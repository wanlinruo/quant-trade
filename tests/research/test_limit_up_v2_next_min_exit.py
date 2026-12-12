"""Unit tests for #824 strict causal next-minute exit policy (two_stage_limit_hold_next_min)."""

from __future__ import annotations

from datetime import date, datetime, time, timezone
from pathlib import Path

import polars as pl
import pytest
from pydantic import ValidationError

from qsys.backtest.fees import (
    ACCOUNT_COMMISSION_RATE,
    ACCOUNT_MIN_COMMISSION,
    AShareFeeModel,
)
from qsys.core.trading import Side
from qsys.research.limit_up_v2.arena_store import ArenaModelRecord, ArenaWriter
from qsys.research.limit_up_v2.freeze import FreezeConfig
from qsys.research.limit_up_v2.outcomes import (
    ARENA_EXIT_POLICIES,
    OutcomeConfig,
    VALID_EXIT_POLICIES,
    exit_policy_requires_minutes,
    label_counterfactual_outcomes,
    load_outcome_inputs,
    evaluate_outcome_inputs,
    resolve_minute_query_spec,
    simulate_exit_from_entry,
)


def _write_yearly(root: Path, table: str, frame: pl.DataFrame) -> None:
    folder = root / table / "year=2025"
    folder.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(folder / "part.parquet")


def _write_minutes(root: Path, day: date, rows: list[dict[str, object]]) -> None:
    folder = root / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}"
    folder.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(folder / "part.parquet")


def _make_bar(
    symbol: str,
    day: date,
    visible_t: time,
    *,
    o: float,
    h: float,
    l: float,
    c: float,
    vol: float = 1000.0,
    left_label: bool = True,
    ts_override: datetime | None = None,
) -> dict[str, object]:
    vis = datetime.combine(day, visible_t)
    if ts_override is not None:
        ts = ts_override
    elif left_label:
        ts = vis.replace(minute=vis.minute - 1) if vis.minute > 0 else datetime.combine(day, time(vis.hour - 1, 59))
    else:
        ts = vis
    return {
        "symbol": symbol,
        "ts": ts,
        "open": o,
        "high": h,
        "low": l,
        "close": c,
        "volume": vol,
        "visible_at": vis,
    }


def _build_minimal_warehouse(
    root: Path,
    *,
    sessions: list[date],
    daily_rows: list[dict[str, object]],
    limit_rows: list[dict[str, object]],
    status_rows: list[dict[str, object]] | None = None,
    flag_rows: list[dict[str, object]] | None = None,
    ca_rows: list[dict[str, object]] | None = None,
) -> None:
    _write_yearly(
        root,
        "market_regime",
        pl.DataFrame({"dt": sessions, "limit_up_count": [30] * len(sessions)}),
    )
    _write_yearly(
        root,
        "trading_calendar",
        pl.DataFrame({
            "exchange": ["SSE"] * len(sessions),
            "dt": sessions,
            "is_open": [True] * len(sessions),
        }),
    )
    _write_yearly(
        root,
        "bar_daily",
        pl.DataFrame(
            daily_rows,
            schema_overrides={
                "dt": pl.Date,
                "symbol": pl.String,
                "open": pl.Float64,
                "high": pl.Float64,
                "low": pl.Float64,
                "close": pl.Float64,
                "pre_close": pl.Float64,
            },
        ),
    )
    # Ensure price_limit_daily includes canonical pre_close column (backfill from daily_rows if omitted)
    daily_pre = {(r["dt"], r["symbol"]): r.get("pre_close") for r in daily_rows}
    enriched_limits = [
        {"pre_close": daily_pre.get((r["dt"], r["symbol"])), **r}
        for r in limit_rows
    ]
    _write_yearly(root, "price_limit_daily", pl.DataFrame(enriched_limits))
    if status_rows is None:
        status_rows = [
            {"dt": r["dt"], "symbol": r["symbol"], "is_suspended": False, "is_delisting": False}
            for r in limit_rows
        ]
    _write_yearly(root, "security_status_daily", pl.DataFrame(status_rows))
    if flag_rows is None:
        flag_rows = [
            {"dt": r["dt"], "symbol": r["symbol"], "is_st": False}
            for r in limit_rows
        ]
    _write_yearly(root, "daily_flags", pl.DataFrame(flag_rows))
    ca_dir = root / "corporate_actions"
    ca_dir.mkdir(parents=True, exist_ok=True)
    if ca_rows:
        pl.DataFrame(ca_rows).write_parquet(ca_dir / "part.parquet")
    else:
        pl.DataFrame(
            schema={
                "symbol": pl.String,
                "ex_date": pl.Date,
                "cash_per_share": pl.Float64,
                "stock_per_share": pl.Float64,
                "rights_per_share": pl.Float64,
            }
        ).write_parquet(ca_dir / "part.parquet")


def _entries_df(pred: date, entry_day: date, symbol: str = "600001.SH", px: float = 10.0) -> pl.DataFrame:
    return pl.DataFrame({
        "prediction_date": [pred],
        "target_session": [entry_day],
        "symbol": [symbol],
        "outcome_entry_price": [px],
        "outcome_entry_qty": [1000],
    })


@pytest.mark.parametrize("left_label", [True, False], ids=["paid_left_label", "qmt_right_label"])
def test_next_min_1125_exit_executes_at_1126_open_and_preserves_legacy(
    tmp_path: Path, left_label: bool,
) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.8, "low": 9.2, "close": 10.1, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym, d2, time(9, 31), o=10.2, h=10.4, l=10.1, c=10.3, left_label=left_label),
            # 11:25 breaks limit-up (> pre_close 10.0 and < limit_up 11.0)
            _make_bar(sym, d2, time(11, 25), o=10.6, h=10.7, l=10.5, c=10.60, left_label=left_label),
            # 11:26 execution bar opens at 10.40, then crashes to 9.50 (post-exit low must NOT enter MAE)
            _make_bar(sym, d2, time(11, 26), o=10.40, h=10.45, l=9.50, c=9.80, left_label=left_label),
        ],
    )
    entries = _entries_df(d0, d1, sym, px=10.0)

    res_next = simulate_exit_from_entry(
        tmp_path, entries, exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0,
    )
    row = res_next.row(0, named=True)
    assert row["outcome_exit_reason"] == "two_stage_1125_next_min_exit"
    assert row["outcome_exit_time"] == time(11, 26)
    assert row["outcome_exit_price"] == pytest.approx(10.40)
    # MAE must exactly match pre-exec low (10.1 at 09:31), NOT 11:26 low (9.50) or daily low (9.2)
    fee_model = AShareFeeModel(
        commission_rate=ACCOUNT_COMMISSION_RATE,
        min_commission=ACCOUNT_MIN_COMMISSION,
    )
    committed = 10_000.0 + fee_model.fee_for(Side.BUY, 10_000.0)
    expected_mae = (10.1 * 1000.0) / committed - 1.0
    assert row["outcome_mae"] == pytest.approx(expected_mae, rel=1e-9)

    # Legacy policy still uses 11:25 same-bar close (zero regression)
    res_legacy = simulate_exit_from_entry(
        tmp_path, entries, exit_policy="two_stage_limit_hold", slippage_rate=0.0,
    )
    row_leg = res_legacy.row(0, named=True)
    assert row_leg["outcome_exit_reason"] == "two_stage_1125_exit"
    assert row_leg["outcome_exit_time"] == time(11, 25)
    assert row_leg["outcome_exit_price"] == pytest.approx(10.60)


def test_next_min_1125_exit_does_not_require_eod_close_but_overnight_hold_does(tmp_path: Path) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym_exit, sym_hold = "600001.SH", "600002.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym_exit, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d1, "symbol": sym_hold, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            # d2 has pre_close known before open, but open/close/low are NULL (not yet closed)
            {"dt": d2, "symbol": sym_exit, "open": None, "high": None, "low": None, "close": None, "pre_close": 10.0},
            {"dt": d2, "symbol": sym_hold, "open": None, "high": None, "low": None, "close": None, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym_exit, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d1, "symbol": sym_hold, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym_exit, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d2, "symbol": sym_hold, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym_exit, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            _make_bar(sym_exit, d2, time(11, 26), o=10.45, h=10.5, l=10.4, c=10.42),
            # sym_hold stays sealed at limit_up at both 11:25 and 14:25 -> needs EOD close -> missing_exit_data
            _make_bar(sym_hold, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym_hold, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    entries = pl.DataFrame({
        "prediction_date": [d0, d0],
        "target_session": [d1, d1],
        "symbol": [sym_exit, sym_hold],
        "outcome_entry_price": [10.0, 10.0],
        "outcome_entry_qty": [1000, 1000],
    })
    out = simulate_exit_from_entry(
        tmp_path, entries, exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0,
    )
    by_sym = {r["symbol"]: r for r in out.iter_rows(named=True)}
    assert by_sym[sym_exit]["outcome_exit_reason"] == "two_stage_1125_next_min_exit"
    assert by_sym[sym_exit]["outcome_exit_price"] == pytest.approx(10.45)
    assert by_sym[sym_hold]["outcome_exit_reason"] == "missing_exit_data"
    assert by_sym[sym_hold]["outcome_net_return"] is None
    assert by_sym[sym_hold]["outcome_exit_price"] is None


@pytest.mark.parametrize("left_label", [True, False], ids=["paid_left_label", "qmt_right_label"])
def test_b1_limit_down_open_blocks_sell_without_peeking_bar_high_then_exits_1426(
    tmp_path: Path, left_label: bool,
) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.6, "low": 9.0, "close": 9.6, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.2, h=10.3, l=10.1, c=10.2, left_label=left_label),
            # 11:26 opens at limit-down 9.00 even though high later bounces to 9.30 -> MUST be sell-blocked
            _make_bar(sym, d2, time(11, 26), o=9.00, h=9.30, l=9.00, c=9.25, left_label=left_label),
            _make_bar(sym, d2, time(14, 25), o=9.50, h=9.60, l=9.45, c=9.55, left_label=left_label),
            _make_bar(sym, d2, time(14, 26), o=9.50, h=9.55, l=9.10, c=9.20, left_label=left_label),
        ],
    )
    out = simulate_exit_from_entry(
        tmp_path, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0,
    )
    row = out.row(0, named=True)
    assert row["outcome_exit_reason"] == "two_stage_1425_next_min_exit"
    assert row["outcome_exit_time"] == time(14, 26)
    assert row["outcome_exit_price"] == pytest.approx(9.50)
    assert row["outcome_sell_blocked"] is True


def test_h4_prior_sell_blocked_does_not_force_mtm_when_maturity_close_is_tradable(tmp_path: Path) -> None:
    d0, d1, d2, d3 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5), date(2025, 3, 6)
    sym = "600001.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2, d3],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 9.5, "high": 10.2, "low": 9.0, "close": 9.2, "pre_close": 10.0},
            {"dt": d3, "symbol": sym, "open": 10.12, "high": 10.12, "low": 10.0, "close": 10.05, "pre_close": 9.2},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d3, "symbol": sym, "limit_up": 10.12, "limit_down": 8.28},
        ],
    )
    # Day 2: blocked at 14:26 (open == limit_down 9.0) -> carries over with sell_blocked=True
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=9.5, h=9.6, l=9.4, c=9.5),
            _make_bar(sym, d2, time(14, 25), o=9.1, h=9.2, l=9.05, c=9.1),
            _make_bar(sym, d2, time(14, 26), o=9.0, h=9.0, l=9.0, c=9.0),
        ],
    )
    # Day 3 (maturity, held_days=2): sealed at limit_up at 11:25 & 14:25, closes tradable at 10.05 (> 8.28) with 15:00 bar
    _write_minutes(
        tmp_path,
        d3,
        [
            _make_bar(sym, d3, time(11, 25), o=10.12, h=10.12, l=10.12, c=10.12),
            _make_bar(sym, d3, time(14, 25), o=10.12, h=10.12, l=10.12, c=10.12),
            _make_bar(sym, d3, time(15, 0), o=10.05, h=10.08, l=10.02, c=10.05),
        ],
    )
    out = simulate_exit_from_entry(
        tmp_path,
        _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min",
        slippage_rate=0.0,
        max_hold_sessions=2,
    )
    row = out.row(0, named=True)
    assert row["outcome_exit_reason"] == "max_hold_close_exit"
    assert row["outcome_exit_price"] == pytest.approx(10.05)
    assert row["outcome_sell_blocked"] is True


def test_h2_slippage_clamped_to_limit_down_floor(tmp_path: Path) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "pre_close": 90.91},
            {"dt": d2, "symbol": sym, "open": 95.0, "high": 102.0, "low": 90.0, "close": 91.0, "pre_close": 100.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 100.0, "limit_down": 81.82},
            {"dt": d2, "symbol": sym, "limit_up": 110.0, "limit_down": 90.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=101.0, h=101.5, l=100.5, c=101.0),
            # open 90.01 is strictly > down + 0.005, but 0.05% slippage would yield 89.96 < 90.00
            _make_bar(sym, d2, time(11, 26), o=90.01, h=90.50, l=90.00, c=90.20),
        ],
    )
    out = simulate_exit_from_entry(
        tmp_path,
        _entries_df(d0, d1, sym, px=100.0),
        exit_policy="two_stage_limit_hold_next_min",
        slippage_rate=0.0005,
    )
    row = out.row(0, named=True)
    assert row["outcome_exit_reason"] == "two_stage_1125_next_min_exit"
    assert row["outcome_exit_price"] == pytest.approx(90.00)


@pytest.mark.parametrize(
    "fault",
    [
        "missing_exec_bar",
        "duplicate_exec_bar",
        "misaligned_ts",
        "zero_volume",
        "bad_checkpoint_ohlc",
        "corrupt_pre_exit_mae_bar",
        "exec_price_outside_limit_band",
        "inverted_limits",
    ],
)
def test_fail_closed_negative_cases_for_next_min_exit(tmp_path: Path, fault: str) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    up_d2, down_d2 = (9.0, 11.0) if fault == "inverted_limits" else (11.0, 9.0)
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": up_d2, "limit_down": down_d2},
        ],
    )
    if fault == "bad_checkpoint_ohlc":
        bars = [
            _make_bar(sym, d2, time(11, 25), o=10.6, h=10.5, l=10.3, c=10.5),
            _make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4),
        ]
    else:
        bars = [_make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5)]
        if fault == "duplicate_exec_bar":
            bars.append(_make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4, left_label=True))
            bars.append(_make_bar(sym, d2, time(11, 26), o=10.3, h=10.5, l=10.2, c=10.3, left_label=False))
        elif fault == "misaligned_ts":
            bars.append(
                _make_bar(
                    sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4,
                    ts_override=datetime(2025, 3, 5, 11, 25, 30),
                )
            )
        elif fault == "zero_volume":
            bars.append(_make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4, vol=0.0))
        elif fault == "corrupt_pre_exit_mae_bar":
            # B2: misaligned/contradictory non-checkpoint 10:00 bar must fail closed, not poison MAE
            bars.append(
                _make_bar(
                    sym, d2, time(10, 0), o=10.3, h=10.2, l=1.0, c=10.1,
                    ts_override=datetime(2025, 3, 5, 9, 59, 30),
                )
            )
            bars.append(_make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4))
        elif fault == "exec_price_outside_limit_band":
            bars.append(_make_bar(sym, d2, time(11, 26), o=12.0, h=12.1, l=11.9, c=12.0))
        elif fault == "inverted_limits":
            bars.append(_make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4))
    _write_minutes(tmp_path, d2, bars)

    out = simulate_exit_from_entry(
        tmp_path,
        _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min",
        strict_completeness=False,
    )
    row = out.row(0, named=True)
    assert row["outcome_exit_reason"] == "missing_exit_data"
    assert row["outcome_net_return"] is None
    assert row["outcome_exit_price"] is None


@pytest.mark.parametrize(
    ("strict_flag", "stock_ps", "cash_ps"),
    [
        (True, -1.0, 0.0),
        (False, -1.0, 0.0),
        (False, -1.25, 0.0),
        (False, float("nan"), 0.0),
    ],
)
def test_h1_corporate_action_invalid_values_fail_closed_in_both_modes(
    tmp_path: Path, strict_flag: bool, stock_ps: float, cash_ps: float,
) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.0, "high": 10.5, "low": 9.8, "close": 10.2, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
        ca_rows=[
            {"symbol": sym, "ex_date": d2, "cash_per_share": cash_ps, "stock_per_share": stock_ps, "rights_per_share": 0.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            _make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4),
        ],
    )
    out = simulate_exit_from_entry(
        tmp_path,
        _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min",
        strict_completeness=strict_flag,
    )
    row = out.row(0, named=True)
    assert row["outcome_exit_reason"] == "missing_corporate_action"
    assert row["outcome_net_return"] is None
    assert row["outcome_exit_price"] is None


def test_maturity_limit_down_and_full_day_suspension_mtm(tmp_path: Path) -> None:
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym_ld, sym_susp = "600001.SH", "600002.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym_ld, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d1, "symbol": sym_susp, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym_ld, "open": 11.0, "high": 11.0, "low": 9.0, "close": 9.0, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym_ld, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d1, "symbol": sym_susp, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym_ld, "limit_up": 11.0, "limit_down": 9.0},
            {"dt": d2, "symbol": sym_susp, "limit_up": 11.0, "limit_down": 9.0},
        ],
        status_rows=[
            {"dt": d1, "symbol": sym_ld, "is_suspended": False, "is_delisting": False},
            {"dt": d1, "symbol": sym_susp, "is_suspended": False, "is_delisting": False},
            {"dt": d2, "symbol": sym_ld, "is_suspended": False, "is_delisting": False},
            {"dt": d2, "symbol": sym_susp, "is_suspended": True, "is_delisting": False},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            # sym_ld sealed at limit-up at 11:25 & 14:25, then collapses to limit-down at close (maturity=1)
            _make_bar(sym_ld, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym_ld, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    entries = pl.DataFrame({
        "prediction_date": [d0, d0],
        "target_session": [d1, d1],
        "symbol": [sym_ld, sym_susp],
        "outcome_entry_price": [10.0, 10.0],
        "outcome_entry_qty": [1000, 1000],
    })
    out = simulate_exit_from_entry(
        tmp_path,
        entries,
        exit_policy="two_stage_limit_hold_next_min",
        max_hold_sessions=1,
        forced_mtm_haircut=0.05,
    )
    by_sym = {r["symbol"]: r for r in out.iter_rows(named=True)}
    assert by_sym[sym_ld]["outcome_exit_reason"] == "forced_mark_to_market"
    assert by_sym[sym_ld]["outcome_exit_price"] == pytest.approx(8.55)
    assert by_sym[sym_susp]["outcome_exit_reason"] == "forced_mark_to_market"
    assert by_sym[sym_susp]["outcome_exit_price"] == pytest.approx(9.50)


def test_h6_cli_isolation_refuses_next_min_for_arena_and_freeze() -> None:
    import scripts.freeze_limit_up_v2_model as freeze_cli
    import scripts.limit_up_arena_cli as arena_cli

    with pytest.raises(SystemExit):
        arena_cli.main([
            "--state", "/tmp/a.sqlite3", "register",
            "--model-id", "m1", "--role", "challenger",
            "--pool", "continuation", "--entry-mode", "overnight_limit_queue",
            "--exit-policy", "vwap_trail_stop_next_min",
            "--artifact", "/tmp/a.joblib",
        ])
    with pytest.raises(SystemExit):
        freeze_cli.main([
            "--warehouse", "/tmp/wh", "--as-of", "2025-03-04", "--out", "/tmp/out",
            "--exit-policy", "vwap_trail_stop_next_min",
        ])

    # Programmatic FreezeConfig & ArenaWriter.register_model bypasses must also be blocked
    with pytest.raises(ValueError, match="unsupported Arena freeze exit_policy"):
        FreezeConfig(as_of=date(2025, 3, 4), exit_policy="vwap_trail_stop_next_min")  # type: ignore[arg-type]


def test_r2_audit_hardening_regressions(tmp_path: Path) -> None:
    """Dedicated regressions for Round-2 Codex CLI audit findings (B1/B2/H1/H2/H3/H6)."""
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"

    # 1. H-6: ArenaWriter.register_model refuses model_copy bypass
    writer = ArenaWriter(tmp_path / "arena.sqlite3")
    valid_rec = ArenaModelRecord(
        model_id="m_bypass",
        role="challenger",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path="/tmp/a.joblib",
        artifact_sha="abcdef1234567",
        registered_at=datetime(2025, 3, 4, 12, 0, tzinfo=timezone.utc),
    )
    bypassed = valid_rec.model_copy(update={"exit_policy": "vwap_trail_stop_next_min"})
    with pytest.raises(ValueError, match="not allowed in Arena"):
        writer.register_model(bypassed)

    # 2. B1: duplicate (symbol, visible_at=11:26) with ts=NULL must NOT be dropped by loader
    wh_dup = tmp_path / "wh_dup"
    _build_minimal_warehouse(
        wh_dup,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.8, "low": 10.0, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_dup,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            _make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4),
            {
                "symbol": sym, "ts": None, "open": 10.4, "high": 10.5,
                "low": 10.3, "close": 10.4, "volume": 1000.0,
                "visible_at": datetime.combine(d2, time(11, 26)),
            },
        ],
    )
    out_dup = simulate_exit_from_entry(wh_dup, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min")
    assert out_dup.row(0, named=True)["outcome_exit_reason"] == "missing_exit_data"

    # 3. B1 positive: exec bar with NULL high/low/close but valid open/volume/ts fills cleanly
    wh_open_only = tmp_path / "wh_open_only"
    _build_minimal_warehouse(
        wh_open_only,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.8, "low": 10.0, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_open_only,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            {
                "symbol": sym, "ts": datetime.combine(d2, time(11, 25)),
                "open": 10.42, "high": None, "low": None, "close": None,
                "volume": 500.0, "visible_at": datetime.combine(d2, time(11, 26)),
            },
        ],
    )
    out_oo = simulate_exit_from_entry(
        wh_open_only, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0,
    )
    assert out_oo.row(0, named=True)["outcome_exit_reason"] == "two_stage_1125_next_min_exit"
    assert out_oo.row(0, named=True)["outcome_exit_price"] == pytest.approx(10.42)

    # 4. B2: lunch-break 12:00 bar fails closed even on maturity hold path
    wh_lunch = tmp_path / "wh_lunch"
    _build_minimal_warehouse(
        wh_lunch,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 11.0, "high": 11.0, "low": 10.5, "close": 11.0, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_lunch,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym, d2, time(12, 0), o=9.5, h=9.6, l=9.1, c=9.5),
            _make_bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    out_lunch = simulate_exit_from_entry(
        wh_lunch, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    )
    assert out_lunch.row(0, named=True)["outcome_exit_reason"] == "missing_exit_data"

    # 5. H-1: stock_per_share=1e308 overflow fails closed without OverflowError
    wh_ovf = tmp_path / "wh_ovf"
    _build_minimal_warehouse(
        wh_ovf,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
        ca_rows=[
            {"symbol": sym, "ex_date": d2, "cash_per_share": 0.0, "stock_per_share": 1e308, "rights_per_share": 0.0},
        ],
    )
    _write_minutes(wh_ovf, d2, [_make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5)])
    out_ovf = simulate_exit_from_entry(wh_ovf, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min")
    assert out_ovf.row(0, named=True)["outcome_exit_reason"] == "missing_corporate_action"

    # 6. H-2: daily.pre_close != price_limit_daily.pre_close (10.00 vs 10.01) fails closed
    wh_pre = tmp_path / "wh_pre"
    _build_minimal_warehouse(
        wh_pre,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.01, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_pre,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            _make_bar(sym, d2, time(11, 26), o=10.4, h=10.5, l=10.3, c=10.4),
        ],
    )
    out_pre = simulate_exit_from_entry(wh_pre, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min")
    assert out_pre.row(0, named=True)["outcome_exit_reason"] == "missing_exit_data"

    # 7. H-3: intraday halt (is_suspended=True, missing daily_row) WITH minute volume fails closed
    wh_halt = tmp_path / "wh_halt"
    _build_minimal_warehouse(
        wh_halt,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
        status_rows=[
            {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": False},
            {"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False},
        ],
    )
    _write_minutes(wh_halt, d2, [_make_bar(sym, d2, time(14, 0), o=10.1, h=10.2, l=10.0, c=10.1, vol=500.0)])
    out_halt = simulate_exit_from_entry(
        wh_halt, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    )
    assert out_halt.row(0, named=True)["outcome_exit_reason"] == "missing_exit_data"


def test_r3_audit_hardening_regressions(tmp_path: Path) -> None:
    """Regressions for Round-3 Codex CLI audit findings (09:30 auction, leading zero-vol,
    post-14:26 halt volume, negative/all-zero CA, limit.pre_close bounds, EOD daily.low)."""
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"

    # 1. Blocker + H1 positive: canonical 09:30 auction bar & flat leading zero-vol bar must NOT fail closed
    wh_ok = tmp_path / "wh_ok"
    _build_minimal_warehouse(
        wh_ok,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.8, "low": 10.0, "close": 10.4, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            # Also exercises exact 0.005 half-cent boundary (10.005 vs 10.00)
            {"dt": d2, "symbol": sym, "pre_close": 10.005, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_ok,
        d2,
        [
            # Canonical QMT 09:30 opening auction bar (zero-vol leading) + QMT 09:31 zero-vol flat bar
            {**_make_bar(sym, d2, time(9, 30), o=10.0, h=10.0, l=10.0, c=10.0, vol=0.0, left_label=False), "amount": 0.0},
            {**_make_bar(sym, d2, time(9, 31), o=10.0, h=10.0, l=10.0, c=10.0, vol=0.0, left_label=False), "amount": 0.0},
            {**_make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5, left_label=False), "amount": 10500.0},
            {**_make_bar(sym, d2, time(11, 26), o=10.45, h=10.5, l=10.4, c=10.45, left_label=False), "amount": 10450.0},
        ],
    )
    out_ok = simulate_exit_from_entry(
        wh_ok, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0,
    )
    assert out_ok.row(0, named=True)["outcome_exit_reason"] == "two_stage_1125_next_min_exit"
    assert out_ok.row(0, named=True)["outcome_exit_price"] == pytest.approx(10.45)

    # 2. H2: post-14:26 volume (14:27) on purportedly suspended day with missing daily_row fails closed
    wh_late = tmp_path / "wh_late"
    _build_minimal_warehouse(
        wh_late,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
        status_rows=[
            {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": False},
            {"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False},
        ],
    )
    _write_minutes(wh_late, d2, [_make_bar(sym, d2, time(14, 27), o=10.1, h=10.2, l=10.0, c=10.1, vol=200.0)])
    out_late = simulate_exit_from_entry(
        wh_late, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    )
    assert out_late.row(0, named=True)["outcome_exit_reason"] == "missing_exit_data"

    # 3. H3: unrecorded pre_close jump (no action) fails closed
    wh_jump = tmp_path / "wh_jump"
    _build_minimal_warehouse(
        wh_jump,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 9.6, "high": 10.0, "low": 9.5, "close": 9.8, "pre_close": 9.6},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 9.6, "limit_up": 10.56, "limit_down": 8.64},
        ],
    )
    _write_minutes(wh_jump, d2, [_make_bar(sym, d2, time(11, 25), o=9.9, h=10.0, l=9.8, c=9.9)])
    out_jump = simulate_exit_from_entry(wh_jump, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min")
    assert out_jump.row(0, named=True)["outcome_exit_reason"] == "missing_corporate_action"

    # 4. H5: EOD out-of-band daily.low=0.01 fails closed on maturity hold
    wh_low = tmp_path / "wh_low"
    _build_minimal_warehouse(
        wh_low,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 11.0, "high": 11.0, "low": 0.01, "close": 11.0, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_low,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    out_low = simulate_exit_from_entry(
        wh_low, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    )
    assert out_low.row(0, named=True)["outcome_exit_reason"] == "missing_exit_data"


def test_r4_audit_hardening_regressions(tmp_path: Path) -> None:
    """Regressions for Round-4 Codex CLI audit findings (corrupt schema suspension,
    09:30 / non-leading zero-vol hardening, negative CA, half-cent no-action, strict EOD low)."""
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"

    # 1. H1 + M1: tz-aware visible_at & nested List volume fail closed on suspension without raising
    for bad_kind in ("tz_aware", "nested_list_vol", "bad_str_amount"):
        wh = tmp_path / f"wh_susp_{bad_kind}"
        _build_minimal_warehouse(
            wh,
            sessions=[d1, d2],
            daily_rows=[
                {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            ],
            limit_rows=[
                {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
                {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
            ],
            status_rows=[
                {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": False},
                {"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False},
            ],
        )
        folder = wh / "bar_minute_1m" / f"year={d2.year}" / f"date={d2:%Y%m%d}"
        folder.mkdir(parents=True, exist_ok=True)
        if bad_kind == "tz_aware":
            pl.DataFrame({
                "symbol": [sym],
                "ts": [datetime(2025, 3, 5, 11, 25, tzinfo=timezone.utc)],
                "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
                "volume": [100.0],
                "visible_at": [datetime(2025, 3, 5, 11, 25, tzinfo=timezone.utc)],
            }).write_parquet(folder / "part.parquet")
        elif bad_kind == "nested_list_vol":
            pl.DataFrame({
                "symbol": [sym],
                "ts": [datetime(2025, 3, 5, 11, 25)],
                "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
                "volume": [[100.0]],
                "visible_at": [datetime(2025, 3, 5, 11, 25)],
            }).write_parquet(folder / "part.parquet")
        else:
            pl.DataFrame({
                "symbol": [sym],
                "ts": [datetime(2025, 3, 5, 11, 25)],
                "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
                "volume": [0.0], "amount": ["corrupt_amt"],
                "visible_at": [datetime(2025, 3, 5, 11, 25)],
            }).write_parquet(folder / "part.parquet")
        out = simulate_exit_from_entry(
            wh, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
        )
        r = out.row(0, named=True)
        assert r["outcome_exit_reason"] == "missing_exit_data"
        assert r["outcome_net_return"] is None
        assert r["outcome_exit_price"] is None

    # 2. H2: negative-vol 09:30 bar, positive-vol 09:30 + zero-vol 09:31, visible_at=NULL, and non-leading zero-vol fail closed
    for exempt_fault in ("bad_0930", "pos_0930_then_zero_0931", "null_visible_at", "non_leading_zero_vol"):
        wh = tmp_path / f"wh_ex_{exempt_fault}"
        _build_minimal_warehouse(
            wh,
            sessions=[d1, d2],
            daily_rows=[
                {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
                {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.8, "low": 10.0, "close": 10.4, "pre_close": 10.0},
            ],
            limit_rows=[
                {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
                {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
            ],
        )
        bars = [
            _make_bar(sym, d2, time(9, 31), o=10.2, h=10.3, l=10.1, c=10.2, vol=100.0),
            _make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5, vol=100.0),
            _make_bar(sym, d2, time(11, 26), o=10.45, h=10.5, l=10.4, c=10.45, vol=100.0),
        ]
        if exempt_fault == "bad_0930":
            bars.insert(0, _make_bar(sym, d2, time(9, 30), o=10.2, h=10.2, l=10.2, c=10.2, vol=-1.0, left_label=False))
        elif exempt_fault == "pos_0930_then_zero_0931":
            bars = [
                {**_make_bar(sym, d2, time(9, 30), o=10.2, h=10.2, l=10.2, c=10.2, vol=500.0, left_label=False), "amount": 5100.0},
                {**_make_bar(sym, d2, time(9, 31), o=10.2, h=10.2, l=10.2, c=10.2, vol=0.0, left_label=False), "amount": 0.0},
                {**_make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5, left_label=False), "amount": 10500.0},
                {**_make_bar(sym, d2, time(11, 26), o=10.45, h=10.5, l=10.4, c=10.45, left_label=False), "amount": 10450.0},
            ]
        elif exempt_fault == "null_visible_at":
            bars.append({
                "symbol": sym, "ts": datetime.combine(d2, time(10, 0)),
                "open": 9.5, "high": 9.6, "low": 9.0, "close": 9.5,
                "volume": 100.0, "visible_at": None,
            })
        else:
            bars.insert(1, _make_bar(sym, d2, time(9, 32), o=10.2, h=10.2, l=10.2, c=10.2, vol=0.0))
        _write_minutes(wh, d2, bars)
        out = simulate_exit_from_entry(wh, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min")
        r = out.row(0, named=True)
        assert r["outcome_exit_reason"] == "missing_exit_data"
        assert r["outcome_net_return"] is None
        assert r["outcome_exit_price"] is None

    # 3. H3: negative cash_per_share fails closed
    wh_neg_ca = tmp_path / "wh_neg_ca"
    _build_minimal_warehouse(
        wh_neg_ca,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.6, "low": 10.0, "close": 10.4, "pre_close": 11.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 11.0, "limit_up": 12.1, "limit_down": 9.9},
        ],
        ca_rows=[{"symbol": sym, "ex_date": d2, "cash_per_share": -1.0, "stock_per_share": 0.0, "rights_per_share": 0.0}],
    )
    _write_minutes(wh_neg_ca, d2, [_make_bar(sym, d2, time(11, 25), o=11.5, h=11.6, l=11.4, c=11.5)])
    r_neg = simulate_exit_from_entry(
        wh_neg_ca, _entries_df(d0, d1, sym), exit_policy="two_stage_limit_hold_next_min",
    ).row(0, named=True)
    assert r_neg["outcome_exit_reason"] == "missing_corporate_action"
    assert r_neg["outcome_net_return"] is None
    assert r_neg["outcome_exit_price"] is None

    # 4. H5: EOD daily.low=8.997 (< down=9.00) fails closed under strict 1e-9 EOD price band
    wh_eod_low = tmp_path / "wh_eod_low"
    _build_minimal_warehouse(
        wh_eod_low,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 11.0, "high": 11.0, "low": 8.997, "close": 10.5, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_eod_low,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    r_eod = simulate_exit_from_entry(
        wh_eod_low, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    ).row(0, named=True)
    assert r_eod["outcome_exit_reason"] == "missing_exit_data"
    assert r_eod["outcome_net_return"] is None
    assert r_eod["outcome_exit_price"] is None

    # 5. R5: NULL symbol in minute partition fails closed on suspension; no-action half-cent passes
    wh_null_sym = tmp_path / "wh_null_sym"
    _build_minimal_warehouse(
        wh_null_sym,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
        status_rows=[
            {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": False},
            {"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False},
        ],
    )
    folder_ns = wh_null_sym / "bar_minute_1m" / f"year={d2.year}" / f"date={d2:%Y%m%d}"
    folder_ns.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": [None],
        "ts": [datetime(2025, 3, 5, 11, 25)],
        "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
        "volume": [100.0], "visible_at": [datetime(2025, 3, 5, 11, 25)],
    }, schema_overrides={"symbol": pl.String}).write_parquet(folder_ns / "part.parquet")
    r_ns = simulate_exit_from_entry(
        wh_null_sym, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    ).row(0, named=True)
    assert r_ns["outcome_exit_reason"] == "missing_exit_data"
    assert r_ns["outcome_net_return"] is None
    assert r_ns["outcome_exit_price"] is None

    # 6. R6/R7: standalone pl.Null amount column (valid visible_at) & 14:27 zero-vol bad bar fail closed on suspension
    for susp_case in ("null_amount_col", "late_1427_zero_vol_bad"):
        wh_s = tmp_path / f"wh_s_{susp_case}"
        _build_minimal_warehouse(
            wh_s,
            sessions=[d1, d2],
            daily_rows=[
                {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            ],
            limit_rows=[
                {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
                {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
            ],
            status_rows=[
                {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": False},
                {"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False},
            ],
        )
        folder_s = wh_s / "bar_minute_1m" / f"year={d2.year}" / f"date={d2:%Y%m%d}"
        folder_s.mkdir(parents=True, exist_ok=True)
        if susp_case == "null_amount_col":
            # Use unrelated symbol "600999.SH" so rejection independently proves pl.Null column check
            pl.DataFrame({
                "symbol": ["600999.SH"], "ts": [datetime(2025, 3, 5, 11, 25)],
                "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
                "volume": [100.0], "amount": [None], "visible_at": [datetime(2025, 3, 5, 11, 25)],
            }).write_parquet(folder_s / "part.parquet")
        else:
            pl.DataFrame({
                "symbol": [sym], "ts": [datetime(2025, 3, 5, 14, 27)],
                "open": [10.0], "high": [1.0], "low": [1.0], "close": [10.0],
                "volume": [0.0], "amount": [0.0], "visible_at": [datetime(2025, 3, 5, 14, 27)],
            }).write_parquet(folder_s / "part.parquet")
        r_s = simulate_exit_from_entry(
            wh_s, _entries_df(d0, d1, sym),
            exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
        ).row(0, named=True)
        assert r_s["outcome_exit_reason"] == "missing_exit_data"
        assert r_s["outcome_net_return"] is None
        assert r_s["outcome_exit_price"] is None

    # Auction entry refuses duplicate 09:31, zero-vol 09:31, and directory-as-partition under next-min
    for entry_fault in ("dup_0931", "zero_vol_0931", "dir_partition"):
        wh_e = tmp_path / f"wh_e_{entry_fault}"
        _build_minimal_warehouse(
            wh_e,
            sessions=[d1, d2],
            daily_rows=[
                {"dt": d1, "symbol": sym, "open": 9.3, "high": 9.9, "low": 9.2, "close": 9.8, "pre_close": 9.09},
                {"dt": d2, "symbol": sym, "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "pre_close": 9.8},
            ],
            limit_rows=[
                {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
                {"dt": d2, "symbol": sym, "pre_close": 9.8, "limit_up": 10.78, "limit_down": 8.82},
            ],
        )
        if entry_fault == "dir_partition":
            (wh_e / "bar_minute_1m" / f"year={d1.year}" / f"date={d1:%Y%m%d}" / "part.parquet").mkdir(parents=True)
            _write_minutes(wh_e, d2, [_make_bar(sym, d2, time(11, 25), o=10.1, h=10.2, l=10.0, c=10.1)])
        elif entry_fault == "zero_vol_0931":
            _write_minutes(wh_e, d1, [{**_make_bar(sym, d1, time(9, 31), o=9.3, h=9.3, l=9.3, c=9.3, vol=0.0), "amount": 0.0}])
        else:
            _write_minutes(
                wh_e,
                d1,
                [
                    _make_bar(sym, d1, time(9, 31), o=9.30, h=9.40, l=9.25, c=9.35, left_label=True),
                    _make_bar(sym, d1, time(9, 31), o=9.31, h=9.40, l=9.25, c=9.35, left_label=False),
                ],
            )
        cands = pl.DataFrame({"prediction_date": [d0], "target_session": [d1], "symbol": [sym]})
        out_e = label_counterfactual_outcomes(
            wh_e,
            cands,
            OutcomeConfig(entry_mode="auction_limit_gate", exit_policy="two_stage_limit_hold_next_min"),
        )
        assert out_e.row(0, named=True)["outcome_filled"] is False
        assert out_e.row(0, named=True)["outcome_fill_reason"] == "missing_entry_minute"

    # 7. R8: 11:00 future bad bar does NOT leak into 09:31 auction entry; need_minutes=False fails closed
    wh_no_leak = tmp_path / "wh_no_leak"
    _build_minimal_warehouse(
        wh_no_leak,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 9.3, "high": 9.9, "low": 9.2, "close": 9.8, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "pre_close": 9.8},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 9.8, "limit_up": 10.78, "limit_down": 8.82},
        ],
    )
    _write_minutes(
        wh_no_leak,
        d1,
        [
            _make_bar(sym, d1, time(9, 31), o=9.30, h=9.40, l=9.25, c=9.35),
            # Corrupt 11:00 bar strictly after 09:31 must NOT retroactively block 09:31 entry
            _make_bar(sym, d1, time(11, 0), o=9.50, h=9.40, l=1.00, c=9.45),
        ],
    )
    _write_minutes(
        wh_no_leak,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.2, h=10.3, l=10.1, c=10.2),
            _make_bar(sym, d2, time(11, 26), o=10.15, h=10.2, l=10.1, c=10.15),
        ],
    )
    cands_nl = pl.DataFrame({"prediction_date": [d0], "target_session": [d1], "symbol": [sym]})
    cfg_nl = OutcomeConfig(entry_mode="auction_limit_gate", exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0)
    out_nl = label_counterfactual_outcomes(wh_no_leak, cands_nl, cfg_nl)
    assert out_nl.row(0, named=True)["outcome_filled"] is True
    assert out_nl.row(0, named=True)["outcome_exit_reason"] == "two_stage_1125_next_min_exit"

    # Preloading with need_minutes=False must fail closed even for overnight_limit_queue + max_hold_sessions=0
    cfg_on0 = OutcomeConfig(
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold_next_min",
        max_hold_sessions=0,
    )
    pre_no_min = load_outcome_inputs(wh_no_leak, cands_nl, cfg_on0, need_minutes=False)
    out_nm = evaluate_outcome_inputs(cands_nl, pre_no_min, cfg_on0)
    assert out_nm.row(0, named=True)["outcome_filled"] is False
    assert out_nm.row(0, named=True)["outcome_fill_reason"] == "missing_entry_minute"
    assert out_nm.row(0, named=True)["outcome_net_return"] is None

    # Late-arriving duplicate ts (visible_at=11:00) must NOT retroactively block 09:31 entry
    wh_late_ts = tmp_path / "wh_late_ts"
    _build_minimal_warehouse(
        wh_late_ts,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 9.3, "high": 9.9, "low": 9.2, "close": 9.8, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.0, "high": 10.5, "low": 9.9, "close": 10.2, "pre_close": 9.8},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 9.8, "limit_up": 10.78, "limit_down": 8.82},
        ],
    )
    _write_minutes(
        wh_late_ts,
        d1,
        [
            _make_bar(sym, d1, time(9, 31), o=9.30, h=9.40, l=9.25, c=9.35, left_label=False),
            # Late-arriving row with same ts=09:31 but visible_at=11:00 (future relative to 09:31)
            _make_bar(
                sym, d1, time(11, 0), o=9.30, h=9.40, l=9.25, c=9.35,
                ts_override=datetime.combine(d1, time(9, 31)),
            ),
        ],
    )
    _write_minutes(
        wh_late_ts,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.2, h=10.3, l=10.1, c=10.2),
            _make_bar(sym, d2, time(11, 26), o=10.15, h=10.2, l=10.1, c=10.15),
        ],
    )
    out_lt = label_counterfactual_outcomes(wh_late_ts, cands_nl, cfg_nl)
    assert out_lt.row(0, named=True)["outcome_filled"] is True
    assert out_lt.row(0, named=True)["outcome_exit_reason"] == "two_stage_1125_next_min_exit"

    # Maturity day without 15:00 closing minute volume falls back to forced_mark_to_market (not max_hold_close_exit)
    wh_no_1500 = tmp_path / "wh_no_1500"
    _build_minimal_warehouse(
        wh_no_1500,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 11.0, "high": 11.0, "low": 10.5, "close": 10.6, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_no_1500,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
        ],
    )
    out_n15 = simulate_exit_from_entry(
        wh_no_1500, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1, forced_mtm_haircut=0.05,
    )
    assert out_n15.row(0, named=True)["outcome_exit_reason"] == "forced_mark_to_market"
    assert out_n15.row(0, named=True)["outcome_exit_price"] == pytest.approx(10.07)

    # 8. R10: dangling symlink at bar_minute_1m root fails closed on suspension
    wh_dangling = tmp_path / "wh_dangling"
    _build_minimal_warehouse(
        wh_dangling,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
        status_rows=[
            {"dt": d1, "symbol": sym, "is_suspended": False, "is_delisting": False},
            {"dt": d2, "symbol": sym, "is_suspended": True, "is_delisting": False},
        ],
    )
    (wh_dangling / "bar_minute_1m").symlink_to(tmp_path / "nonexistent_target")
    r_dl = simulate_exit_from_entry(
        wh_dangling, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    ).row(0, named=True)
    assert r_dl["outcome_exit_reason"] == "missing_exit_data"
    assert r_dl["outcome_net_return"] is None

    # 9. R10: out-of-band 15:00 bar (99.00 > limit_up=11.00) fails closed as missing_exit_data
    wh_bad1500 = tmp_path / "wh_bad1500"
    _build_minimal_warehouse(
        wh_bad1500,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 11.0, "high": 11.0, "low": 10.5, "close": 10.6, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 10.0, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        wh_bad1500,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym, d2, time(14, 25), o=11.0, h=11.0, l=11.0, c=11.0),
            _make_bar(sym, d2, time(15, 0), o=99.0, h=99.0, l=99.0, c=99.0),
        ],
    )
    r_b15 = simulate_exit_from_entry(
        wh_bad1500, _entries_df(d0, d1, sym),
        exit_policy="two_stage_limit_hold_next_min", max_hold_sessions=1,
    ).row(0, named=True)
    assert r_b15["outcome_exit_reason"] == "missing_exit_data"
    assert r_b15["outcome_net_return"] is None

    # 10. R10: strict auction_limit_gate succeeds without entry-day EOD low/close & positive 09:30 low enters MAE
    wh_auc = tmp_path / "wh_auc"
    _build_minimal_warehouse(
        wh_auc,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 9.3, "high": None, "low": None, "close": None, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 9.5, "high": 10.2, "low": 9.0, "close": 9.9, "pre_close": 9.3},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "pre_close": 9.09, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "pre_close": 9.3, "limit_up": 10.23, "limit_down": 8.37},
        ],
    )
    _write_minutes(
        wh_auc,
        d1,
        [_make_bar(sym, d1, time(9, 31), o=9.30, h=9.40, l=9.25, c=9.35, left_label=False)],
    )
    _write_minutes(
        wh_auc,
        d2,
        [
            # Positive-vol 09:30 auction low = 8.80 must enter MAE
            _make_bar(sym, d2, time(9, 30), o=8.80, h=8.80, l=8.80, c=8.80, vol=300.0, left_label=False),
            _make_bar(sym, d2, time(11, 25), o=9.80, h=9.90, l=9.70, c=9.80, left_label=False),
            _make_bar(sym, d2, time(11, 26), o=9.75, h=9.80, l=9.70, c=9.75, left_label=False),
        ],
    )
    out_auc = label_counterfactual_outcomes(
        wh_auc,
        cands_nl,
        OutcomeConfig(
            entry_mode="auction_limit_gate",
            exit_policy="two_stage_limit_hold_next_min",
            strict_completeness=True,
            slippage_rate=0.0,
            cost_stress=0.0,
        ),
    )
    r_auc = out_auc.row(0, named=True)
    assert r_auc["outcome_filled"] is True
    assert r_auc["outcome_exit_reason"] == "two_stage_1125_next_min_exit"
    fee_m = AShareFeeModel(commission_rate=ACCOUNT_COMMISSION_RATE, min_commission=ACCOUNT_MIN_COMMISSION)
    qty_auc = int(r_auc["outcome_entry_qty"])
    gross_auc = float(r_auc["outcome_entry_price"]) * qty_auc
    committed_auc = gross_auc + fee_m.fee_for(Side.BUY, gross_auc)
    assert r_auc["outcome_mae"] == pytest.approx((8.80 * qty_auc) / committed_auc - 1.0, rel=1e-9)


def test_h6_h7_shared_minute_spec_parity_and_arena_whitelist_isolation(tmp_path: Path) -> None:
    assert "two_stage_limit_hold_next_min" in VALID_EXIT_POLICIES
    # #835 promoted two_stage_limit_hold_next_min into ARENA_EXIT_POLICIES; Stage 4 offline policies remain excluded.
    assert "two_stage_limit_hold_next_min" in ARENA_EXIT_POLICIES
    assert "vwap_trail_stop_next_min" not in ARENA_EXIT_POLICIES
    assert exit_policy_requires_minutes("two_stage_limit_hold_next_min") is True
    assert exit_policy_requires_minutes("next_open") is False

    end_leg, cols_leg = resolve_minute_query_spec(("two_stage_limit_hold",), strict_completeness=False)
    assert end_leg == time(14, 25)
    assert "high" not in cols_leg

    end_mix, cols_mix = resolve_minute_query_spec(
        ("two_stage_limit_hold", "two_stage_limit_hold_next_min"), strict_completeness=False,
    )
    assert end_mix == time(14, 26)
    assert {"high", "volume"}.issubset(cols_mix)

    # ArenaModelRecord strictly refuses offline Stage 4 exit policies (prevents Web contract failure)
    with pytest.raises(ValidationError):
        ArenaModelRecord(
            model_id="m1",
            role="challenger",
            pool="continuation",
            entry_mode="overnight_limit_queue",
            exit_policy="vwap_trail_stop_next_min",  # type: ignore[arg-type]
            artifact_path="/tmp/a.joblib",
            artifact_sha="abcdef1234567",
            registered_at=datetime(2025, 3, 4, 12, 0, tzinfo=timezone.utc),
        )

    # Parity between streaming label_counterfactual_outcomes and preloaded evaluate_outcome_inputs
    d0, d1, d2 = date(2025, 3, 3), date(2025, 3, 4), date(2025, 3, 5)
    sym = "600001.SH"
    _build_minimal_warehouse(
        tmp_path,
        sessions=[d1, d2],
        daily_rows=[
            {"dt": d1, "symbol": sym, "open": 9.8, "high": 10.0, "low": 9.7, "close": 10.0, "pre_close": 9.09},
            {"dt": d2, "symbol": sym, "open": 10.2, "high": 10.6, "low": 10.1, "close": 10.5, "pre_close": 10.0},
        ],
        limit_rows=[
            {"dt": d1, "symbol": sym, "limit_up": 10.0, "limit_down": 8.18},
            {"dt": d2, "symbol": sym, "limit_up": 11.0, "limit_down": 9.0},
        ],
    )
    _write_minutes(
        tmp_path,
        d2,
        [
            _make_bar(sym, d2, time(11, 25), o=10.5, h=10.6, l=10.4, c=10.5),
            _make_bar(sym, d2, time(11, 26), o=10.42, h=10.5, l=10.35, c=10.40),
        ],
    )
    cands = pl.DataFrame({"prediction_date": [d0], "target_session": [d1], "symbol": [sym]})
    cfg = OutcomeConfig(exit_policy="two_stage_limit_hold_next_min", slippage_rate=0.0)
    streamed = label_counterfactual_outcomes(tmp_path, cands, cfg)
    preloaded = load_outcome_inputs(tmp_path, cands, cfg)
    evaluated = evaluate_outcome_inputs(cands, preloaded, cfg)
    assert streamed.to_dicts() == evaluated.to_dicts()
    assert streamed.row(0, named=True)["outcome_exit_price"] == pytest.approx(10.42)
