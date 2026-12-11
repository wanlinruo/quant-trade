"""Tests for strictly date-bounded Shenwan L2/L3 theme & echelon features (#818)."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from qsys.data.storage import Warehouse
from qsys.research.limit_up_v2.auction_features import AUCTION_0925_FEATURES
from qsys.research.limit_up_v2.evaluate import (
    EvaluationConfig,
    VARIANT_LEGACY,
    VARIANT_V2_UTILITY,
    build_verdict,
    resolve_v2_feature_columns,
    run_walk_forward_ablation,
)
from qsys.research.limit_up_v2.features import FEATURE_COLUMNS
from qsys.research.limit_up_v2.models import GatePolicy
from qsys.research.limit_up_v2.theme_features import (
    LOOKBACK_CALENDAR_DAYS,
    THEME_ECHELON_FEATURES,
    THEME_ECHELON_PIT_SEMANTICS,
    _parse_security_master_list_dates,
    _validate_calendar_and_extract_sessions,
    attach_theme_echelon_features,
    compute_theme_echelon_features,
)


def _write_year_parquet(root: Path, table: str, df: pl.DataFrame) -> None:
    for year in sorted({d.year for d in df["dt"].to_list()}):
        sub = df.filter(pl.col("dt").dt.year() == year)
        out_dir = root / table / f"year={year}"
        out_dir.mkdir(parents=True, exist_ok=True)
        sub.write_parquet(out_dir / "part.parquet")


def _build_continuous_calendar_df(
    open_sessions: list[date],
    *,
    drop_dates: set[date] | None = None,
) -> pl.DataFrame:
    open_set = set(open_sessions)
    start_d = min(open_sessions) - timedelta(days=LOOKBACK_CALENDAR_DAYS)
    end_d = max(open_sessions)
    rows: list[dict] = []
    cur = start_d
    prev_open: date = start_d - timedelta(days=1)
    while cur <= end_d:
        is_op = cur in open_set
        if drop_dates is None or cur not in drop_dates:
            rows.append(
                {
                    "market": "SSE",
                    "dt": cur,
                    "is_open": is_op,
                    "pretrade_date": prev_open,
                }
            )
        if is_op:
            prev_open = cur
        cur += timedelta(days=1)
    return pl.DataFrame(
        rows,
        schema={
            "market": pl.String,
            "dt": pl.Date,
            "is_open": pl.Boolean,
            "pretrade_date": pl.Date,
        },
    )


def _write_synthetic_warehouse(
    root: Path,
    *,
    sessions: list[date],
    flags_rows: list[dict],
    daily_rows: list[dict],
    limit_list_rows: list[dict],
    membership_rows: list[dict],
    drop_cal_dates: set[date] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _write_year_parquet(
        root,
        "trading_calendar",
        _build_continuous_calendar_df(sessions, drop_dates=drop_cal_dates),
    )
    if flags_rows:
        _write_year_parquet(
            root,
            "daily_flags",
            pl.DataFrame(
                flags_rows,
                schema={
                    "dt": pl.Date,
                    "symbol": pl.String,
                    "prev_close": pl.Float64,
                    "adj_prev_close": pl.Float64,
                    "limit_up": pl.Float64,
                    "limit_down": pl.Float64,
                    "is_limit_up": pl.Boolean,
                    "is_limit_down": pl.Boolean,
                    "touched_limit_up": pl.Boolean,
                    "is_broken_board": pl.Boolean,
                    "is_first_board": pl.Boolean,
                    "limit_pct": pl.Float64,
                    "is_st": pl.Boolean,
                    "st_source": pl.String,
                },
            ),
        )
    if daily_rows:
        _write_year_parquet(
            root,
            "tushare_daily",
            pl.DataFrame(
                daily_rows,
                schema={
                    "dt": pl.Date,
                    "symbol": pl.String,
                    "open": pl.Float64,
                    "high": pl.Float64,
                    "low": pl.Float64,
                    "close": pl.Float64,
                    "pre_close": pl.Float64,
                    "volume": pl.Float64,
                    "amount": pl.Float64,
                },
            ),
        )
    if limit_list_rows:
        enriched_ll = [
            {
                "symbol": r["symbol"],
                "dt": r["dt"],
                "limit_type": r["limit_type"],
                "limit_times": r["limit_times"],
                "open_times": 0,
                "first_time": "09:35:00",
                "fd_amount": 1e7,
                "limit_amount": 1e8,
                "float_mv": 5e9,
            }
            for r in limit_list_rows
        ]
        _write_year_parquet(
            root,
            "limit_list_daily",
            pl.DataFrame(
                enriched_ll,
                schema={
                    "symbol": pl.String,
                    "dt": pl.Date,
                    "limit_type": pl.String,
                    "limit_times": pl.Int64,
                    "open_times": pl.Int64,
                    "first_time": pl.String,
                    "fd_amount": pl.Float64,
                    "limit_amount": pl.Float64,
                    "float_mv": pl.Float64,
                },
            ),
        )
    ind_dir = root / "industry_membership"
    ind_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(
        membership_rows,
        schema={
            "symbol": pl.String,
            "l1_code": pl.String,
            "l2_code": pl.String,
            "l3_code": pl.String,
            "in_date": pl.Date,
            "out_date": pl.Date,
        },
    ).write_parquet(ind_dir / "part.parquet")
    return root


def _flag_row(dt: date, sym: str, is_lu: bool, is_st: bool = False) -> dict:
    return {
        "dt": dt,
        "symbol": sym,
        "prev_close": 10.0,
        "adj_prev_close": 10.0,
        "limit_up": 11.0,
        "limit_down": 9.0,
        "is_limit_up": is_lu,
        "is_limit_down": False,
        "touched_limit_up": is_lu,
        "is_broken_board": False,
        "is_first_board": False,
        "limit_pct": 0.05 if is_st else 0.10,
        "is_st": is_st,
        "st_source": "test",
    }


def _daily_row(dt: date, sym: str, close: float, pre_close: float = 10.0) -> dict:
    return {
        "dt": dt,
        "symbol": sym,
        "open": pre_close,
        "high": max(close, pre_close),
        "low": min(close, pre_close),
        "close": close,
        "pre_close": pre_close,
        "volume": 1000.0,
        "amount": 10000.0,
    }


def test_exact_math_all_eight_features() -> None:
    # 5 consecutive open sessions (d0..d4), with a holiday gap between d2 and d3.
    sessions = [
        date(2025, 4, 28),  # d0
        date(2025, 4, 29),  # d1
        date(2025, 4, 30),  # d2
        date(2025, 5, 6),   # d3 (after Labor Day holiday)
        date(2025, 5, 7),   # d4 (target prediction_date)
    ]
    d0, d1, d2, d3, d4 = sessions

    # Sectors:
    # L2_A (has L3_A1: A1, A2; L3_A2: A3, A4)
    # L2_B (has L3_B1: B1, B2)
    # L2_C (has L3_C1: C1, C2)
    # L2_D (has L3_D1: D1)
    # L2_Z (zero limit-ups on d4: Z1)
    members = [
        ("A1", "L2_A", "L3_A1"),
        ("A2", "L2_A", "L3_A1"),
        ("A3", "L2_A", "L3_A2"),
        ("A4", "L2_A", "L3_A2"),
        ("B1", "L2_B", "L3_B1"),
        ("B2", "L2_B", "L3_B1"),
        ("C1", "L2_C", "L3_C1"),
        ("C2", "L2_C", "L3_C1"),
        ("D1", "L2_D", "L3_D1"),
        ("Z1", "L2_Z", "L3_Z1"),
    ]
    membership_df = pl.DataFrame(
        [
            {"dt": d, "symbol": sym, "l2_code": l2, "l3_code": l3}
            for d in sessions
            for sym, l2, l3 in members
        ]
    )

    # Limit-up pattern:
    # d0: none (breaks streak)
    # d1: A1 (only 1 in L2_A -> does not start streak)
    # d2: A1, A2 (L2_A=2 -> streak=1), B1 (L2_B=1) -> mkt=3
    # d3: A1, A2 (L2_A=2 -> streak=2), B1 (L2_B=1) -> mkt=3
    # d4: A1(4-board), A2(2-board), A3(1-board), A4(1-board) -> L2_A=4, echelon_depth=3, streak=3
    #     B1(2-board), B2(1-board) -> L2_B=2
    #     C1(1-board), C2(1-board) -> L2_C=2
    #     D1(1-board) -> L2_D=1
    #     Z1(not limit up) -> L2_Z=0
    # Active L2 counts on d4: [1(D), 2(B), 2(C), 4(A)] -> rank_pct: D=0.0, B=0.5, C=0.5, A=1.0, Z=0.0
    lu_by_day = {
        d0: set(),
        d1: {"A1"},
        d2: {"A1", "A2", "B1"},
        d3: {"A1", "A2", "B1"},
        d4: {"A1", "A2", "A3", "A4", "B1", "B2", "C1", "C2", "D1"},
    }
    flags_rows = []
    for d in sessions:
        for sym, _, _ in members:
            flags_rows.append({"dt": d, "symbol": sym, "is_limit_up": sym in lu_by_day[d], "is_st": False})

    # Daily returns for prior-limit-up premium (d2 uses d1 LU={A1}, d3 uses d2 LU={A1,A2,B1}, d4 uses d3 LU={A1,A2,B1}):
    # Include d0, d1 traded bars so all 5 sessions have complete daily cross-sections.
    # On d2: A1 ret = +0.06 -> L2_A prem(d2) = 0.06
    # On d3: A1 ret = +0.10, A2 suspended (no daily row!) -> L2_A prem(d3) = 0.10; B1 ret = -0.02 -> L2_B prem(d3) = -0.02
    # On d4: A1 ret = +0.02, A2 ret = +0.04 -> L2_A prem(d4) = 0.03; B1 ret = +0.04 -> L2_B prem(d4) = 0.04
    # => L2_A 3d mean = (0.06 + 0.10 + 0.03) / 3 = 0.063333...
    # => L2_B 3d mean = (-0.02 + 0.04) / 2 = 0.01 (d2 had 0 prior-LU in L2_B on a complete session -> skipped)
    daily_rows = [
        {"dt": d0, "symbol": "A1", "close": 10.0, "pre_close": 10.0},
        {"dt": d1, "symbol": "A1", "close": 11.0, "pre_close": 10.0},
        {"dt": d2, "symbol": "A1", "close": 10.6, "pre_close": 10.0},
        {"dt": d3, "symbol": "A1", "close": 11.0, "pre_close": 10.0},
        {"dt": d3, "symbol": "B1", "close": 9.8, "pre_close": 10.0},
        {"dt": d4, "symbol": "A1", "close": 10.2, "pre_close": 10.0},
        {"dt": d4, "symbol": "A2", "close": 10.4, "pre_close": 10.0},
        {"dt": d4, "symbol": "B1", "close": 10.4, "pre_close": 10.0},
    ]

    limit_list_rows = [
        {"dt": d4, "symbol": "A1", "limit_type": "U", "limit_times": 4},
        {"dt": d4, "symbol": "A2", "limit_type": "U", "limit_times": 2},
        {"dt": d4, "symbol": "A3", "limit_type": "U", "limit_times": 1},
        {"dt": d4, "symbol": "A4", "limit_type": "U", "limit_times": 1},
        {"dt": d4, "symbol": "B1", "limit_type": "U", "limit_times": 2},
        {"dt": d4, "symbol": "B2", "limit_type": "U", "limit_times": 1},
        {"dt": d4, "symbol": "C1", "limit_type": "U", "limit_times": 1},
        {"dt": d4, "symbol": "C2", "limit_type": "U", "limit_times": 1},
        {"dt": d4, "symbol": "D1", "limit_type": "U", "limit_times": 1},
    ]

    target_keys = pl.DataFrame(
        {"prediction_date": [d4] * 6, "symbol": ["A1", "A3", "B1", "C1", "D1", "Z1"]}
    )
    res = compute_theme_echelon_features(
        sessions,
        target_keys,
        flags_df=pl.DataFrame(flags_rows),
        daily_df=pl.DataFrame(daily_rows),
        limit_list_df=pl.DataFrame(limit_list_rows),
        membership_df=membership_df,
    )
    by_sym = {r["symbol"]: r for r in res.to_dicts()}

    # A1: L2_A leader, market height leader
    assert by_sym["A1"]["l2_active_streak_days"] == pytest.approx(3.0)
    # L2_A 3d sum = 2 + 2 + 4 = 8; market 3d sum = 3 + 3 + 9 = 15
    assert by_sym["A1"]["l2_limit_up_sum_3d_ratio"] == pytest.approx(8.0 / 15.0)
    assert by_sym["A1"]["l2_limit_up_count_rank_pct"] == pytest.approx(1.0)
    assert by_sym["A1"]["l2_echelon_depth"] == pytest.approx(3.0)
    assert by_sym["A1"]["l2_is_sector_leader"] == pytest.approx(1.0)
    assert by_sym["A1"]["l2_is_market_height_leader"] == pytest.approx(1.0)
    assert by_sym["A1"]["l2_prior_premium_3d_mean"] == pytest.approx((0.06 + 0.10 + 0.03) / 3.0)
    # L3_A1 has A1, A2 (2) / L2_A (4) = 0.5
    assert by_sym["A1"]["l3_limit_up_share_in_l2"] == pytest.approx(0.5)

    # A3: follower in L2_A
    assert by_sym["A3"]["l2_is_sector_leader"] == pytest.approx(0.0)
    assert by_sym["A3"]["l2_is_market_height_leader"] == pytest.approx(1.0)
    assert by_sym["A3"]["l3_limit_up_share_in_l2"] == pytest.approx(0.5)

    # B1 & C1: tied rank_pct == 0.5
    assert by_sym["B1"]["l2_limit_up_count_rank_pct"] == pytest.approx(0.5)
    assert by_sym["C1"]["l2_limit_up_count_rank_pct"] == pytest.approx(0.5)
    assert by_sym["B1"]["l2_is_sector_leader"] == pytest.approx(1.0)
    assert by_sym["B1"]["l2_is_market_height_leader"] == pytest.approx(0.0)
    assert by_sym["B1"]["l2_prior_premium_3d_mean"] == pytest.approx(0.01)

    # D1: lowest active L2 (rank_pct=0.0), only 1 limit-up so not sector leader
    assert by_sym["D1"]["l2_limit_up_count_rank_pct"] == pytest.approx(0.0)
    assert by_sym["D1"]["l2_is_sector_leader"] == pytest.approx(0.0)
    assert by_sym["D1"]["l2_echelon_depth"] == pytest.approx(1.0)

    # Z1: zero limit-ups on complete session
    assert by_sym["Z1"]["l2_active_streak_days"] == pytest.approx(0.0)
    assert by_sym["Z1"]["l2_limit_up_count_rank_pct"] == pytest.approx(0.0)
    assert by_sym["Z1"]["l2_echelon_depth"] == pytest.approx(0.0)
    assert by_sym["Z1"]["l3_limit_up_share_in_l2"] is None


def test_ambiguous_membership_excluded_before_aggregation(tmp_path: Path) -> None:
    d0, d1, d2 = date(2025, 6, 3), date(2025, 6, 4), date(2025, 6, 5)
    sessions = [d0, d1, d2]

    # Stock A has overlapping old L2_OLD (out_date=d2) and new L2_NEW (in_date=d2) on d2!
    # Stock B is uniquely in L2_OLD; Stock C is uniquely in L2_NEW.
    membership_rows = [
        {"symbol": "A", "l1_code": "L1", "l2_code": "L2_OLD", "l3_code": "L3_O", "in_date": d0, "out_date": d2},
        {"symbol": "A", "l1_code": "L1", "l2_code": "L2_NEW", "l3_code": "L3_N", "in_date": d2, "out_date": None},
        {"symbol": "B", "l1_code": "L1", "l2_code": "L2_OLD", "l3_code": "L3_O", "in_date": d0, "out_date": None},
        {"symbol": "C", "l1_code": "L1", "l2_code": "L2_NEW", "l3_code": "L3_N", "in_date": d0, "out_date": None},
    ]
    flags_rows = [
        _flag_row(d, s, True) for d in sessions for s in ("A", "B", "C")
    ]
    daily_rows = [
        _daily_row(d, s, 11.0, 10.0) for d in sessions for s in ("A", "B", "C")
    ]
    limit_list_rows = [
        {"dt": d2, "symbol": s, "limit_type": "U", "limit_times": 2} for s in ("A", "B", "C")
    ]
    wh = _write_synthetic_warehouse(
        tmp_path / "wh",
        sessions=sessions,
        flags_rows=flags_rows,
        daily_rows=daily_rows,
        limit_list_rows=limit_list_rows,
        membership_rows=membership_rows,
    )
    ds = pl.DataFrame(
        {"prediction_date": [d2, d2, d2], "target_session": [date(2025, 6, 6)] * 3, "symbol": ["A", "B", "C"]}
    )
    out = attach_theme_echelon_features(wh, ds)
    by_sym = {r["symbol"]: r for r in out.to_dicts()}

    # A is ambiguous on d2 -> all 8 features must be None.
    for col in THEME_ECHELON_FEATURES:
        assert by_sym["A"][col] is None

    # B is in L2_OLD: on d2, A must NOT contribute to L2_OLD, so L2_OLD has count=1 on d2 -> streak=0.0, not leader!
    assert by_sym["B"]["l2_active_streak_days"] == pytest.approx(0.0)
    assert by_sym["B"]["l2_is_sector_leader"] == pytest.approx(0.0)
    # Market 3d sum includes A (3+3+3=9); L2_OLD 3d sum = 2(d0)+2(d1)+1(d2) = 5 -> 5/9
    assert by_sym["B"]["l2_limit_up_sum_3d_ratio"] == pytest.approx(5.0 / 9.0)

    # C is in L2_NEW: on d2, A must NOT contribute to L2_NEW, so L2_NEW has count=1 -> 3/9
    assert by_sym["C"]["l2_limit_up_sum_3d_ratio"] == pytest.approx(3.0 / 9.0)


def test_missing_open_session_propagates_null_fail_closed() -> None:
    d0, d1, d2 = date(2025, 6, 8), date(2025, 6, 9), date(2025, 6, 10)
    sessions = [d0, d1, d2]
    # d1 is an open session in trading_calendar, but completely missing from flags_df!
    flags_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "is_limit_up": True, "is_st": False},
            {"dt": d0, "symbol": "B", "is_limit_up": True, "is_st": False},
            {"dt": d2, "symbol": "A", "is_limit_up": True, "is_st": False},
            {"dt": d2, "symbol": "B", "is_limit_up": True, "is_st": False},
        ]
    )
    daily_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "close": 11.0, "pre_close": 10.0},
            {"dt": d2, "symbol": "A", "close": 11.0, "pre_close": 10.0},
        ]
    )
    limit_list_df = pl.DataFrame(
        [
            {"dt": d2, "symbol": "A", "limit_type": "U", "limit_times": 2},
            {"dt": d2, "symbol": "B", "limit_type": "U", "limit_times": 1},
        ]
    )
    membership_df = pl.DataFrame(
        [
            {"dt": d, "symbol": s, "l2_code": "L2_A", "l3_code": "L3_A"}
            for d in sessions
            for s in ("A", "B")
        ]
    )
    res = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d2], "symbol": ["A"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=limit_list_df,
        membership_df=membership_df,
    ).to_dicts()[0]

    # Streak, 3d ratio, and 3d prior premium MUST propagate None because d1 is missing!
    assert res["l2_active_streak_days"] is None
    assert res["l2_limit_up_sum_3d_ratio"] is None
    assert res["l2_prior_premium_3d_mean"] is None
    # Same-day d2 cross-section is complete, so d2-only features are still valid:
    assert res["l2_echelon_depth"] == pytest.approx(2.0)
    assert res["l2_is_sector_leader"] == pytest.approx(1.0)


def test_single_ipo_null_limit_up_row_does_not_invalidate_session() -> None:
    d0, d1, d2 = date(2025, 6, 8), date(2025, 6, 9), date(2025, 6, 10)
    sessions = [d0, d1, d2]
    # On d1, 688999.SH has confirmed no-price-limit (is_limit_up=None, limit_up=None, limit_pct=None).
    flags_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "000001.SZ", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d0, "symbol": "000002.SZ", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d1, "symbol": "000001.SZ", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d1, "symbol": "000002.SZ", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d1, "symbol": "688999.SH", "is_limit_up": None, "is_st": False, "limit_up": None, "limit_pct": None},
            {"dt": d2, "symbol": "000001.SZ", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d2, "symbol": "000002.SZ", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
        ],
        schema={
            "dt": pl.Date,
            "symbol": pl.String,
            "is_limit_up": pl.Boolean,
            "is_st": pl.Boolean,
            "limit_up": pl.Float64,
            "limit_pct": pl.Float64,
        },
    )
    daily_df = pl.DataFrame(
        [{"dt": d, "symbol": s, "close": 11.0, "pre_close": 10.0} for d in sessions for s in ("000001.SZ", "000002.SZ")]
    )
    limit_list_df = pl.DataFrame(
        [
            {"dt": d2, "symbol": "000001.SZ", "limit_type": "U", "limit_times": 2},
            {"dt": d2, "symbol": "000002.SZ", "limit_type": "U", "limit_times": 1},
        ]
    )
    membership_df = pl.DataFrame(
        [
            {"dt": d, "symbol": s, "l2_code": "L2_A", "l3_code": "L3_A"}
            for d in sessions
            for s in ("000001.SZ", "000002.SZ")
        ]
    )
    res = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d2], "symbol": ["000001.SZ"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=limit_list_df,
        membership_df=membership_df,
        list_dates={"688999.SH": d1},
    ).to_dicts()[0]
    assert res["l2_limit_up_sum_3d_ratio"] == pytest.approx(1.0)
    assert res["l2_echelon_depth"] == pytest.approx(2.0)

    # Negative H2 counterexample: ordinary seasoned stock (listed 2020) with all-None limit columns
    # is NOT an IPO exemption and MUST invalidate d1 fail-closed!
    res_seasoned = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d2], "symbol": ["000001.SZ"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=limit_list_df,
        membership_df=membership_df,
        list_dates={"688999.SH": date(2020, 1, 2)},
    ).to_dicts()[0]
    assert res_seasoned["l2_limit_up_sum_3d_ratio"] is None

    # H2-a: BSE (.BJ) stock only has no price limits on day 1; day 2 (d1 when listed on d0) MUST fail closed!
    flags_bj = flags_df.with_columns(
        pl.when(pl.col("symbol") == "688999.SH").then(pl.lit("920001.BJ")).otherwise(pl.col("symbol")).alias("symbol")
    )
    res_bj_day2 = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d2], "symbol": ["000001.SZ"]}),
        flags_df=flags_bj,
        daily_df=daily_df,
        limit_list_df=limit_list_df,
        membership_df=membership_df,
        list_dates={"920001.BJ": d0},
    ).to_dicts()[0]
    assert res_bj_day2["l2_limit_up_sum_3d_ratio"] is None

    # H2-a: whitespace or non-ASCII (full-width digit) symbol codes MUST NOT be exempted!
    for bad_sym in (" 920001.BJ", "９２０００１.BJ"):
        flags_bad = flags_df.with_columns(
            pl.when(pl.col("symbol") == "688999.SH").then(pl.lit(bad_sym)).otherwise(pl.col("symbol")).alias("symbol")
        )
        res_bad = compute_theme_echelon_features(
            sessions,
            pl.DataFrame({"prediction_date": [d2], "symbol": ["000001.SZ"]}),
            flags_df=flags_bad,
            daily_df=daily_df,
            limit_list_df=limit_list_df,
            membership_df=membership_df,
            list_dates={bad_sym: d1},
        ).to_dicts()[0]
        assert res_bad["l2_limit_up_sum_3d_ratio"] is None

    # H2-b: duplicate conflicting list_date in security_master excludes the symbol fail-closed;
    # non-Date list_date dtype raises ValueError.
    sm_conflict = pl.DataFrame(
        {"symbol": ["688999.SH", "688999.SH", "000001.SZ"], "list_date": [d1, d0, d0]},
        schema={"symbol": pl.String, "list_date": pl.Date},
    )
    parsed = _parse_security_master_list_dates(sm_conflict)
    assert "688999.SH" not in parsed
    assert parsed["000001.SZ"] == d0

    sm_bad_dtype = pl.DataFrame({"symbol": ["688999.SH"], "list_date": ["2025-06-09"]})
    with pytest.raises(ValueError, match="dtype Date"):
        _parse_security_master_list_dates(sm_bad_dtype)


def test_st_excluded_from_height_ladder_and_conflict_fails_closed() -> None:
    d0 = date(2025, 7, 1)
    sessions = [d0]
    membership_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "l2_code": "L2_A", "l3_code": "L3_A"},
            {"dt": d0, "symbol": "B", "l2_code": "L2_A", "l3_code": "L3_A"},
            {"dt": d0, "symbol": "ST1", "l2_code": "L2_A", "l3_code": "L3_A"},
        ]
    )
    flags_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "is_limit_up": True, "is_st": False},
            {"dt": d0, "symbol": "B", "is_limit_up": True, "is_st": False},
            # ST stock has is_limit_up=True but no limit_list_daily row (structural warehouse boundary)
            {"dt": d0, "symbol": "ST1", "is_limit_up": True, "is_st": True},
        ]
    )
    daily_df = pl.DataFrame(
        [{"dt": d0, "symbol": s, "close": 11.0, "pre_close": 10.0} for s in ("A", "B", "ST1")]
    )
    # Case 1: clean non-ST heights -> ST1 does NOT poison L2_A or market height!
    ll_clean = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "limit_type": "U", "limit_times": 3},
            {"dt": d0, "symbol": "B", "limit_type": "U", "limit_times": 1},
        ]
    )
    res_clean = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d0, d0], "symbol": ["A", "ST1"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=ll_clean,
        membership_df=membership_df,
    ).to_dicts()
    assert res_clean[0]["l2_echelon_depth"] == pytest.approx(2.0)
    assert res_clean[0]["l2_is_sector_leader"] == pytest.approx(1.0)
    assert res_clean[0]["l2_is_market_height_leader"] == pytest.approx(1.0)
    assert res_clean[1]["l2_is_sector_leader"] == pytest.approx(0.0)

    # Case 2: conflicting U rows for non-ST stock A -> height features fail closed to None!
    ll_conflict = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "limit_type": "U", "limit_times": 3},
            {"dt": d0, "symbol": "A", "limit_type": "U", "limit_times": 4},
            {"dt": d0, "symbol": "B", "limit_type": "U", "limit_times": 1},
        ]
    )
    res_conflict = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d0], "symbol": ["A"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=ll_conflict,
        membership_df=membership_df,
    ).to_dicts()[0]
    assert res_conflict["l2_echelon_depth"] is None
    assert res_conflict["l2_is_sector_leader"] is None
    assert res_conflict["l2_is_market_height_leader"] is None


def test_future_day_mutation_invariance_and_row_order(tmp_path: Path) -> None:
    d0, d1, d2, d3 = date(2025, 8, 4), date(2025, 8, 5), date(2025, 8, 6), date(2025, 8, 7)
    sessions = [d0, d1, d2, d3]
    base_members = [
        {"symbol": "S1", "l1_code": "L1", "l2_code": "L2_1", "l3_code": "L3_1", "in_date": d0, "out_date": None},
        {"symbol": "S2", "l1_code": "L1", "l2_code": "L2_1", "l3_code": "L3_1", "in_date": d0, "out_date": None},
    ]
    base_flags = [_flag_row(d, s, True) for d in sessions for s in ("S1", "S2")]
    base_daily = [_daily_row(d, s, 10.5, 10.0) for d in sessions for s in ("S1", "S2")]
    base_ll = [
        {"dt": d, "symbol": "S1", "limit_type": "U", "limit_times": 2} for d in sessions
    ] + [
        {"dt": d, "symbol": "S2", "limit_type": "U", "limit_times": 1} for d in sessions
    ]

    wh1 = _write_synthetic_warehouse(
        tmp_path / "wh1",
        sessions=sessions,
        flags_rows=base_flags,
        daily_rows=base_daily,
        limit_list_rows=base_ll,
        membership_rows=base_members,
    )
    # Mutate d3 (T+1) heavily: flip flags, prices, heights, and add future industry membership on d3.
    mut_flags = [_flag_row(d, s, False if d == d3 else True) for d in sessions for s in ("S1", "S2")]
    mut_daily = [_daily_row(d, s, 9.0 if d == d3 else 10.5, 10.0) for d in sessions for s in ("S1", "S2")]
    mut_ll = [r for r in base_ll if r["dt"] != d3] + [
        {"dt": d3, "symbol": "S2", "limit_type": "U", "limit_times": 9}
    ]
    mut_members = [
        {"symbol": "S1", "l1_code": "L1", "l2_code": "L2_1", "l3_code": "L3_1", "in_date": d0, "out_date": d2},
        {"symbol": "S1", "l1_code": "L1", "l2_code": "L2_9", "l3_code": "L3_9", "in_date": d3, "out_date": None},
        {"symbol": "S2", "l1_code": "L1", "l2_code": "L2_1", "l3_code": "L3_1", "in_date": d0, "out_date": None},
    ]
    wh2 = _write_synthetic_warehouse(
        tmp_path / "wh2",
        sessions=sessions,
        flags_rows=mut_flags,
        daily_rows=mut_daily,
        limit_list_rows=mut_ll,
        membership_rows=mut_members,
    )

    # Deliberately unsorted row order to verify exact row-order preservation.
    ds = pl.DataFrame(
        {
            "prediction_date": [d2, d2],
            "target_session": [d3, d3],
            "symbol": ["S2", "S1"],
            "marker": [200, 100],
        }
    )
    out1 = attach_theme_echelon_features(wh1, ds)
    out2 = attach_theme_echelon_features(wh2, ds)

    assert out1["symbol"].to_list() == ["S2", "S1"]
    assert out1["marker"].to_list() == [200, 100]
    assert out1.equals(out2)


def test_streak_cap_at_ten_days() -> None:
    base_day = date(2025, 3, 3)
    sessions = [base_day + timedelta(days=i) for i in range(13)]
    flags_df = pl.DataFrame(
        [{"dt": d, "symbol": s, "is_limit_up": True, "is_st": False} for d in sessions for s in ("A", "B")]
    )
    daily_df = pl.DataFrame(
        [{"dt": d, "symbol": s, "close": 11.0, "pre_close": 10.0} for d in sessions for s in ("A", "B")]
    )
    ll_df = pl.DataFrame(
        [{"dt": sessions[-1], "symbol": s, "limit_type": "U", "limit_times": 1} for s in ("A", "B")]
    )
    mem_df = pl.DataFrame(
        [{"dt": d, "symbol": s, "l2_code": "L2_A", "l3_code": "L3_A"} for d in sessions for s in ("A", "B")]
    )
    res = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [sessions[-1]], "symbol": ["A"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=ll_df,
        membership_df=mem_df,
    ).to_dicts()[0]
    assert res["l2_active_streak_days"] == pytest.approx(10.0)


def test_resolve_v2_feature_columns_all_four_combinations_and_fail_closed() -> None:
    c80 = resolve_v2_feature_columns(EvaluationConfig())
    c87 = resolve_v2_feature_columns(EvaluationConfig(include_auction_0925=True))
    c88 = resolve_v2_feature_columns(EvaluationConfig(include_theme_echelon=True))
    c95 = resolve_v2_feature_columns(
        EvaluationConfig(include_auction_0925=True, include_theme_echelon=True)
    )
    assert c80 == FEATURE_COLUMNS
    assert c87 == FEATURE_COLUMNS + AUCTION_0925_FEATURES
    assert c88 == FEATURE_COLUMNS + THEME_ECHELON_FEATURES
    assert c95 == FEATURE_COLUMNS + AUCTION_0925_FEATURES + THEME_ECHELON_FEATURES
    assert len(set(c95)) == len(c95)

    # Missing columns must fail closed
    empty_ds = pl.DataFrame({"prediction_date": [date(2025, 1, 2)], "split": ["VALID"]})
    with pytest.raises(ValueError, match="missing theme echelon feature columns"):
        run_walk_forward_ablation(empty_ds, EvaluationConfig(include_theme_echelon=True))

    # All-null theme columns must fail closed
    all_null_ds = empty_ds.with_columns(
        [pl.lit(None, dtype=pl.Float64).alias(c) for c in THEME_ECHELON_FEATURES]
    )
    with pytest.raises(ValueError, match="100% null"):
        run_walk_forward_ablation(all_null_ds, EvaluationConfig(include_theme_echelon=True))

    # Infinite values must fail closed
    inf_ds = empty_ds.with_columns(
        [
            pl.lit(float("inf") if i == 0 else 1.0, dtype=pl.Float64).alias(c)
            for i, c in enumerate(THEME_ECHELON_FEATURES)
        ]
    )
    with pytest.raises(ValueError, match="infinite"):
        run_walk_forward_ablation(inf_ds, EvaluationConfig(include_theme_echelon=True))

    # M2: All-NaN theme columns must fail closed
    nan_ds = empty_ds.with_columns(
        [pl.lit(float("nan"), dtype=pl.Float64).alias(c) for c in THEME_ECHELON_FEATURES]
    )
    with pytest.raises(ValueError, match="100% null/NaN"):
        run_walk_forward_ablation(nan_ds, EvaluationConfig(include_theme_echelon=True))

    # M2: Float32 overflow must fail closed
    ovf_ds = empty_ds.with_columns(
        [
            pl.lit(1e40 if i == 0 else 1.0, dtype=pl.Float64).alias(c)
            for i, c in enumerate(THEME_ECHELON_FEATURES)
        ]
    )
    with pytest.raises(ValueError, match="float32"):
        run_walk_forward_ablation(ovf_ds, EvaluationConfig(include_theme_echelon=True))


def test_h1_calendar_gap_fails_closed(tmp_path: Path) -> None:
    d0, d1, d2 = date(2025, 6, 3), date(2025, 6, 4), date(2025, 6, 5)
    sessions = [d0, d1, d2]
    wh = _write_synthetic_warehouse(
        tmp_path / "wh_gap",
        sessions=sessions,
        flags_rows=[_flag_row(d, "A", True) for d in sessions],
        daily_rows=[_daily_row(d, "A", 11.0, 10.0) for d in sessions],
        limit_list_rows=[{"dt": d2, "symbol": "A", "limit_type": "U", "limit_times": 2}],
        membership_rows=[
            {"symbol": "A", "l1_code": "L1", "l2_code": "L2_A", "l3_code": "L3_A", "in_date": d0, "out_date": None}
        ],
        drop_cal_dates={d1},
    )
    ds = pl.DataFrame({"prediction_date": [d2], "symbol": ["A"]})
    with pytest.raises(ValueError, match="natural-date gap"):
        attach_theme_echelon_features(wh, ds)


def test_h2_partial_flags_and_unexplained_null_fail_closed() -> None:
    d0, d1, d2 = date(2025, 6, 8), date(2025, 6, 9), date(2025, 6, 10)
    sessions = [d0, d1, d2]
    # Unexplained is_limit_up=None WITH finite positive limit_up price on d1 invalidates d1.
    flags_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d1, "symbol": "A", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d1, "symbol": "B", "is_limit_up": None, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
            {"dt": d2, "symbol": "A", "is_limit_up": True, "is_st": False, "limit_up": 11.0, "limit_pct": 0.10},
        ],
        schema={
            "dt": pl.Date,
            "symbol": pl.String,
            "is_limit_up": pl.Boolean,
            "is_st": pl.Boolean,
            "limit_up": pl.Float64,
            "limit_pct": pl.Float64,
        },
    )
    daily_df = pl.DataFrame(
        [{"dt": d, "symbol": s, "close": 11.0, "pre_close": 10.0} for d in sessions for s in ("A", "B") if not (d != d1 and s == "B")]
    )
    ll_df = pl.DataFrame([{"dt": d2, "symbol": "A", "limit_type": "U", "limit_times": 2}])
    mem_df = pl.DataFrame(
        [{"dt": d, "symbol": s, "l2_code": "L2_A", "l3_code": "L3_A"} for d in sessions for s in ("A", "B")]
    )
    res = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d2], "symbol": ["A"]}),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=ll_df,
        membership_df=mem_df,
    ).to_dicts()[0]
    assert res["l2_limit_up_sum_3d_ratio"] is None


def test_h3_ex_dividend_pre_close_used_not_raw_prev_close(tmp_path: Path) -> None:
    d0, d1, d2, d3 = date(2025, 6, 3), date(2025, 6, 4), date(2025, 6, 5), date(2025, 6, 6)
    sessions = [d0, d1, d2, d3]
    # On d3, stock A went ex-dividend: prev raw close in daily_flags=20.0,
    # exchange ex-div pre_close in tushare_daily=10.0, close=11.0 => true day_ret = +10% (NOT -45%!).
    flags_rows = []
    for d in sessions:
        row = _flag_row(d, "A", True)
        if d == d3:
            row["prev_close"] = 20.0  # raw previous close before 2-for-1 split
        flags_rows.append(row)
    daily_rows = [
        _daily_row(d0, "A", 11.0, 10.0),
        _daily_row(d1, "A", 11.0, 10.0),  # +10%
        _daily_row(d2, "A", 11.0, 10.0),  # +10%
        _daily_row(d3, "A", 11.0, 10.0),  # ex-div pre_close=10.0 -> +10%
    ]
    ll_rows = [{"dt": d3, "symbol": "A", "limit_type": "U", "limit_times": 2}]
    mem_rows = [
        {"symbol": "A", "l1_code": "L1", "l2_code": "L2_A", "l3_code": "L3_A", "in_date": d0, "out_date": None}
    ]
    wh = _write_synthetic_warehouse(
        tmp_path / "wh_exdiv",
        sessions=sessions,
        flags_rows=flags_rows,
        daily_rows=daily_rows,
        limit_list_rows=ll_rows,
        membership_rows=mem_rows,
    )
    out = attach_theme_echelon_features(wh, pl.DataFrame({"prediction_date": [d3], "symbol": ["A"]}))
    assert out["l2_prior_premium_3d_mean"][0] == pytest.approx(0.10)


def test_h4_unknown_st_and_uz_conflict_and_m3_non_st_leader_threshold() -> None:
    d0 = date(2025, 7, 1)
    sessions = [d0]
    daily_df = pl.DataFrame(
        [{"dt": d0, "symbol": s, "close": 11.0, "pre_close": 10.0} for s in ("A", "B")]
    )
    mem_df = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "l2_code": "L2_A", "l3_code": "L3_A"},
            {"dt": d0, "symbol": "B", "l2_code": "L2_A", "l3_code": "L3_A"},
        ]
    )

    # H4a: unknown is_st=None must fail closed on height features
    flags_unk_st = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "is_limit_up": True, "is_st": None},
            {"dt": d0, "symbol": "B", "is_limit_up": True, "is_st": False},
        ],
        schema={"dt": pl.Date, "symbol": pl.String, "is_limit_up": pl.Boolean, "is_st": pl.Boolean},
    )
    ll_ok = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "limit_type": "U", "limit_times": 3},
            {"dt": d0, "symbol": "B", "limit_type": "U", "limit_times": 1},
        ]
    )
    res_unk = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d0], "symbol": ["A"]}),
        flags_df=flags_unk_st,
        daily_df=daily_df,
        limit_list_df=ll_ok,
        membership_df=mem_df,
    ).to_dicts()[0]
    assert res_unk["l2_is_sector_leader"] is None
    assert res_unk["l2_echelon_depth"] is None
    assert res_unk["l2_is_market_height_leader"] is None

    # H4b: U + Z conflict for same (dt, symbol) must fail closed
    flags_ok = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "is_limit_up": True, "is_st": False},
            {"dt": d0, "symbol": "B", "is_limit_up": True, "is_st": False},
        ]
    )
    ll_uz = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "limit_type": "U", "limit_times": 4},
            {"dt": d0, "symbol": "A", "limit_type": "Z", "limit_times": 0},
            {"dt": d0, "symbol": "B", "limit_type": "U", "limit_times": 1},
        ]
    )
    res_uz = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d0], "symbol": ["A"]}),
        flags_df=flags_ok,
        daily_df=daily_df,
        limit_list_df=ll_uz,
        membership_df=mem_df,
    ).to_dicts()[0]
    assert res_uz["l2_echelon_depth"] is None
    assert res_uz["l2_is_sector_leader"] is None

    # M3: 1 non-ST + 1 ST limit-up does NOT satisfy non-ST competitor count >= 2
    flags_1nonst_1st = pl.DataFrame(
        [
            {"dt": d0, "symbol": "A", "is_limit_up": True, "is_st": False},
            {"dt": d0, "symbol": "B", "is_limit_up": True, "is_st": True},
        ]
    )
    ll_a_only = pl.DataFrame([{"dt": d0, "symbol": "A", "limit_type": "U", "limit_times": 3}])
    res_m3 = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d0], "symbol": ["A"]}),
        flags_df=flags_1nonst_1st,
        daily_df=daily_df,
        limit_list_df=ll_a_only,
        membership_df=mem_df,
    ).to_dicts()[0]
    assert res_m3["l2_is_sector_leader"] == pytest.approx(0.0)


def test_h5_build_verdict_blocks_arena_when_theme_echelon_enabled() -> None:
    def _row(variant: str, split: str, ret: float, sharpe: float) -> dict:
        return {
            "variant": variant,
            "split": split,
            "slot_accepted_trades": 50,
            "cum_return": ret,
            "daily_return_ci95_low": 0.001,
            "max_drawdown": 0.05,
            "month_win_rate": 0.80,
            "top5_profit_share": 0.25,
            "annualised_sharpe": sharpe,
        }

    summary = pl.DataFrame(
        [
            _row(VARIANT_V2_UTILITY, "OBS", 0.20, 2.0),
            _row(VARIANT_LEGACY, "OBS", 0.05, 0.5),
            _row(VARIANT_V2_UTILITY, "TEST", 0.25, 2.5),
            _row(VARIANT_LEGACY, "TEST", 0.05, 0.5),
        ]
    )
    pol = GatePolicy(fallback_used=False)
    v_base = build_verdict(summary, pol, EvaluationConfig(include_theme_echelon=False))
    v_theme = build_verdict(summary, pol, EvaluationConfig(include_theme_echelon=True))
    assert v_base["ready_for_phase3_arena"] is True
    assert v_theme["research_metrics_passed"] is True
    assert v_theme["offline_research_only"] is True
    assert v_theme["ready_for_phase3_arena"] is False
    assert v_theme["arena_block_reason"] == "offline_research_only_theme_echelon"


def test_l1_empty_zero_column_dataframe_stays_empty(tmp_path: Path) -> None:
    out = attach_theme_echelon_features(tmp_path, pl.DataFrame())
    assert out.height == 0
    assert tuple(out.columns) == THEME_ECHELON_FEATURES

    # L1: 0-row DataFrame with wrong prediction_date dtype must still fail closed.
    bad_empty = pl.DataFrame(schema={"prediction_date": pl.String, "symbol": pl.String})
    with pytest.raises(ValueError, match="dtype Date"):
        attach_theme_echelon_features(tmp_path, bad_empty)


def test_r2_hardened_invariants_h1_h2_h3_h4_h5() -> None:
    d0, d1, d2 = date(2025, 6, 3), date(2025, 6, 4), date(2025, 6, 5)
    sessions = [d0, d1, d2]

    # H1: left-truncated calendar or non-Boolean is_open must fail closed
    cal_trunc = pl.DataFrame(
        {
            "dt": [d1, d2],
            "is_open": [True, True],
            "pretrade_date": [d0, d1],
        },
        schema={"dt": pl.Date, "is_open": pl.Boolean, "pretrade_date": pl.Date},
    )
    with pytest.raises(ValueError, match="does not cover"):
        _validate_calendar_and_extract_sessions(cal_trunc, [d2], expected_start=d0, expected_end=d2)

    cal_bad_type = pl.DataFrame(
        {"dt": [d0, d1, d2], "is_open": ["1", "0", "1"], "pretrade_date": [date(2025, 6, 2), d0, d1]},
        schema={"dt": pl.Date, "is_open": pl.String, "pretrade_date": pl.Date},
    )
    with pytest.raises(ValueError, match="Boolean"):
        _validate_calendar_and_extract_sessions(cal_bad_type, [d2], expected_start=d0, expected_end=d2)

    # H2: empty daily_df must NOT certify flags sessions as complete
    flags_ok = pl.DataFrame(
        [{"dt": d, "symbol": s, "is_limit_up": True, "is_st": False} for d in sessions for s in ("A", "B")]
    )
    ll_ok = pl.DataFrame(
        [{"dt": d2, "symbol": "A", "limit_type": "U", "limit_times": 2}, {"dt": d2, "symbol": "B", "limit_type": "U", "limit_times": 1}]
    )
    mem_ok = pl.DataFrame(
        [{"dt": d, "symbol": s, "l2_code": "L2_A", "l3_code": "L3_A"} for d in sessions for s in ("A", "B")]
    )
    res_empty_daily = compute_theme_echelon_features(
        sessions,
        pl.DataFrame({"prediction_date": [d2], "symbol": ["A"]}),
        flags_df=flags_ok,
        daily_df=pl.DataFrame(schema={"dt": pl.Date, "symbol": pl.String, "close": pl.Float64, "pre_close": pl.Float64}),
        limit_list_df=ll_ok,
        membership_df=mem_ok,
    ).to_dicts()[0]
    assert res_empty_daily["l2_limit_up_sum_3d_ratio"] is None
    assert res_empty_daily["l2_echelon_depth"] is None

    # H3: invalid pre_close on a prior-limit-up stock must fail closed for its L2 prior premium (4 sessions + control)
    d3 = date(2025, 6, 6)
    s4 = [d0, d1, d2, d3]
    flags_4 = pl.DataFrame(
        [{"dt": d, "symbol": s, "is_limit_up": True, "is_st": False} for d in s4 for s in ("A", "B")]
    )
    ll_4 = pl.DataFrame(
        [{"dt": d3, "symbol": "A", "limit_type": "U", "limit_times": 2}, {"dt": d3, "symbol": "B", "limit_type": "U", "limit_times": 1}]
    )
    mem_4 = pl.DataFrame(
        [{"dt": d, "symbol": s, "l2_code": "L2_A", "l3_code": "L3_A"} for d in s4 for s in ("A", "B")]
    )
    daily_good_4 = pl.DataFrame(
        [{"dt": d, "symbol": s, "close": 11.0, "pre_close": 10.0} for d in s4 for s in ("A", "B")],
        schema={"dt": pl.Date, "symbol": pl.String, "close": pl.Float64, "pre_close": pl.Float64},
    )
    res_good_pc = compute_theme_echelon_features(
        s4,
        pl.DataFrame({"prediction_date": [d3], "symbol": ["A"]}),
        flags_df=flags_4,
        daily_df=daily_good_4,
        limit_list_df=ll_4,
        membership_df=mem_4,
    ).to_dicts()[0]
    assert res_good_pc["l2_prior_premium_3d_mean"] == pytest.approx(0.10)

    daily_bad_pc = pl.DataFrame(
        [
            {"dt": d, "symbol": s, "close": 11.0, "pre_close": None if (d == d3 and s == "B") else 10.0}
            for d in s4
            for s in ("A", "B")
        ],
        schema={"dt": pl.Date, "symbol": pl.String, "close": pl.Float64, "pre_close": pl.Float64},
    )
    res_bad_pc = compute_theme_echelon_features(
        s4,
        pl.DataFrame({"prediction_date": [d3], "symbol": ["A"]}),
        flags_df=flags_4,
        daily_df=daily_bad_pc,
        limit_list_df=ll_4,
        membership_df=mem_4,
    ).to_dicts()[0]
    assert res_bad_pc["l2_prior_premium_3d_mean"] is None

    # H4: U+Z conflict on a stock whose flags.is_limit_up is False AND spans TWO L2 sectors
    # must fail closed on height for BOTH affected L2 sectors!
    flags_multi = pl.DataFrame(
        [
            {"dt": d2, "symbol": "A", "is_limit_up": True, "is_st": False},
            {"dt": d2, "symbol": "C", "is_limit_up": True, "is_st": False},
            {"dt": d2, "symbol": "B", "is_limit_up": False, "is_st": False},
        ]
    )
    daily_multi = pl.DataFrame(
        [{"dt": d2, "symbol": s, "close": 11.0, "pre_close": 10.0} for s in ("A", "B", "C")]
    )
    ll_uz_on_b = pl.DataFrame(
        [
            {"dt": d2, "symbol": "A", "limit_type": "U", "limit_times": 3},
            {"dt": d2, "symbol": "C", "limit_type": "U", "limit_times": 2},
            {"dt": d2, "symbol": "B", "limit_type": "U", "limit_times": 4},
            {"dt": d2, "symbol": "B", "limit_type": "Z", "limit_times": 0},
        ]
    )
    mem_multi = pl.DataFrame(
        [
            {"dt": d2, "symbol": "A", "l2_code": "L2_OLD", "l3_code": "L3_O"},
            {"dt": d2, "symbol": "C", "l2_code": "L2_NEW", "l3_code": "L3_N"},
            {"dt": d2, "symbol": "B", "l2_code": "L2_OLD", "l3_code": "L3_O"},
            {"dt": d2, "symbol": "B", "l2_code": "L2_NEW", "l3_code": "L3_N"},
        ]
    )
    res_h4 = compute_theme_echelon_features(
        [d2],
        pl.DataFrame({"prediction_date": [d2, d2], "symbol": ["A", "C"]}),
        flags_df=flags_multi,
        daily_df=daily_multi,
        limit_list_df=ll_uz_on_b,
        membership_df=mem_multi,
    ).to_dicts()
    for row in res_h4:
        assert row["l2_echelon_depth"] is None
        assert row["l2_is_sector_leader"] is None
        assert row["l2_is_market_height_leader"] is None

    # H5: build_verdict early return (missing OBS) still preserves offline_research_only & pit_semantics
    empty_summary = pl.DataFrame(schema={"variant": pl.String, "split": pl.String})
    v_early = build_verdict(empty_summary, GatePolicy(), EvaluationConfig(include_theme_echelon=True))
    assert v_early["ready_for_phase3_arena"] is False
    assert v_early["research_metrics_passed"] is False
    assert v_early["offline_research_only"] is True
    assert v_early["pit_semantics"] == THEME_ECHELON_PIT_SEMANTICS
    assert v_early["arena_block_reason"] == "offline_research_only_theme_echelon"
