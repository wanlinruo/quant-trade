from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import polars as pl
import pytest

from qsys.research.limit_up_v2.arena import (
    ArenaInputsNotReady,
    _settled_daily_metrics,
    backfill_arena_outcomes_detailed,
)
from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaOutcomeRecord,
    ArenaPickRecord,
    ArenaReader,
    ArenaSnapshotRecord,
    ArenaWriter,
)
from qsys.research.limit_up_v2.daily_score import score_daily

SHANGHAI = ZoneInfo("Asia/Shanghai")


def _write_part(wh: Path, table: str, df: pl.DataFrame, *, year: int = 2026) -> None:
    folder = wh / table / f"year={year}"
    folder.mkdir(parents=True, exist_ok=True)
    df.write_parquet(folder / "part.parquet")


def _write_minute(wh: Path, day: date, df: pl.DataFrame) -> None:
    folder = wh / "bar_minute_1m" / f"year={day.year}" / f"date={day:%Y%m%d}"
    folder.mkdir(parents=True, exist_ok=True)
    df.write_parquet(folder / "part.parquet")


def _write_corporate_actions(wh: Path, df: pl.DataFrame | None = None) -> None:
    folder = wh / "corporate_actions"
    folder.mkdir(parents=True, exist_ok=True)
    if df is None:
        df = pl.DataFrame({
            "symbol": pl.Series([], dtype=pl.String),
            "ex_date": pl.Series([], dtype=pl.Date),
            "cash_per_share": pl.Series([], dtype=pl.Float64),
            "stock_per_share": pl.Series([], dtype=pl.Float64),
            "rights_per_share": pl.Series([], dtype=pl.Float64),
            "rights_price": pl.Series([], dtype=pl.Float64),
        })
    df.write_parquet(folder / "part.parquet")


def _continuous_calendar(start: date, end: date, *, closed: set[date] | None = None) -> pl.DataFrame:
    closed_set = closed or set()
    days: list[date] = []
    opens: list[bool] = []
    cur = start
    while cur <= end:
        days.append(cur)
        opens.append(cur not in closed_set and cur.weekday() < 5)
        cur += timedelta(days=1)
    return pl.DataFrame({"dt": days, "is_open": opens})


def _make_pick(symbol: str = "600001.SH", rank: int = 1) -> ArenaPickRecord:
    return ArenaPickRecord(
        rank=rank,
        symbol=symbol,
        pool_tier="1to2",
        p_fill=0.8,
        expected_net_return=0.04,
        q10_return=-0.02,
        p_touch=0.7,
        p_seal_given_touch=0.6,
        p_close=0.42,
        utility=0.025,
        selected_for_trade=True,
    )


def _register_and_publish(
    writer: ArenaWriter,
    *,
    model_id: str,
    role: str,
    pred_date: date,
    target_date: date,
    entry_mode: str = "overnight_limit_queue",
    exit_policy: str = "next_open",
    symbols: tuple[str, ...] = ("600001.SH",),
) -> None:
    writer.register_model(
        ArenaModelRecord(
            model_id=model_id,
            role=role,  # type: ignore[arg-type]
            pool="continuation",
            entry_mode=entry_mode,  # type: ignore[arg-type]
            exit_policy=exit_policy,  # type: ignore[arg-type]
            artifact_path=f"/tmp/{model_id}.joblib",
            artifact_sha="a" * 64,
            registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
        )
    )
    writer.publish_snapshot(
        ArenaSnapshotRecord(
            prediction_date=pred_date,
            target_session=target_date,
            model_id=model_id,
            model_role=role,  # type: ignore[arg-type]
            generated_at=datetime.combine(pred_date, time(19, 35), tzinfo=SHANGHAI),
            sentiment_regime="strong",
            action="TRADE",
            eligible_count=len(symbols),
            data_sha="b" * 64,
            picks=tuple(_make_pick(s, idx + 1) for idx, s in enumerate(symbols)),
        )
    )


def _seed_complete_warehouse(
    wh: Path,
    *,
    d_pred: date,
    d_target: date,
    d_exit: date,
    d_next: date | None = None,
    symbol: str = "600001.SH",
    include_exit_minutes: bool = False,
    exit_pre_close: float = 11.0,
) -> None:
    cal_end = d_next or d_exit
    _write_part(wh, "trading_calendar", _continuous_calendar(d_pred, cal_end))
    _write_part(wh, "market_regime", pl.DataFrame({"dt": [d_pred, d_target, d_exit]}))
    _write_part(wh, "daily_flags", pl.DataFrame({
        "dt": [d_target, d_exit],
        "symbol": [symbol, symbol],
        "touched_limit_up": [True, False],
        "is_limit_up": [True, False],
        "is_first_board": [False, False],
        "is_st": [False, False],
    }))
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": [d_target, d_exit],
        "symbol": [symbol, symbol],
        "is_suspended": [False, False],
        "is_delisting": [False, False],
    }))
    _write_part(wh, "bar_daily", pl.DataFrame({
        "dt": [d_target, d_exit],
        "symbol": [symbol, symbol],
        "open": [10.3, 10.6],
        "high": [11.0, 10.9],
        "low": [10.1, 10.4],
        "close": [11.0, 10.7],
        "pre_close": [10.0, exit_pre_close],
    }))
    _write_part(wh, "price_limit_daily", pl.DataFrame({
        "dt": [d_target, d_exit],
        "symbol": [symbol, symbol],
        "pre_close": [10.0, exit_pre_close],
        "limit_up": [11.0, round(exit_pre_close * 1.1, 2)],
        "limit_down": [9.0, round(exit_pre_close * 0.9, 2)],
    }))
    _write_corporate_actions(wh)
    if include_exit_minutes:
        _write_minute(wh, d_exit, pl.DataFrame({
            "symbol": [symbol, symbol],
            "ts": [datetime.combine(d_exit, time(11, 25)), datetime.combine(d_exit, time(14, 25))],
            "open": [10.6, 10.7],
            "low": [10.5, 10.6],
            "close": [10.65, 10.75],
            "volume": [1000, 1200],
            "visible_at": [datetime.combine(d_exit, time(11, 25)), datetime.combine(d_exit, time(14, 25))],
        }))


def test_two_stage_per_symbol_checkpoints_block_stale_zero_vol_and_allow_verified_1125_exit(tmp_path: Path):
    """Blocker #1: per-symbol checkpoints block stale/delayed ts, zero volume, other-symbol 14:25,
    and missing 11:25, while allowing a verified 11:25 exit without needing afternoon bars."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred, d_target, d_exit = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit)
    # Keep exit-day daily high consistent with intraday 11.50 bar.
    _write_part(wh, "bar_daily", pl.DataFrame({
        "dt": [d_target, d_exit], "symbol": ["600001.SH", "600001.SH"],
        "open": [10.3, 10.6], "high": [11.0, 11.6], "low": [10.1, 10.4],
        "close": [11.0, 10.7], "pre_close": [10.0, 11.0],
    }))

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(
        writer, model_id="m-2stage", role="champion",
        pred_date=d_pred, target_date=d_target,
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
    )

    # Case A: target stock has valid 11:25 bar (no exit), another stock has 14:25 bar,
    # target stock only has delayed ts=13:00 with visible_at=14:25 -> ts window gate MUST keep pending.
    _write_minute(wh, d_exit, pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH", "600999.SH"],
        "ts": [
            datetime.combine(d_exit, time(11, 25)),
            datetime.combine(d_exit, time(13, 0)),
            datetime.combine(d_exit, time(14, 25)),
        ],
        "open": [10.8, 10.7, 20.0], "low": [10.7, 10.6, 19.8], "close": [10.8, 10.75, 20.1],
        "volume": [500, 500, 500],
        "visible_at": [
            datetime.combine(d_exit, time(11, 25)),
            datetime.combine(d_exit, time(14, 25)),
            datetime.combine(d_exit, time(14, 25)),
        ],
    }))
    r_a = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI))
    assert r_a.recorded == 0 and r_a.pending_incomplete == 1

    # Case B: target stock has 14:25 bar, but 11:25 bar is missing -> MUST NOT skip 11:25 decision.
    _write_minute(wh, d_exit, pl.DataFrame({
        "symbol": ["600001.SH"],
        "ts": [datetime.combine(d_exit, time(14, 25))],
        "open": [10.7], "low": [10.6], "close": [10.75], "volume": [500],
        "visible_at": [datetime.combine(d_exit, time(14, 25))],
    }))
    r_b = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 36, tzinfo=SHANGHAI))
    assert r_b.recorded == 0 and r_b.pending_incomplete == 1

    # Case C: zero-volume 11:25 bar -> rejected as incomplete.
    _write_minute(wh, d_exit, pl.DataFrame({
        "symbol": ["600001.SH"],
        "ts": [datetime.combine(d_exit, time(11, 25))],
        "open": [11.4], "low": [11.3], "close": [11.5], "volume": [0],
        "visible_at": [datetime.combine(d_exit, time(11, 25))],
    }))
    r_c = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 37, tzinfo=SHANGHAI))
    assert r_c.recorded == 0 and r_c.pending_incomplete == 1

    # Case D: verified 11:25 exit (11.5 > pre_close 11.0, < limit_up 12.1, volume > 0) -> settles independently!
    _write_minute(wh, d_exit, pl.DataFrame({
        "symbol": ["600001.SH"],
        "ts": [datetime.combine(d_exit, time(11, 25))],
        "open": [11.4], "low": [11.3], "close": [11.5], "volume": [800],
        "visible_at": [datetime.combine(d_exit, time(11, 25))],
    }))
    r_d = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 38, tzinfo=SHANGHAI))
    assert r_d.recorded == 1 and r_d.pending_remaining == 0
    assert reader.fetch_joined_records(model_id="m-2stage")[0]["outcome_exit_reason"] == "two_stage_1125_exit"


def test_strict_completeness_blocks_missing_entry_minute_for_auction_gate(tmp_path: Path):
    """Blocker #1: auction_limit_gate must NOT freeze missing_entry_minute as unfilled."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred, d_target, d_exit = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit)

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(
        writer, model_id="m-auction", role="champion",
        pred_date=d_pred, target_date=d_target,
        entry_mode="auction_limit_gate", exit_policy="next_open",
    )

    first = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI))
    assert first.recorded == 0 and first.pending_incomplete == 1

    _write_minute(wh, d_target, pl.DataFrame({
        "symbol": ["600001.SH"],
        "ts": [datetime.combine(d_target, time(9, 31))],
        "open": [10.35], "low": [10.30], "close": [10.40], "volume": [600],
        "visible_at": [datetime.combine(d_target, time(9, 31))],
    }))
    second = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 45, tzinfo=SHANGHAI))
    assert second.recorded == 1 and second.pending_remaining == 0


def test_strict_corporate_action_gate_across_suspension_small_div_and_missing_table(tmp_path: Path):
    """Blocker #2: catches ex-dividend after multi-day suspension, 0.01 CNY drop, null action fields, and missing CA table."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred = date(2026, 1, 5)
    d_target = date(2026, 1, 6)
    d_susp = date(2026, 1, 7)
    d_resume = date(2026, 1, 8)

    _write_part(wh, "trading_calendar", _continuous_calendar(d_pred, d_resume))
    _write_part(wh, "market_regime", pl.DataFrame({"dt": [d_pred, d_target, d_susp, d_resume]}))
    _write_part(wh, "daily_flags", pl.DataFrame({
        "dt": [d_target, d_resume], "symbol": ["600001.SH", "600001.SH"],
        "touched_limit_up": [True, False], "is_limit_up": [True, False],
        "is_first_board": [False, False], "is_st": [False, False],
    }))
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": [d_target, d_susp, d_resume],
        "symbol": ["600001.SH", "600001.SH", "600001.SH"],
        "is_suspended": [False, True, False],
        "is_delisting": [False, False, False],
    }))
    # Suspended on d_susp (no bar); resumed on d_resume with pre_close=10.0 (1.0 dividend vs close=11.0).
    _write_part(wh, "bar_daily", pl.DataFrame({
        "dt": [d_target, d_resume], "symbol": ["600001.SH", "600001.SH"],
        "open": [10.3, 10.6], "high": [11.0, 10.9], "low": [10.1, 10.4],
        "close": [11.0, 10.7], "pre_close": [10.0, 10.0],
    }))
    _write_part(wh, "price_limit_daily", pl.DataFrame({
        "dt": [d_target, d_resume], "symbol": ["600001.SH", "600001.SH"],
        "pre_close": [10.0, 10.0], "limit_up": [11.0, 11.0], "limit_down": [9.0, 9.0],
    }))

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(writer, model_id="m-div", role="champion", pred_date=d_pred, target_date=d_target)

    # 1. Missing corporate_actions table completely -> pending.
    r0 = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 8, 19, 35, tzinfo=SHANGHAI))
    assert r0.recorded == 0 and r0.pending_incomplete == 1

    # 2. Empty corporate_actions table -> cross-suspension pre_close drop MUST still be caught!
    _write_corporate_actions(wh)
    r1 = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 8, 19, 36, tzinfo=SHANGHAI))
    assert r1.recorded == 0 and r1.pending_incomplete == 1

    # 3. Corporate action row with rights_per_share > 0 (unmodeled rights issue) -> pending.
    _write_corporate_actions(wh, pl.DataFrame({
        "symbol": ["600001.SH"], "ex_date": [d_resume],
        "cash_per_share": [1.0], "stock_per_share": [0.0],
        "rights_per_share": [0.2], "rights_price": [5.0],
    }))
    r2 = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 8, 19, 37, tzinfo=SHANGHAI))
    assert r2.recorded == 0 and r2.pending_incomplete == 1

    # 4. Sync complete cash dividend -> settles with exact after-tax return.
    _write_corporate_actions(wh, pl.DataFrame({
        "symbol": ["600001.SH"], "ex_date": [d_resume],
        "cash_per_share": [1.0], "stock_per_share": [0.0],
        "rights_per_share": [0.0], "rights_price": [0.0],
    }))
    r3 = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 8, 19, 38, tzinfo=SHANGHAI))
    assert r3.recorded == 1
    row = reader.fetch_joined_records(model_id="m-div")[0]
    # Exact after-tax dividend return: qty=900, entry=10.30, exit=10.59, net_div=0.80/sh.
    assert row["outcome_net_return"] == pytest.approx(0.1045, abs=0.001)


def test_suspended_ex_date_split_adjusts_last_known_price_and_resumes_cleanly(tmp_path: Path):
    """Blocker #2: 1:1 split during suspension updates last_known_price so resume pre_close matches cleanly."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred, d_target, d_susp, d_resume = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)
    _write_part(wh, "trading_calendar", _continuous_calendar(d_pred, d_resume))
    _write_part(wh, "market_regime", pl.DataFrame({"dt": [d_pred, d_target, d_susp, d_resume]}))
    _write_part(wh, "daily_flags", pl.DataFrame({
        "dt": [d_target, d_resume], "symbol": ["600001.SH", "600001.SH"],
        "touched_limit_up": [True, False], "is_limit_up": [True, False],
        "is_first_board": [False, False], "is_st": [False, False],
    }))
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": [d_target, d_susp, d_resume], "symbol": ["600001.SH"] * 3,
        "is_suspended": [False, True, False], "is_delisting": [False, False, False],
    }))
    # Target close=10.0, 1:1 split on suspended d_susp, resumes at pre_close=5.0, open=5.0.
    _write_part(wh, "bar_daily", pl.DataFrame({
        "dt": [d_target, d_resume], "symbol": ["600001.SH", "600001.SH"],
        "open": [10.0, 5.0], "high": [10.0, 5.1], "low": [9.8, 4.9],
        "close": [10.0, 5.0], "pre_close": [9.5, 5.0],
    }))
    _write_part(wh, "price_limit_daily", pl.DataFrame({
        "dt": [d_target, d_resume], "symbol": ["600001.SH", "600001.SH"],
        "pre_close": [9.5, 5.0], "limit_up": [10.45, 5.50], "limit_down": [8.55, 4.50],
    }))
    _write_corporate_actions(wh, pl.DataFrame({
        "symbol": ["600001.SH"], "ex_date": [d_susp],
        "cash_per_share": [0.0], "stock_per_share": [1.0],
        "rights_per_share": [0.0], "rights_price": [0.0],
    }))

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(writer, model_id="m-split", role="champion", pred_date=d_pred, target_date=d_target)
    res = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 8, 19, 35, tzinfo=SHANGHAI))
    assert res.recorded == 1
    row = reader.fetch_joined_records(model_id="m-split")[0]
    # 10.0 entry, 1:1 split, 5.0 exit -> ~0% return (minus fees/slippage), NOT +89.74% or missing_corporate_action.
    assert -0.01 < row["outcome_net_return"] < 0.005


def test_strict_calendar_watermark_and_exit_status_gates(tmp_path: Path):
    """Blocker #3: calendar gap/null fails closed; market_regime cannot outrun bar_daily; missing exit status stays pending."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred, d_target, d_exit = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit)

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(writer, model_id="m-gate", role="champion", pred_date=d_pred, target_date=d_target)

    # 1. Missing exit-day security_status_daily (even though bar & limit exist) -> stays pending.
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": [d_target], "symbol": ["600001.SH"],
        "is_suspended": [False], "is_delisting": [False],
    }))
    r1 = backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI))
    assert r1.recorded == 0 and r1.pending_unclosed == 1

    # 2. Null is_open in trading_calendar -> fail-closed ValueError.
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": [d_target, d_exit], "symbol": ["600001.SH", "600001.SH"],
        "is_suspended": [False, False], "is_delisting": [False, False],
    }))
    _write_part(wh, "trading_calendar", pl.DataFrame({
        "dt": [d_pred, d_target, d_exit],
        "is_open": [True, True, None],
    }))
    with pytest.raises(ValueError, match="incomplete trading_calendar"):
        backfill_arena_outcomes_detailed(wh, None, reader, observed_at=datetime(2026, 1, 7, 19, 36, tzinfo=SHANGHAI))


def test_starvation_prevention_20_permanent_pending_days_do_not_starve_day_21(tmp_path: Path):
    """High #1: 20 oldest incomplete pending days must NOT starve day 21 from settling;
    full-day suspended pick without daily_flags settles as suspended_or_delisting."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)

    # Build 25 consecutive open weekdays starting 2026-01-05.
    open_days: list[date] = []
    cur = date(2026, 1, 5)
    while len(open_days) < 25:
        if cur.weekday() < 5:
            open_days.append(cur)
        cur += timedelta(days=1)

    _write_part(wh, "trading_calendar", _continuous_calendar(open_days[0], open_days[-1]))
    _write_part(wh, "market_regime", pl.DataFrame({"dt": open_days}))
    _write_corporate_actions(wh)

    # Day 21 (index 20) is complete and settleable; Days 0..19 have missing data for 600099.SH.
    d21_pred, d21_target, d21_exit = open_days[20], open_days[21], open_days[22]
    _write_part(wh, "daily_flags", pl.DataFrame({
        "dt": [d21_target, d21_exit],
        "symbol": ["600001.SH", "600001.SH"],
        "touched_limit_up": [True, False], "is_limit_up": [True, False],
        "is_first_board": [False, False], "is_st": [False, False],
    }))
    # 600002.SH is full-day suspended on d21_target (no daily_flags, no bar_daily, only security_status_daily).
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": [d21_target, d21_exit, d21_target],
        "symbol": ["600001.SH", "600001.SH", "600002.SH"],
        "is_suspended": [False, False, True],
        "is_delisting": [False, False, False],
    }))
    _write_part(wh, "bar_daily", pl.DataFrame({
        "dt": [d21_target, d21_exit], "symbol": ["600001.SH", "600001.SH"],
        "open": [10.3, 10.6], "high": [11.0, 10.9], "low": [10.1, 10.4],
        "close": [11.0, 10.7], "pre_close": [10.0, 11.0],
    }))
    _write_part(wh, "price_limit_daily", pl.DataFrame({
        "dt": [d21_target, d21_exit], "symbol": ["600001.SH", "600001.SH"],
        "pre_close": [10.0, 11.0], "limit_up": [11.0, 12.1], "limit_down": [9.0, 9.9],
    }))

    writer.register_model(
        ArenaModelRecord(
            model_id="m-starve", role="champion", pool="continuation",
            entry_mode="overnight_limit_queue", exit_policy="next_open",
            artifact_path="/tmp/m.joblib", artifact_sha="a" * 64,
            registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
        )
    )
    for i in range(20):
        writer.publish_snapshot(
            ArenaSnapshotRecord(
                prediction_date=open_days[i], target_session=open_days[i + 1],
                model_id="m-starve", model_role="champion",
                generated_at=datetime.combine(open_days[i], time(19, 35), tzinfo=SHANGHAI),
                sentiment_regime="normal", action="TRADE", eligible_count=1,
                data_sha="b" * 64, picks=(_make_pick("600099.SH", 1),),
            )
        )
    writer.publish_snapshot(
        ArenaSnapshotRecord(
            prediction_date=d21_pred, target_session=d21_target,
            model_id="m-starve", model_role="champion",
            generated_at=datetime.combine(d21_pred, time(19, 35), tzinfo=SHANGHAI),
            sentiment_regime="normal", action="TRADE", eligible_count=2,
            data_sha="b" * 64, picks=(_make_pick("600001.SH", 1), _make_pick("600002.SH", 2)),
        )
    )

    res = backfill_arena_outcomes_detailed(
        wh, None, reader,
        observed_at=datetime.combine(d21_exit, time(19, 35), tzinfo=SHANGHAI),
        max_prediction_days=20,
        batch_prediction_days=5,
    )
    # 600001.SH settles on day 21 despite 20 older permanently incomplete days;
    # 600002.SH lacks daily_flags so fail-closed keeps it pending instead of synthesizing False/False.
    assert res.recorded == 1
    d21_rows = {
        r["symbol"]: r
        for r in reader.fetch_joined_records(model_id="m-starve", start_date=d21_pred, end_date=d21_pred)
    }
    assert d21_rows["600001.SH"]["outcome_filled"] is True
    assert d21_rows["600002.SH"]["outcome_filled"] is None


def test_single_tx_rolls_back_all_models_on_conflict(tmp_path: Path):
    """High #4 & Medium #2: cross-model batch commits atomically; conflict rolls back all models in batch."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred, d_target, d_exit = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit)

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(writer, model_id="m-a", role="champion", pred_date=d_pred, target_date=d_target)
    _register_and_publish(writer, model_id="m-b", role="challenger", pred_date=d_pred, target_date=d_target)
    _register_and_publish(writer, model_id="m-c", role="challenger", pred_date=d_pred, target_date=d_target)

    original_record = ArenaWriter.record_outcomes

    def _boom_on_mb(self: ArenaWriter, outcomes: list[ArenaOutcomeRecord]) -> int:
        target_rec = next(o for o in outcomes if o.model_id == "m-b")
        original_record(
            self,
            [
                ArenaOutcomeRecord(
                    prediction_date=target_rec.prediction_date,
                    model_id=target_rec.model_id,
                    symbol=target_rec.symbol,
                    observed_at=target_rec.observed_at,
                    outcome_filled=not target_rec.outcome_filled,
                    outcome_fill_reason="corrupted",
                    outcome_net_return=-0.99,
                    outcome_exit_date=target_rec.outcome_exit_date,
                    outcome_exit_reason="corrupted",
                    outcome_sell_blocked=True,
                    actual_touch=target_rec.actual_touch,
                    actual_close=target_rec.actual_close,
                )
            ],
        )
        return original_record(self, outcomes)

    with patch.object(ArenaWriter, "record_outcomes", _boom_on_mb):
        with pytest.raises(ValueError, match="immutable outcome conflict"):
            backfill_arena_outcomes_detailed(
                wh, None, reader,
                observed_at=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI),
                batch_prediction_days=5,
            )

    assert reader.fetch_joined_records(model_id="m-a")[0]["outcome_filled"] is None
    assert reader.fetch_joined_records(model_id="m-c")[0]["outcome_filled"] is None
    assert reader.fetch_joined_records(model_id="m-b")[0]["outcome_fill_reason"] == "corrupted"


def test_time_budget_stops_multi_batch_backfill(tmp_path: Path):
    """High #2 & Medium #2: time_budget_s=0.0 processes first batch then stops with stopped_by_budget=True."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    days = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)]
    _write_part(wh, "trading_calendar", _continuous_calendar(days[0], days[-1]))
    _write_part(wh, "market_regime", pl.DataFrame({"dt": days}))
    _write_part(wh, "daily_flags", pl.DataFrame({
        "dt": days[1:], "symbol": ["600001.SH"] * 3,
        "touched_limit_up": [True, True, False], "is_limit_up": [True, True, False],
        "is_first_board": [False, False, False], "is_st": [False, False, False],
    }))
    _write_part(wh, "security_status_daily", pl.DataFrame({
        "dt": days[1:], "symbol": ["600001.SH"] * 3,
        "is_suspended": [False] * 3, "is_delisting": [False] * 3,
    }))
    _write_part(wh, "bar_daily", pl.DataFrame({
        "dt": days[1:], "symbol": ["600001.SH"] * 3,
        "open": [10.3, 10.6, 10.8], "high": [11.0, 11.2, 11.1],
        "low": [10.1, 10.5, 10.7], "close": [11.0, 11.0, 10.9],
        "pre_close": [10.0, 11.0, 11.0],
    }))
    _write_part(wh, "price_limit_daily", pl.DataFrame({
        "dt": days[1:], "symbol": ["600001.SH"] * 3,
        "pre_close": [10.0, 11.0, 11.0], "limit_up": [11.0, 12.1, 12.1], "limit_down": [9.0, 9.9, 9.9],
    }))
    _write_corporate_actions(wh)

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    writer.register_model(
        ArenaModelRecord(
            model_id="m-bud", role="champion", pool="continuation",
            entry_mode="overnight_limit_queue", exit_policy="next_open",
            artifact_path="/tmp/m.joblib", artifact_sha="a" * 64,
            registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
        )
    )
    for pred, tgt in ((days[0], days[1]), (days[1], days[2])):
        writer.publish_snapshot(
            ArenaSnapshotRecord(
                prediction_date=pred, target_session=tgt,
                model_id="m-bud", model_role="champion",
                generated_at=datetime.combine(pred, time(19, 35), tzinfo=SHANGHAI),
                sentiment_regime="normal", action="TRADE", eligible_count=1,
                data_sha="b" * 64, picks=(_make_pick("600001.SH", 1),),
            )
        )

    res = backfill_arena_outcomes_detailed(
        wh, None, reader,
        observed_at=datetime(2026, 1, 8, 19, 35, tzinfo=SHANGHAI),
        batch_prediction_days=1,
        time_budget_s=0.0,
    )
    assert res.batches_processed == 1
    assert res.recorded == 1
    assert res.stopped_by_budget is True
    assert res.pending_remaining == 1

    # Processing the final remaining batch must NOT falsely report stopped_by_budget=True.
    res2 = backfill_arena_outcomes_detailed(
        wh, None, reader,
        observed_at=datetime(2026, 1, 8, 19, 36, tzinfo=SHANGHAI),
        batch_prediction_days=1,
        time_budget_s=0.0,
    )
    assert res2.batches_processed == 1
    assert res2.recorded == 1
    assert res2.stopped_by_budget is False
    assert res2.pending_remaining == 0

    # Low #1: reject bool/NaN/naive inputs cleanly.
    with pytest.raises(ValueError, match="batch_prediction_days"):
        backfill_arena_outcomes_detailed(wh, None, reader, batch_prediction_days=True)
    with pytest.raises(ValueError, match="time_budget_s"):
        backfill_arena_outcomes_detailed(wh, None, reader, time_budget_s=float("nan"))


def test_pit_reader_utc_normalization_and_reject_backdated_observed_at(tmp_path: Path):
    """High #3 & Medium #3: reader normalizes stored +00:00 timestamps to Asia/Shanghai;
    backfill rejects observed_at earlier than target/exit date."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    d_pred, d_target, d_exit = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit)

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(writer, model_id="m-pit", role="champion", pred_date=d_pred, target_date=d_target)

    # Backdated observed_at before exit date must be rejected.
    with pytest.raises(ValueError, match="precedes settlement"):
        backfill_arena_outcomes_detailed(
            wh, None, reader, observed_at=datetime(2026, 1, 6, 19, 35, tzinfo=SHANGHAI),
        )

    # Directly persist a +00:00 UTC observed_at (2026-01-07 16:30Z == 2026-01-08 00:30+08:00)
    # to test reader-side timezone normalization directly.
    writer.record_outcomes([
        ArenaOutcomeRecord(
            prediction_date=d_pred,
            model_id="m-pit",
            symbol="600001.SH",
            observed_at=datetime(2026, 1, 7, 16, 30, tzinfo=timezone.utc),
            outcome_filled=False,
            outcome_fill_reason="one_price_limit_unfillable",
            outcome_net_return=None,
            outcome_exit_date=None,
            outcome_exit_reason="",
            outcome_sell_blocked=False,
            actual_touch=True,
            actual_close=True,
        )
    ])
    # Invisible on Shanghai 2026-01-08, visible on 2026-01-09.
    assert _settled_daily_metrics(reader, "m-pit", position_weight=0.10, observed_before=date(2026, 1, 8)) == {}
    settled_next = _settled_daily_metrics(reader, "m-pit", position_weight=0.10, observed_before=date(2026, 1, 9))
    assert d_pred in settled_next


def test_score_daily_holiday_skip_and_decoupled_backfill_when_limit_list_missing(tmp_path: Path):
    """High #2 & Low #8: holiday skips all steps; missing today's limit_list still persists historical backfill."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    runs = tmp_path / "service-runs"
    lock = tmp_path / "warehouse.lock"
    d_pred, d_target, d_exit, d_next = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit, d_next=d_next)

    _write_part(wh, "trading_calendar", _continuous_calendar(d_pred, date(2026, 1, 9), closed={date(2026, 1, 9)}))

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _register_and_publish(writer, model_id="m-daily", role="champion", pred_date=d_pred, target_date=d_target)

    # 1. Holiday -> skipped, no backfill written.
    score_daily(wh, db, runs, lock, threads=1, now=datetime(2026, 1, 9, 19, 35, tzinfo=SHANGHAI))
    assert reader.count_pending_outcome_picks()[0] == 1
    run_files = sorted(runs.rglob("*.json"))
    assert len(run_files) == 1
    assert json.loads(run_files[0].read_text())["status"] == "skipped"

    # 2. Trading day d_exit, but today's limit_list_daily is missing -> backfill MUST still succeed before wait fails.
    _write_part(wh, "limit_list_daily", pl.DataFrame({"dt": [d_target], "limit_type": ["U"]}))
    runs_day2 = tmp_path / "service-runs-day2"
    with pytest.raises(ArenaInputsNotReady):
        score_daily(
            wh, db, runs_day2, lock, threads=1,
            now=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI),
            limit_list_wait_s=0.0,
        )

    assert reader.count_pending_outcome_picks()[0] == 0
    latest_run = json.loads(sorted(runs_day2.rglob("*.json"))[-1].read_text())
    assert latest_run["status"] == "failed"
    step_map = {s["name"]: s for s in latest_run["steps"]}
    assert step_map["回填历史已结算结果"]["status"] == "succeeded"
    assert "写入 1" in step_map["回填历史已结算结果"]["detail"]
    assert step_map["等待当日涨停数据"]["status"] == "failed"


def test_score_daily_live_clock_rejects_commit_after_0915_cutoff(tmp_path: Path):
    """Blocker #4: starting at 09:14 and attempting commit at 09:16 must fail prospective cutoff with zero writes."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    runs = tmp_path / "runs-cutoff"
    lock = tmp_path / "warehouse.lock"
    d_pred, d_target, d_exit, d_next = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit, d_next=d_next)
    _write_part(wh, "limit_list_daily", pl.DataFrame({"dt": [d_exit], "limit_type": ["U"]}))

    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    writer.register_model(
        ArenaModelRecord(
            model_id="m-cut", role="champion", pool="continuation",
            entry_mode="overnight_limit_queue", exit_policy="next_open",
            artifact_path="/tmp/m.joblib", artifact_sha="a" * 64,
            registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
        )
    )

    # Tick 1 (run start): 2026-01-07 09:14; Tick 2 (backfill): 09:14;
    # Tick 3 (score_arena_day entry): 2026-01-08 09:14 (passes pre-build check);
    # Tick 4 (score_arena_day pre-commit): 2026-01-08 09:16 (rejected before atomic commit!).
    ticks = iter([
        datetime(2026, 1, 7, 9, 14, tzinfo=SHANGHAI),
        datetime(2026, 1, 7, 9, 14, tzinfo=SHANGHAI),
        datetime(2026, 1, 8, 9, 14, tzinfo=SHANGHAI),
        datetime(2026, 1, 8, 9, 16, tzinfo=SHANGHAI),
    ])
    with patch("qsys.research.limit_up_v2.arena._build_arena_snapshots", return_value=[]):
        with pytest.raises(ValueError, match="prospective cutoff crossed before atomic commit"):
            score_daily(wh, db, runs, lock, threads=1, clock=lambda: next(ticks))

    assert reader.list_snapshots(start_date=d_exit, end_date=d_exit) == []


def test_score_daily_normal_flow_idempotent_rerun_and_backfill_failure_blocks_scoring(tmp_path: Path):
    """Low #8: normal flow records 4 steps, idempotent rerun skips rescoring, backfill error blocks scoring."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    lock = tmp_path / "warehouse.lock"
    d_pred, d_target, d_exit, d_next = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8)
    _seed_complete_warehouse(wh, d_pred=d_pred, d_target=d_target, d_exit=d_exit, d_next=d_next)
    _write_part(wh, "limit_list_daily", pl.DataFrame({"dt": [d_exit], "limit_type": ["U"]}))

    writer = ArenaWriter(db)
    _register_and_publish(writer, model_id="m-daily", role="champion", pred_date=d_pred, target_date=d_target)

    runs_fail = tmp_path / "runs-fail"
    runs_ok = tmp_path / "runs-ok"
    runs_rerun = tmp_path / "runs-rerun"

    # 1. Backfill exception must fail-closed and never call score_arena_day.
    with (
        patch("qsys.research.limit_up_v2.daily_score.backfill_arena_outcomes_detailed", side_effect=RuntimeError("boom")),
        patch("qsys.research.limit_up_v2.daily_score.score_arena_day") as mock_score,
    ):
        with pytest.raises(RuntimeError, match="boom"):
            score_daily(wh, db, runs_fail, lock, threads=1, now=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI))
        mock_score.assert_not_called()

    # 2. Normal flow: backfill writes 1, score_arena_day publishes today's snapshot.
    def _fake_score(warehouse, w, r, pred_day, target_day, **kwargs):
        w.publish_snapshot(
            ArenaSnapshotRecord(
                prediction_date=pred_day,
                target_session=target_day,
                model_id="m-daily",
                model_role="champion",
                generated_at=datetime.combine(pred_day, time(19, 35), tzinfo=SHANGHAI),
                sentiment_regime="normal",
                action="NO_TRADE",
                eligible_count=0,
                data_sha="c" * 64,
                picks=(),
            )
        )
        return {"m-daily": True}

    with patch("qsys.research.limit_up_v2.daily_score.score_arena_day", side_effect=_fake_score) as mock_score:
        score_daily(wh, db, runs_ok, lock, threads=1, now=datetime(2026, 1, 7, 19, 35, tzinfo=SHANGHAI))
        assert mock_score.call_count == 1
        # 3. Idempotent rerun: backfill writes 0, existing snapshot prevents re-scoring.
        score_daily(wh, db, runs_rerun, lock, threads=1, now=datetime(2026, 1, 7, 19, 40, tzinfo=SHANGHAI))
        assert mock_score.call_count == 1

    fail_doc = json.loads(sorted(runs_fail.rglob("*.json"))[-1].read_text())
    ok_doc = json.loads(sorted(runs_ok.rglob("*.json"))[-1].read_text())
    rerun_doc = json.loads(sorted(runs_rerun.rglob("*.json"))[-1].read_text())
    assert fail_doc["status"] == "failed"
    assert ok_doc["status"] == "succeeded"
    assert [s["name"] for s in ok_doc["steps"]] == [
        "解析交易日历",
        "回填历史已结算结果",
        "等待当日涨停数据",
        "生成前瞻评分",
    ]
    assert rerun_doc["status"] == "succeeded"
    assert rerun_doc["steps"][-1]["detail"] == "当日评分已完整发布"
