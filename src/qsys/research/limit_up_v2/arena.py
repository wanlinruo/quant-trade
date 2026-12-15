"""Champion vs Challenger Shadow Arena orchestration and statistical promotion gate.

Hardened invariants (post-Codex audit):
* Prospective-only enforcement: ``score_arena_day`` rejects snapshots generated at
  or after ``target_session 09:15 Asia/Shanghai`` and verifies ``target_session``
  against the warehouse trading calendar when present.
* Backfill completeness & pool parity: never freezes missing ``daily_flags`` or
  ``missing_daily_or_limit`` rows as outcomes, never freezes ``window_end_unclosed``
  trades, and uses ``is_first_board`` for ``first_board`` models vs ``is_limit_up``
  for ``continuation`` models.
* Live Hedge weighting & PSI drift: multi-expert bundles load settled historical
  observations from the arena ledger; models with a ``drift_reference`` compute
  live PSI on full eligible ``p_close``.
* Promotion gate verifies prospective timestamps, matching ``target_session`` and
  ``data_sha``, >= 60 settled sessions, >= 30 fills, and Bonferroni-corrected
  Moving Block Bootstrap CI > 0.
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import math
import random
import time as time_mod
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl

from qsys.data.query import connect_warehouse_query
from qsys.research.limit_up_v2.common import DriftReference, file_sha256, prediction_psi
from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaOutcomeRecord,
    ArenaPickRecord,
    ArenaReader,
    ArenaSnapshotRecord,
    ArenaWriter,
    BackfillCursor,
    MIN_PROMOTION_FILLS,
    MIN_PROMOTION_SESSIONS,
    PendingBackfillWindow,
    PromotionProposalRecord,
)
from qsys.research.limit_up_v2.ensemble import (
    DailyExpertObservation,
    OnlineExpertWeighter,
    blend_expert_predictions,
)
from qsys.research.limit_up_v2.evaluate import (
    _max_drawdown,
    _simulate_slot_constrained_daily_returns,
)
from qsys.research.limit_up_v2.features import (
    FEATURE_COLUMNS,
    PoolKind,
    TIER_COLUMN,
    V2DatasetConfig,
    add_pool_tier,
    dataset_sql,
)
from qsys.research.limit_up_v2.models import (
    GatePolicy,
    MultiHeadLimitUpExpert,
    apply_regime_gate,
    classify_regime_series,
)
from qsys.research.limit_up_v2.outcomes import (
    OutcomeConfig,
    PreloadedOutcomeInputs,
    evaluate_outcome_inputs,
    exit_policy_requires_minutes,
    load_outcome_inputs,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")
PROSPECTIVE_CUTOFF_TIME = time(9, 15)


@dataclass(frozen=True)
class PromotionGateConfig:
    """Audit-hardened promotion thresholds: 60+ settled sessions, 30+ fills, Bonferroni."""

    min_sessions: int = MIN_PROMOTION_SESSIONS
    min_fills: int = MIN_PROMOTION_FILLS
    max_drawdown: float = 0.15
    brier_tolerance: float = 0.005
    position_weight: float = 0.10
    bootstrap_samples: int = 2_000
    bootstrap_block_size: int = 5
    random_seed: int = 260

    def __post_init__(self) -> None:
        if self.min_sessions < MIN_PROMOTION_SESSIONS:
            raise ValueError(f"min_sessions cannot be below {MIN_PROMOTION_SESSIONS}")
        if self.min_fills < MIN_PROMOTION_FILLS:
            raise ValueError(f"min_fills cannot be below {MIN_PROMOTION_FILLS}")


def _verify_prospective_timing(
    warehouse: Path,
    prediction_date: date,
    target_session: date,
    generated_at: datetime,
) -> None:
    """Reject retrospective snapshots generated after target_session 09:15 or invalid calendar links."""
    if generated_at.tzinfo is None:
        raise ValueError("generated_at must include timezone")
    cutoff = datetime.combine(target_session, PROSPECTIVE_CUTOFF_TIME, tzinfo=SHANGHAI)
    if generated_at.astimezone(SHANGHAI) >= cutoff:
        raise ValueError(
            f"retrospective snapshot rejected: generated_at {generated_at.isoformat()} "
            f">= target cutoff {cutoff.isoformat()}"
        )
    if arena_target_session(warehouse, prediction_date) != target_session:
        raise ValueError(f"target_session {target_session} does not match next open trading calendar session")


def arena_target_session(warehouse: Path, prediction_date: date) -> date | None:
    """Resolve the next session, or return None for a confirmed holiday."""
    paths = list((warehouse / "trading_calendar").glob("year=*/part.parquet"))
    if not paths:
        raise FileNotFoundError("authoritative trading_calendar is required to verify target_session")
    calendar = pl.scan_parquet(paths)
    today = calendar.filter(pl.col("dt") == prediction_date).select("is_open").unique().collect()
    if today.height != 1 or today["is_open"][0] is None:
        raise ValueError(f"trading_calendar has no unambiguous status for {prediction_date}")
    if not today["is_open"][0]:
        return None
    following = calendar.filter((pl.col("dt") > prediction_date) & pl.col("is_open"))
    following = following.select("dt").sort("dt").head(1).collect()
    if following.is_empty():
        raise ValueError(f"trading_calendar has no open session after {prediction_date}")
    return following["dt"][0]


def arena_prev_prediction_date(warehouse: Path, target_session: date) -> date | None:
    """Resolve the prior open prediction_date for ``target_session``, or None for a confirmed holiday.

    Fails closed (raises) if ``trading_calendar`` is missing or ambiguous for ``target_session``
    so missing calendar data is never silently misclassified as a holiday (#835 M-4).
    """
    paths = list((warehouse / "trading_calendar").glob("year=*/part.parquet"))
    if not paths:
        raise FileNotFoundError("authoritative trading_calendar is required to verify target_session")
    calendar = pl.scan_parquet(paths)
    today = calendar.filter(pl.col("dt") == target_session).select("is_open").unique().collect()
    if today.height != 1 or today["is_open"][0] is None:
        raise ValueError(f"trading_calendar has no unambiguous status for {target_session}")
    if not today["is_open"][0]:
        return None
    prior = (
        calendar.filter((pl.col("dt") < target_session) & pl.col("is_open"))
        .select("dt")
        .sort("dt", descending=True)
        .head(1)
        .collect()
    )
    if prior.is_empty():
        raise ValueError(f"trading_calendar has no open session before {target_session}")
    return prior["dt"][0]


class ArenaInputsNotReady(ValueError):
    """The published warehouse does not yet contain the required session."""


def require_arena_limit_list(warehouse: Path, prediction_date: date) -> None:
    paths = list((warehouse / "limit_list_daily").glob("year=*/part.parquet"))
    if paths:
        rows = pl.scan_parquet(paths).filter(
            (pl.col("dt") == prediction_date) & (pl.col("limit_type") == "U")
        ).select("dt").head(1).collect()
        if not rows.is_empty():
            return
    raise ArenaInputsNotReady(f"{prediction_date} 的 limit_list_daily 尚无当日涨停数据，评分未发布")


def _scoring_slice(
    warehouse: Path,
    pool: PoolKind,
    prediction_date: date,
    target_session: date,
    *,
    threads: int = 2,
    min_observations: int = 60,
) -> pl.DataFrame:
    from qsys.data.query_budget import connect_warehouse_query

    cfg = V2DatasetConfig(
        pool=pool,
        history_start=prediction_date - timedelta(days=400),
        feature_start=prediction_date,
        feature_end=prediction_date,
        min_observations=min_observations,
        threads=max(threads, 1),
    )
    con = connect_warehouse_query()
    try:
        con.execute(f"PRAGMA threads={cfg.threads}")
        frame = con.execute(
            dataset_sql(warehouse, cfg, target_session_override=target_session)
        ).pl()
    finally:
        con.close()
    if frame.is_empty():
        return frame
    return add_pool_tier(frame, pool)


def _frame_sha(frame: pl.DataFrame) -> str:
    canonical = frame.select("prediction_date", "target_session", "symbol", *FEATURE_COLUMNS).sort("symbol")
    buf = io.BytesIO()
    canonical.write_ipc(buf, compression="zstd")
    return hashlib.sha256(buf.getvalue()).hexdigest()


def _load_artifact(record: ArenaModelRecord) -> Any:
    path = Path(record.artifact_path)
    if not path.is_file():
        raise FileNotFoundError(f"model artifact missing for {record.model_id}: {path}")
    actual_sha = file_sha256(path)
    if actual_sha != record.artifact_sha:
        raise ValueError(
            f"artifact SHA mismatch for {record.model_id}: expected {record.artifact_sha}, got {actual_sha}"
        )
    import joblib

    return joblib.load(path)


@contextmanager
def shared_warehouse_lock(
    lock_path: Path | None, *, timeout_s: float = 60.0,
) -> Iterator[None]:
    """Acquire a bounded shared flock (LOCK_SH) only during warehouse reads (P0-1)."""
    if lock_path is None:
        yield
        return
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time_mod.monotonic() + max(timeout_s, 0.1)
    with path.open("a+") as handle:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time_mod.monotonic() >= deadline:
                    raise TimeoutError(
                        f"timed out after {timeout_s:.1f}s waiting for shared lock: {path}"
                    ) from None
                time_mod.sleep(0.2)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _policy_from_metadata(metadata: dict[str, Any]) -> GatePolicy:
    raw = metadata.get("gate_policy")
    if raw is None:
        return GatePolicy()
    if not isinstance(raw, dict):
        raise ValueError("gate_policy metadata must be a JSON object")
    valid_fields = set(GatePolicy.__dataclass_fields__.keys())
    unknown = sorted(set(raw.keys()) - valid_fields)
    if unknown:
        raise ValueError(f"unknown gate_policy fields (refusing silent fallback): {unknown}")
    return GatePolicy(**raw)


def _drift_reference_from_metadata(metadata: dict[str, Any]) -> DriftReference | None:
    raw = metadata.get("drift_reference")
    if not isinstance(raw, dict):
        return None
    edges = tuple(float(v) for v in raw.get("bin_edges", ()))
    props = tuple(float(v) for v in raw.get("proportions", ()))
    if len(edges) < 2 or len(props) != len(edges) - 1:
        return None
    return DriftReference(
        source_sha=str(raw.get("source_sha", "0" * 64)),
        rows=max(1, int(raw.get("rows", 1))),
        bin_edges=edges,
        proportions=props,
    )


def _historical_expert_observations(
    reader: ArenaReader,
    expert_ids: list[str],
    *,
    as_of: date,
    position_weight: float = 0.10,
) -> dict[str, list[DailyExpertObservation]]:
    """Load strictly settled historical OOS observations (exit_date < as_of) for Hedge."""
    obs_by_expert: dict[str, list[DailyExpertObservation]] = {}
    for eid in expert_ids:
        metrics = _settled_daily_metrics(
            reader, eid, position_weight=position_weight, observed_before=as_of,
        )
        obs_by_expert[eid] = [
            DailyExpertObservation(
                prediction_date=day,
                daily_return_contrib=float(m["daily_return"]),
                brier_fill=float(m["brier_fill"]),
                brier_close=float(m["brier_close"]),
                fully_settled=True,
            )
            for day, m in sorted(metrics.items())
        ]
    return obs_by_expert


def _lookup_pit_sw_l1(
    warehouse: Path, prediction_date: date, symbols: Sequence[str],
) -> dict[str, str]:
    """Resolve strictly PIT Shenwan L1 industry name (or code fallback) for ``prediction_date``."""
    con = None
    try:
        mem_path = warehouse / "industry_membership" / "part.parquet"
        if not symbols or not mem_path.is_file():
            return {}
        con = connect_warehouse_query()
        escaped = str(mem_path).replace("'", "''")
        cols = {
            row[0]
            for row in con.execute(
                f"DESCRIBE SELECT * FROM read_parquet('{escaped}')"
            ).fetchall()
        }
        name_col = "l1_name" if "l1_name" in cols else ("l1_code" if "l1_code" in cols else None)
        if name_col is None:
            return {}
        sym_list = ", ".join("'" + str(s).replace("'", "''") + "'" for s in sorted(set(symbols)))
        pred_iso = prediction_date.isoformat()
        rows = con.execute(
            f"""
            SELECT symbol, {name_col}
            FROM read_parquet('{escaped}')
            WHERE symbol IN ({sym_list})
              AND in_date <= DATE '{pred_iso}'
              AND (out_date IS NULL OR out_date >= DATE '{pred_iso}')
            ORDER BY in_date DESC
            """
        ).fetchall()
        out: dict[str, str] = {}
        for sym, val in rows:
            if sym not in out and val is not None:
                out[str(sym)] = str(val)
        return out
    except Exception:
        return {}
    finally:
        if con is not None:
            con.close()


def _classify_gate_status(row: dict[str, Any], policy: GatePolicy) -> tuple[bool, str]:
    """Return (gate_passed, filter_reason) consistent with apply_regime_gate."""
    if bool(row["selected_for_trade"]):
        return True, ""
    regime = str(row.get("sentiment_regime", ""))
    if regime == "freezing" and not policy.allow_freezing:
        return False, "regime_freezing"
    if float(row["p_fill"]) < float(policy.min_fill_prob):
        return False, f"p_fill<{policy.min_fill_prob:.0%}"
    if float(row["q10_return"]) < -float(policy.max_tail_loss):
        return False, f"q10<-{policy.max_tail_loss:.0%}"
    if float(row["utility"]) < float(policy.min_utility):
        return False, f"utility<{policy.min_utility:.2%}"
    return True, f"max_picks_cap({policy.max_picks_per_day})"


def score_arena_day(
    warehouse: Path,
    writer: ArenaWriter,
    reader: ArenaReader,
    prediction_date: date,
    target_session: date,
    *,
    top_k: int = 20,
    threads: int = 2,
    min_observations: int = 60,
    generated_at: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    warehouse_lock: Path | None = None,
    lock_timeout_s: float = 60.0,
    require_fresh_limit_list: bool = False,
) -> dict[str, bool]:
    """Score all active champions & challengers prospectively and publish atomically."""
    if generated_at is not None and clock is not None:
        raise ValueError("specify at most one of generated_at or clock")
    if generated_at is not None and generated_at.tzinfo is None:
        raise ValueError("generated_at must include timezone")
    now_fn = clock if clock is not None else (lambda: datetime.now(SHANGHAI))
    now = (generated_at or now_fn()).astimezone(SHANGHAI)
    with shared_warehouse_lock(warehouse_lock, timeout_s=lock_timeout_s):
        _verify_prospective_timing(warehouse, prediction_date, target_session, now)
    active_models = [
        m for m in reader.list_models()
        if m.role in {"champion", "challenger"} and m.entry_mode != "intraday_broken_reseal_0925"
    ]
    if not active_models:
        return {}
    batch = _build_arena_snapshots(
        warehouse, reader, prediction_date, target_session, active_models, now,
        top_k=top_k, threads=threads, min_observations=min_observations,
        warehouse_lock=warehouse_lock, lock_timeout_s=lock_timeout_s,
        require_fresh_limit_list=require_fresh_limit_list,
    )
    # P0-4 / #792: re-check 09:15 cutoff both before acquiring the SQLite write lock (fast fail)
    # and inside the BEGIN IMMEDIATE transaction before any new INSERT & before COMMIT.
    cutoff = datetime.combine(target_session, PROSPECTIVE_CUTOFF_TIME, tzinfo=SHANGHAI)

    def _check_commit_deadline() -> None:
        commit_time = (generated_at or now_fn()).astimezone(SHANGHAI)
        if commit_time >= cutoff:
            raise ValueError(
                f"prospective cutoff crossed before atomic commit: {commit_time.isoformat()} >= {cutoff.isoformat()}"
            )

    _check_commit_deadline()
    return writer.publish_snapshots_batch(batch, before_insert=_check_commit_deadline)


def _build_arena_snapshots(
    warehouse: Path,
    reader: ArenaReader,
    prediction_date: date,
    target_session: date,
    active_models: Sequence[ArenaModelRecord],
    now: datetime,
    *,
    top_k: int = 20,
    threads: int = 2,
    min_observations: int = 60,
    warehouse_lock: Path | None = None,
    lock_timeout_s: float = 60.0,
    require_fresh_limit_list: bool = False,
) -> list[ArenaSnapshotRecord]:
    with shared_warehouse_lock(warehouse_lock, timeout_s=lock_timeout_s):
        if require_fresh_limit_list:
            require_arena_limit_list(warehouse, prediction_date)
        slices_by_pool: dict[PoolKind, pl.DataFrame] = {}
        for model_rec in active_models:
            if model_rec.pool not in slices_by_pool:
                slices_by_pool[model_rec.pool] = _scoring_slice(
                    warehouse, model_rec.pool, prediction_date, target_session,
                    threads=threads, min_observations=min_observations,
                )
        all_syms: list[str] = []
        for sl in slices_by_pool.values():
            if not sl.is_empty():
                all_syms.extend(sl["symbol"].to_list())
        sw_l1_by_sym = _lookup_pit_sw_l1(warehouse, prediction_date, all_syms)

    # All model inference, TreeSHAP, and DB writes execute strictly outside the warehouse lock.
    batch: list[ArenaSnapshotRecord] = []
    for model_rec in active_models:
        frame = slices_by_pool[model_rec.pool]
        if frame.is_empty():
            raise ValueError(
                f"no eligible scoring rows for pool={model_rec.pool} on {prediction_date}"
            )

        artifact = _load_artifact(model_rec)
        policy = _policy_from_metadata(model_rec.metadata)
        expert_weights: dict[str, float] = {}

        if isinstance(artifact, MultiHeadLimitUpExpert):
            scores = artifact.predict(frame, policy=policy)
            disagreement_std = np.zeros(frame.height, dtype=np.float64)
            uncertainty_levels = np.full(frame.height, "low", dtype=object)
            primary_expert = artifact
            expert_weights = {model_rec.model_id: 1.0}
        elif isinstance(artifact, dict) and artifact:
            expert_ids = list(artifact.keys())
            expert_outputs = {
                eid: exp.predict(frame, policy=policy)
                for eid, exp in artifact.items()
            }
            # Wire real settled historical observations into OnlineExpertWeighter.
            hist_obs = _historical_expert_observations(reader, expert_ids, as_of=prediction_date)
            weighter = OnlineExpertWeighter()
            expert_weights = weighter.compute_weights(expert_ids, hist_obs)
            blended = blend_expert_predictions(expert_outputs, expert_weights)
            scores = blended
            disagreement_std = blended["disagreement_std"]
            uncertainty_levels = blended["uncertainty_level"]
            top_eid = max(expert_weights, key=lambda k: expert_weights[k])
            primary_expert = artifact[top_eid]
        else:
            raise TypeError(f"unsupported model artifact type for {model_rec.model_id}")

        drift_ref = _drift_reference_from_metadata(model_rec.metadata)
        drift_psi = (
            prediction_psi([float(v) for v in scores["p_close"]], drift_ref)
            if drift_ref is not None
            else None
        )

        scored = frame.select(
            "prediction_date", "target_session", "symbol", TIER_COLUMN,
            "market_advance_ratio", "broken_board_rate", "prior_limitup_nextday_return_mean",
        ).with_columns(
            pl.Series("p_fill", scores["p_fill"], dtype=pl.Float64),
            pl.Series("expected_net_return", scores["expected_net_return"], dtype=pl.Float64),
            pl.Series("q10_return", scores["q10_return"], dtype=pl.Float64),
            pl.Series("p_touch", scores["p_touch"], dtype=pl.Float64),
            pl.Series("p_seal_given_touch", scores["p_seal_given_touch"], dtype=pl.Float64),
            pl.Series("p_close", scores["p_close"], dtype=pl.Float64),
            pl.Series("utility", scores["utility"], dtype=pl.Float64),
            pl.Series("disagreement_std", disagreement_std, dtype=pl.Float64),
            pl.Series("uncertainty_level", uncertainty_levels.tolist(), dtype=pl.String),
        )
        scored = scored.with_columns(classify_regime_series(scored))
        gated = apply_regime_gate(scored, policy).sort(
            ["selected_for_trade", "utility", "symbol"],
            descending=[True, True, False],
        )
        frontier_k = max(int(top_k), 80)
        top_frame = gated.head(frontier_k)
        explain_limit = max(int(top_k), int(policy.max_picks_per_day))
        explain_symbols = top_frame.head(explain_limit)["symbol"].to_list()
        feat_for_shap = (
            pl.DataFrame({"symbol": explain_symbols})
            .join(frame, on="symbol", how="inner")
        )
        explanations = primary_expert.explain_rows(feat_for_shap) if not feat_for_shap.is_empty() else []
        exp_by_sym = dict(zip(feat_for_shap["symbol"].to_list(), explanations, strict=True))
        attr_method = (
            "lightgbm_treeshap"
            if getattr(primary_expert, "backend", "") == "lightgbm"
            else "perturbation"
        )

        regime = str(scored["sentiment_regime"][0])
        any_selected = bool(top_frame["selected_for_trade"].any())
        picks_list: list[ArenaPickRecord] = []
        for idx, row in enumerate(top_frame.iter_rows(named=True), 1):
            sym = str(row["symbol"])
            gate_passed, filter_reason = _classify_gate_status(row, policy)
            row_attr = exp_by_sym.get(sym, {})
            picks_list.append(
                ArenaPickRecord(
                    rank=idx,
                    symbol=sym,
                    pool_tier=str(row[TIER_COLUMN]),
                    p_fill=float(row["p_fill"]),
                    expected_net_return=float(row["expected_net_return"]),
                    q10_return=float(row["q10_return"]),
                    p_touch=float(row["p_touch"]),
                    p_seal_given_touch=float(row["p_seal_given_touch"]),
                    p_close=float(row["p_close"]),
                    utility=float(row["utility"]),
                    disagreement_std=float(row["disagreement_std"]),
                    uncertainty_level=str(row["uncertainty_level"]),
                    selected_for_trade=bool(row["selected_for_trade"]),
                    sw_l1_name=sw_l1_by_sym.get(sym, ""),
                    gate_passed=gate_passed,
                    filter_reason=filter_reason,
                    attribution_method=attr_method if row_attr else "",
                    attribution=row_attr,
                )
            )
        picks = tuple(picks_list)
        snapshot = ArenaSnapshotRecord(
            prediction_date=prediction_date,
            target_session=target_session,
            model_id=model_rec.model_id,
            model_role=model_rec.role,
            generated_at=now,
            sentiment_regime=regime,
            action="TRADE" if any_selected else "NO_TRADE",
            eligible_count=frame.height,
            drift_psi=drift_psi,
            data_sha=_frame_sha(frame),
            expert_weights=expert_weights,
            picks=picks,
        )
        batch.append(snapshot)

    return batch


_INCOMPLETE_FILL_REASONS: frozenset[str] = frozenset({
    "not_evaluated",
    "missing_daily_or_limit",
    "missing_pre_close",
    "missing_entry_minute",
    "missing_status_or_flags",
})
_INCOMPLETE_EXIT_REASONS: frozenset[str] = frozenset({
    "",
    "missing_exit_data",
    "missing_corporate_action",
})


@dataclass(frozen=True)
class BackfillSummary:
    """Structured outcome-backfill telemetry for ServiceRun and diagnostics."""

    recorded: int
    pending_unclosed: int
    pending_incomplete: int
    pending_remaining: int
    oldest_pending_date: date | None
    batches_processed: int
    stopped_by_budget: bool
    cursor_action: str = "unchanged"


def backfill_arena_outcomes_detailed(
    warehouse: Path,
    writer: ArenaWriter | None,
    reader: ArenaReader,
    *,
    observed_at: datetime | None = None,
    warehouse_lock: Path | None = None,
    lock_timeout_s: float = 60.0,
    max_prediction_days: int | None = None,
    batch_prediction_days: int = 5,
    max_rows: int | None = None,
    time_budget_s: float | None = None,
    use_cursor: bool = False,
) -> BackfillSummary:
    """Backfill immutable outcomes with strict completeness, short locks, and single-tx batch commits."""
    if observed_at is not None and observed_at.tzinfo is None:
        raise ValueError("observed_at must include timezone")
    now = (observed_at or datetime.now(SHANGHAI)).astimezone(SHANGHAI)
    if (
        isinstance(batch_prediction_days, bool)
        or not isinstance(batch_prediction_days, int)
        or batch_prediction_days < 1
    ):
        raise ValueError("batch_prediction_days must be an int >= 1")
    if time_budget_s is not None and (
        isinstance(time_budget_s, bool)
        or not isinstance(time_budget_s, (int, float))
        or not math.isfinite(float(time_budget_s))
        or float(time_budget_s) < 0.0
    ):
        raise ValueError("time_budget_s must be a finite number >= 0")

    existing_cursor: BackfillCursor | None = None
    cursor_was_corrupt = False
    window: PendingBackfillWindow | None = None
    active_writer = writer

    def _apply_cursor_cas(
        target_cursor: BackfillCursor | None, desired_action: str,
    ) -> str:
        nonlocal active_writer
        if active_writer is None:
            active_writer = ArenaWriter(reader.path)
        ok = active_writer.compare_and_set_backfill_cursor(
            existing_cursor,
            target_cursor,
            allow_corrupt_reset=cursor_was_corrupt,
        )
        return desired_action if ok else "cas_skipped"

    if use_cursor:
        existing_cursor, cursor_was_corrupt = reader.read_backfill_cursor()

    if use_cursor and max_rows is not None:
        window = reader.list_pending_outcome_picks_window(
            max_rows=max_rows,
            cursor=existing_cursor,
            max_prediction_days=max_prediction_days,
        )
        pending = window.rows
    else:
        pending = reader.list_pending_outcome_picks(
            max_prediction_days=max_prediction_days,
            max_rows=max_rows,
        )
    if not pending:
        cursor_action = "unchanged"
        if use_cursor and (existing_cursor is not None or cursor_was_corrupt):
            cursor_action = _apply_cursor_cas(
                None, "corrupt_reset" if cursor_was_corrupt else "wrapped",
            )
        remaining, oldest = reader.count_pending_outcome_picks()
        return BackfillSummary(
            recorded=0,
            pending_unclosed=0,
            pending_incomplete=0,
            pending_remaining=remaining,
            oldest_pending_date=oldest,
            batches_processed=0,
            stopped_by_budget=False,
            cursor_action=cursor_action,
        )

    models_by_id = {m.model_id: m for m in reader.list_models()}
    by_pred_day: dict[str, list[dict[str, Any]]] = {}
    for row in pending:
        by_pred_day.setdefault(str(row["prediction_date"]), []).append(row)
    # H1: process newest pending prediction dates first so historical backlog never starves recent days.
    pred_days = sorted(by_pred_day.keys(), reverse=True)

    # H3: split batches on large date gaps (> 30 calendar days) as well as batch_prediction_days
    # so sparse recent+historical selections never share one wide warehouse read window.
    day_batches: list[list[str]] = []
    cur_batch: list[str] = []
    for d_iso in pred_days:
        if cur_batch:
            first_d = date.fromisoformat(cur_batch[0])
            cur_d = date.fromisoformat(d_iso)
            if len(cur_batch) >= batch_prediction_days or abs((first_d - cur_d).days) > 30:
                day_batches.append(cur_batch)
                cur_batch = [d_iso]
                continue
        cur_batch.append(d_iso)
    if cur_batch:
        day_batches.append(cur_batch)

    flags_paths = list((Path(warehouse) / "daily_flags").glob("year=*/part.parquet"))
    deadline = (time_mod.monotonic() + float(time_budget_s)) if time_budget_s is not None else None

    total_recorded = 0
    pending_unclosed = 0
    pending_incomplete = 0
    batches_processed = 0
    stopped_by_budget = False
    processed_rows: list[dict[str, Any]] = []

    for batch_idx, batch_days in enumerate(day_batches):
        if deadline is not None and batches_processed > 0 and time_mod.monotonic() >= deadline:
            stopped_by_budget = True
            break
        batch_rows = [r for d in batch_days for r in by_pred_day[d]]
        batch_targets = sorted({date.fromisoformat(r["target_session"]) for r in batch_rows})
        batch_symbols = sorted({str(r["symbol"]) for r in batch_rows})

        # Short-lock phase: read consistent warehouse inputs once per batch, then release immediately.
        flag_map: dict[tuple[date, str], tuple[Any, Any, Any]] = {}
        preloaded: PreloadedOutcomeInputs | None = None
        model_candidates: dict[str, tuple[ArenaModelRecord, pl.DataFrame]] = {}

        if not flags_paths:
            pending_incomplete += len(batch_rows)
            processed_rows.extend(batch_rows)
            batches_processed += 1
            if deadline is not None and time_mod.monotonic() >= deadline and batch_idx + 1 < len(day_batches):
                stopped_by_budget = True
                break
            continue

        effective_lock_timeout = lock_timeout_s
        budget_clamped_lock = False
        if deadline is not None:
            remaining_s = deadline - time_mod.monotonic()
            if batches_processed > 0 and remaining_s <= 0:
                stopped_by_budget = True
                break
            if remaining_s < lock_timeout_s:
                budget_clamped_lock = True
                effective_lock_timeout = max(0.1, remaining_s)

        with ExitStack() as lock_stack:
            try:
                lock_stack.enter_context(
                    shared_warehouse_lock(warehouse_lock, timeout_s=effective_lock_timeout)
                )
            except TimeoutError:
                if budget_clamped_lock:
                    stopped_by_budget = True
                    break
                raise
            flags_df = (
                pl.scan_parquet(flags_paths)
                .filter(
                    pl.col("dt").is_in(batch_targets)
                    & pl.col("symbol").is_in(batch_symbols)
                )
                .select("dt", "symbol", "touched_limit_up", "is_limit_up", "is_first_board")
                .collect()
            )
            flag_map = {
                (r["dt"], r["symbol"]): (
                    r["touched_limit_up"], r["is_limit_up"], r["is_first_board"]
                )
                for r in flags_df.iter_rows(named=True)
            }

            by_model: dict[str, list[dict[str, Any]]] = {}
            standard_rows: list[dict[str, Any]] = []
            standard_by_model: dict[str, list[dict[str, Any]]] = {}
            route_b_candidates: dict[str, tuple[ArenaModelRecord, pl.DataFrame]] = {}
            for row in batch_rows:
                model_id = str(row["model_id"])
                if model_id not in models_by_id:
                    pending_incomplete += 1
                    continue
                by_model.setdefault(model_id, []).append(row)
                if models_by_id[model_id].entry_mode != "intraday_broken_reseal_0925":
                    standard_by_model.setdefault(model_id, []).append(row)
                    standard_rows.append(row)

            if standard_rows:
                batch_exit_policies = tuple(
                    dict.fromkeys(models_by_id[mid].exit_policy for mid in standard_by_model)
                )
                any_needs_minutes = any(
                    models_by_id[mid].entry_mode == "auction_limit_gate"
                    or exit_policy_requires_minutes(models_by_id[mid].exit_policy)
                    for mid in standard_by_model
                )
                merged_df = pl.DataFrame({
                    "prediction_date": [date.fromisoformat(r["prediction_date"]) for r in standard_rows],
                    "target_session": [date.fromisoformat(r["target_session"]) for r in standard_rows],
                    "symbol": [str(r["symbol"]) for r in standard_rows],
                }).unique()
                shared_cfg = OutcomeConfig(
                    require_minute_entry=True,
                    strict_completeness=True,
                )
                preloaded = load_outcome_inputs(
                    warehouse,
                    merged_df,
                    shared_cfg,
                    need_minutes=any_needs_minutes,
                    minute_exit_policies=batch_exit_policies,
                )
                for model_id, rows in standard_by_model.items():
                    model_rec = models_by_id[model_id]
                    cand_df = pl.DataFrame({
                        "prediction_date": [date.fromisoformat(r["prediction_date"]) for r in rows],
                        "target_session": [date.fromisoformat(r["target_session"]) for r in rows],
                        "symbol": [str(r["symbol"]) for r in rows],
                    })
                    model_candidates[model_id] = (model_rec, cand_df)

            for model_id, rows in by_model.items():
                model_rec = models_by_id[model_id]
                if model_rec.entry_mode == "intraday_broken_reseal_0925":
                    cand_df = pl.DataFrame({
                        "prediction_date": [date.fromisoformat(r["prediction_date"]) for r in rows],
                        "target_session": [date.fromisoformat(r["target_session"]) for r in rows],
                        "symbol": [str(r["symbol"]) for r in rows],
                    })
                    route_b_candidates[model_id] = (model_rec, cand_df)

        # Lock-free phase: run deterministic simulation in memory and commit batch in one tx.
        batch_outcomes: list[ArenaOutcomeRecord] = []
        obs_day = now.date()
        if route_b_candidates:
            from qsys.research.limit_up_v2.arena_route_b import evaluate_route_b_backfill_chunk

            for model_id, (model_rec, cand_df) in route_b_candidates.items():
                rb_chunk = evaluate_route_b_backfill_chunk(
                    warehouse, model_rec, cand_df, flag_map, observed_at=now,
                )
                batch_outcomes.extend(rb_chunk.outcomes)
                pending_unclosed += rb_chunk.pending_unclosed
                pending_incomplete += rb_chunk.pending_incomplete
        if preloaded is not None:
            for model_id, (model_rec, cand_df) in model_candidates.items():
                cfg = OutcomeConfig(
                    entry_mode=model_rec.entry_mode,
                    exit_policy=model_rec.exit_policy,
                    require_minute_entry=True,
                    strict_completeness=True,
                )
                labelled = evaluate_outcome_inputs(cand_df, preloaded, cfg)
                for item in labelled.iter_rows(named=True):
                    fill_reason = str(item["outcome_fill_reason"] or "")
                    exit_reason = str(item["outcome_exit_reason"] or "")
                    if fill_reason in _INCOMPLETE_FILL_REASONS:
                        pending_incomplete += 1
                        continue
                    if item["outcome_filled"]:
                        if exit_reason == "window_end_unclosed":
                            pending_unclosed += 1
                            continue
                        if (
                            exit_reason in _INCOMPLETE_EXIT_REASONS
                            or item["outcome_exit_date"] is None
                            or item["outcome_net_return"] is None
                        ):
                            pending_incomplete += 1
                            continue
                    target = item["target_session"]
                    exit_dt = item["outcome_exit_date"]
                    if obs_day < target or (exit_dt is not None and obs_day < exit_dt):
                        raise ValueError(
                            f"observed_at date {obs_day.isoformat()} precedes settlement "
                            f"(target={target.isoformat()}, exit={exit_dt})"
                        )
                    sym = str(item["symbol"])
                    flag_vals = flag_map.get((target, sym))
                    if flag_vals is None or flag_vals[0] is None or flag_vals[1] is None:
                        # Fail-closed: never infer actual_touch/actual_close when daily_flags is missing
                        # (security_status_daily.is_suspended includes intraday halts).
                        pending_incomplete += 1
                        continue
                    touched_raw, is_lu_raw, is_fb_raw = flag_vals
                    if model_rec.pool == "first_board":
                        if is_fb_raw is None:
                            pending_incomplete += 1
                            continue
                        actual_close = bool(is_fb_raw)
                    else:
                        actual_close = bool(is_lu_raw)
                    batch_outcomes.append(
                        ArenaOutcomeRecord(
                            prediction_date=item["prediction_date"],
                            model_id=model_id,
                            symbol=sym,
                            observed_at=now,
                            outcome_filled=bool(item["outcome_filled"]),
                            outcome_fill_reason=fill_reason,
                            outcome_net_return=(
                                float(item["outcome_net_return"])
                                if item["outcome_net_return"] is not None else None
                            ),
                            outcome_exit_date=exit_dt,
                            outcome_exit_reason=exit_reason,
                            outcome_sell_blocked=bool(item["outcome_sell_blocked"]),
                            actual_touch=bool(touched_raw),
                            actual_close=actual_close,
                        )
                    )

        if batch_outcomes:
            if active_writer is None:
                active_writer = ArenaWriter(reader.path)
            total_recorded += active_writer.record_outcomes(batch_outcomes)
        processed_rows.extend(batch_rows)
        batches_processed += 1
        if deadline is not None and time_mod.monotonic() >= deadline and batch_idx + 1 < len(day_batches):
            stopped_by_budget = True
            break

    cursor_action = "unchanged"
    if use_cursor and window is not None:
        processed_keys = {
            (str(r["prediction_date"]), str(r["model_id"]), str(r["symbol"]))
            for r in processed_rows
        }
        if existing_cursor is not None:
            cursor_processed = [
                r for r in processed_rows
                if (str(r["prediction_date"]), str(r["model_id"]), str(r["symbol"])) in window.cursor_keys
            ]
            all_cursor_batches_done = window.cursor_keys.issubset(processed_keys)
            if all_cursor_batches_done and not window.has_more:
                cursor_action = _apply_cursor_cas(None, "wrapped")
            elif cursor_processed:
                candidate = max(
                    (BackfillCursor.from_row(r) for r in cursor_processed),
                    key=lambda c: c.order_key(),
                )
                if candidate.order_key() > existing_cursor.order_key():
                    cursor_action = _apply_cursor_cas(candidate, "advanced")
            elif stopped_by_budget:
                cursor_action = "preserved_on_budget"
        else:
            all_selected_done = len(processed_rows) == len(window.rows)
            if (window.has_more or not all_selected_done) and processed_rows:
                candidate = max(
                    (BackfillCursor.from_row(r) for r in processed_rows),
                    key=lambda c: c.order_key(),
                )
                cursor_action = _apply_cursor_cas(candidate, "initialized")
            elif cursor_was_corrupt:
                cursor_action = _apply_cursor_cas(None, "corrupt_reset")
    elif (
        use_cursor
        and max_rows is None
        and max_prediction_days is None
        and not stopped_by_budget
        and (existing_cursor is not None or cursor_was_corrupt)
    ):
        cursor_action = _apply_cursor_cas(
            None, "corrupt_reset" if cursor_was_corrupt else "wrapped",
        )

    remaining, oldest = reader.count_pending_outcome_picks()
    return BackfillSummary(
        recorded=total_recorded,
        pending_unclosed=pending_unclosed,
        pending_incomplete=pending_incomplete,
        pending_remaining=remaining,
        oldest_pending_date=oldest,
        batches_processed=batches_processed,
        stopped_by_budget=stopped_by_budget,
        cursor_action=cursor_action,
    )


def backfill_arena_outcomes(
    warehouse: Path,
    writer: ArenaWriter | None,
    reader: ArenaReader,
    *,
    observed_at: datetime | None = None,
    warehouse_lock: Path | None = None,
    lock_timeout_s: float = 60.0,
) -> int:
    """Backfill immutable outcome facts using targeted key queries under short shared locks."""
    return backfill_arena_outcomes_detailed(
        warehouse,
        writer,
        reader,
        observed_at=observed_at,
        warehouse_lock=warehouse_lock,
        lock_timeout_s=lock_timeout_s,
    ).recorded


def _paired_block_bootstrap_ci_low(
    diffs: list[float],
    *,
    alpha: float,
    block_size: int = 5,
    samples: int = 2_000,
    seed: int = 260,
) -> float:
    if not diffs:
        return 0.0
    n = len(diffs)
    b = max(1, min(block_size, n))
    num_blocks = math.ceil(n / b)
    rng = random.Random(seed)
    draws: list[float] = []
    for _ in range(samples):
        buf: list[float] = []
        for _ in range(num_blocks):
            start = rng.randrange(n - b + 1)
            buf.extend(diffs[start : start + b])
        draws.append(sum(buf[:n]) / n)
    draws.sort()
    idx = max(0, min(int(samples * (alpha / 2.0)), samples - 1))
    return draws[idx]


def _settled_daily_metrics(
    reader: ArenaReader,
    model_id: str,
    *,
    position_weight: float,
    observed_before: date | None = None,
    require_prospective: bool = False,
    con: Any | None = None,
) -> dict[date, dict[str, Any]]:
    """Aggregate fully settled daily return, fill counts, MTM count, and Brier errors."""
    snaps = reader.list_snapshots(model_id=model_id, con=con)
    joined = reader.fetch_joined_records(
        model_id=model_id, include_attribution=False, con=con,
    )
    picks_by_day: dict[date, list[dict[str, Any]]] = {}
    for row in joined:
        picks_by_day.setdefault(date.fromisoformat(row["prediction_date"]), []).append(row)

    result: dict[date, dict[str, Any]] = {}
    for snap in snaps:
        day = date.fromisoformat(snap["prediction_date"])
        target = date.fromisoformat(snap["target_session"])
        if observed_before is not None and (day >= observed_before or target >= observed_before):
            continue
        if require_prospective:
            gen_dt = datetime.fromisoformat(snap["generated_at"]).astimezone(SHANGHAI)
            cutoff = datetime.combine(target, PROSPECTIVE_CUTOFF_TIME, tzinfo=SHANGHAI)
            if gen_dt >= cutoff:
                continue
        raw_rows = picks_by_day.get(day, [])
        # Keep settlement and Brier evaluation anchored to core Top-20 / selected picks
        # so extra scatter-frontier rows (#21..#80) never disqualify a day.
        rows = [r for r in raw_rows if int(r["rank"]) <= 20 or bool(r["selected_for_trade"])]
        if not rows or any(r["outcome_filled"] is None for r in rows):
            continue
        if observed_before is not None:
            # Ensure every pick's exit/observation was strictly known before ``observed_before``
            # in Asia/Shanghai local date semantics.
            if any(
                (r["outcome_exit_date"] is not None and date.fromisoformat(r["outcome_exit_date"]) >= observed_before)
                or (
                    r["observed_at"] is not None
                    and datetime.fromisoformat(r["observed_at"]).astimezone(SHANGHAI).date() >= observed_before
                )
                for r in rows
            ):
                continue

        daily_ret = 0.0
        fills = 0
        mtm_count = 0
        brier_fill_sum = 0.0
        brier_close_sum = 0.0
        for r in rows:
            brier_fill_sum += (float(r["p_fill"]) - float(bool(r["outcome_filled"]))) ** 2
            brier_close_sum += (float(r["p_close"]) - float(bool(r["actual_close"]))) ** 2
            if r["selected_for_trade"] and r["outcome_filled"] and r["outcome_net_return"] is not None:
                daily_ret += float(r["outcome_net_return"]) * position_weight
                fills += 1
                if r["outcome_exit_reason"] == "forced_mark_to_market":
                    mtm_count += 1
        result[day] = {
            "target_session": target,
            "action": str(snap["action"]),
            "data_sha": snap["data_sha"],
            "daily_return": daily_ret,
            "fills": fills,
            "mtm_count": mtm_count,
            "brier_fill": brier_fill_sum / len(rows),
            "brier_close": brier_close_sum / len(rows),
        }
    return result


def simulate_slot_equity_curve(
    reader: ArenaReader,
    model_id: str,
    *,
    position_weight: float = 0.10,
    observed_before: date | None = None,
    require_prospective: bool = False,
    con: Any | None = None,
) -> dict[str, Any]:
    """Compute slot-constrained equity curve & summary metrics matching promotion gate exactly."""
    settled = _settled_daily_metrics(
        reader,
        model_id,
        position_weight=position_weight,
        observed_before=observed_before,
        require_prospective=require_prospective,
        con=con,
    )
    days = sorted(settled.keys())
    if not days:
        return {
            "settled_sessions": 0,
            "settled_fills": 0,
            "cum_return": None,
            "max_drawdown": None,
            "sharpe": None,
            "brier_fill": None,
            "brier_close": None,
            "points": [],
        }

    day_set = set(days)
    joined = reader.fetch_joined_records(
        model_id=model_id,
        start_date=days[0],
        end_date=days[-1],
        include_attribution=False,
        con=con,
    )
    sel_rows = [
        r for r in joined
        if date.fromisoformat(r["prediction_date"]) in day_set
        and r["selected_for_trade"]
    ]
    if sel_rows:
        sel_df = pl.DataFrame({
            "prediction_date": [date.fromisoformat(r["prediction_date"]) for r in sel_rows],
            "target_session": [date.fromisoformat(r["target_session"]) for r in sel_rows],
            "rank": [int(r["rank"]) for r in sel_rows],
            "outcome_filled": [bool(r["outcome_filled"]) for r in sel_rows],
            "outcome_net_return": [
                float(r["outcome_net_return"]) if r["outcome_net_return"] is not None else None
                for r in sel_rows
            ],
            "outcome_exit_date": [
                date.fromisoformat(r["outcome_exit_date"]) if r["outcome_exit_date"] else None
                for r in sel_rows
            ],
        })
        daily_rets, fills = _simulate_slot_constrained_daily_returns(
            sel_df,
            days,
            position_weight=position_weight,
        )
    else:
        daily_rets = [0.0] * len(days)
        fills = 0

    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    points: list[dict[str, Any]] = []
    for day, ret in zip(days, daily_rets, strict=True):
        equity *= (1.0 + ret)
        if equity > peak:
            peak = equity
        dd = (equity / peak) - 1.0  # <= 0.0 underwater drawdown
        if -dd > max_dd:
            max_dd = -dd
        points.append({
            "prediction_date": day,
            "target_session": settled[day]["target_session"],
            "model_id": model_id,
            "cum_return": round(equity - 1.0, 6),
            "drawdown": round(dd, 6),
            "action": settled[day]["action"],
        })

    sharpe: float | None = None
    if len(daily_rets) >= 2:
        arr = np.asarray(daily_rets, dtype=np.float64)
        std = float(np.std(arr, ddof=1))
        if std > 1e-12:
            sharpe = round(float(np.mean(arr) / std * math.sqrt(252.0)), 3)

    brier_fill = round(sum(float(settled[d]["brier_fill"]) for d in days) / len(days), 4)
    brier_close = round(sum(float(settled[d]["brier_close"]) for d in days) / len(days), 4)
    return {
        "settled_sessions": len(days),
        "settled_fills": int(fills),
        "cum_return": round(equity - 1.0, 6),
        "max_drawdown": round(max_dd, 6),
        "sharpe": sharpe,
        "brier_fill": brier_fill,
        "brier_close": brier_close,
        "points": points,
    }


def evaluate_challenger_promotion(
    writer: ArenaWriter,
    reader: ArenaReader,
    challenger_id: str,
    *,
    config: PromotionGateConfig = PromotionGateConfig(),
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate a challenger against its pool champion on strictly prospective settled days."""
    ts = now or datetime.now(SHANGHAI)
    models = {m.model_id: m for m in reader.list_models()}
    chall = models.get(challenger_id)
    if chall is None or chall.role != "challenger":
        raise ValueError(f"active challenger not found: {challenger_id!r}")

    same_slot = [
        m for m in models.values()
        if m.pool == chall.pool
        and m.entry_mode == chall.entry_mode
        and m.exit_policy == chall.exit_policy
    ]
    champions = [m for m in same_slot if m.role == "champion"]
    if len(champions) != 1:
        raise ValueError("exact active champion required for promotion evaluation")
    champ = champions[0]
    active_challenger_count = max(1, sum(1 for m in same_slot if m.role == "challenger"))

    # P0-1: only count strictly prospective snapshots (generated_at < target_session 09:15)
    # where both models scored the exact same target_session and data_sha.
    chall_days = _settled_daily_metrics(
        reader, chall.model_id, position_weight=config.position_weight, require_prospective=True,
    )
    champ_days = _settled_daily_metrics(
        reader, champ.model_id, position_weight=config.position_weight, require_prospective=True,
    )
    common_days = sorted(
        d for d in (set(chall_days.keys()) & set(champ_days.keys()))
        if chall_days[d]["target_session"] == champ_days[d]["target_session"]
        and chall_days[d]["data_sha"] == champ_days[d]["data_sha"]
    )

    if len(common_days) < config.min_sessions:
        return {
            "eligible": False,
            "proposal_id": None,
            "reason": f"insufficient prospective settled sessions: {len(common_days)} < {config.min_sessions}",
            "window_sessions": len(common_days),
            "checks": {"sufficient_sessions": False},
        }

    # Enforce 100% concurrent slot budget across multi-day holdings, matching Phase 2 exactly.
    common_set = set(common_days)

    def _slot_constrained_series(model_id: str) -> tuple[list[float], int]:
        rows = [
            r for r in reader.fetch_joined_records(model_id=model_id)
            if date.fromisoformat(r["prediction_date"]) in common_set
            and r["selected_for_trade"]
        ]
        if not rows:
            return [0.0] * len(common_days), 0
        sel_df = pl.DataFrame({
            "prediction_date": [date.fromisoformat(r["prediction_date"]) for r in rows],
            "target_session": [date.fromisoformat(r["target_session"]) for r in rows],
            "rank": [int(r["rank"]) for r in rows],
            "outcome_filled": [bool(r["outcome_filled"]) for r in rows],
            "outcome_net_return": [
                float(r["outcome_net_return"]) if r["outcome_net_return"] is not None else None
                for r in rows
            ],
            "outcome_exit_date": [
                date.fromisoformat(r["outcome_exit_date"]) if r["outcome_exit_date"] else None
                for r in rows
            ],
        })
        return _simulate_slot_constrained_daily_returns(
            sel_df, common_days, position_weight=config.position_weight,
        )

    chall_series, chall_fills = _slot_constrained_series(chall.model_id)
    champ_series, champ_fills = _slot_constrained_series(champ.model_id)
    diffs = [a - b for a, b in zip(chall_series, champ_series, strict=True)]

    chall_cum = math.prod(1.0 + r for r in chall_series) - 1.0
    champ_cum = math.prod(1.0 + r for r in champ_series) - 1.0
    chall_dd = _max_drawdown(chall_series)
    chall_mtm_rate = (
        sum(chall_days[d]["mtm_count"] for d in common_days) / chall_fills if chall_fills else 0.0
    )
    champ_mtm_rate = (
        sum(champ_days[d]["mtm_count"] for d in common_days) / champ_fills if champ_fills else 0.0
    )
    chall_brier_fill = sum(chall_days[d]["brier_fill"] for d in common_days) / len(common_days)
    champ_brier_fill = sum(champ_days[d]["brier_fill"] for d in common_days) / len(common_days)
    chall_brier_close = sum(chall_days[d]["brier_close"] for d in common_days) / len(common_days)
    champ_brier_close = sum(champ_days[d]["brier_close"] for d in common_days) / len(common_days)

    bonferroni_alpha = 0.05 / active_challenger_count
    ci_low = _paired_block_bootstrap_ci_low(
        diffs,
        alpha=bonferroni_alpha,
        block_size=config.bootstrap_block_size,
        samples=config.bootstrap_samples,
        seed=config.random_seed,
    )

    checks = {
        "sufficient_sessions": len(common_days) >= config.min_sessions,
        "sufficient_fills": chall_fills >= config.min_fills,
        "challenger_positive_cum_return": chall_cum > 0.0,
        "beats_champion_cum_return": chall_cum > champ_cum,
        "bonferroni_block_bootstrap_ci_positive": ci_low > 0.0,
        "max_drawdown_within_limit": chall_dd <= config.max_drawdown,
        "mtm_rate_not_worse": chall_mtm_rate <= champ_mtm_rate + 1e-9,
        "brier_fill_not_worse": chall_brier_fill <= champ_brier_fill + config.brier_tolerance,
        "brier_close_not_worse": chall_brier_close <= champ_brier_close + config.brier_tolerance,
    }
    eligible = all(checks.values())
    evidence = {
        "window_start": common_days[0].isoformat(),
        "window_end": common_days[-1].isoformat(),
        "active_challenger_count": active_challenger_count,
        "bonferroni_alpha": bonferroni_alpha,
        "challenger_max_drawdown": round(chall_dd, 4),
        "challenger_mtm_rate": round(chall_mtm_rate, 4),
        "champion_mtm_rate": round(champ_mtm_rate, 4),
        "challenger_brier_fill": round(chall_brier_fill, 6),
        "champion_brier_fill": round(champ_brier_fill, 6),
        "challenger_brier_close": round(chall_brier_close, 6),
        "champion_brier_close": round(champ_brier_close, 6),
        "checks": checks,
    }

    proposal_id: str | None = None
    if eligible:
        proposal_id = f"promo-{chall.model_id}-{common_days[-1]:%Y%m%d}-{ts:%H%M%S}"
        proposal = PromotionProposalRecord(
            proposal_id=proposal_id,
            challenger_id=chall.model_id,
            champion_id=champ.model_id,
            created_at=ts,
            window_sessions=len(common_days),
            challenger_fills=chall_fills,
            challenger_cum_return=round(chall_cum, 6),
            champion_cum_return=round(champ_cum, 6),
            bootstrap_ci_low=round(ci_low, 6),
            status="proposed",
            evidence=evidence,
        )
        writer.create_promotion_proposal(proposal)

    return {
        "eligible": eligible,
        "proposal_id": proposal_id,
        "challenger_id": chall.model_id,
        "champion_id": champ.model_id,
        "window_sessions": len(common_days),
        "challenger_fills": chall_fills,
        "challenger_cum_return": round(chall_cum, 6),
        "champion_cum_return": round(champ_cum, 6),
        "bootstrap_ci_low": round(ci_low, 6),
        "checks": checks,
    }
