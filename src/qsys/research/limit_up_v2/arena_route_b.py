"""Route B (#835) 09:25 auction 95-feature Arena scoring, premarket cache & 5-state backfill.

Strictly isolated from live/paper trading and legacy overnight Arena slots:
* T-1 post-close ``prepare_premarket_88d_cache`` persists ONLY T-1 known static features
  (80 base + 8 Shenwan L2/L3 theme echelon) and market-wide T-1 limit-up / L2 context.
  Target-day ``pre_close``, ``limit_up``, ``limit_down``, and ``is_suspended`` are NEVER
  frozen on T-1.
* T-day 09:25:20 ``score_arena_auction_day`` validates dual timestamps
  (``quote_published_at`` and ``generated_at`` both within ``[09:25:05, 09:30:00)``),
  enforces market-wide coverage (>= 98% active stocks) and 100% continuation-candidate
  coverage, computes the 7 auction features via ``compute_auction_0925_snapshot_features``,
  verifies frozen feature-column SHA-256 fingerprint, applies deterministic regime +
  ``top_k_selection`` gating, archives the 09:25 input snapshot for replay/parity audits,
  and publishes atomically before 09:30:00.
* Post-close ``backfill_route_b_outcomes`` requires 1m minute partition readiness and maps
  ``run_intraday_signal_backtest(mode="continuation_broken_reseal")`` strictly into 5 states
  (never freezing ``window_end_unclosed`` or ``missing_data``).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
import json
import math
import os
import re
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl

from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaOutcomeRecord,
    ArenaPickRecord,
    ArenaReader,
    ArenaSnapshotRecord,
    ArenaWriter,
)
from qsys.research.limit_up_v2.auction_features import (
    AUCTION_0925_FEATURES,
    compute_auction_0925_snapshot_features,
)
from qsys.research.limit_up_v2.common import file_sha256, prediction_psi, write_json
from qsys.research.limit_up_v2.features import PoolKind, TIER_COLUMN
from qsys.research.limit_up_v2.freeze import feature_columns_fingerprint
from qsys.research.limit_up_v2.intraday_backtest import (
    IntradayBacktestConfig,
    run_intraday_signal_backtest,
)
from qsys.research.limit_up_v2.intraday_signals import IntradaySignalConfig
from qsys.research.limit_up_v2.models import (
    MultiHeadLimitUpExpert,
    classify_regime_series,
)
from qsys.research.limit_up_v2.theme_features import attach_theme_echelon_features


SHANGHAI = ZoneInfo("Asia/Shanghai")
AUCTION_QUOTE_START_TIME = time(9, 25, 5)
AUCTION_COMMIT_DEADLINE = time(9, 29, 50)
AUCTION_CUTOFF_TIME = time(9, 30, 0)
ROUTE_B_ENTRY_MODE = "intraday_broken_reseal_0925"
DEFAULT_MIN_MARKET_COVERAGE = 0.98
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def validate_feature_columns_sha256(value: Any) -> str:
    """Validate a canonical 64-hex-char lowercase SHA-256 feature fingerprint (#835 H-4)."""
    if not isinstance(value, str) or value != value.strip():
        raise ValueError("feature_columns_sha256 must be a 64-char hex string without whitespace")
    normalized = value.lower()
    if not _SHA256_HEX_RE.match(normalized):
        raise ValueError(
            f"feature_columns_sha256 must be a 64-char hex SHA-256 (got {value!r})"
        )
    return normalized


def verify_auction_0925_timing(
    target_session: date,
    quote_published_at: datetime,
    generated_at: datetime,
    *,
    is_replay: bool = False,
) -> None:
    """Enforce dual PIT timing bounds (#835 B-2/H-3).

    * ``quote_published_at`` must fall in ``[09:25:05, 09:30:00)`` Asia/Shanghai.
    * In live mode (``not is_replay``), ``generated_at`` must fall in
      ``[09:25:05, 09:29:50)`` (leaving a 10s safety buffer before 09:30:00) and
      must not precede ``quote_published_at``.
    """
    if quote_published_at.tzinfo is None:
        raise ValueError("quote_published_at must include timezone")
    if generated_at.tzinfo is None:
        raise ValueError("generated_at must include timezone")

    q_sh = quote_published_at.astimezone(SHANGHAI)
    g_sh = generated_at.astimezone(SHANGHAI)
    win_start = datetime.combine(target_session, AUCTION_QUOTE_START_TIME, tzinfo=SHANGHAI)
    commit_deadline = datetime.combine(target_session, AUCTION_COMMIT_DEADLINE, tzinfo=SHANGHAI)
    win_end = datetime.combine(target_session, AUCTION_CUTOFF_TIME, tzinfo=SHANGHAI)

    if q_sh < win_start or q_sh >= win_end:
        raise ValueError(
            f"auction quote_published_at {q_sh.isoformat()} outside PIT window "
            f"[{win_start.isoformat()}, {win_end.isoformat()})"
        )
    if not is_replay:
        if g_sh < win_start or g_sh >= commit_deadline:
            raise ValueError(
                f"auction generated_at {g_sh.isoformat()} outside live commit window "
                f"[{win_start.isoformat()}, {commit_deadline.isoformat()})"
            )
        if g_sh < q_sh:
            raise ValueError(
                f"auction generated_at {g_sh.isoformat()} precedes quote_published_at {q_sh.isoformat()}"
            )


def _atomic_write_parquet(df: pl.DataFrame, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp.{os.getpid()}")
    try:
        df.write_parquet(tmp, compression="zstd")
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def premarket_cache_paths(cache_dir: Path, target_session: date) -> tuple[Path, Path, Path]:
    """Return ``(candidates_88d_path, market_context_path, meta_json_path)`` for target_session."""
    tag = target_session.isoformat()
    return (
        cache_dir / f"premarket_88d_{tag}.parquet",
        cache_dir / f"premarket_market_ctx_{tag}.parquet",
        cache_dir / f"premarket_88d_{tag}.meta.json",
    )


def auction_archive_path(cache_dir: Path, target_session: date) -> Path:
    """Archived 09:25 input frame for deterministic replay & post-close parity audits."""
    return cache_dir / f"auction_0925_archive_{target_session.isoformat()}.parquet"


def load_verified_premarket_88d_cache(
    cache_dir: Path,
    prediction_date: date,
    target_session: date,
) -> tuple[pl.DataFrame, pl.DataFrame, dict[str, Any]]:
    """Load premarket 88d cache only after verifying meta dates, SHA-256, rows, and internal dates."""
    cand_path, ctx_path, meta_path = premarket_cache_paths(cache_dir, target_session)
    if not meta_path.exists():
        raise FileNotFoundError(
            f"premarket 88d cache meta missing for {target_session.isoformat()}: {meta_path}"
        )
    if not cand_path.exists() or not ctx_path.exists():
        raise FileNotFoundError(
            f"premarket 88d cache parquet missing for {target_session.isoformat()} under {cache_dir}"
        )
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if meta.get("prediction_date") != prediction_date.isoformat():
        raise ValueError(
            f"premarket cache prediction_date mismatch: meta={meta.get('prediction_date')!r}, "
            f"expected={prediction_date.isoformat()!r}"
        )
    if meta.get("target_session") != target_session.isoformat():
        raise ValueError(
            f"premarket cache target_session mismatch: meta={meta.get('target_session')!r}, "
            f"expected={target_session.isoformat()!r}"
        )
    actual_cand_sha = file_sha256(cand_path)
    if meta.get("candidates_sha256") != actual_cand_sha:
        raise ValueError(
            f"premarket cache candidates_sha256 mismatch: meta={meta.get('candidates_sha256')!r}, "
            f"actual={actual_cand_sha!r}"
        )
    actual_ctx_sha = file_sha256(ctx_path)
    if meta.get("market_ctx_sha256") != actual_ctx_sha:
        raise ValueError(
            f"premarket cache market_ctx_sha256 mismatch: meta={meta.get('market_ctx_sha256')!r}, "
            f"actual={actual_ctx_sha!r}"
        )
    cand_df = pl.read_parquet(cand_path)
    ctx_df = pl.read_parquet(ctx_path)
    if meta.get("candidate_rows") != cand_df.height:
        raise ValueError(
            f"premarket cache candidate_rows mismatch: meta={meta.get('candidate_rows')}, "
            f"actual={cand_df.height}"
        )
    if meta.get("market_ctx_rows") != ctx_df.height:
        raise ValueError(
            f"premarket cache market_ctx_rows mismatch: meta={meta.get('market_ctx_rows')}, "
            f"actual={ctx_df.height}"
        )
    for col_name, expected_dt in (
        ("prediction_date", prediction_date),
        ("target_session", target_session),
    ):
        if col_name not in cand_df.columns:
            raise ValueError(f"premarket candidates parquet missing required column: {col_name}")
        unique_dts = set(cand_df[col_name].to_list())
        if unique_dts != {expected_dt}:
            raise ValueError(
                f"premarket candidates {col_name} values {sorted(unique_dts)} != [{expected_dt}]"
            )
    return cand_df, ctx_df, meta


def _parse_aware_datetime(val: Any, *, field_name: str) -> datetime:
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, str):
        dt = datetime.fromisoformat(val)
    else:
        raise ValueError(f"{field_name} must be an ISO-8601 datetime string or datetime (got {val!r})")
    if dt.tzinfo is None:
        raise ValueError(f"{field_name} must include timezone (got {val!r})")
    return dt.astimezone(SHANGHAI)


def _verify_quotes_frame_binding(
    market_quotes_df: pl.DataFrame,
    target_session: date,
    quote_published_at: datetime,
) -> bool:
    """Verify embedded timestamp/date columns on ``market_quotes_df`` if present.

    Returns True when an embedded ``published_at`` / ``quote_published_at`` column was verified.
    """
    expected_q = quote_published_at.astimezone(SHANGHAI)
    for date_col in ("target_session", "trade_date"):
        if date_col in market_quotes_df.columns:
            raw_vals = market_quotes_df[date_col].to_list()
            if any(v is None for v in raw_vals):
                raise ValueError(f"market_quotes_df.{date_col} contains null values")
            parsed_dates = {
                v.date() if isinstance(v, datetime) else (
                    v if isinstance(v, date) else date.fromisoformat(str(v))
                )
                for v in raw_vals
            }
            if parsed_dates != {target_session}:
                raise ValueError(
                    f"market_quotes_df.{date_col} values {sorted(parsed_dates)} != [{target_session}]"
                )

    ts_col = next(
        (c for c in ("published_at", "quote_published_at") if c in market_quotes_df.columns),
        None,
    )
    if ts_col is None:
        return False
    raw_ts = market_quotes_df[ts_col].to_list()
    if not raw_ts or any(v is None for v in raw_ts):
        raise ValueError(f"market_quotes_df.{ts_col} cannot be empty or contain nulls")
    parsed_ts = {_parse_aware_datetime(v, field_name=f"market_quotes_df.{ts_col}") for v in raw_ts}
    if parsed_ts != {expected_q}:
        raise ValueError(
            f"market_quotes_df.{ts_col} timestamps {[t.isoformat() for t in sorted(parsed_ts)]} "
            f"do not match quote_published_at {expected_q.isoformat()}"
        )
    return True


def verify_quotes_provenance(
    quotes_parquet: Path,
    market_quotes_df: pl.DataFrame,
    target_session: date,
    quote_published_at: datetime,
) -> dict[str, Any]:
    """Bind ``quote_published_at`` to verified sidecar provenance (source + SHA-256 + timestamp).

    Production CLI scoring requires a verified sidecar ``<quotes>.meta.json`` emitted by the
    upstream quote collector (containing non-empty ``source``, ``target_session``,
    ``quote_published_at``, and ``quotes_sha256``), and also cross-checks embedded
    ``published_at`` / ``target_session`` columns when present on ``market_quotes_df``.
    """
    if quote_published_at.tzinfo is None:
        raise ValueError("quote_published_at must include timezone")
    expected_q = quote_published_at.astimezone(SHANGHAI)
    _verify_quotes_frame_binding(market_quotes_df, target_session, expected_q)

    sidecar = quotes_parquet.with_suffix(".meta.json")
    if not sidecar.exists():
        raise FileNotFoundError(
            f"quotes provenance sidecar missing: {sidecar} "
            "(upstream quote collector must emit verified .meta.json with source, "
            "target_session, quote_published_at, and quotes_sha256)"
        )
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    raw_source = meta.get("source")
    if not isinstance(raw_source, str) or not raw_source.strip():
        raise ValueError(f"quotes sidecar {sidecar.name} missing non-empty 'source' identifier")
    if meta.get("target_session") != target_session.isoformat():
        raise ValueError(
            f"quotes sidecar target_session {meta.get('target_session')!r} != {target_session.isoformat()!r}"
        )
    meta_q = _parse_aware_datetime(
        meta.get("quote_published_at"), field_name="quotes_meta.quote_published_at",
    )
    if meta_q != expected_q:
        raise ValueError(
            f"quotes sidecar quote_published_at {meta_q.isoformat()} != {expected_q.isoformat()}"
        )
    actual_sha = file_sha256(quotes_parquet)
    if meta.get("quotes_sha256") != actual_sha:
        raise ValueError(
            f"quotes sidecar quotes_sha256 {meta.get('quotes_sha256')!r} != actual {actual_sha!r}"
        )
    return meta


def prepare_premarket_88d_cache(
    warehouse: Path,
    prediction_date: date,
    target_session: date,
    cache_dir: Path,
    *,
    pool: PoolKind = "continuation",
    threads: int = 2,
    min_observations: int = 60,
    warehouse_lock: Path | None = None,
    lock_timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Pre-compute T-1 static 88-feature candidates & market-wide T-1 context (#835 M-2).

    Never freezes target-day ``pre_close``, ``limit_up``, ``limit_down``, or ``is_suspended``.
    """
    from qsys.research.limit_up_v2.arena import (
        _lookup_pit_sw_l1,
        _scoring_slice,
        shared_warehouse_lock,
    )

    if target_session <= prediction_date:
        raise ValueError(
            f"target_session {target_session} must strictly follow prediction_date {prediction_date}"
        )

    with shared_warehouse_lock(warehouse_lock, timeout_s=lock_timeout_s):
        base_80 = _scoring_slice(
            warehouse, pool, prediction_date, target_session,
            threads=threads, min_observations=min_observations,
        )
        if base_80.is_empty():
            raise ValueError(f"no eligible {pool} candidates on {prediction_date}")
        cand_88 = attach_theme_echelon_features(warehouse, base_80, threads=max(threads, 1))
        sw_l1_map = _lookup_pit_sw_l1(warehouse, prediction_date, cand_88["symbol"].to_list())
        cand_88 = cand_88.with_columns(
            pl.Series(
                "sw_l1_name",
                [sw_l1_map.get(str(s), "") for s in cand_88["symbol"].to_list()],
                dtype=pl.String,
            )
        )

        # Market-wide T-1 context needed by compute_auction_0925_snapshot_features:
        # symbol, prev_is_limit_up, prev_limit_times, l2_code (strictly T-1 known!).
        wh_root = Path(warehouse)
        flags_paths = list((wh_root / "daily_flags").glob("year=*/part.parquet"))
        ll_paths = list((wh_root / "limit_list_daily").glob("year=*/part.parquet"))
        ind_root = wh_root / "industry_membership"
        ind_paths = sorted(
            {
                *ind_root.glob("*.parquet"),
                *ind_root.glob("year=*/part.parquet"),
            }
        )
        if not flags_paths:
            raise FileNotFoundError(f"daily_flags missing under {wh_root}")
        fl_t1 = (
            pl.scan_parquet(flags_paths)
            .filter(pl.col("dt") == prediction_date)
            .select(
                pl.col("symbol").cast(pl.String),
                pl.col("is_limit_up").cast(pl.Boolean).fill_null(False).alias("prev_is_limit_up"),
            )
            .unique(subset=["symbol"])
            .collect()
        )
        if ll_paths:
            ll_t1 = (
                pl.scan_parquet(ll_paths)
                .filter(pl.col("dt") == prediction_date)
                .select(
                    pl.col("symbol").cast(pl.String),
                    pl.col("limit_times").cast(pl.Int64).alias("prev_limit_times"),
                )
                .group_by("symbol")
                .agg(pl.col("prev_limit_times").max())
                .collect()
            )
        else:
            ll_t1 = pl.DataFrame(schema={"symbol": pl.String, "prev_limit_times": pl.Int64})

        if ind_paths:
            ind_t1 = (
                pl.scan_parquet(ind_paths)
                .filter(
                    (pl.col("in_date") <= prediction_date)
                    & (pl.col("out_date").is_null() | (pl.col("out_date") > prediction_date))
                )
                .select(
                    pl.col("symbol").cast(pl.String),
                    pl.col("l2_code").cast(pl.String),
                )
                .unique(subset=["symbol"], keep="last")
                .collect()
            )
        else:
            ind_t1 = pl.DataFrame(schema={"symbol": pl.String, "l2_code": pl.String})

        mkt_ctx = (
            fl_t1.join(ll_t1, on="symbol", how="left")
            .join(ind_t1, on="symbol", how="left")
        )

    cand_path, ctx_path, meta_path = premarket_cache_paths(cache_dir, target_session)
    _atomic_write_parquet(cand_88, cand_path)
    _atomic_write_parquet(mkt_ctx, ctx_path)
    meta = {
        "prediction_date": prediction_date.isoformat(),
        "target_session": target_session.isoformat(),
        "pool": pool,
        "candidate_rows": cand_88.height,
        "market_ctx_rows": mkt_ctx.height,
        "candidates_sha256": file_sha256(cand_path),
        "market_ctx_sha256": file_sha256(ctx_path),
        "created_at": datetime.now(SHANGHAI).isoformat(),
    }
    write_json(meta_path, meta)
    return meta


def build_live_auction_95d_frame(
    premarket_88d_df: pl.DataFrame,
    market_ctx_df: pl.DataFrame,
    market_quotes_df: pl.DataFrame,
    premarket_limits_df: pl.DataFrame,
    *,
    min_market_coverage: float = DEFAULT_MIN_MARKET_COVERAGE,
) -> tuple[pl.DataFrame, dict[str, Any]]:
    """Combine T-1 88d cache + T-day premarket limits + 09:25 full-market quotes into 95d frame.

    Enforces #835 B-1 / M-1 / M-2 invariants:
    - Reuses ``compute_auction_0925_snapshot_features`` (zero duplicate feature math).
    - Requires >= ``min_market_coverage`` valid 09:25 opens across active (non-suspended) market.
    - Requires 100% valid 09:25 opens & valid limit bands for all non-suspended candidates.
    - Validates every quoted open falls within ``[limit_down - 1e-9, limit_up + 1e-9]``.
    """
    if not (0.0 < min_market_coverage <= 1.0):
        raise ValueError(f"min_market_coverage must be in (0, 1] (got {min_market_coverage})")
    if premarket_88d_df.is_empty():
        raise ValueError("premarket_88d_df cannot be empty")
    req_lim_cols = {"symbol", "pre_close", "limit_up", "limit_down", "is_suspended"}
    if miss := req_lim_cols - set(premarket_limits_df.columns):
        raise ValueError(f"premarket_limits_df missing required columns: {sorted(miss)}")
    req_q_cols = {"symbol", "open"}
    if miss := req_q_cols - set(market_quotes_df.columns):
        raise ValueError(f"market_quotes_df missing required columns: {sorted(miss)}")
    req_ctx_cols = {"symbol", "prev_is_limit_up", "prev_limit_times", "l2_code"}
    if miss := req_ctx_cols - set(market_ctx_df.columns):
        raise ValueError(f"market_ctx_df missing required columns: {sorted(miss)}")

    # Ensure unique symbol keys on T-1 context & T-day limits/quotes (fail-closed on duplicates).
    if market_ctx_df.is_empty():
        raise ValueError("market_ctx_df cannot be empty (independent T-1 market universe required)")
    if market_ctx_df.height != market_ctx_df["symbol"].n_unique():
        raise ValueError("market_ctx_df contains duplicate symbol rows")
    if premarket_limits_df.height != premarket_limits_df["symbol"].n_unique():
        raise ValueError("premarket_limits_df contains duplicate symbol rows")
    if market_quotes_df.height != market_quotes_df["symbol"].n_unique():
        raise ValueError("market_quotes_df contains duplicate symbol rows")

    # Cross-check premarket_limits_df against independent T-1 full-market universe (#835 H-5).
    t1_universe_syms = set(market_ctx_df["symbol"].cast(pl.String).to_list())
    limit_syms = set(premarket_limits_df["symbol"].cast(pl.String).to_list())
    missing_from_limits = len(t1_universe_syms - limit_syms)
    limits_universe_cov = (len(t1_universe_syms) - missing_from_limits) / float(len(t1_universe_syms))
    if limits_universe_cov < min_market_coverage:
        raise ValueError(
            f"premarket_limits_df truncated vs independent T-1 market universe: "
            f"{len(t1_universe_syms) - missing_from_limits}/{len(t1_universe_syms)} "
            f"({limits_universe_cov:.4f} < {min_market_coverage:.4f})"
        )

    day_frame = (
        premarket_limits_df.select(
            pl.col("symbol").cast(pl.String),
            pl.col("pre_close").cast(pl.Float64),
            pl.col("limit_up").cast(pl.Float64),
            pl.col("limit_down").cast(pl.Float64),
            pl.col("is_suspended").cast(pl.Boolean).fill_null(False),
        )
        .join(
            market_quotes_df.select(
                pl.col("symbol").cast(pl.String),
                pl.col("open").cast(pl.Float64),
            ),
            on="symbol",
            how="left",
        )
        .join(
            market_ctx_df.select(
                pl.col("symbol").cast(pl.String),
                pl.col("prev_is_limit_up").cast(pl.Boolean).fill_null(False),
                pl.col("prev_limit_times").cast(pl.Int64),
                pl.col("l2_code").cast(pl.String),
            ),
            on="symbol",
            how="left",
        )
        .with_columns(pl.col("prev_is_limit_up").fill_null(False))
    )

    active_df = day_frame.filter(~pl.col("is_suspended"))
    total_active = active_df.height
    if total_active == 0:
        raise ValueError("zero active (non-suspended) symbols in premarket_limits_df")

    valid_open_expr = (
        pl.col("open").is_not_null()
        & pl.col("open").is_finite()
        & (pl.col("open") > 0.0)
        & pl.col("pre_close").is_not_null()
        & pl.col("pre_close").is_finite()
        & (pl.col("pre_close") > 0.0)
        & pl.col("limit_up").is_not_null()
        & pl.col("limit_down").is_not_null()
        & (pl.col("limit_down") < pl.col("limit_up"))
        & (pl.col("open") >= pl.col("limit_down") - 1e-9)
        & (pl.col("open") <= pl.col("limit_up") + 1e-9)
    )
    valid_active = active_df.filter(valid_open_expr).height
    # Denominator includes T-1 universe symbols missing from premarket_limits_df so
    # dropping rows from premarket_limits_df cannot artificially inflate coverage (#835 H-5).
    denominator_active = total_active + missing_from_limits
    coverage_ratio = valid_active / float(denominator_active)
    if coverage_ratio < min_market_coverage:
        raise ValueError(
            f"insufficient 09:25 market coverage: {valid_active}/{denominator_active} "
            f"({coverage_ratio:.4f} < {min_market_coverage:.4f})"
        )

    # Verify 100% coverage for all non-suspended candidates in premarket_88d_df.
    cand_syms = premarket_88d_df["symbol"].cast(pl.String).to_list()
    cand_check = day_frame.filter(pl.col("symbol").is_in(cand_syms))
    if cand_check.height != len(set(cand_syms)):
        missing_lim_syms = sorted(set(cand_syms) - set(cand_check["symbol"].to_list()))
        raise ValueError(
            f"candidates missing T-day premarket limits: {missing_lim_syms[:5]}"
        )
    active_cands = cand_check.filter(~pl.col("is_suspended"))
    bad_cands = active_cands.filter(~valid_open_expr)
    if not bad_cands.is_empty():
        raise ValueError(
            f"active continuation candidates missing/out-of-band 09:25 open quote: "
            f"{bad_cands['symbol'].to_list()[:5]}"
        )

    # Delegate 7-feature computation to canonical pure function (exact training/inference parity).
    auc_feats = compute_auction_0925_snapshot_features(day_frame)
    # Drop any pre-existing auction feature columns before joining fresh 09:25 features.
    drop_existing = [c for c in AUCTION_0925_FEATURES if c in premarket_88d_df.columns]
    base_clean = premarket_88d_df.drop(drop_existing) if drop_existing else premarket_88d_df
    joined = base_clean.join(auc_feats, on="symbol", how="left")

    coverage_meta = {
        "t1_universe_total": len(t1_universe_syms),
        "limits_universe_coverage": round(limits_universe_cov, 6),
        "total_active_market": denominator_active,
        "valid_active_market": valid_active,
        "market_coverage_ratio": round(coverage_ratio, 6),
        "candidates_total": len(set(cand_syms)),
        "candidates_active": active_cands.height,
        "candidates_suspended": cand_check.height - active_cands.height,
    }
    return joined, coverage_meta


def _verify_model_feature_fingerprint(
    model_rec: ArenaModelRecord,
    expert: MultiHeadLimitUpExpert,
) -> None:
    """Fail closed if artifact feature list fingerprint is missing or mismatches (#835 H-2/H-4)."""
    expected_fp = model_rec.metadata.get("feature_columns_sha256")
    if expected_fp is None:
        if model_rec.entry_mode == ROUTE_B_ENTRY_MODE:
            raise ValueError(
                f"Route B model {model_rec.model_id} missing mandatory metadata['feature_columns_sha256']"
            )
        return
    normalized_expected = validate_feature_columns_sha256(expected_fp)
    actual_fp = feature_columns_fingerprint(list(expert.feature_columns))
    if normalized_expected != actual_fp:
        raise ValueError(
            f"feature fingerprint mismatch for {model_rec.model_id}: "
            f"expected={normalized_expected}, actual={actual_fp}"
        )


def score_arena_auction_day(
    reader: ArenaReader,
    writer: ArenaWriter,
    prediction_date: date,
    target_session: date,
    *,
    premarket_88d_df: pl.DataFrame,
    market_ctx_df: pl.DataFrame,
    market_quotes_df: pl.DataFrame,
    premarket_limits_df: pl.DataFrame,
    quote_published_at: datetime,
    generated_at: datetime | None = None,
    clock: Callable[[], datetime] | None = None,
    archive_dir: Path | None = None,
    min_market_coverage: float = DEFAULT_MIN_MARKET_COVERAGE,
    is_replay: bool = False,
) -> dict[str, bool]:
    """Score active ``intraday_broken_reseal_0925`` models at 09:25 and publish atomically."""
    from qsys.research.limit_up_v2.arena import (
        _drift_reference_from_metadata,
        _load_artifact,
        _policy_from_metadata,
    )

    if is_replay and reader.path.resolve() == writer.path.resolve():
        raise ValueError(
            "replay scoring must write to an isolated replay ledger, not the source state ledger"
        )
    now_fn = clock if clock is not None else (lambda: datetime.now(SHANGHAI))
    raw_now = generated_at if generated_at is not None else now_fn()
    verify_auction_0925_timing(
        target_session, quote_published_at, raw_now, is_replay=is_replay,
    )
    now = raw_now.astimezone(SHANGHAI)
    _verify_quotes_frame_binding(market_quotes_df, target_session, quote_published_at)

    active_models = [
        m for m in reader.list_models()
        if m.role in {"champion", "challenger"} and m.entry_mode == ROUTE_B_ENTRY_MODE
    ]
    if not active_models:
        return {}

    frame_95, cov_meta = build_live_auction_95d_frame(
        premarket_88d_df,
        market_ctx_df,
        market_quotes_df,
        premarket_limits_df,
        min_market_coverage=min_market_coverage,
    )
    if archive_dir is not None and not is_replay:
        arch_path = auction_archive_path(archive_dir, target_session)
        _atomic_write_parquet(frame_95, arch_path)
        write_json(
            arch_path.with_suffix(".meta.json"),
            {
                "prediction_date": prediction_date.isoformat(),
                "target_session": target_session.isoformat(),
                "quote_published_at": quote_published_at.astimezone(SHANGHAI).isoformat(),
                "generated_at": now.isoformat(),
                "coverage": cov_meta,
                "archive_sha256": file_sha256(arch_path),
            },
        )

    data_sha = file_sha256(auction_archive_path(archive_dir, target_session)) if (
        archive_dir is not None and auction_archive_path(archive_dir, target_session).exists()
    ) else feature_columns_fingerprint(
        [f"{r['symbol']}:{r.get('auction_gap')}" for r in frame_95.sort("symbol").iter_rows(named=True)]
    )[:16]

    batch: list[ArenaSnapshotRecord] = []
    for model_rec in active_models:
        raw_top_k = model_rec.metadata.get("top_k_selection")
        if isinstance(raw_top_k, bool) or not isinstance(raw_top_k, int) or raw_top_k < 1:
            raise ValueError(
                f"model {model_rec.model_id} missing valid positive integer metadata['top_k_selection']"
            )
        artifact = _load_artifact(model_rec)
        if not isinstance(artifact, MultiHeadLimitUpExpert):
            raise TypeError(f"Route B model {model_rec.model_id} must be MultiHeadLimitUpExpert")
        _verify_model_feature_fingerprint(model_rec, artifact)
        policy = _policy_from_metadata(model_rec.metadata)
        scores = artifact.predict(frame_95, policy=policy)

        drift_ref = _drift_reference_from_metadata(model_rec.metadata)
        drift_psi = (
            prediction_psi([float(v) for v in scores["p_close"]], drift_ref)
            if drift_ref is not None
            else None
        )

        scored = frame_95.select(
            "prediction_date", "target_session", "symbol", TIER_COLUMN,
            "market_advance_ratio", "broken_board_rate", "prior_limitup_nextday_return_mean",
            *([c for c in ("sw_l1_name",) if c in frame_95.columns]),
        ).with_columns(
            pl.Series("p_fill", scores["p_fill"], dtype=pl.Float64),
            pl.Series("expected_net_return", scores["expected_net_return"], dtype=pl.Float64),
            pl.Series("q10_return", scores["q10_return"], dtype=pl.Float64),
            pl.Series("p_touch", scores["p_touch"], dtype=pl.Float64),
            pl.Series("p_seal_given_touch", scores["p_seal_given_touch"], dtype=pl.Float64),
            pl.Series("p_close", scores["p_close"], dtype=pl.Float64),
            pl.Series("utility", scores["utility"], dtype=pl.Float64),
        )
        scored = scored.with_columns(classify_regime_series(scored))
        regime = str(scored["sentiment_regime"][0])
        # #835 M-3: Deterministic regime + top_k selection (respects freezing NO_TRADE).
        ordered = scored.sort(["utility", "symbol"], descending=[True, False])
        is_freezing = regime == "freezing"

        picks_list: list[ArenaPickRecord] = []
        for idx, row in enumerate(ordered.head(max(raw_top_k, 80)).iter_rows(named=True), start=1):
            selected = (not is_freezing) and (idx <= raw_top_k)
            filter_reason = (
                "freezing_no_trade"
                if is_freezing
                else ("" if selected else f"rank_gt_top_{raw_top_k}")
            )
            picks_list.append(
                ArenaPickRecord(
                    rank=idx,
                    symbol=str(row["symbol"]),
                    pool_tier=str(row[TIER_COLUMN]),
                    p_fill=float(row["p_fill"]),
                    expected_net_return=float(row["expected_net_return"]),
                    q10_return=float(row["q10_return"]),
                    p_touch=float(row["p_touch"]),
                    p_seal_given_touch=float(row["p_seal_given_touch"]),
                    p_close=float(row["p_close"]),
                    utility=float(row["utility"]),
                    disagreement_std=0.0,
                    uncertainty_level="low",
                    selected_for_trade=selected,
                    sw_l1_name=str(row.get("sw_l1_name") or ""),
                    gate_passed=selected,
                    filter_reason=filter_reason,
                    attribution_method="",
                    attribution={},
                )
            )
        any_selected = any(p.selected_for_trade for p in picks_list)
        batch.append(
            ArenaSnapshotRecord(
                prediction_date=prediction_date,
                target_session=target_session,
                model_id=model_rec.model_id,
                model_role=model_rec.role,
                generated_at=now,
                sentiment_regime=regime,
                action="TRADE" if any_selected else "NO_TRADE",
                eligible_count=frame_95.height,
                drift_psi=drift_psi,
                data_sha=data_sha,
                expert_weights={model_rec.model_id: 1.0},
                picks=tuple(picks_list),
            )
        )

    commit_deadline = datetime.combine(target_session, AUCTION_COMMIT_DEADLINE, tzinfo=SHANGHAI)
    hard_cutoff = datetime.combine(target_session, AUCTION_CUTOFF_TIME, tzinfo=SHANGHAI)

    def _check_commit_deadline() -> None:
        if is_replay:
            return
        # Always consult live clock (never static generated_at) so slow scoring/COMMIT
        # cannot mask crossing the 09:29:50 deadline (#835 R2 H-1).
        raw_commit = now_fn()
        if raw_commit.tzinfo is None:
            raise ValueError("clock must include timezone")
        commit_time = raw_commit.astimezone(SHANGHAI)
        if commit_time >= commit_deadline:
            raise ValueError(
                f"auction commit deadline {commit_deadline.isoformat()} crossed before atomic commit: "
                f"{commit_time.isoformat()}"
            )

    _check_commit_deadline()
    published = writer.publish_snapshots_batch(batch, before_insert=_check_commit_deadline)
    if not is_replay and any(published.values()):
        raw_post = now_fn()
        if raw_post.tzinfo is None:
            raise ValueError("clock must include timezone")
        post_time = raw_post.astimezone(SHANGHAI)
        if post_time >= hard_cutoff:
            raise RuntimeError(
                f"auction snapshot COMMIT completed after hard 09:30 cutoff: "
                f"{post_time.isoformat()} >= {hard_cutoff.isoformat()}"
            )
    return published


@dataclass(frozen=True)
class RouteBBackfillChunk:
    outcomes: tuple[ArenaOutcomeRecord, ...]
    pending_unclosed: int
    pending_incomplete: int


def evaluate_route_b_backfill_chunk(
    warehouse: Path,
    model_rec: ArenaModelRecord,
    cand_df: pl.DataFrame,
    flag_map: dict[tuple[date, str], tuple[bool | None, bool | None, bool | None]],
    *,
    observed_at: datetime,
) -> RouteBBackfillChunk:
    """Evaluate ``intraday_broken_reseal_0925`` candidates into strict 5-state Arena outcomes (#835 H-1/M-4).

    5 states:
    1. Not triggered intraday broken-reseal -> frozen ``outcome_filled=False, outcome_fill_reason="not_triggered_reseal"``
    2. Triggered but unfilled -> frozen ``outcome_filled=False, outcome_fill_reason="reseal_unfilled"``
    3. Filled & ``window_end_unclosed`` -> NOT frozen (``pending_unclosed += 1``)
    4. Missing 1m partition / ``missing_*`` / missing ``daily_flags`` -> NOT frozen (``pending_incomplete += 1``)
    5. Filled & settled (``closed`` / ``forced_mtm``) -> frozen full ``ArenaOutcomeRecord``
    """
    if cand_df.is_empty():
        return RouteBBackfillChunk(outcomes=(), pending_unclosed=0, pending_incomplete=0)

    wh_root = Path(warehouse)
    obs_day = observed_at.date()
    pending_unclosed = 0
    pending_incomplete = 0

    # #835 M-4: Verify target_session 1m minute archive partitions exist before running backtest.
    ready_rows: list[dict[str, Any]] = []
    for r in cand_df.iter_rows(named=True):
        t_day = r["target_session"]
        part = wh_root / "bar_minute_1m" / f"year={t_day.year}" / f"date={t_day.strftime('%Y%m%d')}" / "part.parquet"
        if not part.exists() or obs_day < t_day:
            pending_incomplete += 1
            continue
        ready_rows.append(r)

    if not ready_rows:
        return RouteBBackfillChunk(
            outcomes=(),
            pending_unclosed=pending_unclosed,
            pending_incomplete=pending_incomplete,
        )

    ready_df = pl.DataFrame(ready_rows)
    bt_cfg = IntradayBacktestConfig(
        signal=IntradaySignalConfig(mode="continuation_broken_reseal"),
        mainboard_only=False,
        exit_policy=model_rec.exit_policy,
    )
    trades = run_intraday_signal_backtest(wh_root, ready_df, bt_cfg)
    trade_by_key: dict[tuple[date, str], dict[str, Any]] = {}
    if not trades.is_empty():
        for tr in trades.iter_rows(named=True):
            trade_by_key[(tr["target_session"], str(tr["symbol"]))] = tr

    outcomes: list[ArenaOutcomeRecord] = []
    for r in ready_rows:
        p_day: date = r["prediction_date"]
        t_day: date = r["target_session"]
        sym = str(r["symbol"])
        flag_vals = flag_map.get((t_day, sym))
        if flag_vals is None or flag_vals[0] is None or flag_vals[1] is None:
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

        tr = trade_by_key.get((t_day, sym))
        if tr is None:
            # State 1: Target session minute partition ready, signal never triggered.
            outcomes.append(
                ArenaOutcomeRecord(
                    prediction_date=p_day,
                    model_id=model_rec.model_id,
                    symbol=sym,
                    observed_at=observed_at,
                    outcome_filled=False,
                    outcome_fill_reason="not_triggered_reseal",
                    outcome_net_return=None,
                    outcome_exit_date=None,
                    outcome_exit_reason="",
                    outcome_sell_blocked=False,
                    actual_touch=bool(touched_raw),
                    actual_close=actual_close,
                )
            )
            continue

        filled = bool(tr.get("outcome_filled"))
        fill_reason = str(tr.get("outcome_fill_reason") or tr.get("fill_reason") or "")
        exit_reason = str(tr.get("outcome_exit_reason") or "")
        exit_dt = tr.get("outcome_exit_date")
        net_ret = tr.get("outcome_net_return")
        sell_blocked = bool(tr.get("outcome_sell_blocked", False))

        if "missing" in fill_reason.lower() or "missing" in exit_reason.lower():
            pending_incomplete += 1
            continue
        if not filled:
            # State 2: Triggered broken-reseal but entry unfilled.
            outcomes.append(
                ArenaOutcomeRecord(
                    prediction_date=p_day,
                    model_id=model_rec.model_id,
                    symbol=sym,
                    observed_at=observed_at,
                    outcome_filled=False,
                    outcome_fill_reason=fill_reason or "reseal_unfilled",
                    outcome_net_return=None,
                    outcome_exit_date=None,
                    outcome_exit_reason="",
                    outcome_sell_blocked=False,
                    actual_touch=bool(touched_raw),
                    actual_close=actual_close,
                )
            )
            continue

        if exit_reason == "window_end_unclosed":
            # State 3: Still open -> do not freeze.
            pending_unclosed += 1
            continue
        if exit_dt is None or net_ret is None or not math.isfinite(float(net_ret)):
            # State 4: Incomplete exit evidence -> do not freeze.
            pending_incomplete += 1
            continue
        if obs_day < exit_dt:
            raise ValueError(
                f"observed_at date {obs_day.isoformat()} precedes Route B exit {exit_dt.isoformat()}"
            )

        # State 5: Settled (closed / forced_mtm).
        outcomes.append(
            ArenaOutcomeRecord(
                prediction_date=p_day,
                model_id=model_rec.model_id,
                symbol=sym,
                observed_at=observed_at,
                outcome_filled=True,
                outcome_fill_reason=fill_reason or "broken_reseal_filled",
                outcome_net_return=float(net_ret),
                outcome_exit_date=exit_dt,
                outcome_exit_reason=exit_reason,
                outcome_sell_blocked=sell_blocked,
                actual_touch=bool(touched_raw),
                actual_close=actual_close,
            )
        )

    return RouteBBackfillChunk(
        outcomes=tuple(outcomes),
        pending_unclosed=pending_unclosed,
        pending_incomplete=pending_incomplete,
    )
