"""Immutable SQLite ledger for the limit-up v2 Champion/Challenger Shadow Arena.

Hardened safety invariants (post-Codex audit):
* Sentinel table ``arena_meta`` refuses opening any existing non-Arena SQLite DB
  (e.g. accidental pointer to #212 ``limit-up-shadow.sqlite3`` or live/paper DBs).
* Rollback journal mode (``journal_mode=DELETE``), never WAL, so ``ArenaReader``
  (``mode=ro`` + ``PRAGMA query_only=ON``) never needs directory write permission.
* Slot-level partial unique index ``WHERE role = 'champion'`` + ``BEGIN IMMEDIATE``
  transactions + guarded ``UPDATE ... WHERE role = ?`` physically prevent
  concurrent double-champion races.
* Full canonical SHA-256 snapshot digest and full-field outcome comparison detect
  any silent mutation attempts.
* In-DB promotion approval gate re-verifies slot match, 60-session/30-fill
  thresholds, positive CI, and all-true checks before swapping champion.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
import re
from typing import Any, Iterator, Literal, Sequence
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field, model_validator

from qsys.research.limit_up_v2.outcomes import (
    ARENA_ENTRY_MODES,
    ARENA_EXIT_POLICIES,
    ArenaEntryMode,
    ArenaExitPolicy,
)


ModelRole = Literal["champion", "challenger", "retired"]
ActionKind = Literal["TRADE", "NO_TRADE"]
UncertaintyKind = Literal["low", "medium", "high"]
PromotionStatus = Literal["proposed", "approved", "rejected"]

ARENA_SCHEMA_KIND = "limit_up_v2_arena"
ARENA_SCHEMA_VERSION = 3
SUPPORTED_SCHEMA_VERSIONS = frozenset({2, 3})
MIN_PROMOTION_SESSIONS = 60
MIN_PROMOTION_FILLS = 30
BACKFILL_CURSOR_META_KEY = "backfill_cursor_v1"
_ISO_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


@dataclass(frozen=True)
class BackfillCursor:
    """4 元组严格全序回填游标，对应 (prediction_date DESC, model_id ASC, rank ASC, symbol ASC)（#793）。"""

    prediction_date: date
    model_id: str
    rank: int
    symbol: str

    def __post_init__(self) -> None:
        if not isinstance(self.prediction_date, date) or isinstance(self.prediction_date, datetime):
            raise ValueError("BackfillCursor.prediction_date must be a date")
        if type(self.model_id) is not str or not self.model_id or self.model_id != self.model_id.strip():
            raise ValueError("BackfillCursor.model_id must be a non-empty trimmed str")
        if type(self.rank) is not int or self.rank < 1:
            raise ValueError("BackfillCursor.rank must be an int >= 1")
        if type(self.symbol) is not str or not self.symbol or self.symbol != self.symbol.strip():
            raise ValueError("BackfillCursor.symbol must be a non-empty trimmed str")

    def order_key(self) -> tuple[int, str, int, str]:
        """越大表示在 (prediction_date DESC, model_id ASC, rank ASC, symbol ASC) 中越靠后。"""
        return (-self.prediction_date.toordinal(), self.model_id, self.rank, self.symbol)

    def to_json(self) -> str:
        return json.dumps(
            {
                "prediction_date": self.prediction_date.isoformat(),
                "model_id": self.model_id,
                "rank": self.rank,
                "symbol": self.symbol,
            },
            ensure_ascii=False,
            sort_keys=True,
        )

    @classmethod
    def from_json(cls, raw: str) -> "BackfillCursor":
        if type(raw) is not str:
            raise ValueError("cursor payload must be a JSON string")
        data = json.loads(raw)
        if type(data) is not dict or set(data.keys()) != {"prediction_date", "model_id", "rank", "symbol"}:
            raise ValueError("cursor payload must be an object with exact 4 keys")
        pred_raw = data["prediction_date"]
        if type(pred_raw) is not str or not _ISO_DATE_RE.fullmatch(pred_raw):
            raise ValueError("cursor prediction_date must be YYYY-MM-DD")
        return cls(
            prediction_date=date.fromisoformat(pred_raw),
            model_id=data["model_id"],
            rank=data["rank"],
            symbol=data["symbol"],
        )

    @classmethod
    def from_row(cls, row: dict[str, Any]) -> "BackfillCursor":
        pred = row["prediction_date"]
        pred_date = pred if isinstance(pred, date) and not isinstance(pred, datetime) else date.fromisoformat(str(pred))
        return cls(
            prediction_date=pred_date,
            model_id=str(row["model_id"]),
            rank=int(row["rank"]),
            symbol=str(row["symbol"]),
        )


@dataclass(frozen=True)
class PendingBackfillWindow:
    """单轮有界回填窗口：合并去重后的待处理行、游标段键集合与游标后继是否仍有更多行。"""

    rows: list[dict[str, Any]]
    cursor_keys: frozenset[tuple[str, str, str]]
    has_more: bool


def arena_replay_path(state: Path, day: date) -> Path:
    """Keep each replay ledger separate from the prospective Arena database."""
    return state.with_name(f"{state.stem}-replay-{day.isoformat()}{state.suffix}")


class ArenaModelRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_id: str = Field(min_length=1)
    role: ModelRole
    pool: Literal["continuation", "first_board"]
    entry_mode: ArenaEntryMode
    exit_policy: ArenaExitPolicy
    artifact_path: str = Field(min_length=1)
    artifact_sha: str = Field(min_length=7)
    registered_at: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _has_tz(self) -> "ArenaModelRecord":
        if self.registered_at.tzinfo is None:
            raise ValueError("registered_at must include timezone")
        return self


class ArenaPickRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    rank: int = Field(ge=1)
    symbol: str = Field(min_length=1)
    pool_tier: str = ""
    p_fill: float = Field(ge=0.0, le=1.0)
    expected_net_return: float
    q10_return: float
    p_touch: float = Field(ge=0.0, le=1.0)
    p_seal_given_touch: float = Field(ge=0.0, le=1.0)
    p_close: float = Field(ge=0.0, le=1.0)
    utility: float
    disagreement_std: float = Field(ge=0.0, default=0.0)
    uncertainty_level: UncertaintyKind = "low"
    selected_for_trade: bool = False
    sw_l1_name: str = ""
    gate_passed: bool = False
    filter_reason: str = ""
    attribution_method: str = ""
    attribution: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _coherent_probs(self) -> "ArenaPickRecord":
        if abs(self.p_close - self.p_touch * self.p_seal_given_touch) > 1e-6:
            raise ValueError("p_close must equal p_touch * p_seal_given_touch")
        return self


class ArenaSnapshotRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    prediction_date: date
    target_session: date
    model_id: str = Field(min_length=1)
    model_role: ModelRole = "champion"
    generated_at: datetime
    sentiment_regime: str = Field(min_length=1)
    action: ActionKind
    eligible_count: int = Field(ge=0)
    drift_psi: float | None = Field(default=None, ge=0.0)
    data_sha: str = Field(min_length=7)
    expert_weights: dict[str, float] = Field(default_factory=dict)
    picks: tuple[ArenaPickRecord, ...] = ()

    @model_validator(mode="after")
    def _coherent_snapshot(self) -> "ArenaSnapshotRecord":
        if self.target_session <= self.prediction_date:
            raise ValueError("target_session must be after prediction_date")
        if self.generated_at.tzinfo is None:
            raise ValueError("generated_at must include timezone")
        ranks = [p.rank for p in self.picks]
        if ranks and ranks != list(range(1, len(ranks) + 1)):
            raise ValueError("pick ranks must be contiguous starting at 1")
        symbols = [p.symbol for p in self.picks]
        if len(symbols) != len(set(symbols)):
            raise ValueError("pick symbols must be unique")
        selected_count = sum(1 for p in self.picks if p.selected_for_trade)
        if self.action == "NO_TRADE" and selected_count > 0:
            raise ValueError("NO_TRADE snapshot cannot mark picks as selected_for_trade")
        return self

    def content_sha(self) -> str:
        pick_dicts: list[dict[str, Any]] = []
        for p in self.picks:
            d = p.model_dump(mode="json")
            # Preserve exact v2 content_sha compatibility when v3 columns are default/unset.
            if not d.get("sw_l1_name") and not d.get("gate_passed") and not d.get("filter_reason") and not d.get("attribution_method"):
                for k in ("sw_l1_name", "gate_passed", "filter_reason", "attribution_method"):
                    d.pop(k, None)
            pick_dicts.append(d)
        payload = {
            "prediction_date": self.prediction_date.isoformat(),
            "target_session": self.target_session.isoformat(),
            "model_id": self.model_id,
            "model_role": self.model_role,
            "sentiment_regime": self.sentiment_regime,
            "action": self.action,
            "eligible_count": self.eligible_count,
            "drift_psi": self.drift_psi,
            "data_sha": self.data_sha,
            "expert_weights": self.expert_weights,
            "picks": pick_dicts,
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ArenaOutcomeRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    prediction_date: date
    model_id: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    observed_at: datetime
    outcome_filled: bool
    outcome_fill_reason: str = ""
    outcome_net_return: float | None = None
    outcome_exit_date: date | None = None
    outcome_exit_reason: str = ""
    outcome_sell_blocked: bool = False
    actual_touch: bool
    actual_close: bool

    @model_validator(mode="after")
    def _coherent_outcome(self) -> "ArenaOutcomeRecord":
        if self.observed_at.tzinfo is None:
            raise ValueError("observed_at must include timezone")
        if self.actual_close and not self.actual_touch:
            raise ValueError("actual_close implies actual_touch")
        return self


class PromotionProposalRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    proposal_id: str = Field(min_length=1)
    challenger_id: str = Field(min_length=1)
    champion_id: str = Field(min_length=1)
    created_at: datetime
    window_sessions: int = Field(ge=1)
    challenger_fills: int = Field(ge=0)
    challenger_cum_return: float
    champion_cum_return: float
    bootstrap_ci_low: float
    status: PromotionStatus = "proposed"
    evidence: dict[str, Any] = Field(default_factory=dict)
    decided_by: str | None = None
    decided_at: datetime | None = None


_SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS arena_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

INSERT OR IGNORE INTO arena_meta (key, value) VALUES ('kind', '{ARENA_SCHEMA_KIND}');
INSERT OR IGNORE INTO arena_meta (key, value) VALUES ('schema_version', '{ARENA_SCHEMA_VERSION}');

CREATE TABLE IF NOT EXISTS arena_models (
    model_id TEXT PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('champion', 'challenger', 'retired')),
    pool TEXT NOT NULL,
    entry_mode TEXT NOT NULL,
    exit_policy TEXT NOT NULL,
    artifact_path TEXT NOT NULL,
    artifact_sha TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_arena_active_champion_per_slot
ON arena_models (pool, entry_mode, exit_policy)
WHERE role = 'champion';

CREATE TABLE IF NOT EXISTS arena_snapshots (
    prediction_date TEXT NOT NULL,
    target_session TEXT NOT NULL,
    model_id TEXT NOT NULL,
    model_role TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    sentiment_regime TEXT NOT NULL,
    action TEXT NOT NULL,
    eligible_count INTEGER NOT NULL,
    drift_psi REAL,
    data_sha TEXT NOT NULL,
    snapshot_sha TEXT NOT NULL,
    expert_weights_json TEXT NOT NULL,
    PRIMARY KEY (prediction_date, model_id),
    FOREIGN KEY (model_id) REFERENCES arena_models(model_id)
);

CREATE TABLE IF NOT EXISTS arena_picks (
    prediction_date TEXT NOT NULL,
    model_id TEXT NOT NULL,
    rank INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    pool_tier TEXT NOT NULL,
    p_fill REAL NOT NULL,
    expected_net_return REAL NOT NULL,
    q10_return REAL NOT NULL,
    p_touch REAL NOT NULL,
    p_seal_given_touch REAL NOT NULL,
    p_close REAL NOT NULL,
    utility REAL NOT NULL,
    disagreement_std REAL NOT NULL,
    uncertainty_level TEXT NOT NULL,
    selected_for_trade INTEGER NOT NULL,
    sw_l1_name TEXT NOT NULL DEFAULT '',
    gate_passed INTEGER NOT NULL DEFAULT 0,
    filter_reason TEXT NOT NULL DEFAULT '',
    attribution_method TEXT NOT NULL DEFAULT '',
    attribution_json TEXT NOT NULL,
    PRIMARY KEY (prediction_date, model_id, symbol),
    FOREIGN KEY (prediction_date, model_id)
      REFERENCES arena_snapshots(prediction_date, model_id)
);

CREATE TABLE IF NOT EXISTS arena_outcomes (
    prediction_date TEXT NOT NULL,
    model_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    outcome_filled INTEGER NOT NULL,
    outcome_fill_reason TEXT NOT NULL,
    outcome_net_return REAL,
    outcome_exit_date TEXT,
    outcome_exit_reason TEXT NOT NULL,
    outcome_sell_blocked INTEGER NOT NULL,
    actual_touch INTEGER NOT NULL,
    actual_close INTEGER NOT NULL,
    PRIMARY KEY (prediction_date, model_id, symbol),
    FOREIGN KEY (prediction_date, model_id, symbol)
      REFERENCES arena_picks(prediction_date, model_id, symbol)
);

CREATE TABLE IF NOT EXISTS arena_promotions (
    proposal_id TEXT PRIMARY KEY,
    challenger_id TEXT NOT NULL,
    champion_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    window_sessions INTEGER NOT NULL,
    challenger_fills INTEGER NOT NULL,
    challenger_cum_return REAL NOT NULL,
    champion_cum_return REAL NOT NULL,
    bootstrap_ci_low REAL NOT NULL,
    status TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    decided_by TEXT,
    decided_at TEXT
);
"""


def _verify_existing_db_is_arena(path: Path) -> None:
    """Refuse symlink/hardlink aliases and any existing non-Arena SQLite DB (P0-2/P0-6)."""
    if path.is_symlink():
        raise ValueError(f"refusing symlink database path: {path}")
    if not path.exists():
        return
    st = path.stat()
    if st.st_nlink > 1:
        raise ValueError(f"refusing hardlinked database path (nlink={st.st_nlink}): {path}")
    if st.st_size == 0:
        return
    uri = f"file:{path.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        tables = {
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if not tables:
            return
        if "arena_meta" not in tables:
            raise ValueError(
                f"refusing to open non-arena SQLite database: {path} "
                f"(found tables: {sorted(tables)[:5]})"
            )
        row = con.execute(
            "SELECT value FROM arena_meta WHERE key = 'kind'"
        ).fetchone()
        if row is None or row[0] != ARENA_SCHEMA_KIND:
            raise ValueError(f"SQLite database has unexpected arena_meta kind: {path}")
        ver_row = con.execute(
            "SELECT value FROM arena_meta WHERE key = 'schema_version'"
        ).fetchone()
        if ver_row is None:
            raise ValueError(f"SQLite database missing arena_meta schema_version: {path}")
        try:
            ver = int(ver_row[0])
        except ValueError as exc:
            raise ValueError(f"SQLite database has invalid arena_meta schema_version: {path}") from exc
        if ver not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"SQLite database has unsupported arena_meta schema_version={ver}: {path}"
            )
    finally:
        con.close()


def _ensure_v3_columns(con: sqlite3.Connection) -> None:
    """Atomically upgrade existing v2 arena_picks tables in-place (must run inside BEGIN IMMEDIATE)."""
    cols = _table_columns(con, "arena_picks")
    added_gate_passed = False
    migrations = [
        ("sw_l1_name", "ALTER TABLE arena_picks ADD COLUMN sw_l1_name TEXT NOT NULL DEFAULT ''"),
        ("gate_passed", "ALTER TABLE arena_picks ADD COLUMN gate_passed INTEGER NOT NULL DEFAULT 0"),
        ("filter_reason", "ALTER TABLE arena_picks ADD COLUMN filter_reason TEXT NOT NULL DEFAULT ''"),
        ("attribution_method", "ALTER TABLE arena_picks ADD COLUMN attribution_method TEXT NOT NULL DEFAULT ''"),
    ]
    for col_name, ddl in migrations:
        if col_name not in cols:
            con.execute(ddl)
            if col_name == "gate_passed":
                added_gate_passed = True
    if added_gate_passed:
        con.execute("UPDATE arena_picks SET gate_passed = selected_for_trade")
    con.execute(
        "INSERT OR REPLACE INTO arena_meta (key, value) VALUES ('schema_version', ?)",
        (str(ARENA_SCHEMA_VERSION),),
    )


def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in con.execute(f"PRAGMA table_info({table})").fetchall()}


@contextmanager
def _immediate_tx(path: Path, *, exclusive: bool = False) -> Iterator[sqlite3.Connection]:
    """Open SQLite with sentinel re-check + explicit BEGIN IMMEDIATE/EXCLUSIVE to serialize writers."""
    _verify_existing_db_is_arena(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA foreign_keys=ON")
        con.execute("BEGIN EXCLUSIVE" if exclusive else "BEGIN IMMEDIATE")
        yield con
        con.execute("COMMIT")
    except BaseException:
        if con.in_transaction:
            con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def _sqlite_ro_uri(path: Path) -> str:
    return f"file:{quote(str(path.resolve()), safe='/')}?mode=ro"


def _verify_ro_sentinel(con: sqlite3.Connection, path: Path) -> None:
    row = con.execute(
        "SELECT value FROM arena_meta WHERE key = 'kind'"
    ).fetchone()
    if row is None or row[0] != ARENA_SCHEMA_KIND:
        raise ValueError(f"SQLite database is not a valid limit_up_v2 arena DB: {path}")
    ver_row = con.execute(
        "SELECT value FROM arena_meta WHERE key = 'schema_version'"
    ).fetchone()
    if ver_row is None or int(ver_row[0]) not in SUPPORTED_SCHEMA_VERSIONS:
        raise ValueError(f"SQLite database has unsupported arena schema_version: {path}")


def _connect_ro(path: Path) -> sqlite3.Connection:
    try:
        lst = os.lstat(path)
    except FileNotFoundError as exc:
        raise FileNotFoundError(f"arena sqlite does not exist: {path}") from exc
    if stat.S_ISLNK(lst.st_mode):
        raise ValueError(f"refusing symlink database path: {path}")
    if not stat.S_ISREG(lst.st_mode):
        raise ValueError(f"refusing non-regular database path: {path}")
    if lst.st_nlink > 1:
        raise ValueError(f"refusing hardlinked database path (nlink={lst.st_nlink}): {path}")
    con = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=5.0, isolation_level=None)
    con.row_factory = sqlite3.Row
    try:
        con.execute("PRAGMA query_only=ON")
    except BaseException:
        con.close()
        raise
    return con


@contextmanager
def _ro_tx(path: Path) -> Iterator[sqlite3.Connection]:
    """Open a verified read-only SQLite connection with sentinel check inside BEGIN."""
    con = _connect_ro(path)
    try:
        con.execute("BEGIN")
        _verify_ro_sentinel(con, path)
        yield con
    finally:
        if con.in_transaction:
            try:
                con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        con.close()


def _verify_ledger_has_real_evidence(
    con: sqlite3.Connection,
    challenger_id: str,
    champion_id: str,
) -> None:
    """P0-4: verify the DB holds >=60 common non-empty settled sessions & >=30 in-window fills."""
    common_cte = """
        WITH common_days AS (
            SELECT s1.prediction_date
            FROM arena_snapshots s1
            JOIN arena_snapshots s2
              ON s1.prediction_date = s2.prediction_date
             AND s1.target_session = s2.target_session
             AND s1.data_sha = s2.data_sha
            WHERE s1.model_id = ? AND s2.model_id = ?
              AND EXISTS (
                  SELECT 1 FROM arena_picks p1
                  WHERE p1.prediction_date = s1.prediction_date AND p1.model_id = ?
              )
              AND EXISTS (
                  SELECT 1 FROM arena_picks p2
                  WHERE p2.prediction_date = s2.prediction_date AND p2.model_id = ?
              )
              AND NOT EXISTS (
                  SELECT 1 FROM arena_picks p
                  LEFT JOIN arena_outcomes o
                    ON o.prediction_date = p.prediction_date
                   AND o.model_id = p.model_id
                   AND o.symbol = p.symbol
                  WHERE p.prediction_date = s1.prediction_date
                    AND p.model_id IN (?, ?)
                    AND o.outcome_filled IS NULL
              )
        )
    """
    params = (challenger_id, champion_id, challenger_id, champion_id, challenger_id, champion_id)
    common_days_row = con.execute(
        common_cte + "SELECT COUNT(*) AS cnt FROM common_days", params,
    ).fetchone()
    real_sessions = int(common_days_row["cnt"]) if common_days_row else 0
    if real_sessions < MIN_PROMOTION_SESSIONS:
        raise ValueError(
            f"ledger holds only {real_sessions} common settled sessions "
            f"(minimum required: {MIN_PROMOTION_SESSIONS})"
        )
    fills_row = con.execute(
        common_cte
        + """
        SELECT COUNT(*) AS cnt
        FROM arena_picks p
        JOIN common_days cd ON cd.prediction_date = p.prediction_date
        JOIN arena_outcomes o
          ON o.prediction_date = p.prediction_date
         AND o.model_id = p.model_id
         AND o.symbol = p.symbol
        WHERE p.model_id = ?
          AND p.selected_for_trade = 1
          AND o.outcome_filled = 1
          AND o.outcome_net_return IS NOT NULL
        """,
        (*params, challenger_id),
    ).fetchone()
    real_fills = int(fills_row["cnt"]) if fills_row else 0
    if real_fills < MIN_PROMOTION_FILLS:
        raise ValueError(
            f"ledger holds only {real_fills} in-window settled fills for {challenger_id!r} "
            f"(minimum required: {MIN_PROMOTION_FILLS})"
        )


def _validate_promotion_evidence(
    *,
    window_sessions: int,
    challenger_fills: int,
    challenger_cum_return: float,
    champion_cum_return: float,
    bootstrap_ci_low: float,
    evidence: dict[str, Any],
) -> None:
    if window_sessions < MIN_PROMOTION_SESSIONS:
        raise ValueError(
            f"promotion requires at least {MIN_PROMOTION_SESSIONS} sessions (got {window_sessions})"
        )
    if challenger_fills < MIN_PROMOTION_FILLS:
        raise ValueError(
            f"promotion requires at least {MIN_PROMOTION_FILLS} fills (got {challenger_fills})"
        )
    if challenger_cum_return <= 0.0:
        raise ValueError("challenger cumulative return must be strictly positive")
    if challenger_cum_return <= champion_cum_return:
        raise ValueError("challenger cumulative return must exceed champion cumulative return")
    if bootstrap_ci_low <= 0.0:
        raise ValueError("promotion requires positive Bonferroni block-bootstrap CI lower bound")
    checks = evidence.get("checks")
    if not isinstance(checks, dict) or not checks or not all(bool(v) for v in checks.values()):
        raise ValueError("promotion evidence must contain a non-empty all-true checks dict")


class ArenaWriter:
    """Offline batch writer enforcing strict immutability, DB sentinel, and serialized locking."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        _verify_existing_db_is_arena(self.path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.path), timeout=30.0, isolation_level=None)
        try:
            con.execute("PRAGMA journal_mode=DELETE")
            con.execute("PRAGMA foreign_keys=ON")
            con.execute("BEGIN IMMEDIATE")
            for stmt in _SCHEMA_SQL.split(";"):
                s = stmt.strip()
                if s:
                    con.execute(s)
            _ensure_v3_columns(con)
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
        finally:
            con.close()

    def register_model(self, record: ArenaModelRecord) -> None:
        if record.exit_policy not in ARENA_EXIT_POLICIES:
            raise ValueError(
                f"exit_policy {record.exit_policy!r} is not allowed in Arena "
                f"(allowed: {ARENA_EXIT_POLICIES})"
            )
        if record.entry_mode == "intraday_broken_reseal_0925":
            from qsys.research.limit_up_v2.arena_route_b import validate_feature_columns_sha256

            if record.exit_policy != "two_stage_limit_hold_next_min":
                raise ValueError(
                    "intraday_broken_reseal_0925 registration requires "
                    "exit_policy='two_stage_limit_hold_next_min'"
                )
            raw_top_k = record.metadata.get("top_k_selection")
            if isinstance(raw_top_k, bool) or not isinstance(raw_top_k, int) or raw_top_k < 1:
                raise ValueError(
                    "intraday_broken_reseal_0925 registration requires positive integer "
                    "metadata['top_k_selection']"
                )
            if "feature_columns_sha256" not in record.metadata:
                raise ValueError(
                    "intraday_broken_reseal_0925 registration requires "
                    "metadata['feature_columns_sha256']"
                )
            validate_feature_columns_sha256(record.metadata["feature_columns_sha256"])
        meta_json = json.dumps(record.metadata, ensure_ascii=False, sort_keys=True)
        with _immediate_tx(self.path) as con:
            existing = con.execute(
                "SELECT model_id, artifact_sha, metadata_json FROM arena_models WHERE model_id = ?",
                (record.model_id,),
            ).fetchone()
            if existing is not None:
                if existing["artifact_sha"] == record.artifact_sha and existing["metadata_json"] == meta_json:
                    return
                raise ValueError(
                    f"model_id {record.model_id!r} already exists with different artifact_sha or metadata"
                )
            try:
                con.execute(
                    """
                    INSERT INTO arena_models (
                        model_id, role, pool, entry_mode, exit_policy,
                        artifact_path, artifact_sha, registered_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.model_id, record.role, record.pool,
                        record.entry_mode, record.exit_policy,
                        record.artifact_path, record.artifact_sha,
                        record.registered_at.isoformat(),
                        meta_json,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise ValueError(
                    f"active champion already exists for ({record.pool}, "
                    f"{record.entry_mode}, {record.exit_policy})"
                ) from exc

    def _insert_snapshot_in_tx(
        self,
        con: sqlite3.Connection,
        snapshot: ArenaSnapshotRecord,
        *,
        before_insert: Callable[[], None] | None = None,
    ) -> bool:
        pred_iso = snapshot.prediction_date.isoformat()
        digest = snapshot.content_sha()
        existing = con.execute(
            """
            SELECT snapshot_sha FROM arena_snapshots
            WHERE prediction_date = ? AND model_id = ?
            """,
            (pred_iso, snapshot.model_id),
        ).fetchone()
        if existing is not None:
            if existing["snapshot_sha"] == digest:
                return False
            raise ValueError(
                f"immutable snapshot conflict for ({pred_iso}, {snapshot.model_id})"
            )
        if before_insert is not None:
            before_insert()
        con.execute(
            """
            INSERT INTO arena_snapshots (
                prediction_date, target_session, model_id, model_role, generated_at,
                sentiment_regime, action, eligible_count, drift_psi,
                data_sha, snapshot_sha, expert_weights_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                pred_iso,
                snapshot.target_session.isoformat(),
                snapshot.model_id,
                snapshot.model_role,
                snapshot.generated_at.isoformat(),
                snapshot.sentiment_regime,
                snapshot.action,
                snapshot.eligible_count,
                snapshot.drift_psi,
                snapshot.data_sha,
                digest,
                json.dumps(snapshot.expert_weights, ensure_ascii=False, sort_keys=True),
            ),
        )
        for pick in snapshot.picks:
            con.execute(
                """
                INSERT INTO arena_picks (
                    prediction_date, model_id, rank, symbol, pool_tier,
                    p_fill, expected_net_return, q10_return,
                    p_touch, p_seal_given_touch, p_close, utility,
                    disagreement_std, uncertainty_level, selected_for_trade,
                    sw_l1_name, gate_passed, filter_reason, attribution_method,
                    attribution_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pred_iso, snapshot.model_id, pick.rank, pick.symbol, pick.pool_tier,
                    pick.p_fill, pick.expected_net_return, pick.q10_return,
                    pick.p_touch, pick.p_seal_given_touch, pick.p_close, pick.utility,
                    pick.disagreement_std, pick.uncertainty_level,
                    int(pick.selected_for_trade),
                    pick.sw_l1_name,
                    int(pick.gate_passed),
                    pick.filter_reason,
                    pick.attribution_method,
                    json.dumps(pick.attribution, ensure_ascii=False, sort_keys=True),
                ),
            )
        return True

    def publish_snapshot(
        self,
        snapshot: ArenaSnapshotRecord,
        *,
        before_insert: Callable[[], None] | None = None,
    ) -> bool:
        """Persist an immutable snapshot; exact content_sha match is idempotent, any diff raises."""
        with _immediate_tx(self.path, exclusive=(before_insert is not None)) as con:
            inserted = self._insert_snapshot_in_tx(con, snapshot, before_insert=before_insert)
            if inserted and before_insert is not None:
                before_insert()
            return inserted

    def publish_snapshots_batch(
        self,
        snapshots: Sequence[ArenaSnapshotRecord],
        *,
        before_insert: Callable[[], None] | None = None,
    ) -> dict[str, bool]:
        """Atomically publish all model snapshots for a day in one transaction (P0-4/#792).

        When ``before_insert`` is provided, uses ``BEGIN EXCLUSIVE`` so concurrent readers cannot
        block ``COMMIT`` past the deadline; invokes ``before_insert`` right before any new INSERT
        (skipping pure idempotent hits) and once more immediately before COMMIT.
        """
        results: dict[str, bool] = {}
        inserted_any = False
        with _immediate_tx(self.path, exclusive=(before_insert is not None)) as con:
            for snap in snapshots:
                inserted = self._insert_snapshot_in_tx(con, snap, before_insert=before_insert)
                results[snap.model_id] = inserted
                inserted_any = inserted_any or inserted
            if inserted_any and before_insert is not None:
                before_insert()
        return results

    def record_outcomes(self, outcomes: list[ArenaOutcomeRecord]) -> int:
        """Persist immutable outcome facts; idempotent on exact full-field match, raises on any diff."""
        inserted = 0
        with _immediate_tx(self.path) as con:
            for item in outcomes:
                pred_iso = item.prediction_date.isoformat()
                exit_iso = item.outcome_exit_date.isoformat() if item.outcome_exit_date else None
                existing = con.execute(
                    """
                    SELECT outcome_filled, outcome_fill_reason, outcome_net_return,
                           outcome_exit_date, outcome_exit_reason, outcome_sell_blocked,
                           actual_touch, actual_close
                    FROM arena_outcomes
                    WHERE prediction_date = ? AND model_id = ? AND symbol = ?
                    """,
                    (pred_iso, item.model_id, item.symbol),
                ).fetchone()
                if existing is not None:
                    same_ret = (
                        existing["outcome_net_return"] is None and item.outcome_net_return is None
                    ) or (
                        existing["outcome_net_return"] is not None
                        and item.outcome_net_return is not None
                        and float(existing["outcome_net_return"]) == float(item.outcome_net_return)
                    )
                    if (
                        bool(existing["outcome_filled"]) == item.outcome_filled
                        and existing["outcome_fill_reason"] == item.outcome_fill_reason
                        and same_ret
                        and existing["outcome_exit_date"] == exit_iso
                        and existing["outcome_exit_reason"] == item.outcome_exit_reason
                        and bool(existing["outcome_sell_blocked"]) == item.outcome_sell_blocked
                        and bool(existing["actual_touch"]) == item.actual_touch
                        and bool(existing["actual_close"]) == item.actual_close
                    ):
                        continue
                    raise ValueError(
                        f"immutable outcome conflict for ({pred_iso}, {item.model_id}, {item.symbol})"
                    )
                con.execute(
                    """
                    INSERT INTO arena_outcomes (
                        prediction_date, model_id, symbol, observed_at,
                        outcome_filled, outcome_fill_reason, outcome_net_return,
                        outcome_exit_date, outcome_exit_reason, outcome_sell_blocked,
                        actual_touch, actual_close
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        pred_iso, item.model_id, item.symbol, item.observed_at.isoformat(),
                        int(item.outcome_filled), item.outcome_fill_reason,
                        item.outcome_net_return, exit_iso, item.outcome_exit_reason,
                        int(item.outcome_sell_blocked),
                        int(item.actual_touch), int(item.actual_close),
                    ),
                )
                inserted += 1
        return inserted

    def create_promotion_proposal(self, proposal: PromotionProposalRecord) -> None:
        if proposal.status != "proposed":
            raise ValueError("new promotion proposals must start with status='proposed'")
        _validate_promotion_evidence(
            window_sessions=proposal.window_sessions,
            challenger_fills=proposal.challenger_fills,
            challenger_cum_return=proposal.challenger_cum_return,
            champion_cum_return=proposal.champion_cum_return,
            bootstrap_ci_low=proposal.bootstrap_ci_low,
            evidence=proposal.evidence,
        )
        with _immediate_tx(self.path) as con:
            champ = con.execute(
                "SELECT role, pool, entry_mode, exit_policy FROM arena_models WHERE model_id = ?",
                (proposal.champion_id,),
            ).fetchone()
            chall = con.execute(
                "SELECT role, pool, entry_mode, exit_policy FROM arena_models WHERE model_id = ?",
                (proposal.challenger_id,),
            ).fetchone()
            if champ is None or champ["role"] != "champion":
                raise ValueError("proposal champion_id must reference an active champion")
            if chall is None or chall["role"] != "challenger":
                raise ValueError("proposal challenger_id must reference an active challenger")
            if (
                champ["pool"], champ["entry_mode"], champ["exit_policy"]
            ) != (
                chall["pool"], chall["entry_mode"], chall["exit_policy"]
            ):
                raise ValueError("champion and challenger must belong to the exact same slot")
            _verify_ledger_has_real_evidence(con, proposal.challenger_id, proposal.champion_id)
            con.execute(
                """
                INSERT INTO arena_promotions (
                    proposal_id, challenger_id, champion_id, created_at,
                    window_sessions, challenger_fills, challenger_cum_return,
                    champion_cum_return, bootstrap_ci_low, status,
                    evidence_json, decided_by, decided_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    proposal.proposal_id, proposal.challenger_id, proposal.champion_id,
                    proposal.created_at.isoformat(), proposal.window_sessions,
                    proposal.challenger_fills, proposal.challenger_cum_return,
                    proposal.champion_cum_return, proposal.bootstrap_ci_low,
                    proposal.status,
                    json.dumps(proposal.evidence, ensure_ascii=False, sort_keys=True),
                    None, None,
                ),
            )

    def approve_promotion(
        self, proposal_id: str, *, approved_by: str, decided_at: datetime,
    ) -> PromotionProposalRecord:
        """Atomically and safely swap champion under BEGIN IMMEDIATE + full evidence re-check."""
        if not approved_by.strip():
            raise ValueError("approved_by is required for explicit human sign-off")
        if decided_at.tzinfo is None:
            raise ValueError("decided_at must include timezone")
        with _immediate_tx(self.path) as con:
            row = con.execute(
                "SELECT * FROM arena_promotions WHERE proposal_id = ?", (proposal_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"promotion proposal not found: {proposal_id!r}")
            if row["status"] != "proposed":
                raise ValueError(f"proposal {proposal_id!r} is already {row['status']!r}")
            evidence = json.loads(row["evidence_json"])
            _validate_promotion_evidence(
                window_sessions=int(row["window_sessions"]),
                challenger_fills=int(row["challenger_fills"]),
                challenger_cum_return=float(row["challenger_cum_return"]),
                champion_cum_return=float(row["champion_cum_return"]),
                bootstrap_ci_low=float(row["bootstrap_ci_low"]),
                evidence=evidence,
            )
            champ = con.execute(
                "SELECT role, pool, entry_mode, exit_policy FROM arena_models WHERE model_id = ?",
                (row["champion_id"],),
            ).fetchone()
            chall = con.execute(
                "SELECT role, pool, entry_mode, exit_policy FROM arena_models WHERE model_id = ?",
                (row["challenger_id"],),
            ).fetchone()
            if champ is None or champ["role"] != "champion":
                raise ValueError("recorded champion is no longer the active champion")
            if chall is None or chall["role"] != "challenger":
                raise ValueError("recorded challenger is no longer an active challenger")
            if (
                champ["pool"], champ["entry_mode"], champ["exit_policy"]
            ) != (
                chall["pool"], chall["entry_mode"], chall["exit_policy"]
            ):
                raise ValueError("champion and challenger belong to different slots")
            _verify_ledger_has_real_evidence(con, row["challenger_id"], row["champion_id"])

            c1 = con.execute(
                "UPDATE arena_models SET role = 'retired' WHERE model_id = ? AND role = 'champion'",
                (row["champion_id"],),
            )
            if c1.rowcount != 1:
                raise ValueError("concurrent modification detected while retiring champion")
            c2 = con.execute(
                "UPDATE arena_models SET role = 'champion' WHERE model_id = ? AND role = 'challenger'",
                (row["challenger_id"],),
            )
            if c2.rowcount != 1:
                raise ValueError("concurrent modification detected while promoting challenger")
            c3 = con.execute(
                """
                UPDATE arena_promotions
                SET status = 'approved', decided_by = ?, decided_at = ?
                WHERE proposal_id = ? AND status = 'proposed'
                """,
                (approved_by.strip(), decided_at.isoformat(), proposal_id),
            )
            if c3.rowcount != 1:
                raise ValueError("concurrent modification detected while approving proposal")
            updated = con.execute(
                "SELECT * FROM arena_promotions WHERE proposal_id = ?", (proposal_id,),
            ).fetchone()
        return _row_to_proposal(updated)

    def retire_model(
        self,
        model_id: str,
        *,
        reason: str,
        retired_by: str,
        retired_at: datetime,
    ) -> dict[str, Any]:
        """Atomically retire a champion or challenger while preserving history and metadata.

        Any pending ``proposed`` promotion rows referencing the retired model are
        atomically marked ``rejected`` so no orphaned proposals remain active.
        """
        clean_reason = reason.strip()
        clean_actor = retired_by.strip()
        if not clean_reason:
            raise ValueError("reason is required when retiring an arena model")
        if not clean_actor:
            raise ValueError("retired_by is required when retiring an arena model")
        if retired_at.tzinfo is None:
            raise ValueError("retired_at must include timezone")

        retired_iso = retired_at.isoformat()
        with _immediate_tx(self.path) as con:
            row = con.execute(
                "SELECT role, metadata_json FROM arena_models WHERE model_id = ?",
                (model_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"arena model not found: {model_id!r}")
            prev_role = str(row["role"])
            if prev_role == "retired":
                raise ValueError(f"arena model {model_id!r} is already retired")

            meta = json.loads(row["metadata_json"] or "{}")
            if not isinstance(meta, dict):
                meta = {}
            meta["retirement"] = {
                "reason": clean_reason,
                "retired_by": clean_actor,
                "retired_at": retired_iso,
                "previous_role": prev_role,
            }
            c_model = con.execute(
                """
                UPDATE arena_models
                SET role = 'retired', metadata_json = ?
                WHERE model_id = ? AND role != 'retired'
                """,
                (json.dumps(meta, ensure_ascii=False, sort_keys=True), model_id),
            )
            if c_model.rowcount != 1:
                raise ValueError(f"concurrent modification detected while retiring {model_id!r}")

            pending = con.execute(
                """
                SELECT proposal_id, evidence_json
                FROM arena_promotions
                WHERE status = 'proposed' AND (champion_id = ? OR challenger_id = ?)
                ORDER BY proposal_id
                """,
                (model_id, model_id),
            ).fetchall()
            rejected_ids: list[str] = []
            for prop in pending:
                prop_id = str(prop["proposal_id"])
                ev = json.loads(prop["evidence_json"] or "{}")
                if not isinstance(ev, dict):
                    ev = {}
                ev["auto_rejected_on_retirement"] = {
                    "retired_model_id": model_id,
                    "reason": clean_reason,
                    "retired_by": clean_actor,
                    "retired_at": retired_iso,
                }
                c_prop = con.execute(
                    """
                    UPDATE arena_promotions
                    SET status = 'rejected', decided_by = ?, decided_at = ?, evidence_json = ?
                    WHERE proposal_id = ? AND status = 'proposed'
                    """,
                    (
                        clean_actor,
                        retired_iso,
                        json.dumps(ev, ensure_ascii=False, sort_keys=True),
                        prop_id,
                    ),
                )
                if c_prop.rowcount != 1:
                    raise ValueError(f"concurrent modification detected while rejecting proposal {prop_id!r}")
                rejected_ids.append(prop_id)

        return {
            "model_id": model_id,
            "previous_role": prev_role,
            "role": "retired",
            "retired_by": clean_actor,
            "retired_at": retired_iso,
            "reason": clean_reason,
            "rejected_proposals": rejected_ids,
        }

    def compare_and_set_backfill_cursor(
        self,
        expected: BackfillCursor | None,
        new_cursor: BackfillCursor | None,
        *,
        allow_corrupt_reset: bool = False,
    ) -> bool:
        """原子 CAS 更新/清除回填游标，防止并发运行互相覆盖或回退（#793）。"""
        with _immediate_tx(self.path) as con:
            row = con.execute(
                "SELECT value FROM arena_meta WHERE key = ?",
                (BACKFILL_CURSOR_META_KEY,),
            ).fetchone()
            current: BackfillCursor | None = None
            is_corrupt = False
            if row is not None:
                try:
                    current = BackfillCursor.from_json(str(row["value"]))
                except (ValueError, TypeError, json.JSONDecodeError):
                    is_corrupt = True
            if is_corrupt:
                if not allow_corrupt_reset:
                    return False
            elif current != expected:
                return False
            if new_cursor is None:
                con.execute(
                    "DELETE FROM arena_meta WHERE key = ?",
                    (BACKFILL_CURSOR_META_KEY,),
                )
            else:
                con.execute(
                    "INSERT OR REPLACE INTO arena_meta (key, value) VALUES (?, ?)",
                    (BACKFILL_CURSOR_META_KEY, new_cursor.to_json()),
                )
        return True


def _row_to_model(row: sqlite3.Row) -> ArenaModelRecord:
    return ArenaModelRecord(
        model_id=row["model_id"],
        role=row["role"],
        pool=row["pool"],
        entry_mode=row["entry_mode"],
        exit_policy=row["exit_policy"],
        artifact_path=row["artifact_path"],
        artifact_sha=row["artifact_sha"],
        registered_at=datetime.fromisoformat(row["registered_at"]),
        metadata=json.loads(row["metadata_json"]),
    )


def _row_to_proposal(row: sqlite3.Row) -> PromotionProposalRecord:
    return PromotionProposalRecord(
        proposal_id=row["proposal_id"],
        challenger_id=row["challenger_id"],
        champion_id=row["champion_id"],
        created_at=datetime.fromisoformat(row["created_at"]),
        window_sessions=int(row["window_sessions"]),
        challenger_fills=int(row["challenger_fills"]),
        challenger_cum_return=float(row["challenger_cum_return"]),
        champion_cum_return=float(row["champion_cum_return"]),
        bootstrap_ci_low=float(row["bootstrap_ci_low"]),
        status=row["status"],
        evidence=json.loads(row["evidence_json"]),
        decided_by=row["decided_by"],
        decided_at=datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None,
    )


class ArenaReader:
    """Strictly read-only reader (SQLite ``mode=ro`` + ``query_only=ON`` + sentinel)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @contextmanager
    def read_session(self) -> Iterator[sqlite3.Connection]:
        """Run multiple read queries inside a single consistent read-only SQLite transaction."""
        with _ro_tx(self.path) as con:
            yield con

    @contextmanager
    def _use_con(self, con: sqlite3.Connection | None) -> Iterator[sqlite3.Connection]:
        if con is not None:
            yield con
        else:
            with _ro_tx(self.path) as owned:
                yield owned

    def list_models(
        self,
        *,
        role: ModelRole | None = None,
        con: sqlite3.Connection | None = None,
    ) -> list[ArenaModelRecord]:
        with self._use_con(con) as c:
            if role is None:
                rows = c.execute(
                    "SELECT * FROM arena_models ORDER BY registered_at ASC"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM arena_models WHERE role = ? ORDER BY registered_at ASC",
                    (role,),
                ).fetchall()
        return [_row_to_model(r) for r in rows]

    def get_snapshot(
        self,
        prediction_date: date,
        model_id: str,
        *,
        con: sqlite3.Connection | None = None,
    ) -> ArenaSnapshotRecord | None:
        pred_iso = prediction_date.isoformat()
        with self._use_con(con) as c:
            snap = c.execute(
                "SELECT * FROM arena_snapshots WHERE prediction_date = ? AND model_id = ?",
                (pred_iso, model_id),
            ).fetchone()
            if snap is None:
                return None
            pick_cols = _table_columns(c, "arena_picks")
            pick_rows = c.execute(
                """
                SELECT * FROM arena_picks
                WHERE prediction_date = ? AND model_id = ?
                ORDER BY rank ASC
                """,
                (pred_iso, model_id),
            ).fetchall()
        has_sw = "sw_l1_name" in pick_cols
        has_gp = "gate_passed" in pick_cols
        has_fr = "filter_reason" in pick_cols
        has_am = "attribution_method" in pick_cols
        picks = tuple(
            ArenaPickRecord(
                rank=int(r["rank"]),
                symbol=r["symbol"],
                pool_tier=r["pool_tier"],
                p_fill=float(r["p_fill"]),
                expected_net_return=float(r["expected_net_return"]),
                q10_return=float(r["q10_return"]),
                p_touch=float(r["p_touch"]),
                p_seal_given_touch=float(r["p_seal_given_touch"]),
                p_close=float(r["p_close"]),
                utility=float(r["utility"]),
                disagreement_std=float(r["disagreement_std"]),
                uncertainty_level=r["uncertainty_level"],
                selected_for_trade=bool(r["selected_for_trade"]),
                sw_l1_name=str(r["sw_l1_name"]) if has_sw else "",
                gate_passed=bool(r["gate_passed"]) if has_gp else bool(r["selected_for_trade"]),
                filter_reason=str(r["filter_reason"]) if has_fr else "",
                attribution_method=str(r["attribution_method"]) if has_am else "",
                attribution=json.loads(r["attribution_json"]),
            )
            for r in pick_rows
        )
        return ArenaSnapshotRecord(
            prediction_date=date.fromisoformat(snap["prediction_date"]),
            target_session=date.fromisoformat(snap["target_session"]),
            model_id=snap["model_id"],
            model_role=snap["model_role"],
            generated_at=datetime.fromisoformat(snap["generated_at"]),
            sentiment_regime=snap["sentiment_regime"],
            action=snap["action"],
            eligible_count=int(snap["eligible_count"]),
            drift_psi=float(snap["drift_psi"]) if snap["drift_psi"] is not None else None,
            data_sha=snap["data_sha"],
            expert_weights=json.loads(snap["expert_weights_json"]),
            picks=picks,
        )

    def fetch_joined_records(
        self,
        *,
        model_id: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        include_attribution: bool = True,
        con: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return joined snapshot + pick + optional outcome rows for analytics and briefings."""
        clauses: list[str] = []
        params: list[Any] = []
        if model_id is not None:
            clauses.append("s.model_id = ?")
            params.append(model_id)
        if start_date is not None:
            clauses.append("s.prediction_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("s.prediction_date <= ?")
            params.append(end_date.isoformat())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        with self._use_con(con) as c:
            pick_cols = _table_columns(c, "arena_picks")
            v3_parts = [
                "p.sw_l1_name" if "sw_l1_name" in pick_cols else "'' AS sw_l1_name",
                "p.gate_passed" if "gate_passed" in pick_cols else "p.selected_for_trade AS gate_passed",
                "p.filter_reason" if "filter_reason" in pick_cols else "'' AS filter_reason",
                "p.attribution_method" if "attribution_method" in pick_cols else "'' AS attribution_method",
            ]
            v3_select = ", ".join(v3_parts) + ","
            attr_select = "p.attribution_json," if include_attribution else "'{}' AS attribution_json,"
            sql = f"""
                SELECT s.prediction_date, s.target_session, s.model_id, s.model_role,
                       s.generated_at, s.sentiment_regime, s.action, s.drift_psi, s.data_sha,
                       p.rank, p.symbol, p.pool_tier, p.p_fill,
                       p.expected_net_return, p.q10_return, p.p_close,
                       p.utility, p.disagreement_std, p.uncertainty_level,
                       p.selected_for_trade, {v3_select} {attr_select}
                       o.observed_at, o.outcome_filled, o.outcome_fill_reason, o.outcome_net_return,
                       o.outcome_exit_date, o.outcome_exit_reason,
                       o.outcome_sell_blocked, o.actual_touch, o.actual_close
                FROM arena_snapshots s
                JOIN arena_picks p
                  ON p.prediction_date = s.prediction_date AND p.model_id = s.model_id
                LEFT JOIN arena_outcomes o
                  ON o.prediction_date = p.prediction_date
                 AND o.model_id = p.model_id
                 AND o.symbol = p.symbol
                {where}
                ORDER BY s.prediction_date ASC, s.model_id ASC, p.rank ASC
            """
            rows = c.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["selected_for_trade"] = bool(item["selected_for_trade"])
            item["gate_passed"] = bool(item["gate_passed"])
            item["attribution"] = json.loads(item.pop("attribution_json")) if include_attribution else {}
            if not include_attribution:
                item.pop("attribution_json", None)
            if item["outcome_filled"] is not None:
                item["outcome_filled"] = bool(item["outcome_filled"])
                item["outcome_sell_blocked"] = bool(item["outcome_sell_blocked"])
                item["actual_touch"] = bool(item["actual_touch"])
                item["actual_close"] = bool(item["actual_close"])
            out.append(item)
        return out

    def list_pending_outcome_picks(
        self,
        *,
        max_prediction_days: int | None = None,
        max_rows: int | None = None,
        con: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        """Return minimal unsettled pick keys (SQL-filtered, no attribution JSON).

        When ``max_prediction_days`` is bounded, reserves half of the day budget for the
        newest pending prediction dates and half for the oldest so permanently incomplete
        historical dates can never starve recent sessions.
        """
        if max_prediction_days is not None and (
            isinstance(max_prediction_days, bool)
            or not isinstance(max_prediction_days, int)
            or max_prediction_days < 1
        ):
            raise ValueError("max_prediction_days must be an int >= 1")
        if max_rows is not None and (
            isinstance(max_rows, bool)
            or not isinstance(max_rows, int)
            or max_rows < 1
        ):
            raise ValueError("max_rows must be an int >= 1")
        params: list[Any] = []
        day_clause = ""
        if max_prediction_days is not None:
            recent_quota = max(1, (max_prediction_days + 1) // 2)
            oldest_quota = max_prediction_days - recent_quota
            if oldest_quota > 0:
                day_clause = """
                    AND s.prediction_date IN (
                        SELECT prediction_date FROM (
                            SELECT DISTINCT s2.prediction_date
                            FROM arena_snapshots s2
                            JOIN arena_picks p2
                              ON p2.prediction_date = s2.prediction_date AND p2.model_id = s2.model_id
                            LEFT JOIN arena_outcomes o2
                              ON o2.prediction_date = p2.prediction_date
                             AND o2.model_id = p2.model_id
                             AND o2.symbol = p2.symbol
                            WHERE o2.prediction_date IS NULL
                            ORDER BY s2.prediction_date DESC
                            LIMIT ?
                        )
                        UNION
                        SELECT prediction_date FROM (
                            SELECT DISTINCT s3.prediction_date
                            FROM arena_snapshots s3
                            JOIN arena_picks p3
                              ON p3.prediction_date = s3.prediction_date AND p3.model_id = s3.model_id
                            LEFT JOIN arena_outcomes o3
                              ON o3.prediction_date = p3.prediction_date
                             AND o3.model_id = p3.model_id
                             AND o3.symbol = p3.symbol
                            WHERE o3.prediction_date IS NULL
                            ORDER BY s3.prediction_date ASC
                            LIMIT ?
                        )
                    )
                """
                params.extend([recent_quota, oldest_quota])
            else:
                day_clause = """
                    AND s.prediction_date IN (
                        SELECT DISTINCT s2.prediction_date
                        FROM arena_snapshots s2
                        JOIN arena_picks p2
                          ON p2.prediction_date = s2.prediction_date AND p2.model_id = s2.model_id
                        LEFT JOIN arena_outcomes o2
                          ON o2.prediction_date = p2.prediction_date
                         AND o2.model_id = p2.model_id
                         AND o2.symbol = p2.symbol
                        WHERE o2.prediction_date IS NULL
                        ORDER BY s2.prediction_date DESC
                        LIMIT ?
                    )
                """
                params.append(recent_quota)
        limit_clause = ""
        if max_rows is not None:
            limit_clause = "LIMIT ?"
            params.append(max_rows)
        sql = f"""
            SELECT s.prediction_date, s.target_session, s.model_id, p.symbol, p.rank
            FROM arena_snapshots s
            JOIN arena_picks p
              ON p.prediction_date = s.prediction_date AND p.model_id = s.model_id
            LEFT JOIN arena_outcomes o
              ON o.prediction_date = p.prediction_date
             AND o.model_id = p.model_id
             AND o.symbol = p.symbol
            WHERE o.prediction_date IS NULL
            {day_clause}
            ORDER BY s.prediction_date DESC, s.model_id ASC, p.rank ASC
            {limit_clause}
        """
        with self._use_con(con) as c:
            rows = c.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def read_backfill_cursor(
        self,
        *,
        con: sqlite3.Connection | None = None,
    ) -> tuple[BackfillCursor | None, bool]:
        """只读读取回填游标；返回 (cursor, was_corrupt)，损坏时不崩溃。"""
        with self._use_con(con) as c:
            row = c.execute(
                "SELECT value FROM arena_meta WHERE key = ?",
                (BACKFILL_CURSOR_META_KEY,),
            ).fetchone()
        if row is None:
            return None, False
        try:
            return BackfillCursor.from_json(str(row["value"])), False
        except (ValueError, TypeError, json.JSONDecodeError):
            return None, True

    def list_pending_outcome_picks_window(
        self,
        *,
        max_rows: int,
        cursor: BackfillCursor | None = None,
        max_prediction_days: int | None = None,
        con: sqlite3.Connection | None = None,
    ) -> PendingBackfillWindow:
        """双段配额 + 4 元组游标轮转查询，以 LIMIT N+1 精确判定表尾防饿死与空转（#793）。"""
        if type(max_rows) is not int or max_rows < 1:
            raise ValueError("max_rows must be an int >= 1")
        if max_prediction_days is not None and (type(max_prediction_days) is not int or max_prediction_days < 1):
            raise ValueError("max_prediction_days must be an int >= 1")

        def _row_key(r: dict[str, Any]) -> tuple[str, str, str]:
            return (str(r["prediction_date"]), str(r["model_id"]), str(r["symbol"]))

        def _query_recent(c: sqlite3.Connection, limit: int, days_limit: int | None) -> list[dict[str, Any]]:
            params: list[Any] = []
            day_clause = ""
            if days_limit is not None:
                day_clause = """
                    AND s.prediction_date IN (
                        SELECT DISTINCT s2.prediction_date
                        FROM arena_snapshots s2
                        JOIN arena_picks p2
                          ON p2.prediction_date = s2.prediction_date AND p2.model_id = s2.model_id
                        LEFT JOIN arena_outcomes o2
                          ON o2.prediction_date = p2.prediction_date
                         AND o2.model_id = p2.model_id
                         AND o2.symbol = p2.symbol
                        WHERE o2.prediction_date IS NULL
                        ORDER BY s2.prediction_date DESC
                        LIMIT ?
                    )
                """
                params.append(days_limit)
            params.append(limit)
            sql = f"""
                SELECT s.prediction_date, s.target_session, s.model_id, p.symbol, p.rank
                FROM arena_snapshots s
                JOIN arena_picks p
                  ON p.prediction_date = s.prediction_date AND p.model_id = s.model_id
                LEFT JOIN arena_outcomes o
                  ON o.prediction_date = p.prediction_date
                 AND o.model_id = p.model_id
                 AND o.symbol = p.symbol
                WHERE o.prediction_date IS NULL
                {day_clause}
                ORDER BY s.prediction_date DESC, s.model_id ASC, p.rank ASC, p.symbol ASC
                LIMIT ?
            """
            return [dict(r) for r in c.execute(sql, params).fetchall()]

        def _query_after_cursor(c: sqlite3.Connection, cur: BackfillCursor, limit: int) -> list[dict[str, Any]]:
            pred_iso = cur.prediction_date.isoformat()
            sql = """
                SELECT s.prediction_date, s.target_session, s.model_id, p.symbol, p.rank
                FROM arena_snapshots s
                JOIN arena_picks p
                  ON p.prediction_date = s.prediction_date AND p.model_id = s.model_id
                LEFT JOIN arena_outcomes o
                  ON o.prediction_date = p.prediction_date
                 AND o.model_id = p.model_id
                 AND o.symbol = p.symbol
                WHERE o.prediction_date IS NULL
                  AND s.prediction_date <= ?
                  AND (
                    s.prediction_date < ?
                    OR (s.prediction_date = ? AND (
                      s.model_id > ?
                      OR (s.model_id = ? AND (
                        p.rank > ?
                        OR (p.rank = ? AND p.symbol > ?)
                      ))
                    ))
                  )
                ORDER BY s.prediction_date DESC, s.model_id ASC, p.rank ASC, p.symbol ASC
                LIMIT ?
            """
            params = (
                pred_iso, pred_iso, pred_iso,
                cur.model_id, cur.model_id,
                cur.rank, cur.rank, cur.symbol,
                limit,
            )
            return [dict(r) for r in c.execute(sql, params).fetchall()]

        with self._use_con(con) as c:
            if cursor is None:
                # 首次无游标：按全序 LIMIT max_rows + 1 扫描，不套用旧 UNION 日期截断
                raw = _query_recent(c, max_rows + 1, None)
                has_more = len(raw) > max_rows
                rows = raw[:max_rows]
                return PendingBackfillWindow(
                    rows=rows,
                    cursor_keys=frozenset(_row_key(r) for r in rows),
                    has_more=has_more,
                )

            if max_rows == 1:
                raw_cursor = _query_after_cursor(c, cursor, 2)
                if raw_cursor:
                    cursor_rows = raw_cursor[:1]
                    return PendingBackfillWindow(
                        rows=cursor_rows,
                        cursor_keys=frozenset(_row_key(r) for r in cursor_rows),
                        has_more=len(raw_cursor) > 1,
                    )
                fallback_recent = _query_recent(c, 1, max_prediction_days)
                return PendingBackfillWindow(
                    rows=fallback_recent,
                    cursor_keys=frozenset(),
                    has_more=False,
                )

            recent_quota = max(1, max_rows // 2)
            cursor_quota = max_rows - recent_quota
            recent_rows = _query_recent(c, recent_quota, max_prediction_days)
            raw_cursor = _query_after_cursor(c, cursor, cursor_quota + 1)
            has_more = len(raw_cursor) > cursor_quota
            cursor_rows = raw_cursor[:cursor_quota]
            cursor_keys = frozenset(_row_key(r) for r in cursor_rows)

            merged: list[dict[str, Any]] = []
            seen: set[tuple[str, str, str]] = set()
            for r in (*recent_rows, *cursor_rows):
                k = _row_key(r)
                if k not in seen:
                    seen.add(k)
                    merged.append(r)
            return PendingBackfillWindow(rows=merged, cursor_keys=cursor_keys, has_more=has_more)

    def count_pending_outcome_picks(
        self,
        *,
        con: sqlite3.Connection | None = None,
    ) -> tuple[int, date | None]:
        """Return (pending_count, oldest_pending_prediction_date) without scanning JSON blobs."""
        sql = """
            SELECT COUNT(*) AS cnt, MIN(s.prediction_date) AS oldest
            FROM arena_snapshots s
            JOIN arena_picks p
              ON p.prediction_date = s.prediction_date AND p.model_id = s.model_id
            LEFT JOIN arena_outcomes o
              ON o.prediction_date = p.prediction_date
             AND o.model_id = p.model_id
             AND o.symbol = p.symbol
            WHERE o.prediction_date IS NULL
        """
        with self._use_con(con) as c:
            row = c.execute(sql).fetchone()
        cnt = int(row["cnt"]) if row is not None else 0
        oldest = date.fromisoformat(row["oldest"]) if (row is not None and row["oldest"]) else None
        return cnt, oldest

    def list_snapshots(
        self,
        *,
        model_id: str | None = None,
        model_role: ModelRole | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        limit: int | None = None,
        descending: bool = False,
        con: sqlite3.Connection | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if model_id is not None:
            clauses.append("model_id = ?")
            params.append(model_id)
        if model_role is not None:
            clauses.append("model_role = ?")
            params.append(model_role)
        if start_date is not None:
            clauses.append("prediction_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("prediction_date <= ?")
            params.append(end_date.isoformat())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        order = "DESC" if descending else "ASC"
        lim = f" LIMIT {int(limit)}" if limit is not None else ""
        with self._use_con(con) as c:
            rows = c.execute(
                f"SELECT * FROM arena_snapshots {where} ORDER BY prediction_date {order}, model_id ASC{lim}",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def count_selected_by_day(
        self,
        *,
        model_role: ModelRole = "champion",
        model_id: str | None = None,
        con: sqlite3.Connection | None = None,
    ) -> dict[str, int]:
        """Fast SQL count of selected picks per prediction_date without decoding attribution JSON."""
        where_clause = "WHERE s.model_id = ?" if model_id is not None else "WHERE s.model_role = ?"
        param = model_id if model_id is not None else model_role
        sql = f"""
            SELECT s.prediction_date,
                   SUM(
                     CASE
                       WHEN s.action = 'TRADE' AND s.sentiment_regime != 'freezing'
                            AND p.selected_for_trade = 1
                       THEN 1 ELSE 0
                     END
                   ) AS selected_count
            FROM arena_snapshots s
            LEFT JOIN arena_picks p
              ON p.prediction_date = s.prediction_date AND p.model_id = s.model_id
            {where_clause}
            GROUP BY s.prediction_date
        """
        with self._use_con(con) as c:
            rows = c.execute(sql, (param,)).fetchall()
        return {str(r["prediction_date"]): int(r["selected_count"] or 0) for r in rows}

    def list_proposals(
        self,
        *,
        status: PromotionStatus | None = None,
        con: sqlite3.Connection | None = None,
    ) -> list[PromotionProposalRecord]:
        with self._use_con(con) as c:
            if status is None:
                rows = c.execute(
                    "SELECT * FROM arena_promotions ORDER BY created_at DESC"
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM arena_promotions WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
        return [_row_to_proposal(r) for r in rows]
