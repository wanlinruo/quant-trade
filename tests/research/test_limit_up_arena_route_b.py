"""Unit tests for Issue #835 Route B (95-dim 09:25 auction Top-K + broken-reseal + next_min)."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import polars as pl
import pytest

from qsys.data.board.store import RAW_SCHEMA
from qsys.data.storage import Warehouse
from qsys.ops.services import ARENA_AUCTION_SERVICE, SERVICE_BY_ID
from qsys.research.limit_up_v2.arena import ArenaInputsNotReady, arena_prev_prediction_date
from qsys.research.limit_up_v2.arena_route_b import (
    ROUTE_B_ENTRY_MODE,
    auction_archive_path,
    build_live_auction_95d_frame,
    evaluate_route_b_backfill_chunk,
    extract_board_raw_0925_quotes,
    load_verified_premarket_88d_cache,
    load_warehouse_premarket_limits,
    premarket_cache_paths,
    score_arena_auction_day,
    validate_feature_columns_sha256,
    verify_auction_0925_timing,
    verify_quotes_provenance,
    write_verified_quotes_snapshot,
)
from qsys.research.limit_up_v2.daily_score import arena_replay_path, score_auction_daily, score_daily
from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaPickRecord,
    ArenaReader,
    ArenaSnapshotRecord,
    ArenaWriter,
)
from qsys.research.limit_up_v2.auction_features import AUCTION_0925_FEATURES
from qsys.research.limit_up_v2.briefing import build_overnight_briefing
from qsys.research.limit_up_v2.common import file_sha256
from qsys.research.limit_up_v2.features import FEATURE_COLUMNS, TIER_COLUMN
from qsys.research.limit_up_v2.freeze import (
    FreezeConfig,
    feature_columns_fingerprint,
    resolve_freeze_feature_columns,
)
from qsys.research.limit_up_v2.models import MultiHeadLimitUpExpert
from qsys.research.limit_up_v2.theme_features import THEME_ECHELON_FEATURES
from qsys.webapp.queries.ailu import arena_board

SHANGHAI = ZoneInfo("Asia/Shanghai")


def test_freeze_config_route_b_95d_contract() -> None:
    cfg = FreezeConfig(
        as_of=date(2026, 12, 11),
        pool="continuation",
        entry_mode="intraday_broken_reseal_0925",
        exit_policy="two_stage_limit_hold_next_min",
        include_auction_0925=True,
        include_theme_echelon=True,
        top_k_selection=3,
        ranking_label_mode="auction_limit_gate_proxy",
    )
    cols = resolve_freeze_feature_columns(cfg)
    assert len(cols) == len(FEATURE_COLUMNS) + len(AUCTION_0925_FEATURES) + len(THEME_ECHELON_FEATURES)
    assert len(feature_columns_fingerprint(cols)) == 64

    # Must fail closed if missing auction/theme switches, wrong exit policy, missing top_k, or implicit ranking_label_mode
    with pytest.raises(ValueError, match="ranking_label_mode"):
        FreezeConfig(
            as_of=date(2026, 12, 11),
            entry_mode="intraday_broken_reseal_0925",
            exit_policy="two_stage_limit_hold_next_min",
            include_auction_0925=True,
            include_theme_echelon=True,
            top_k_selection=3,
        )
    with pytest.raises(ValueError, match="ranking_label_mode"):
        FreezeConfig(
            as_of=date(2026, 12, 11),
            entry_mode="overnight_limit_queue",
            exit_policy="two_stage_limit_hold",
            ranking_label_mode="auction_limit_gate_proxy",
        )
    with pytest.raises(ValueError, match="include_auction_0925"):
        FreezeConfig(
            as_of=date(2026, 12, 11),
            entry_mode="intraday_broken_reseal_0925",
            exit_policy="two_stage_limit_hold_next_min",
            include_auction_0925=False,
            include_theme_echelon=True,
            top_k_selection=3,
            ranking_label_mode="auction_limit_gate_proxy",
        )
    with pytest.raises(ValueError, match="two_stage_limit_hold_next_min"):
        FreezeConfig(
            as_of=date(2026, 12, 11),
            entry_mode="intraday_broken_reseal_0925",
            exit_policy="two_stage_limit_hold",
            include_auction_0925=True,
            include_theme_echelon=True,
            top_k_selection=3,
            ranking_label_mode="auction_limit_gate_proxy",
        )
    with pytest.raises(ValueError, match="top_k_selection"):
        FreezeConfig(
            as_of=date(2026, 12, 11),
            entry_mode="intraday_broken_reseal_0925",
            exit_policy="two_stage_limit_hold_next_min",
            include_auction_0925=True,
            include_theme_echelon=True,
            top_k_selection=None,
            ranking_label_mode="auction_limit_gate_proxy",
        )


def test_verify_auction_0925_dual_timing_gate() -> None:
    d = date(2026, 12, 11)
    q_ok = datetime(2026, 12, 11, 9, 25, 19, tzinfo=SHANGHAI)
    g_ok = datetime(2026, 12, 11, 9, 25, 25, tzinfo=SHANGHAI)
    verify_auction_0925_timing(d, q_ok, g_ok)

    # Quote before 09:25:05 rejected
    with pytest.raises(ValueError, match="quote_published_at"):
        verify_auction_0925_timing(d, datetime(2026, 12, 11, 9, 24, 59, tzinfo=SHANGHAI), g_ok)
    # Quote at/after 09:30:00 rejected
    with pytest.raises(ValueError, match="quote_published_at"):
        verify_auction_0925_timing(d, datetime(2026, 12, 11, 9, 30, 0, tzinfo=SHANGHAI), datetime(2026, 12, 11, 9, 30, 5, tzinfo=SHANGHAI))
    # Generated at/after 09:29:50 safety commit deadline rejected for live scoring
    with pytest.raises(ValueError, match="generated_at"):
        verify_auction_0925_timing(d, q_ok, datetime(2026, 12, 11, 9, 29, 50, tzinfo=SHANGHAI))
    with pytest.raises(ValueError, match="generated_at"):
        verify_auction_0925_timing(d, q_ok, datetime(2026, 12, 11, 9, 30, 0, tzinfo=SHANGHAI))
    # Naive datetimes rejected
    with pytest.raises(ValueError, match="timezone"):
        verify_auction_0925_timing(d, q_ok, datetime(2026, 12, 11, 9, 25, 25))
    # Generated before quote rejected
    with pytest.raises(ValueError, match="precedes"):
        verify_auction_0925_timing(d, q_ok, datetime(2026, 12, 11, 9, 25, 10, tzinfo=SHANGHAI))
    # Replay allows post-close wall clock while still enforcing historical quote_published_at window
    verify_auction_0925_timing(d, q_ok, datetime(2026, 12, 11, 20, 0, 0, tzinfo=SHANGHAI), is_replay=True)
    with pytest.raises(ValueError, match="quote_published_at"):
        verify_auction_0925_timing(d, datetime(2026, 12, 11, 9, 31, 0, tzinfo=SHANGHAI), datetime(2026, 12, 11, 20, 0, 0, tzinfo=SHANGHAI), is_replay=True)


def _sample_market_inputs(p_day: date, t_day: date, syms: list[str]) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame, pl.DataFrame]:
    cand_rows = []
    for i, s in enumerate(syms[:4]):
        row: dict[str, object] = {
            "prediction_date": p_day,
            "target_session": t_day,
            "symbol": s,
            TIER_COLUMN: "2B",
            "sw_l1_name": "电子",
            "market_advance_ratio": 0.60,
            "broken_board_rate": 0.25,
            "prior_limitup_nextday_return_mean": 0.02,
        }
        for col in FEATURE_COLUMNS:
            row.setdefault(col, 0.1 * (i + 1))
        for col in THEME_ECHELON_FEATURES:
            row[col] = 0.2 * (i + 1)
        cand_rows.append(row)
    pre_88 = pl.DataFrame(cand_rows)
    ctx = pl.DataFrame({
        "symbol": syms,
        "prev_is_limit_up": [i < 4 for i in range(len(syms))],
        "prev_limit_times": [2 if i < 4 else 0 for i in range(len(syms))],
        "l2_code": ["801081" for _ in syms],
    })
    limits = pl.DataFrame({
        "symbol": syms,
        "pre_close": [10.0 for _ in syms],
        "limit_up": [11.0 for _ in syms],
        "limit_down": [9.0 for _ in syms],
        "is_suspended": [False for _ in syms],
    })
    quotes = pl.DataFrame({
        "symbol": syms,
        "open": [10.2 + 0.1 * (i % 5) for i in range(len(syms))],
    })
    return pre_88, ctx, quotes, limits


def test_build_live_auction_95d_coverage_and_band_gates() -> None:
    p_day, t_day = date(2026, 12, 10), date(2026, 12, 11)
    syms = [f"6000{i:02d}.SH" for i in range(1, 51)]
    pre_88, ctx, quotes, limits = _sample_market_inputs(p_day, t_day, syms)

    joined, meta = build_live_auction_95d_frame(pre_88, ctx, quotes, limits, min_market_coverage=0.98)
    assert joined.height == 4
    assert all(c in joined.columns for c in AUCTION_0925_FEATURES)
    assert meta["market_coverage_ratio"] == pytest.approx(1.0)
    assert meta["candidates_active"] == 4

    # Low market coverage fails closed
    quotes_sparse = quotes.head(40)
    with pytest.raises(ValueError, match="insufficient 09:25 market coverage"):
        build_live_auction_95d_frame(pre_88, ctx, quotes_sparse, limits, min_market_coverage=0.98)

    # Out-of-band candidate quote fails closed even when overall market coverage >= 98%
    quotes_oob = quotes.with_columns(
        pl.when(pl.col("symbol") == syms[0]).then(12.5).otherwise(pl.col("open")).alias("open")
    )
    with pytest.raises(ValueError, match="missing/out-of-band 09:25 open quote"):
        build_live_auction_95d_frame(pre_88, ctx, quotes_oob, limits, min_market_coverage=0.90)

    # H-5: Truncating both premarket_limits_df and quotes cannot shrink denominator to bypass coverage
    limits_trunc = limits.head(40)
    quotes_trunc = quotes.head(40)
    with pytest.raises(ValueError, match="truncated vs independent T-1 market universe"):
        build_live_auction_95d_frame(pre_88, ctx, quotes_trunc, limits_trunc, min_market_coverage=0.98)


class _Dummy95Expert(MultiHeadLimitUpExpert):
    """Lightweight deterministic expert for unit testing Route B Arena orchestration."""

    def __init__(self, feature_columns: tuple[str, ...]) -> None:
        self.feature_columns = feature_columns
        self.backend = "dummy"

    def predict(self, df: pl.DataFrame, *, policy: object | None = None) -> dict[str, np.ndarray]:
        n = df.height
        # Deterministic utility descending by symbol order reversed so last symbol ranks #1
        utils = np.linspace(0.01, 0.05, n)
        p_t = np.full(n, 0.6)
        p_s = np.full(n, 0.5)
        return {
            "p_fill": np.full(n, 0.8),
            "expected_net_return": utils,
            "q10_return": np.full(n, -0.03),
            "p_touch": p_t,
            "p_seal_given_touch": p_s,
            "p_close": p_t * p_s,
            "utility": utils,
        }


def test_score_arena_auction_day_fingerprint_freezing_archive_and_multislot_web(tmp_path: Path) -> None:
    p_day, t_day = date(2026, 12, 10), date(2026, 12, 11)
    syms = [f"6000{i:02d}.SH" for i in range(1, 51)]
    pre_88, ctx, quotes, limits = _sample_market_inputs(p_day, t_day, syms)

    cfg95 = FreezeConfig(
        as_of=p_day,
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        include_auction_0925=True,
        include_theme_echelon=True,
        top_k_selection=2,
        ranking_label_mode="auction_limit_gate_proxy",
    )
    cols95 = resolve_freeze_feature_columns(cfg95)
    fp95 = feature_columns_fingerprint(cols95)
    art_path = tmp_path / "m95_top2.joblib"
    joblib.dump(_Dummy95Expert(cols95), art_path)
    art_sha = file_sha256(art_path)

    db_path = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db_path)
    reader = ArenaReader(db_path)

    # Register both a legacy overnight champion and a new Route B champion in separate slots
    legacy_art = tmp_path / "legacy.joblib"
    joblib.dump(_Dummy95Expert(FEATURE_COLUMNS), legacy_art)
    legacy_sha = file_sha256(legacy_art)
    writer.register_model(ArenaModelRecord(
        model_id="legacy_h120",
        role="champion",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path=str(legacy_art),
        artifact_sha=legacy_sha,
        registered_at=datetime(2026, 12, 3, 16, 0, tzinfo=SHANGHAI),
    ))
    writer.register_model(ArenaModelRecord(
        model_id="route_b_m95_top2",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=art_sha,
        registered_at=datetime(2026, 12, 11, 9, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": fp95},
    ))

    q_at = datetime(2026, 12, 11, 9, 25, 19, tzinfo=SHANGHAI)
    g_at = datetime(2026, 12, 11, 9, 25, 25, tzinfo=SHANGHAI)
    cache_dir = tmp_path / "cache"

    # Normal scoring selects strictly top_k=2 and writes 09:25 archive
    pub = score_arena_auction_day(
        reader, writer, p_day, t_day,
        premarket_88d_df=pre_88,
        market_ctx_df=ctx,
        market_quotes_df=quotes,
        premarket_limits_df=limits,
        quote_published_at=q_at,
        clock=lambda: g_at,
        archive_dir=cache_dir,
    )
    assert pub == {"route_b_m95_top2": True}
    assert auction_archive_path(cache_dir, t_day).exists()
    snap = reader.get_snapshot(p_day, "route_b_m95_top2")
    assert snap is not None
    assert snap.action == "TRADE"
    assert sum(1 for p in snap.picks if p.selected_for_trade) == 2

    # Retire legacy champion -> briefing & Web load_arena_board still work cleanly with Route B champion
    writer.retire_model("legacy_h120", reason="time proxy leak", retired_by="maintainer", retired_at=datetime(2026, 12, 11, 20, 0, tzinfo=SHANGHAI))
    brief = build_overnight_briefing(reader, p_day, entry_mode=ROUTE_B_ENTRY_MODE)
    assert len(brief["champion_pools"]) == 1
    assert brief["champion_pools"][0]["model_id"] == "route_b_m95_top2"
    board = arena_board(reader, None)
    assert board.state == "ready"
    assert len(board.champion_pools) == 1

    # Freezing regime forces NO_TRADE even with top_k=2
    db_frz = tmp_path / "arena_frz.sqlite3"
    w_frz = ArenaWriter(db_frz)
    r_frz = ArenaReader(db_frz)
    w_frz.register_model(ArenaModelRecord(
        model_id="route_b_frz",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=art_sha,
        registered_at=datetime(2026, 12, 11, 9, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": fp95},
    ))
    pre_frz = pre_88.with_columns(
        pl.lit(0.10).alias("market_advance_ratio"),
        pl.lit(0.80).alias("broken_board_rate"),
        pl.lit(-0.05).alias("prior_limitup_nextday_return_mean"),
    )
    score_arena_auction_day(
        r_frz, w_frz, p_day, t_day,
        premarket_88d_df=pre_frz,
        market_ctx_df=ctx,
        market_quotes_df=quotes,
        premarket_limits_df=limits,
        quote_published_at=q_at,
        clock=lambda: g_at,
    )
    snap_frz = r_frz.get_snapshot(p_day, "route_b_frz")
    assert snap_frz is not None and snap_frz.action == "NO_TRADE"
    assert all(not p.selected_for_trade for p in snap_frz.picks)

    # Feature fingerprint mismatch fails closed
    db_bad = tmp_path / "arena_bad_fp.sqlite3"
    w_bad = ArenaWriter(db_bad)
    r_bad = ArenaReader(db_bad)
    w_bad.register_model(ArenaModelRecord(
        model_id="route_b_bad_fp",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=art_sha,
        registered_at=datetime(2026, 12, 11, 9, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": "0" * 64},
    ))
    with pytest.raises(ValueError, match="feature fingerprint mismatch"):
        score_arena_auction_day(
            r_bad, w_bad, p_day, t_day,
            premarket_88d_df=pre_88,
            market_ctx_df=ctx,
            market_quotes_df=quotes,
            premarket_limits_df=limits,
            quote_published_at=q_at,
            clock=lambda: g_at,
        )


def test_route_b_backfill_missing_partition_not_frozen(tmp_path: Path) -> None:
    p_day, t_day = date(2026, 12, 10), date(2026, 12, 11)
    model_rec = ArenaModelRecord(
        model_id="route_b_m95_top3",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path="/tmp/a.joblib",
        artifact_sha="abcdef1",
        registered_at=datetime(2026, 12, 11, 9, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 3},
    )
    cand_df = pl.DataFrame({
        "prediction_date": [p_day],
        "target_session": [t_day],
        "symbol": ["600001.SH"],
    })
    chunk = evaluate_route_b_backfill_chunk(
        tmp_path,
        model_rec,
        cand_df,
        {(t_day, "600001.SH"): (True, True, False)},
        observed_at=datetime(2026, 12, 11, 19, 35, tzinfo=SHANGHAI),
    )
    assert chunk.outcomes == ()
    assert chunk.pending_incomplete == 1
    assert chunk.pending_unclosed == 0


def test_route_b_hardening_fingerprint_naive_clock_deadline_cache_and_replay_isolation(
    tmp_path: Path,
) -> None:
    """Covers Codex Round 1 H-2/H-3/H-4 and M-1/M-3/M-4/M-5 invariants."""
    import scripts.limit_up_arena_cli as cli

    p_day, t_day = date(2026, 12, 10), date(2026, 12, 11)
    syms = [f"6000{i:02d}.SH" for i in range(1, 51)]
    pre_88, ctx, quotes, limits = _sample_market_inputs(p_day, t_day, syms)
    q_at = datetime(2026, 12, 11, 9, 25, 19, tzinfo=SHANGHAI)
    g_at = datetime(2026, 12, 11, 9, 25, 25, tzinfo=SHANGHAI)

    cfg95 = FreezeConfig(
        as_of=p_day,
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        include_auction_0925=True,
        include_theme_echelon=True,
        top_k_selection=2,
        ranking_label_mode="auction_limit_gate_proxy",
    )
    cols95 = resolve_freeze_feature_columns(cfg95)
    fp95 = feature_columns_fingerprint(cols95)
    art_path = tmp_path / "m95.joblib"
    joblib.dump(_Dummy95Expert(cols95), art_path)

    # H-4: CLI register rejects missing or malformed --feature-columns-sha256 for Route B
    state_path = tmp_path / "arena.sqlite3"
    with pytest.raises(ValueError, match="feature-columns-sha256"):
        cli.main([
            "--state", str(state_path), "register",
            "--model-id", "rb_no_fp",
            "--role", "champion",
            "--pool", "continuation",
            "--entry-mode", ROUTE_B_ENTRY_MODE,
            "--exit-policy", "two_stage_limit_hold_next_min",
            "--artifact", str(art_path),
            "--top-k-selection", "2",
        ])
    with pytest.raises(ValueError, match="64-char hex"):
        validate_feature_columns_sha256("not-a-sha")

    # Register valid Route B model via CLI
    assert cli.main([
        "--state", str(state_path), "register",
        "--model-id", "rb_m95_top2",
        "--role", "champion",
        "--pool", "continuation",
        "--entry-mode", ROUTE_B_ENTRY_MODE,
        "--exit-policy", "two_stage_limit_hold_next_min",
        "--artifact", str(art_path),
        "--top-k-selection", "2",
        "--feature-columns-sha256", fp95,
    ]) == 0

    # R2 M-1: ArenaWriter.register_model() enforces mandatory feature_columns_sha256 for Route B API callers
    db_missing_fp = tmp_path / "missing_fp.sqlite3"
    w_mfp = ArenaWriter(db_missing_fp)
    with pytest.raises(ValueError, match="metadata\\['feature_columns_sha256'\\]"):
        w_mfp.register_model(ArenaModelRecord(
            model_id="rb_missing_fp",
            role="champion",
            pool="continuation",
            entry_mode=ROUTE_B_ENTRY_MODE,
            exit_policy="two_stage_limit_hold_next_min",
            artifact_path=str(art_path),
            artifact_sha=file_sha256(art_path),
            registered_at=datetime(2026, 12, 11, 9, 0, tzinfo=SHANGHAI),
            metadata={"top_k_selection": 2},
        ))

    # M-3: Naive generated_at and naive clock are rejected BEFORE astimezone
    reader = ArenaReader(state_path)
    writer = ArenaWriter(state_path)
    with pytest.raises(ValueError, match="timezone"):
        score_arena_auction_day(
            reader, writer, p_day, t_day,
            premarket_88d_df=pre_88,
            market_ctx_df=ctx,
            market_quotes_df=quotes,
            premarket_limits_df=limits,
            quote_published_at=q_at,
            generated_at=datetime(2026, 12, 11, 9, 25, 25),
            clock=lambda: g_at,
        )
    with pytest.raises(ValueError, match="timezone"):
        score_arena_auction_day(
            reader, writer, p_day, t_day,
            premarket_88d_df=pre_88,
            market_ctx_df=ctx,
            market_quotes_df=quotes,
            premarket_limits_df=limits,
            quote_published_at=q_at,
            clock=lambda: datetime(2026, 12, 11, 9, 25, 25),
        )

    # R2 H-1: Static generated_at CANNOT mask live clock crossing 09:29:50 deadline before commit
    with pytest.raises(ValueError, match="commit deadline"):
        score_arena_auction_day(
            reader, writer, p_day, t_day,
            premarket_88d_df=pre_88,
            market_ctx_df=ctx,
            market_quotes_df=quotes,
            premarket_limits_df=limits,
            quote_published_at=q_at,
            generated_at=g_at,
            clock=lambda: datetime(2026, 12, 11, 9, 29, 51, tzinfo=SHANGHAI),
        )
    assert reader.get_snapshot(p_day, "rb_m95_top2") is None

    # R2 H-1: Post-COMMIT crossing hard 09:30:00 cutoff raises RuntimeError
    db_post_cut = tmp_path / "post_cut.sqlite3"
    w_pc = ArenaWriter(db_post_cut)
    r_pc = ArenaReader(db_post_cut)
    w_pc.register_model(ArenaModelRecord(
        model_id="rb_post_cut",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=file_sha256(art_path),
        registered_at=datetime(2026, 12, 11, 9, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": fp95},
    ))
    post_ticks = iter([
        datetime(2026, 12, 11, 9, 29, 45, tzinfo=SHANGHAI),  # pre-tx check
        datetime(2026, 12, 11, 9, 29, 46, tzinfo=SHANGHAI),  # before_insert
        datetime(2026, 12, 11, 9, 29, 47, tzinfo=SHANGHAI),  # pre-COMMIT check
        datetime(2026, 12, 11, 9, 30, 1, tzinfo=SHANGHAI),   # post-COMMIT crosses 09:30:00
    ])
    with pytest.raises(RuntimeError, match="hard 09:30 cutoff"):
        score_arena_auction_day(
            r_pc, w_pc, p_day, t_day,
            premarket_88d_df=pre_88,
            market_ctx_df=ctx,
            market_quotes_df=quotes,
            premarket_limits_df=limits,
            quote_published_at=q_at,
            generated_at=g_at,
            clock=lambda: next(post_ticks),
        )

    # M-1: Verified premarket cache rejects tampered parquet SHA and wrong date
    cache_dir = tmp_path / "cache"
    cand_p, ctx_p, meta_p = premarket_cache_paths(cache_dir, t_day)
    cache_dir.mkdir(parents=True, exist_ok=True)
    pre_88.write_parquet(cand_p)
    ctx.write_parquet(ctx_p)
    meta_payload = {
        "prediction_date": p_day.isoformat(),
        "target_session": t_day.isoformat(),
        "pool": "continuation",
        "candidate_rows": pre_88.height,
        "market_ctx_rows": ctx.height,
        "candidates_sha256": file_sha256(cand_p),
        "market_ctx_sha256": file_sha256(ctx_p),
    }
    meta_p.write_text(json.dumps(meta_payload), encoding="utf-8")
    loaded_c, loaded_m, _ = load_verified_premarket_88d_cache(cache_dir, p_day, t_day)
    assert loaded_c.height == pre_88.height and loaded_m.height == ctx.height

    with pytest.raises(ValueError, match="prediction_date mismatch"):
        load_verified_premarket_88d_cache(cache_dir, date(2026, 12, 9), t_day)

    bad_meta = dict(meta_payload, candidates_sha256="f" * 64)
    meta_p.write_text(json.dumps(bad_meta), encoding="utf-8")
    with pytest.raises(ValueError, match="candidates_sha256 mismatch"):
        load_verified_premarket_88d_cache(cache_dir, p_day, t_day)
    meta_p.write_text(json.dumps(meta_payload), encoding="utf-8")

    # R2 M-2: Quote provenance requires verified sidecar with source + SHA-256 + timestamp
    quotes_unbound_p = tmp_path / "quotes_unbound.parquet"
    quotes.write_parquet(quotes_unbound_p)
    with pytest.raises(FileNotFoundError, match="sidecar missing"):
        verify_quotes_provenance(quotes_unbound_p, quotes, t_day, q_at)

    quotes_bad_ts = quotes.with_columns(
        pl.lit(datetime(2026, 12, 11, 9, 26, 0, tzinfo=SHANGHAI).isoformat()).alias("published_at")
    )
    quotes_bad_p = tmp_path / "quotes_bad_ts.parquet"
    quotes_bad_ts.write_parquet(quotes_bad_p)
    with pytest.raises(ValueError, match="do not match quote_published_at"):
        verify_quotes_provenance(quotes_bad_p, quotes_bad_ts, t_day, q_at)

    quotes_bound = quotes.with_columns(
        pl.lit(q_at.isoformat()).alias("published_at"),
        pl.lit(t_day).alias("target_session"),
    )
    quotes_bound_p = tmp_path / "quotes_bound.parquet"
    quotes_bound.write_parquet(quotes_bound_p)
    quotes_sidecar = quotes_bound_p.with_suffix(".meta.json")
    quotes_sidecar.write_text(
        json.dumps({
            "source": "qmt_board_sqlite_0925",
            "target_session": t_day.isoformat(),
            "quote_published_at": q_at.isoformat(),
            "quotes_sha256": file_sha256(quotes_bound_p),
        }),
        encoding="utf-8",
    )
    verify_quotes_provenance(quotes_bound_p, quotes_bound, t_day, q_at)

    # Missing source identifier in sidecar rejected
    quotes_sidecar.write_text(
        json.dumps({
            "source": "",
            "target_session": t_day.isoformat(),
            "quote_published_at": q_at.isoformat(),
            "quotes_sha256": file_sha256(quotes_bound_p),
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="missing non-empty 'source'"):
        verify_quotes_provenance(quotes_bound_p, quotes_bound, t_day, q_at)
    # Restore valid sidecar for CLI replay test
    quotes_sidecar.write_text(
        json.dumps({
            "source": "qmt_board_sqlite_0925",
            "target_session": t_day.isoformat(),
            "quote_published_at": q_at.isoformat(),
            "quotes_sha256": file_sha256(quotes_bound_p),
        }),
        encoding="utf-8",
    )
    limits_p = tmp_path / "limits.parquet"
    limits.write_parquet(limits_p)

    # H-2: API rejects is_replay=True when writer targets same ledger as reader
    with pytest.raises(ValueError, match="isolated replay ledger"):
        score_arena_auction_day(
            reader, writer, p_day, t_day,
            premarket_88d_df=pre_88,
            market_ctx_df=ctx,
            market_quotes_df=quotes_bound,
            premarket_limits_df=limits,
            quote_published_at=q_at,
            generated_at=datetime(2026, 12, 11, 20, 0, tzinfo=SHANGHAI),
            is_replay=True,
        )

    # H-2: CLI score-auction --replay writes strictly to arena_replay_path, leaving primary state untouched
    assert cli.main([
        "--state", str(state_path), "score-auction",
        "--prediction-date", p_day.isoformat(),
        "--target-session", t_day.isoformat(),
        "--cache-dir", str(cache_dir),
        "--quotes-parquet", str(quotes_bound_p),
        "--limits-parquet", str(limits_p),
        "--quote-published-at", q_at.isoformat(),
        "--replay",
    ]) == 0
    assert reader.get_snapshot(p_day, "rb_m95_top2") is None
    replay_path = arena_replay_path(state_path, p_day)
    assert replay_path.exists()
    replay_snap = ArenaReader(replay_path).get_snapshot(p_day, "rb_m95_top2")
    assert replay_snap is not None and replay_snap.action == "TRADE"


def _write_wh_year_parquet(wh_dir: Path, table: str, year: int, df: pl.DataFrame) -> None:
    part = wh_dir / table / f"year={year}" / "part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    df.write_parquet(part)


def test_pr1b_pool_cache_isolation_warehouse_limits_and_board_raw_extractor(tmp_path: Path) -> None:
    """Covers PR 1B B1/B2/H4/L1/L2 invariants."""
    p_day, t_day = date(2026, 12, 10), date(2026, 12, 11)
    syms = [f"6000{i:02d}.SH" for i in range(1, 51)]
    pre_88, ctx, quotes, _ = _sample_market_inputs(p_day, t_day, syms)

    # B1 / M2: Pool-isolated cache paths do not overwrite each other & loader rejects pool mismatch
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    for pool_name in ("continuation", "first_board"):
        c_p, m_p, j_p = premarket_cache_paths(cache_dir, t_day, pool=pool_name)
        pre_88.write_parquet(c_p)
        ctx.write_parquet(m_p)
        j_p.write_text(
            json.dumps({
                "prediction_date": p_day.isoformat(),
                "target_session": t_day.isoformat(),
                "pool": pool_name,
                "candidate_rows": pre_88.height,
                "market_ctx_rows": ctx.height,
                "candidates_sha256": file_sha256(c_p),
                "market_ctx_sha256": file_sha256(m_p),
            }),
            encoding="utf-8",
        )
    c1, _, meta1 = load_verified_premarket_88d_cache(cache_dir, p_day, t_day, pool="continuation")
    c2, _, meta2 = load_verified_premarket_88d_cache(cache_dir, p_day, t_day, pool="first_board")
    assert meta1["pool"] == "continuation" and meta2["pool"] == "first_board"
    assert c1.height == c2.height == pre_88.height
    _, _, fb_meta = premarket_cache_paths(cache_dir, t_day, pool="first_board")
    tampered = json.loads(fb_meta.read_text(encoding="utf-8"))
    tampered["pool"] = "continuation"
    fb_meta.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ValueError, match="pool mismatch"):
        load_verified_premarket_88d_cache(cache_dir, p_day, t_day, pool="first_board")

    # B2 / H4: load_warehouse_premarket_limits reuses full_day_suspensions semantics
    wh_dir = tmp_path / "warehouse"
    with pytest.raises(ArenaInputsNotReady, match="price_limits_daily not ready"):
        load_warehouse_premarket_limits(wh_dir, t_day)

    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame({
            "symbol": syms,
            "dt": [t_day for _ in syms],
            "pre_close": [10.0 for _ in syms],
            "limit_up": [11.0 for _ in syms],
            "limit_down": [9.0 for _ in syms],
        }),
    )
    # Missing suspend_daily partition must fail closed (never silently assume zero suspensions)
    with pytest.raises(ArenaInputsNotReady, match="suspend_daily partition missing"):
        load_warehouse_premarket_limits(wh_dir, t_day)

    _write_wh_year_parquet(
        wh_dir,
        "suspend_daily",
        2026,
        pl.DataFrame(
            {
                "symbol": [syms[10], syms[11], syms[12], syms[12]],
                "dt": [t_day, t_day, t_day, t_day],
                "suspend_type": ["S", "S", "S", "R"],
                "suspend_timing": [None, "09:30-10:30", None, None],
            },
            schema={
                "symbol": pl.String,
                "dt": pl.Date,
                "suspend_type": pl.String,
                "suspend_timing": pl.String,
            },
        ),
    )
    lim_df = load_warehouse_premarket_limits(wh_dir, t_day)
    susp_map = dict(zip(lim_df["symbol"].to_list(), lim_df["is_suspended"].to_list(), strict=True))
    assert susp_map[syms[10]] is True   # full-day S with null timing
    assert susp_map[syms[11]] is False  # intraday temporary halt must NOT be full-day suspended
    assert susp_map[syms[12]] is False  # same-day R overrides S
    assert susp_map[syms[0]] is False

    # L1 / L2: extract_board_raw_0925_quotes orders mixed naive/aware ISO by real Shanghai time
    board_root = tmp_path / "board"
    raw_dir = board_root / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    raw_db = raw_dir / f"{t_day:%Y%m%d}.sqlite3"
    con = sqlite3.connect(raw_db)
    con.execute("PRAGMA journal_mode=DELETE")
    con.executescript(RAW_SCHEMA)
    # 09:24:59 pre-match (must skip), 09:25:19 UTC (+00:00 -> 17:25 SH, must skip),
    # 09:25:30 aware +08:00, and 09:25:15 naive SH (earliest valid -> must pick!)
    for ts_str, open_px in (
        ("2026-12-11T09:24:59", 9.9),
        ("2026-12-11T09:25:30+08:00", 10.4),
        ("2026-12-11T09:25:15", 10.2),
        ("2026-12-11T09:29:20", 10.5),
    ):
        con.executemany(
            "INSERT INTO raw VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ts_str, s, ts_str, open_px, open_px, open_px, open_px, 10.0, 100, 1000.0, open_px, open_px, 10, 10, 0)
                for s in syms
            ],
        )
    con.commit()
    con.close()

    extracted = extract_board_raw_0925_quotes(board_root, t_day, min_frame_symbols=49)
    assert extracted is not None
    q_df, q_dt = extracted
    assert q_dt == datetime(2026, 12, 11, 9, 25, 15, tzinfo=SHANGHAI)
    assert q_df.height == 50
    assert float(q_df["open"][0]) == pytest.approx(10.2)
    # Read-only open must not create WAL/SHM side files
    assert not raw_db.with_name(raw_db.name + "-wal").exists()
    assert not raw_db.with_name(raw_db.name + "-shm").exists()

    # Insufficient symbols returns None
    assert extract_board_raw_0925_quotes(board_root, t_day, min_frame_symbols=60) is None

    # Symlink raw sqlite rejected
    sym_root = tmp_path / "board_sym"
    (sym_root / "raw").mkdir(parents=True, exist_ok=True)
    (sym_root / "raw" / f"{t_day:%Y%m%d}.sqlite3").symlink_to(raw_db)
    with pytest.raises(ValueError, match="symlinked"):
        extract_board_raw_0925_quotes(sym_root, t_day, min_frame_symbols=1)

    # Ambiguous duplicate timestamp representation for the same instant rejected
    dup_root = tmp_path / "board_dup"
    (dup_root / "raw").mkdir(parents=True, exist_ok=True)
    dup_db = dup_root / "raw" / f"{t_day:%Y%m%d}.sqlite3"
    con_dup = sqlite3.connect(dup_db)
    con_dup.execute("PRAGMA journal_mode=DELETE")
    con_dup.executescript(RAW_SCHEMA)
    for ts_str in ("2026-12-11T09:25:15", "2026-12-11T09:25:15+08:00"):
        con_dup.executemany(
            "INSERT INTO raw VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (ts_str, s, ts_str, 10.2, 10.2, 10.2, 10.2, 10.0, 100, 1000.0, 10.2, 10.2, 10, 10, 0)
                for s in syms
            ],
        )
    con_dup.commit()
    con_dup.close()
    with pytest.raises(ValueError, match="ambiguous duplicate published_at"):
        extract_board_raw_0925_quotes(dup_root, t_day, min_frame_symbols=49)


def test_pr1b_score_auction_daily_end_to_end_idempotent_holiday_and_deadline(tmp_path: Path) -> None:
    """Covers PR 1B H1/H2/H5/M3/M4/B3 end-to-end daily orchestration."""
    p_day, t_day = date(2026, 12, 10), date(2026, 12, 11)
    holiday = date(2026, 12, 12)
    syms = [f"6000{i:02d}.SH" for i in range(1, 51)]
    pre_88, ctx, _, _ = _sample_market_inputs(p_day, t_day, syms)

    # Service registry check (H5)
    assert "limit-up-arena-auction" in SERVICE_BY_ID
    assert SERVICE_BY_ID["limit-up-arena-auction"] == ARENA_AUCTION_SERVICE

    wh_dir = tmp_path / "warehouse"
    _write_wh_year_parquet(
        wh_dir,
        "trading_calendar",
        2026,
        pl.DataFrame({
            "exchange": ["SSE", "SSE", "SSE"],
            "dt": [p_day, t_day, holiday],
            "is_open": [True, True, False],
        }),
    )
    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame({
            "symbol": syms,
            "dt": [t_day for _ in syms],
            "pre_close": [10.0 for _ in syms],
            "limit_up": [11.0 for _ in syms],
            "limit_down": [9.0 for _ in syms],
        }),
    )
    _write_wh_year_parquet(
        wh_dir,
        "suspend_daily",
        2026,
        pl.DataFrame(
            schema={
                "symbol": pl.String,
                "dt": pl.Date,
                "suspend_type": pl.String,
                "suspend_timing": pl.String,
            },
        ),
    )
    assert arena_prev_prediction_date(wh_dir, t_day) == p_day
    assert arena_prev_prediction_date(wh_dir, holiday) is None
    with pytest.raises(ValueError, match="unambiguous"):
        arena_prev_prediction_date(wh_dir, date(2026, 12, 15))

    # Build Route B model & state DB
    cfg95 = FreezeConfig(
        as_of=p_day,
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        include_auction_0925=True,
        include_theme_echelon=True,
        top_k_selection=2,
        ranking_label_mode="auction_limit_gate_proxy",
    )
    cols95 = resolve_freeze_feature_columns(cfg95)
    fp95 = feature_columns_fingerprint(cols95)
    art_path = tmp_path / "rb_daily.joblib"
    joblib.dump(_Dummy95Expert(cols95), art_path)

    state_path = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(state_path)
    writer.register_model(ArenaModelRecord(
        model_id="rb_daily_top2",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=file_sha256(art_path),
        registered_at=datetime(2026, 12, 10, 20, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": fp95},
    ))

    # Write verified pool-isolated premarket cache
    cache_dir = tmp_path / "cache"
    c_p, m_p, j_p = premarket_cache_paths(cache_dir, t_day, pool="continuation")
    cache_dir.mkdir(parents=True, exist_ok=True)
    pre_88.write_parquet(c_p)
    ctx.write_parquet(m_p)
    j_p.write_text(
        json.dumps({
            "prediction_date": p_day.isoformat(),
            "target_session": t_day.isoformat(),
            "pool": "continuation",
            "candidate_rows": pre_88.height,
            "market_ctx_rows": ctx.height,
            "candidates_sha256": file_sha256(c_p),
            "market_ctx_sha256": file_sha256(m_p),
        }),
        encoding="utf-8",
    )

    # Write board raw 09:25 sqlite
    board_root = tmp_path / "board"
    (board_root / "raw").mkdir(parents=True, exist_ok=True)
    raw_db = board_root / "raw" / f"{t_day:%Y%m%d}.sqlite3"
    con = sqlite3.connect(raw_db)
    con.execute("PRAGMA journal_mode=DELETE")
    con.executescript(RAW_SCHEMA)
    ts_str = "2026-12-11T09:25:19"
    con.executemany(
        "INSERT INTO raw VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (ts_str, s, ts_str, 10.3, 10.3, 10.3, 10.3, 10.0, 100, 1000.0, 10.3, 10.3, 10, 10, 0)
            for s in syms
        ],
    )
    con.commit()
    con.close()

    svc_runs = tmp_path / "service-runs"
    lock_file = tmp_path / "wh.lock"

    # Holiday skips cleanly
    assert score_auction_daily(
        wh_dir, state_path, svc_runs, lock_file, board_root,
        cache_dir=cache_dir,
        clock=lambda: datetime(2026, 12, 12, 9, 25, 20, tzinfo=SHANGHAI),
    ) == {}

    # Wait deadline exceeded fails closed with zero writes
    with pytest.raises(TimeoutError, match="等待截止"):
        score_auction_daily(
            wh_dir, state_path, svc_runs, lock_file, board_root,
            cache_dir=cache_dir,
            clock=lambda: datetime(2026, 12, 11, 9, 29, 20, tzinfo=SHANGHAI),
        )
    assert ArenaReader(state_path).get_snapshot(p_day, "rb_daily_top2") is None

    # 限价迟到时，保存可验证的竞价证据，但不能写入正式评分。
    from qsys.research.limit_up_v2 import daily_score

    quote_path = cache_dir / f"quotes_0925_{t_day.isoformat()}.parquet"
    before = datetime(2026, 12, 11, 9, 25, 25, tzinfo=SHANGHAI)
    cutoff = datetime(2026, 12, 11, 9, 29, 15, tzinfo=SHANGHAI)
    current = before

    def late_limits(*args, **kwargs):
        nonlocal current
        current = cutoff
        raise ArenaInputsNotReady("missing limits")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_score, "load_warehouse_premarket_limits", late_limits)
        with pytest.raises(TimeoutError, match="limits_ready=False, quotes_ready=True"):
            score_auction_daily(wh_dir, state_path, svc_runs, lock_file, board_root,
                                cache_dir=cache_dir, clock=lambda: current)
    assert ArenaReader(state_path).get_snapshot(p_day, "rb_daily_top2") is None
    assert verify_quotes_provenance(
        quote_path, pl.read_parquet(quote_path), t_day,
        datetime(2026, 12, 11, 9, 25, 19, tzinfo=SHANGHAI),
    )["rows"] == len(syms)

    # 限价读完时触及等待截止，即使两个输入齐全也不能启动推理。
    current = before

    def slow_limits(*args, **kwargs):
        nonlocal current
        result = load_warehouse_premarket_limits(*args, **kwargs)
        current = cutoff
        return result

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_score, "load_warehouse_premarket_limits", slow_limits)
        with pytest.raises(TimeoutError, match="截止"):
            score_auction_daily(wh_dir, state_path, svc_runs, lock_file, board_root,
                                cache_dir=cache_dir, clock=lambda: current)
    assert ArenaReader(state_path).get_snapshot(p_day, "rb_daily_top2") is None

    def failed_archive(*args, **kwargs):
        raise OSError("quote archive unavailable")

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(daily_score, "write_verified_quotes_snapshot", failed_archive)
        with pytest.raises(OSError, match="quote archive unavailable"):
            score_auction_daily(wh_dir, state_path, svc_runs, lock_file, board_root,
                                cache_dir=cache_dir, clock=lambda: before)
    assert ArenaReader(state_path).get_snapshot(p_day, "rb_daily_top2") is None

    # Normal 09:25:25 run publishes atomically + writes verified quotes sidecar & archive
    pub = score_auction_daily(
        wh_dir, state_path, svc_runs, lock_file, board_root,
        cache_dir=cache_dir,
        clock=lambda: datetime(2026, 12, 11, 9, 25, 25, tzinfo=SHANGHAI),
    )
    assert pub == {"rb_daily_top2": True}
    snap = ArenaReader(state_path).get_snapshot(p_day, "rb_daily_top2")
    assert snap is not None and snap.action == "TRADE"
    assert (cache_dir / f"quotes_0925_{t_day.isoformat()}.meta.json").exists()
    assert auction_archive_path(cache_dir, t_day, pool="continuation").exists()

    # Second run is strictly idempotent
    pub2 = score_auction_daily(
        wh_dir, state_path, svc_runs, lock_file, board_root,
        cache_dir=cache_dir,
        clock=lambda: datetime(2026, 12, 11, 9, 25, 40, tzinfo=SHANGHAI),
    )
    assert pub2 == {"rb_daily_top2": False}

    # M1: 19:35 score_daily with Route B-only active models skips overnight scoring cleanly and reuses verified cache
    _write_wh_year_parquet(
        wh_dir,
        "limit_list_daily",
        2026,
        pl.DataFrame({
            "symbol": [syms[0]],
            "dt": [p_day],
            "limit_type": ["U"],
        }),
    )
    score_daily(
        wh_dir, state_path, svc_runs, lock_file,
        threads=1,
        cache_dir=cache_dir,
        now=datetime(2026, 12, 10, 19, 35, 0, tzinfo=SHANGHAI),
    )

    # Multi-pool atomic rollback: if second pool fails during build, first pool leaves zero partial snapshots
    db_mp = tmp_path / "arena_mp.sqlite3"
    w_mp = ArenaWriter(db_mp)
    w_mp.register_model(ArenaModelRecord(
        model_id="rb_cont_ok",
        role="champion",
        pool="continuation",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=file_sha256(art_path),
        registered_at=datetime(2026, 12, 10, 20, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": fp95},
    ))
    w_mp.register_model(ArenaModelRecord(
        model_id="rb_fb_bad_fp",
        role="champion",
        pool="first_board",
        entry_mode=ROUTE_B_ENTRY_MODE,
        exit_policy="two_stage_limit_hold_next_min",
        artifact_path=str(art_path),
        artifact_sha=file_sha256(art_path),
        registered_at=datetime(2026, 12, 10, 20, 0, tzinfo=SHANGHAI),
        metadata={"top_k_selection": 2, "feature_columns_sha256": "0" * 64},
    ))
    fb_c, fb_m, fb_j = premarket_cache_paths(cache_dir, t_day, pool="first_board")
    pre_88.write_parquet(fb_c)
    ctx.write_parquet(fb_m)
    fb_j.write_text(
        json.dumps({
            "prediction_date": p_day.isoformat(),
            "target_session": t_day.isoformat(),
            "pool": "first_board",
            "candidate_rows": pre_88.height,
            "market_ctx_rows": ctx.height,
            "candidates_sha256": file_sha256(fb_c),
            "market_ctx_sha256": file_sha256(fb_m),
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="feature fingerprint mismatch"):
        score_auction_daily(
            wh_dir, db_mp, svc_runs, lock_file, board_root,
            cache_dir=cache_dir,
            clock=lambda: datetime(2026, 12, 11, 9, 25, 25, tzinfo=SHANGHAI),
        )
    assert ArenaReader(db_mp).get_snapshot(p_day, "rb_cont_ok") is None
    assert ArenaReader(db_mp).get_snapshot(p_day, "rb_fb_bad_fp") is None


def test_issue_867_premarket_limits_pre_close_invariants(tmp_path: Path) -> None:
    """#867: Route B pre_close health checks handle suspensions, coverage, bands, and bad candidates."""
    t_day = date(2026, 12, 14)
    n = 60
    syms = [f"{i:06d}.SZ" for i in range(1, n + 1)]
    wh_dir = tmp_path / "warehouse"

    # Full-day suspension on syms[29] (null timing)
    _write_wh_year_parquet(
        wh_dir,
        "suspend_daily",
        2026,
        pl.DataFrame(
            {
                "symbol": [syms[-1]],
                "dt": [t_day],
                "suspend_type": ["S"],
                "suspend_timing": [None],
            },
            schema={
                "symbol": pl.String,
                "dt": pl.Date,
                "suspend_type": pl.String,
                "suspend_timing": pl.String,
            },
        ),
    )

    # 1. All pre_close null (exact 2026-12-14 production failure) -> must fail closed
    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame(
            {
                "symbol": syms,
                "dt": [t_day] * n,
                "pre_close": [None] * n,
                "limit_up": [11.0] * n,
                "limit_down": [9.0] * n,
            },
            schema={
                "symbol": pl.String,
                "dt": pl.Date,
                "pre_close": pl.Float64,
                "limit_up": pl.Float64,
                "limit_down": pl.Float64,
            },
        ),
    )
    with pytest.raises(ValueError, match="insufficient active pre_close coverage"):
        load_warehouse_premarket_limits(wh_dir, t_day)

    # 2. Suspended stock with pre_close=null + 1 active non-candidate with pre_close=null
    #    + 1 unlimited-band IPO (down=0.01, up=1_000_000, pre_close=25.0) -> coverage 28/29 >= 0.95 -> pass
    pre_closes: list[float | None] = [10.0] * n
    limit_ups = [11.0] * n
    limit_downs = [9.0] * n
    pre_closes[-1] = None   # full-day suspended
    pre_closes[-2] = None   # single active non-candidate null
    pre_closes[-3] = 25.0   # unlimited-band IPO
    limit_ups[-3] = 1_000_000.0
    limit_downs[-3] = 0.01
    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame({
            "symbol": syms,
            "dt": [t_day] * n,
            "pre_close": pre_closes,
            "limit_up": limit_ups,
            "limit_down": limit_downs,
        }),
    )
    lim_df = load_warehouse_premarket_limits(wh_dir, t_day)
    assert lim_df.height == n
    assert lim_df.filter(pl.col("symbol") == syms[-1])["is_suspended"].item() is True

    # Assemble 95d features: non-candidate null passes, but active candidate null must fail closed
    ctx = pl.DataFrame({
        "symbol": syms,
        "prev_is_limit_up": [i < 5 for i in range(n)],
        "prev_limit_times": [1 if i < 5 else 0 for i in range(n)],
        "l2_code": ["801010"] * n,
    })
    quotes = pl.DataFrame({
        "symbol": syms,
        "open": [25.5 if i == n - 3 else 10.2 for i in range(n)],
    })
    good_cands = pl.DataFrame({"symbol": syms[:3]})
    joined, meta = build_live_auction_95d_frame(good_cands, ctx, quotes, lim_df)
    assert joined.height == 3
    assert meta["valid_active_pre_close"] == 58
    assert meta["pre_close_coverage_ratio"] == round(58 / 59, 6)

    # 2b. Dropping active pre_close below 0.98 (57/59 = 0.9661) fails closed
    low_cov_pc = list(pre_closes)
    low_cov_pc[-4] = None
    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame({
            "symbol": syms,
            "dt": [t_day] * n,
            "pre_close": low_cov_pc,
            "limit_up": limit_ups,
            "limit_down": limit_downs,
        }),
    )
    with pytest.raises(ValueError, match="insufficient active pre_close coverage"):
        load_warehouse_premarket_limits(wh_dir, t_day)

    bad_cands = pl.DataFrame({"symbol": [syms[0], syms[-2]]})  # syms[-2] has null pre_close
    with pytest.raises(ValueError, match="active continuation candidates missing/out-of-band"):
        build_live_auction_95d_frame(bad_cands, ctx, quotes, lim_df)

    # 3. Invalid limit band (down >= up) -> fail closed immediately
    bad_band_ups = list(limit_ups)
    bad_band_ups[0] = 8.5
    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame({
            "symbol": syms,
            "dt": [t_day] * n,
            "pre_close": pre_closes,
            "limit_up": bad_band_ups,
            "limit_down": limit_downs,
        }),
    )
    with pytest.raises(ValueError, match="invalid limit band rows"):
        load_warehouse_premarket_limits(wh_dir, t_day)

    # 4. Out-of-band non-null pre_close (pre_close > limit_up) -> fail closed immediately
    oob_pre_closes = list(pre_closes)
    oob_pre_closes[0] = 12.0  # > limit_up (11.0)
    _write_wh_year_parquet(
        wh_dir,
        "price_limits_daily",
        2026,
        pl.DataFrame({
            "symbol": syms,
            "dt": [t_day] * n,
            "pre_close": oob_pre_closes,
            "limit_up": limit_ups,
            "limit_down": limit_downs,
        }),
    )
    with pytest.raises(ValueError, match="invalid non-null pre_close rows"):
        load_warehouse_premarket_limits(wh_dir, t_day)


def test_issue_874_0925_coverage_gate_uses_a_share_universe_and_fails_closed_on_bad_inputs() -> None:
    """#874: 09:25 覆盖率门禁按沪深 A 股计算（排除北交所 .BJ 与 B 股 200/201/900），同时保留全量特征、候选 100% 与格式 fail-closed。"""
    from qsys.research.limit_up_v2.arena_route_b import (
        count_a_share_auction_symbols,
        is_a_share_auction_symbol,
    )

    # 1) 精确分类验证
    for sym in ("600001.SH", "601318.SH", "603596.SH", "605001.SH", "688001.SH", "689009.SH", "000001.SZ", "002001.SZ", "003001.SZ", "300001.SZ", "301001.SZ"):
        assert is_a_share_auction_symbol(sym) is True
    for sym in ("920001.BJ", "900001.BJ", "200011.SZ", "201872.SZ", "900901.SH", "600001.sh", " 600001.SH", "BAD"):
        assert is_a_share_auction_symbol(sym) is False

    # 2) 模拟 2026-12-15 生产比例：100 只沪深 A 股（99 只有效 open -> 99.0% >= 98%），
    #    加上 8 只 .BJ + 2 只深 B (200/201) + 2 只沪 B (900) 全部无 09:25 open，
    #    使全量覆盖率仅 99/112 = 88.4% < 98%，但沪深 A 股覆盖率 99/100 = 99.0% 应正常通过！
    a_syms = [f"600{i:03d}.SH" for i in range(1, 51)] + [f"000{i:03d}.SZ" for i in range(1, 51)]
    non_a_syms = [f"920{i:03d}.BJ" for i in range(1, 9)] + ["200011.SZ", "201872.SZ", "900901.SH", "900902.SH"]
    all_syms = a_syms + non_a_syms

    ctx = pl.DataFrame({
        "symbol": all_syms,
        "prev_is_limit_up": [i < 5 for i in range(len(all_syms))],
        "prev_limit_times": [1 if i < 5 else 0 for i in range(len(all_syms))],
        "l2_code": ["801010"] * len(all_syms),
    })
    assert count_a_share_auction_symbols(ctx, label="ctx") == 100

    lim = pl.DataFrame({
        "symbol": all_syms,
        "pre_close": [10.0] * len(all_syms),
        "limit_up": [11.0] * len(all_syms),
        "limit_down": [9.0] * len(all_syms),
        "is_suspended": [False] * len(all_syms),
    })
    # 仅 1 只非候选 A 股 + 全部 12 只非 A 股缺失 09:25 open
    opens = [10.2] * len(a_syms) + [None] * len(non_a_syms)
    opens[-13] = None  # 最后一只 A 股（非候选）无 open -> 99/100 = 99%
    quotes = pl.DataFrame({"symbol": all_syms, "open": opens}, schema={"symbol": pl.String, "open": pl.Float64})
    cands = pl.DataFrame({"symbol": a_syms[:3]})

    joined, meta = build_live_auction_95d_frame(cands, ctx, quotes, lim)
    assert joined.height == 3
    assert meta["t1_universe_total"] == 112
    assert meta["t1_a_share_universe_total"] == 100
    assert meta["total_active_market"] == 100
    assert meta["valid_active_market"] == 99
    assert meta["market_coverage_ratio"] == 0.99
    assert meta["all_market_active"] == 112
    assert meta["all_market_valid_open"] == 99
    assert meta["excluded_non_a_share_active"] == 12

    # 3) 沪深 A 股自身覆盖率跌破 98%（97/100 = 97%）-> 仍必须 fail-closed 拒绝
    opens_low_a = list(opens)
    opens_low_a[-14] = None
    opens_low_a[-15] = None
    quotes_low_a = pl.DataFrame({"symbol": all_syms, "open": opens_low_a}, schema={"symbol": pl.String, "open": pl.Float64})
    with pytest.raises(ValueError, match=r"insufficient 09:25 market coverage \(A-share\)"):
        build_live_auction_95d_frame(cands, ctx, quotes_low_a, lim)

    # 4) 截断 premarket_limits_df 中 3 只 T-1 沪深 A 股 -> 必须在 A 股截断门禁 fail-closed 拒绝
    lim_trunc = lim.filter(~pl.col("symbol").is_in(a_syms[-3:]))
    with pytest.raises(ValueError, match=r"premarket_limits_df truncated vs independent T-1 market universe \(A-share\)"):
        build_live_auction_95d_frame(cands, ctx, quotes, lim_trunc)

    # 5) 纯非 A 股（无任何沪深 A 股）-> fail-closed 拒绝
    ctx_bj = ctx.filter(pl.col("symbol").is_in(non_a_syms))
    lim_bj = lim.filter(pl.col("symbol").is_in(non_a_syms))
    quotes_bj = quotes.filter(pl.col("symbol").is_in(non_a_syms))
    with pytest.raises(ValueError, match="no active A-share symbols"):
        build_live_auction_95d_frame(pl.DataFrame({"symbol": [non_a_syms[0]]}), ctx_bj, quotes_bj, lim_bj)

    # 6) 非法格式 symbol（小写/空白/null）绝不能被静默排除出 A 股分母 -> 必须 fail-closed
    bad_ctx = ctx.with_columns(
        pl.when(pl.col("symbol") == a_syms[-1]).then(pl.lit("600050.sh")).otherwise(pl.col("symbol")).alias("symbol")
    )
    with pytest.raises(ValueError, match="non-canonical symbol"):
        build_live_auction_95d_frame(cands, bad_ctx, quotes, lim)

    # 7) 即使是非 A 股候选股缺失 09:25 open，候选 100% 校验仍必须 fail-closed
    bad_bj_cand = pl.DataFrame({"symbol": [a_syms[0], non_a_syms[0]]})
    with pytest.raises(ValueError, match="active continuation candidates missing/out-of-band"):
        build_live_auction_95d_frame(bad_bj_cand, ctx, quotes, lim)
