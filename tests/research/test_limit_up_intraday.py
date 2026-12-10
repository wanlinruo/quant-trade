"""Unit tests for Stage 2 (#817) shared intraday signals, causal backtest, and board replay."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path

import polars as pl
import pytest

from qsys.data.board.store import BOARD_SCHEMA
from qsys.research.limit_up_v2.board_replay import (
    aggregate_series_to_synthetic_1m,
    audit_board_minute_parity,
    list_unpruned_compacted_days,
)
from qsys.research.limit_up_v2.intraday_backtest import (
    IntradayBacktestConfig,
    run_intraday_signal_backtest,
)
from qsys.research.limit_up_v2.intraday_signals import (
    IntradaySignalConfig,
    IntradaySignalEvent,
    IntradaySignalState,
    is_valid_decision_time,
    step_intraday_signal_state,
)


def _ev(
    *,
    symbol: str = "000001.SZ",
    ts: datetime,
    visible_at: datetime | None = None,
    open_px: float,
    high: float,
    low: float,
    close: float,
    bar_amount: float = 2_000_000.0,
    cum_amount: float = 60_000_000.0,
    day_open: float = 10.50,
    pre_close: float = 10.00,
    limit_up: float = 11.00,
    limit_pct: float = 0.10,
    ref_daily_amount: float = 100_000_000.0,
    sector_sealed_count: int = 0,
    market_sealed_count: int = 10,
    market_seal_rate: float | None = 0.70,
) -> IntradaySignalEvent:
    return IntradaySignalEvent(
        symbol=symbol,
        ts=ts,
        visible_at=visible_at or ts,
        open=open_px,
        high=high,
        low=low,
        close=close,
        volume=100_000.0,
        bar_amount=bar_amount,
        cum_amount=cum_amount,
        day_open=day_open,
        pre_close=pre_close,
        limit_up=limit_up,
        limit_pct=limit_pct,
        ref_daily_amount=ref_daily_amount,
        sector_sealed_count=sector_sealed_count,
        market_sealed_count=market_sealed_count,
        market_seal_rate=market_seal_rate,
    )


def test_broken_reseal_strict_cross_bar_and_debounce_invariants():
    cfg = IntradaySignalConfig(
        mode="continuation_broken_reseal",
        divergence_min_drop=0.01,
        reseal_min_cum_turnover_ratio=0.50,
        reseal_min_limit_frac=0.80,
        reseal_max_limit_frac=0.995,
        reseal_min_vol_ratio=2.0,
    )
    d = date(2026, 6, 1)
    st = IntradaySignalState()

    # Bar 1 (09:31): straight-line rally from +5% to limit_up (11.00) in ONE bar.
    # Audit High-2: must NOT use bar 1's low (10.50) to claim divergence!
    st, dec = step_intraday_signal_state(
        st,
        _ev(ts=datetime.combine(d, time(9, 31)), open_px=10.50, high=11.00, low=10.50, close=11.00),
        cfg,
    )
    assert dec is None
    assert st.seen_limit_touch is True
    assert st.seen_divergence is False

    # Bar 2 (09:32): tiny flicker below limit (10.95 = -0.5% < 1.0% debounce) -> NOT divergence (#674)
    st, dec = step_intraday_signal_state(
        st,
        _ev(ts=datetime.combine(d, time(9, 32)), open_px=11.00, high=11.00, low=10.95, close=10.96),
        cfg,
    )
    assert dec is None
    assert st.seen_divergence is False

    # Bar 3 (09:33): genuine drop to 10.85 (-1.5% >= 1.0%), closes back at 10.90.
    # Divergence confirmed on bar 3, so CANNOT trigger on bar 3 itself (strict cross-bar).
    st, dec = step_intraday_signal_state(
        st,
        _ev(ts=datetime.combine(d, time(9, 33)), open_px=10.96, high=10.96, low=10.85, close=10.90),
        cfg,
    )
    assert dec is None
    assert st.seen_divergence is True
    assert st.divergence_bar_index == 3

    # Bar 4 (09:34): volume surge back to 10.92 (+9.2%, in [8.0%, 9.95%)) -> TRIGGERS!
    st, dec = step_intraday_signal_state(
        st,
        _ev(
            ts=datetime.combine(d, time(9, 34)),
            open_px=10.89,
            high=10.94,
            low=10.88,
            close=10.92,
            bar_amount=2_000_000.0,   # ref/240 = 416k -> vol_ratio ~ 4.8 >= 2.0
            cum_amount=60_000_000.0,  # 0.60 >= 0.50
        ),
        cfg,
    )
    assert dec is not None
    assert dec.decision_at == datetime.combine(d, time(9, 34))
    assert dec.reason == "broken_board_reseal_triggered"
    assert st.triggered is True

    # Bar 5: idempotent — never triggers a second time
    st2, dec2 = step_intraday_signal_state(
        st,
        _ev(ts=datetime.combine(d, time(9, 35)), open_px=10.92, high=10.95, low=10.90, close=10.94),
        cfg,
    )
    assert dec2 is None
    assert st2 == st


def test_lunch_window_causality_and_invalid_config_guards():
    assert is_valid_decision_time(time(11, 29), earliest=time(9, 32), latest=time(14, 30)) is True
    assert is_valid_decision_time(time(11, 30), earliest=time(9, 32), latest=time(14, 30)) is False
    assert is_valid_decision_time(time(13, 0), earliest=time(9, 32), latest=time(14, 30)) is False
    assert is_valid_decision_time(time(13, 1), earliest=time(9, 32), latest=time(14, 30)) is True

    cfg = IntradaySignalConfig()
    with pytest.raises(ValueError, match="non-causal"):
        step_intraday_signal_state(
            IntradaySignalState(),
            _ev(
                ts=datetime(2026, 6, 1, 9, 35),
                visible_at=datetime(2026, 6, 1, 9, 34),
                open_px=10.5,
                high=10.6,
                low=10.4,
                close=10.55,
            ),
            cfg,
        )

    with pytest.raises(ValueError, match="finite"):
        IntradaySignalConfig(divergence_min_drop=math.nan)
    with pytest.raises(ValueError, match="invalid reseal"):
        IntradaySignalConfig(reseal_min_limit_frac=0.95, reseal_max_limit_frac=0.80)


def _write_synthetic_warehouse(
    root: Path,
    *,
    day: date,
    next_day: date,
    paid_style_ts: bool,
    exec_bar_sealed: bool = False,
    peer_sealed: bool = True,
) -> None:
    """Create minimal valid warehouse tables for causal intraday backtest & board parity tests."""
    # trading_calendar & market_regime
    cal_dir = root / "trading_calendar" / f"year={day.year}"
    cal_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "dt": [day - timedelta(days=1), day, next_day],
        "is_open": [True, True, True],
        "market": ["SSE", "SSE", "SSE"],
    }).write_parquet(cal_dir / "part.parquet")
    mr_dir = root / "market_regime" / f"year={day.year}"
    mr_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({"dt": [day - timedelta(days=1), day, next_day]}).write_parquet(mr_dir / "part.parquet")

    # bar_daily (day-1, day, next_day)
    bd_dir = root / "bar_daily" / f"year={day.year}"
    bd_dir.mkdir(parents=True, exist_ok=True)
    prev_d = day - timedelta(days=1)
    pl.DataFrame({
        "symbol": [
            "000001.SZ", "000002.SZ", "000003.SZ",
            "000001.SZ", "000002.SZ", "000003.SZ",
            "000001.SZ", "000002.SZ", "000003.SZ",
        ],
        "dt": [prev_d, prev_d, prev_d, day, day, day, next_day, next_day, next_day],
        "open": [9.5, 19.0, 9.5, 10.50, 22.00, 10.50, 11.20, 22.50, 11.20],
        "high": [10.0, 20.0, 10.0, 11.00, 22.00, 11.00, 11.50, 22.80, 11.50],
        "low": [9.4, 18.8, 9.4, 10.40, 22.00, 10.40, 11.00, 21.80, 11.00],
        "close": [10.0, 20.0, 10.0, 11.00, 22.00, 11.00, 11.30, 22.20, 11.30],
        "pre_close": [9.09, 18.18, 9.09, 10.00, 20.00, 10.00, 11.00, 22.00, 11.00],
        "volume": [1e7] * 9,
        "amount": [1e8] * 9,
    }).write_parquet(bd_dir / "part.parquet")

    # price_limit_daily
    pl_dir = root / "price_limit_daily" / f"year={day.year}"
    pl_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000001.SZ", "000002.SZ", "000003.SZ"],
        "dt": [day, day, day, next_day, next_day, next_day],
        "pre_close": [10.00, 20.00, 10.00, 11.00, 22.00, 11.00],
        "limit_up": [11.00, 22.00, 11.00, 12.10, 24.20, 12.10],
        "limit_down": [9.00, 18.00, 9.00, 9.90, 19.80, 9.90],
    }).write_parquet(pl_dir / "part.parquet")

    # daily_flags (000003.SZ is ST)
    df_dir = root / "daily_flags" / f"year={day.year}"
    df_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000001.SZ", "000002.SZ", "000003.SZ"],
        "dt": [day, day, day, next_day, next_day, next_day],
        "is_st": [False, False, True, False, False, True],
    }).write_parquet(df_dir / "part.parquet")

    # security_status_daily (is_suspended=True on 000001.SZ intentionally tests NO intraday halt leak!)
    ss_dir = root / "security_status_daily" / f"year={day.year}"
    ss_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000001.SZ", "000002.SZ", "000003.SZ"],
        "dt": [day, day, day, next_day, next_day, next_day],
        "is_suspended": [True, False, False, False, False, False],
        "is_delisting": [False, False, False, False, False, False],
    }).write_parquet(ss_dir / "part.parquet")

    # industry_membership (000001.SZ & 000002.SZ share SW01)
    ind_dir = root / "industry_membership"
    ind_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
        "l2_code": ["SW01", "SW01", "SW02"],
        "in_date": [date(2020, 1, 1)] * 3,
        "out_date": [None, None, None],
    }).write_parquet(ind_dir / "part.parquet")

    # bar_minute_1m for `day` and `next_day`
    def _mk_ts(d: date, t: time) -> tuple[datetime, datetime]:
        vis = datetime.combine(d, t)
        ts = vis - timedelta(minutes=1) if paid_style_ts else vis
        return ts, vis

    exec_open = 11.00 if exec_bar_sealed else 10.93
    exec_low = 11.00 if exec_bar_sealed else 10.90
    peer_px = 22.00 if peer_sealed else 20.50

    m_rows: list[dict[str, object]] = []
    # 000001.SZ: 09:31 touches 11.00, 09:32 drops to 10.85, 09:33 surges to 10.92 (triggers), 09:34 exec bar
    seq_001 = [
        (time(9, 31), 10.50, 11.00, 10.50, 11.00, 30_000_000.0),
        (time(9, 32), 11.00, 11.00, 10.85, 10.86, 25_000_000.0),
        (time(9, 33), 10.86, 10.94, 10.86, 10.92, 10_000_000.0),
        (time(9, 34), exec_open, 11.00, exec_low, 11.00, 8_000_000.0),
    ]
    for tm, o, h, l, c, amt in seq_001:
        ts, vis = _mk_ts(day, tm)
        m_rows.append({
            "symbol": "000001.SZ", "ts": ts, "visible_at": vis,
            "open": o, "high": h, "low": l, "close": c, "volume": 100_000.0, "amount": amt,
            "source": "paid" if paid_style_ts else "qmt",
        })
        m_rows.append({
            "symbol": "000002.SZ", "ts": ts, "visible_at": vis,
            "open": peer_px, "high": peer_px, "low": peer_px, "close": peer_px, "volume": 50_000.0, "amount": 5_000_000.0,
            "source": "paid" if paid_style_ts else "qmt",
        })
        m_rows.append({
            "symbol": "000003.SZ", "ts": ts, "visible_at": vis,
            "open": o, "high": h, "low": l, "close": c, "volume": 100_000.0, "amount": amt,
            "source": "paid" if paid_style_ts else "qmt",
        })

    m_dir = root / "bar_minute_1m" / f"year={day.year}" / f"date={day.strftime('%Y%m%d')}"
    m_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(m_rows).write_parquet(m_dir / "part.parquet")

    # Next-day exit minute bars (11:25 & 14:25) for two_stage_limit_hold
    nm_rows = []
    for tm in (time(9, 31), time(11, 25), time(14, 25)):
        ts, vis = _mk_ts(next_day, tm)
        nm_rows.append({
            "symbol": "000001.SZ", "ts": ts, "visible_at": vis,
            "open": 11.20, "high": 11.30, "low": 11.15, "close": 11.25, "volume": 100_000.0, "amount": 5_000_000.0,
            "source": "paid" if paid_style_ts else "qmt",
        })
    nm_dir = root / "bar_minute_1m" / f"year={next_day.year}" / f"date={next_day.strftime('%Y%m%d')}"
    nm_dir.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(nm_rows).write_parquet(nm_dir / "part.parquet")


def test_offline_backtest_paid_vs_qmt_parity_sealed_reject_and_st_guard(tmp_path: Path):
    day = date(2026, 6, 2)
    next_day = date(2026, 6, 3)
    prev_d = date(2026, 6, 1)

    wh_paid = tmp_path / "wh_paid"
    wh_qmt = tmp_path / "wh_qmt"
    wh_sealed = tmp_path / "wh_sealed"
    _write_synthetic_warehouse(wh_paid, day=day, next_day=next_day, paid_style_ts=True)
    _write_synthetic_warehouse(wh_qmt, day=day, next_day=next_day, paid_style_ts=False)
    _write_synthetic_warehouse(wh_sealed, day=day, next_day=next_day, paid_style_ts=False, exec_bar_sealed=True)

    cands = pl.DataFrame({
        "prediction_date": [prev_d, prev_d],
        "target_session": [day, day],
        "symbol": ["000001.SZ", "000003.SZ"],
        "amount": [100_000_000.0, 100_000_000.0],
    })
    cfg = IntradayBacktestConfig(
        signal=IntradaySignalConfig(mode="continuation_broken_reseal", min_sector_sealed=1),
        exit_policy="next_open",
        strict_completeness=False,
    )

    res_paid = run_intraday_signal_backtest(wh_paid, cands, cfg)
    res_qmt = run_intraday_signal_backtest(wh_qmt, cands, cfg)
    res_sealed = run_intraday_signal_backtest(wh_sealed, cands, cfg)

    r_paid = res_paid.filter(pl.col("symbol") == "000001.SZ").to_dicts()[0]
    r_qmt = res_qmt.filter(pl.col("symbol") == "000001.SZ").to_dicts()[0]
    r_st = res_qmt.filter(pl.col("symbol") == "000003.SZ").to_dicts()[0]
    r_sealed = res_sealed.filter(pl.col("symbol") == "000001.SZ").to_dicts()[0]

    # Exact cross-source visible_at parity between paid and qmt!
    assert r_paid["signal_triggered"] is True
    assert r_paid["outcome_filled"] is True
    assert r_paid["decision_at"] == r_qmt["decision_at"] == datetime.combine(day, time(9, 33))
    assert r_paid["exec_at"] == r_qmt["exec_at"] == datetime.combine(day, time(9, 34))
    assert r_paid["outcome_entry_price"] == r_qmt["outcome_entry_price"]
    assert r_paid["trigger_sector_sealed_count"] == 1
    assert r_paid["intraday_entry_to_close_ret"] is not None

    # ST stock rejected fail-closed
    assert r_st["outcome_filled"] is False
    assert r_st["outcome_fill_reason"] == "ineligible_st_or_delisting"

    # Next-minute one-price limit-up rejected fail-closed (zero winner's-curse)
    assert r_sealed["signal_triggered"] is True
    assert r_sealed["outcome_filled"] is False
    assert r_sealed["outcome_fill_reason"] == "exec_bar_sealed_at_limit"


def test_first_board_resonance_strict_loo_excludes_self(tmp_path: Path):
    day = date(2026, 6, 2)
    next_day = date(2026, 6, 3)
    prev_d = date(2026, 6, 1)

    wh_no_peer = tmp_path / "wh_no_peer"
    wh_with_peer = tmp_path / "wh_with_peer"
    _write_synthetic_warehouse(wh_no_peer, day=day, next_day=next_day, paid_style_ts=False, peer_sealed=False)
    _write_synthetic_warehouse(wh_with_peer, day=day, next_day=next_day, paid_style_ts=False, peer_sealed=True)

    cands = pl.DataFrame({
        "prediction_date": [prev_d],
        "target_session": [day],
        "symbol": ["000001.SZ"],
        "amount": [100_000_000.0],
    })
    cfg = IntradayBacktestConfig(
        signal=IntradaySignalConfig(
            mode="first_board_resonance_ignition",
            fb_min_sector_sealed=1,
            fb_min_limit_frac=0.55,
            fb_max_limit_frac=0.95,
            fb_min_vol_ratio=2.0,
        ),
        mainboard_only=True,
        exit_policy="next_open",
        strict_completeness=False,
    )

    r_no = run_intraday_signal_backtest(wh_no_peer, cands, cfg).to_dicts()[0]
    r_yes = run_intraday_signal_backtest(wh_with_peer, cands, cfg).to_dicts()[0]
    assert r_no["signal_triggered"] is False
    assert r_yes["signal_triggered"] is True
    assert r_yes["trigger_sector_sealed_count"] == 1


def test_board_15s_to_1m_aggregation_retention_and_parity_audit(tmp_path: Path):
    day = date(2026, 6, 2)
    pruned_day = date(2026, 5, 10)
    next_day = date(2026, 6, 3)
    wh = tmp_path / "wh"
    _write_synthetic_warehouse(wh, day=day, next_day=next_day, paid_style_ts=False)

    board_db = tmp_path / "board.sqlite3"
    with closing(sqlite3.connect(board_db)) as con:
        con.executescript(BOARD_SCHEMA)
        con.execute(
            "INSERT INTO day_meta (day, prepared_at, st_published, compacted_at) VALUES (?,?,?,?)",
            (pruned_day.isoformat(), "2026-05-10T09:00:00", 1, "2026-05-10T15:15:00"),
        )
        con.execute(
            "INSERT INTO series_retention (day, pruned_at, rows) VALUES (?,?,?)",
            (pruned_day.isoformat(), "2026-05-25T15:20:00", 1000),
        )
        con.execute(
            "INSERT INTO day_meta (day, prepared_at, st_published, compacted_at) VALUES (?,?,?,?)",
            (day.isoformat(), "2026-06-02T09:00:00", 1, "2026-06-02T15:15:00"),
        )
        con.execute(
            "INSERT INTO limits VALUES (?,?,?,?)",
            (day.isoformat(), "000001.SZ", 11.00, 9.00),
        )
        con.execute(
            "INSERT INTO board VALUES (?,?,?,?,?,?,?,?,?,?)",
            (day.isoformat(), "000001.SZ", "2026-06-02T09:30:45", "touch", "2026-06-02T09:30:45", 1, "sealed", "AI", 1, 1),
        )
        con.execute(
            "INSERT INTO snapshots (day, published_at, quotes, sealed, limit_down, touched, broken, seal_rate, rushing, missing_limit, seal_unknown) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (day.isoformat(), "2026-06-02T09:33:00", 5000, 15, 0, 20, 5, 0.75, 10, 0, 0),
        )
        # Pre-open 09:25 baseline + cumulative amount & volume 15s snapshots matching _write_synthetic_warehouse
        srows = [
            ("000001.SZ", "2026-06-02T09:25:05", "2026-06-02T09:25:00", 10.50, 10.50, 10.00, 0, 0.0, 10.50, 100, 100),
            ("000001.SZ", "2026-06-02T09:30:15", "2026-06-02T09:30:15", 10.50, 10.50, 10.00, 50_000, 10_000_000.0, 10.50, 100, 100),
            ("000001.SZ", "2026-06-02T09:30:45", "2026-06-02T09:30:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            ("000001.SZ", "2026-06-02T09:31:30", "2026-06-02T09:31:30", 10.85, 11.00, 10.00, 180_000, 55_000_000.0, 10.85, 200, 200),
            ("000001.SZ", "2026-06-02T09:32:15", "2026-06-02T09:32:15", 10.86, 11.00, 10.00, 200_000, 60_000_000.0, 10.86, 100, 100),
            ("000001.SZ", "2026-06-02T09:32:45", "2026-06-02T09:32:45", 10.92, 11.00, 10.00, 220_000, 65_000_000.0, 10.92, 100, 100),
        ]
        con.executemany(
            "INSERT INTO series VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(day.isoformat(), *r) for r in srows],
        )
        con.commit()

    eligible, skipped = list_unpruned_compacted_days(board_db)
    assert eligible == [day]
    assert skipped == [pruned_day]

    # Verify cumulative amount diffing into per-minute bar_amount
    synth = aggregate_series_to_synthetic_1m([
        {"at": r[2], "price": r[3], "volume": r[6], "amount": r[7], "bid1": r[8], "bid1_volume": r[9], "ask1_volume": r[10]}
        for r in srows
    ])
    assert len(synth) == 3
    assert synth[0]["bar_amount"] == pytest.approx(30_000_000.0)
    assert synth[1]["bar_amount"] == pytest.approx(25_000_000.0)
    assert synth[2]["bar_amount"] == pytest.approx(10_000_000.0)
    assert synth[2]["cum_amount"] == pytest.approx(65_000_000.0)

    parity = audit_board_minute_parity(
        wh,
        board_db,
        IntradaySignalConfig(mode="continuation_broken_reseal"),
    )
    assert parity["overlap_days_checked"] == [day.isoformat()]
    assert parity["pruned_or_incomplete_days_skipped"] == [pruned_day.isoformat()]
    assert parity["both_triggered"] == 1
    assert parity["jaccard_agreement_rate"] == 1.0
    assert parity["decision_time_diff_min_p50"] == 0.0
    assert parity["one_minute_seal_proxy_false_positive_rate"] == 0.0



def test_weak_to_strong_mode_and_lunch_break_state_advancement():
    cfg_w2s = IntradaySignalConfig(
        mode="continuation_weak_to_strong",
        w2s_gap_min=-0.02,
        w2s_gap_max_limit_frac=0.85,
        w2s_min_limit_frac=0.70,
        w2s_max_limit_frac=0.95,
        w2s_min_vol_ratio=2.5,
    )
    d = date(2026, 6, 4)

    # Bearish bar (close <= open) even with high volume must NOT trigger weak_to_strong (Audit Low-2)
    st, dec = step_intraday_signal_state(
        IntradaySignalState(),
        _ev(
            ts=datetime.combine(d, time(9, 35)),
            open_px=10.80,
            high=10.82,
            low=10.72,
            close=10.75,
            day_open=10.20,
            bar_amount=2_000_000.0,
        ),
        cfg_w2s,
    )
    assert dec is None

    # Bullish bar (close > open) with exact -2.0% open gap (Decimal boundary) triggers cleanly
    st, dec = step_intraday_signal_state(
        st,
        _ev(
            ts=datetime.combine(d, time(9, 36)),
            open_px=10.65,
            high=10.80,
            low=10.64,
            close=10.78,
            day_open=9.80,  # exact -0.02 on pre_close=10.00
            bar_amount=2_000_000.0,
        ),
        cfg_w2s,
    )
    assert dec is not None
    assert dec.reason == "weak_to_strong_reclaim_triggered"
    assert dec.decision_at == datetime.combine(d, time(9, 36))

    # Lunch boundary: 11:30 must NOT trigger, yet MUST still advance seen_limit_touch & seen_divergence;
    # 13:01 resumes triggering cleanly.
    cfg_reseal = IntradaySignalConfig(mode="continuation_broken_reseal")
    st_l = IntradaySignalState()
    # 11:29 touch
    st_l, dec = step_intraday_signal_state(
        st_l,
        _ev(ts=datetime.combine(d, time(11, 29)), open_px=10.90, high=11.00, low=10.90, close=11.00),
        cfg_reseal,
    )
    assert dec is None and st_l.seen_limit_touch is True
    # 11:30 divergence (must update seen_divergence=True, never emit trigger)
    st_l, dec = step_intraday_signal_state(
        st_l,
        _ev(ts=datetime.combine(d, time(11, 30)), open_px=10.95, high=10.96, low=10.80, close=10.92),
        cfg_reseal,
    )
    assert dec is None and st_l.seen_divergence is True
    # 13:01 afternoon resume triggers cleanly
    st_l, dec = step_intraday_signal_state(
        st_l,
        _ev(ts=datetime.combine(d, time(13, 1)), open_px=10.88, high=10.94, low=10.86, close=10.92),
        cfg_reseal,
    )
    assert dec is not None
    assert dec.decision_at == datetime.combine(d, time(13, 1))


def test_future_bar_mutation_invariance_and_warehouse_ref_amount_fallback(tmp_path: Path):
    day = date(2026, 6, 2)
    next_day = date(2026, 6, 3)
    prev_d = date(2026, 6, 1)

    wh_base = tmp_path / "wh_base"
    wh_mut = tmp_path / "wh_mut"
    _write_synthetic_warehouse(wh_base, day=day, next_day=next_day, paid_style_ts=False)
    _write_synthetic_warehouse(wh_mut, day=day, next_day=next_day, paid_style_ts=False)

    # Mutate future bars strictly AFTER exec_at (09:34) in wh_mut
    m_part = wh_mut / "bar_minute_1m" / f"year={day.year}" / f"date={day.strftime('%Y%m%d')}" / "part.parquet"
    existing = pl.read_parquet(m_part)
    extra_future = pl.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "ts": [datetime.combine(day, time(10, 0)), datetime.combine(day, time(14, 0))],
        "visible_at": [datetime.combine(day, time(10, 0)), datetime.combine(day, time(14, 0))],
        "open": [9.10, 9.05],
        "high": [9.20, 9.10],
        "low": [9.00, 9.00],
        "close": [9.02, 9.00],
        "volume": [999_999.0, 999_999.0],
        "amount": [500_000_000.0, 500_000_000.0],
        "source": ["qmt", "qmt"],
    })
    pl.concat([existing, extra_future], how="diagonal_relaxed").write_parquet(m_part)

    # Real limit_up_v2 schema has NO 'amount' column (only log_amount); must load from warehouse bar_daily!
    cands = pl.DataFrame({
        "prediction_date": [prev_d],
        "target_session": [day],
        "symbol": ["000001.SZ"],
        "log_amount": [math.log(100_000_000.0)],
    })
    cfg = IntradayBacktestConfig(
        signal=IntradaySignalConfig(mode="continuation_broken_reseal"),
        exit_policy="next_open",
        strict_completeness=False,
    )
    r_base = run_intraday_signal_backtest(wh_base, cands, cfg).to_dicts()[0]
    r_mut = run_intraday_signal_backtest(wh_mut, cands, cfg).to_dicts()[0]
    assert r_base["outcome_filled"] is True
    assert r_base["decision_at"] == r_mut["decision_at"]
    assert r_base["exec_at"] == r_mut["exec_at"]
    assert r_base["outcome_entry_price"] == r_mut["outcome_entry_price"]
    assert r_base["outcome_entry_qty"] == r_mut["outcome_entry_qty"]


def test_attempt_causal_fill_negative_cases_and_untriggered_schema_parity(tmp_path: Path):
    from qsys.backtest.fees import ACCOUNT_COMMISSION_RATE, ACCOUNT_MIN_COMMISSION, AShareFeeModel
    from qsys.backtest.slippage import FixedRateSlippage
    from qsys.research.limit_up_v2.intraday_backtest import (
        _attempt_causal_fill,
        summarise_intraday_splits,
    )
    from qsys.research.limit_up_v2.intraday_signals import IntradayTriggerDecision

    d = date(2026, 6, 2)
    t_dec = datetime.combine(d, time(9, 33))
    t_exec = datetime.combine(d, time(9, 34))
    dec = IntradayTriggerDecision(
        symbol="000001.SZ",
        mode="continuation_broken_reseal",
        decision_at=t_dec,
        signal_bar_ts=t_dec,
        signal_close=10.50,
        protect_price=10.71,
        bar_vol_ratio=4.0,
        cum_turnover_ratio=0.6,
        sector_sealed_count=1,
        market_seal_rate=0.7,
        reason="broken_board_reseal_triggered",
    )
    slip = FixedRateSlippage(0.0005)
    fee = AShareFeeModel(commission_rate=ACCOUNT_COMMISSION_RATE, min_commission=ACCOUNT_MIN_COMMISSION)

    # 1. missing_exec_bar
    ok, _, _, reason, _, _ = _attempt_causal_fill({}, dec, limit_up=11.0, cash_per_slot=10_000.0, slippage=slip, fee_model=fee)
    assert not ok and reason == "missing_exec_bar"

    # 2. zero_volume_or_invalid_exec_bar
    ok, _, _, reason, _, _ = _attempt_causal_fill(
        {t_exec: {"ts": t_exec, "visible_at": t_exec, "open": 10.60, "low": 10.55, "volume": 0.0}},
        dec, limit_up=11.0, cash_per_slot=10_000.0, slippage=slip, fee_model=fee,
    )
    assert not ok and reason == "zero_volume_or_invalid_exec_bar"

    # 3. exec_open_above_protect
    ok, _, _, reason, _, _ = _attempt_causal_fill(
        {t_exec: {"ts": t_exec, "visible_at": t_exec, "open": 10.80, "low": 10.75, "volume": 1000.0}},
        dec, limit_up=11.0, cash_per_slot=10_000.0, slippage=slip, fee_model=fee,
    )
    assert not ok and reason == "exec_open_above_protect"

    # 4. budget_below_one_lot
    ok, _, _, reason, _, _ = _attempt_causal_fill(
        {t_exec: {"ts": t_exec, "visible_at": t_exec, "open": 10.60, "low": 10.55, "volume": 1000.0}},
        dec, limit_up=11.0, cash_per_slot=500.0, slippage=slip, fee_model=fee,
    )
    assert not ok and reason == "budget_below_one_lot"

    # 5. Empty vs untriggered DataFrame schema parity (Audit Medium-1) + summarise_intraday_splits
    wh = tmp_path / "wh"
    _write_synthetic_warehouse(wh, day=d, next_day=date(2026, 6, 3), paid_style_ts=False)
    cfg = IntradayBacktestConfig(
        signal=IntradaySignalConfig(mode="continuation_broken_reseal", min_sector_sealed=99),
        exit_policy="next_open",
        strict_completeness=False,
    )
    empty_cands = pl.DataFrame(
        schema={"prediction_date": pl.Date, "target_session": pl.Date, "symbol": pl.String}
    )
    untrig_cands = pl.DataFrame({
        "prediction_date": [date(2026, 6, 1)],
        "target_session": [d],
        "symbol": ["000001.SZ"],
    })
    df_empty = run_intraday_signal_backtest(wh, empty_cands, cfg)
    df_untrig = run_intraday_signal_backtest(wh, untrig_cands, cfg)
    assert df_empty.schema == df_untrig.schema
    splits = summarise_intraday_splits(wh, df_untrig)
    assert "OBS" in splits and splits["OBS"]["accepted_trades"] == 0


def test_board_replay_gap_out_of_order_nan_lunch_and_unfiltered_l2_counts(tmp_path: Path):
    from qsys.research.limit_up_v2.board_replay import replay_board_day_triggers

    # Out-of-order + lunch + NaN + multi-minute gap (09:31 -> 09:35)
    raw = [
        {"at": "2026-06-02T09:30:45", "published_at": "2026-06-02T09:30:45", "price": 10.80, "volume": 20_000, "amount": 2_000_000.0, "bid1": 10.8, "bid1_volume": 10, "ask1_volume": 10},
        {"at": "2026-06-02T09:30:15", "published_at": "2026-06-02T09:30:15", "price": 10.50, "volume": 10_000, "amount": 1_000_000.0, "bid1": 10.5, "bid1_volume": 10, "ask1_volume": 10},
        {"at": "2026-06-02T09:34:45", "published_at": "2026-06-02T09:34:45", "price": 10.90, "volume": 90_000, "amount": 9_000_000.0, "bid1": 10.9, "bid1_volume": 10, "ask1_volume": 10},
        {"at": "2026-06-02T09:35:45", "published_at": "2026-06-02T09:35:45", "price": 10.95, "volume": float("nan"), "amount": float("nan"), "bid1": 10.95, "bid1_volume": 10, "ask1_volume": 10},
        {"at": "2026-06-02T12:00:15", "published_at": "2026-06-02T12:00:15", "price": 10.95, "volume": 95_000, "amount": 9_500_000.0, "bid1": 10.95, "bid1_volume": 10, "ask1_volume": 10},
    ]
    bars = aggregate_series_to_synthetic_1m(raw)
    assert len(bars) == 3  # lunch bar excluded
    # Sorted order: open=10.50, close=10.80
    assert bars[0]["open"] == 10.50 and bars[0]["close"] == 10.80
    # Gap 09:31 -> 09:35 zeroes bar_amount (fail-closed) while advancing cum_amount
    assert bars[1]["bar_amount"] == 0.0
    assert bars[1]["cum_amount"] == pytest.approx(9_000_000.0)
    # NaN on 09:36 does not poison cum_amount
    assert math.isfinite(bars[2]["cum_amount"]) and bars[2]["cum_amount"] == pytest.approx(9_000_000.0)

    # Audit High-1: symbols_filter must NOT zero out L2 peer sealed count
    day = date(2026, 6, 2)
    board_db = tmp_path / "board_l2.sqlite3"
    with closing(sqlite3.connect(board_db)) as con:
        con.executescript(BOARD_SCHEMA)
        con.execute("INSERT INTO limits VALUES (?,?,?,?)", (day.isoformat(), "000001.SZ", 11.00, 9.00))
        con.execute("INSERT INTO limits VALUES (?,?,?,?)", (day.isoformat(), "000002.SZ", 11.00, 9.00))
        srows = [
            # Pre-open 09:25 baseline
            ("000002.SZ", "2026-06-02T09:25:05", "2026-06-02T09:25:00", 11.00, 11.00, 10.00, 0, 0.0, 11.00, 500, 0),
            ("000001.SZ", "2026-06-02T09:25:05", "2026-06-02T09:25:00", 10.50, 10.50, 10.00, 0, 0.0, 10.50, 500, 0),
            # Peer 000002.SZ sealed at 09:31..09:33
            ("000002.SZ", "2026-06-02T09:30:45", "2026-06-02T09:30:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            ("000002.SZ", "2026-06-02T09:31:45", "2026-06-02T09:31:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            ("000002.SZ", "2026-06-02T09:32:45", "2026-06-02T09:32:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            # Target 000001.SZ touches -> diverges -> reseals at 09:33
            ("000001.SZ", "2026-06-02T09:30:45", "2026-06-02T09:30:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            ("000001.SZ", "2026-06-02T09:31:45", "2026-06-02T09:31:45", 10.85, 11.00, 10.00, 180_000, 55_000_000.0, 10.85, 200, 200),
            ("000001.SZ", "2026-06-02T09:32:45", "2026-06-02T09:32:45", 10.92, 11.00, 10.00, 220_000, 65_000_000.0, 10.92, 100, 100),
        ]
        con.executemany(
            "INSERT INTO series VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(day.isoformat(), *r) for r in srows],
        )
        con.commit()

    decs, _ = replay_board_day_triggers(
        board_db,
        day,
        IntradaySignalConfig(mode="continuation_broken_reseal", min_sector_sealed=1),
        day_open_by_symbol={"000001.SZ": 10.50},
        ref_daily_amount_by_symbol={"000001.SZ": 100_000_000.0},
        l2_by_symbol={"000001.SZ": "L2_AI", "000002.SZ": "L2_AI"},
        symbols_filter={"000001.SZ"},
    )
    assert "000001.SZ" in decs
    assert decs["000001.SZ"].sector_sealed_count == 1


def test_audit_blocker1_late_published_at_cannot_backfill_past_minute_or_loo(tmp_path: Path):
    """Audit Blocker-1: a peer quote with at=09:32:45 but published_at=09:33:10 must bucket at 09:34, NOT 09:33."""
    from qsys.research.limit_up_v2.board_replay import replay_board_day_triggers

    day = date(2026, 6, 2)
    board_db = tmp_path / "board_late_pub.sqlite3"
    with closing(sqlite3.connect(board_db)) as con:
        con.executescript(BOARD_SCHEMA)
        con.execute("INSERT INTO limits VALUES (?,?,?,?)", (day.isoformat(), "000001.SZ", 11.00, 9.00))
        con.execute("INSERT INTO limits VALUES (?,?,?,?)", (day.isoformat(), "000002.SZ", 11.00, 9.00))
        srows = [
            # Peer 000002.SZ: quote timestamp is 09:32:45, but published late at 09:33:10 -> visible at 09:34:00 only!
            ("000002.SZ", "2026-06-02T09:33:10", "2026-06-02T09:32:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            # Target 000001.SZ touches at 09:31, diverges at 09:32, reseal candidate at 09:33 (only bar in reseal range)
            ("000001.SZ", "2026-06-02T09:30:45", "2026-06-02T09:30:45", 11.00, 11.00, 10.00, 100_000, 30_000_000.0, 11.00, 500, 0),
            ("000001.SZ", "2026-06-02T09:31:45", "2026-06-02T09:31:45", 10.85, 11.00, 10.00, 180_000, 55_000_000.0, 10.85, 200, 200),
            ("000001.SZ", "2026-06-02T09:32:45", "2026-06-02T09:32:45", 10.92, 11.00, 10.00, 220_000, 65_000_000.0, 10.92, 100, 100),
        ]
        con.executemany(
            "INSERT INTO series VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [(day.isoformat(), *r) for r in srows],
        )
        con.commit()

    decs, _ = replay_board_day_triggers(
        board_db,
        day,
        IntradaySignalConfig(mode="continuation_broken_reseal", min_sector_sealed=1),
        day_open_by_symbol={"000001.SZ": 10.50},
        ref_daily_amount_by_symbol={"000001.SZ": 100_000_000.0},
        l2_by_symbol={"000001.SZ": "L2_AI", "000002.SZ": "L2_AI"},
        symbols_filter={"000001.SZ"},
    )
    # Must NOT trigger at 09:33 because peer's sealed snapshot was not published until 09:33:10
    assert "000001.SZ" not in decs


def test_audit_high1_high2_causal_candidates_warehouse_precedence_and_volume_cap(tmp_path: Path):
    """Audit High-1 & High-2: fail-closed prediction_date < target_session, warehouse PIT precedence, volume cap."""
    from qsys.research.limit_up_v2.intraday_backtest import _resolve_ref_daily_amount

    # High-1a: warehouse strict PIT baseline takes strict precedence over inflated candidate columns
    assert _resolve_ref_daily_amount({"amount": 9_999_999_999.0, "prev_day_amount": 5_000_000_000.0}, 100_000_000.0) == pytest.approx(100_000_000.0)
    # Bare ambiguous "amount" column is ignored even when warehouse baseline is absent
    assert _resolve_ref_daily_amount({"amount": 9_999_999_999.0}, None) == 0.0

    # High-1b: non-causal candidate prediction_date >= target_session raises ValueError
    day = date(2026, 6, 2)
    next_day = date(2026, 6, 3)
    wh = tmp_path / "wh"
    _write_synthetic_warehouse(wh, day=day, next_day=next_day, paid_style_ts=False)
    bad_cands = pl.DataFrame({
        "prediction_date": [day],
        "target_session": [day],
        "symbol": ["000001.SZ"],
    })
    with pytest.raises(ValueError, match="non-causal candidates"):
        run_intraday_signal_backtest(wh, bad_cands)

    # High-2 (Audit Blocker-1 unit fix): BAR_MINUTE_1M.volume is in LOTS (1 lot = 100 shares).
    # 1 lot at 10% participation -> 0 lots (< 1 lot) rejected; 50 lots at 10% -> 5 lots = 500 shares (< budget qty).
    from qsys.backtest.fees import AShareFeeModel
    from qsys.backtest.slippage import FixedRateSlippage
    from qsys.research.limit_up_v2.intraday_backtest import _attempt_causal_fill, summarise_intraday_splits
    from qsys.research.limit_up_v2.intraday_signals import IntradayTriggerDecision

    # High-3: pl.Datetime candidates must be rejected even if prediction_date < target_session on same day
    dt_cands = pl.DataFrame({
        "prediction_date": [datetime(2026, 6, 2, 8, 0)],
        "target_session": [datetime(2026, 6, 2, 9, 0)],
        "symbol": ["000001.SZ"],
    })
    with pytest.raises(ValueError, match="must be pl.Date"):
        run_intraday_signal_backtest(wh, dt_cands)

    dec = IntradayTriggerDecision(
        symbol="000001.SZ",
        mode="continuation_broken_reseal",
        decision_at=datetime(2026, 6, 2, 9, 33),
        signal_bar_ts=datetime(2026, 6, 2, 9, 33),
        signal_close=10.92,
        protect_price=11.00,
        bar_vol_ratio=4.0,
        cum_turnover_ratio=0.65,
        sector_sealed_count=1,
        market_seal_rate=0.70,
        reason="ok",
    )
    bar_1_lot = {
        datetime(2026, 6, 2, 9, 34): {
            "ts": datetime(2026, 6, 2, 9, 34),
            "visible_at": datetime(2026, 6, 2, 9, 34),
            "open": 10.90,
            "low": 10.88,
            "volume": 1.0,  # 1 lot = 100 shares
        }
    }
    filled, _, qty, reason, _, _ = _attempt_causal_fill(
        bar_1_lot,
        dec,
        limit_up=11.00,
        cash_per_slot=10_000.0,
        slippage=FixedRateSlippage(0.0005),
        fee_model=AShareFeeModel(),
        max_volume_participation=0.10,
    )
    assert not filled and qty == 0 and reason == "exec_bar_volume_below_one_lot"

    bar_50_lots = {
        datetime(2026, 6, 2, 9, 34): {
            "ts": datetime(2026, 6, 2, 9, 34),
            "visible_at": datetime(2026, 6, 2, 9, 34),
            "open": 10.90,
            "low": 10.88,
            "volume": 50.0,  # 50 lots = 5,000 shares -> 10% = 5 lots = 500 shares
        }
    }
    filled2, fill_px2, qty2, reason2, _, _ = _attempt_causal_fill(
        bar_50_lots,
        dec,
        limit_up=11.00,
        cash_per_slot=10_000.0,
        slippage=FixedRateSlippage(0.0005),
        fee_model=AShareFeeModel(),
        max_volume_participation=0.10,
    )
    assert filled2 and qty2 == 500 and reason2 == "filled_causal_next_minute_vol_capped"

    # High-4: volume-capped partial fill scales portfolio slot return by actual utilization
    partial_df = pl.DataFrame({
        "prediction_date": [date(2026, 6, 1), day],
        "target_session": [day, next_day],
        "symbol": ["000001.SZ", "000002.SZ"],
        "split": ["OBS", "OBS"],
        "signal_triggered": [True, False],
        "exec_bar_start": [datetime(2026, 6, 2, 9, 34), None],
        "exec_at": [datetime(2026, 6, 2, 9, 34), None],
        "funnel_score": [100, 0],
        "outcome_filled": [True, False],
        "outcome_fill_reason": ["filled_causal_next_minute_vol_capped", ""],
        "outcome_entry_price": [fill_px2, None],
        "outcome_entry_qty": [qty2, 0],
        "outcome_fill_utilization": [0.5, None],
        "outcome_net_return": [0.10, None],
        "outcome_exit_date": [next_day, None],
        "outcome_exit_reason": ["next_open", ""],
        "intraday_entry_to_close_ret": [0.02, None],
    })
    sp = summarise_intraday_splits(wh, partial_df, splits=("OBS",))
    # 0.10 net_return * 0.5 utilization * 0.10 default position_weight = 0.005 (not 0.01)
    assert sp["OBS"]["cum_return"] == pytest.approx(0.005, abs=1e-4)


def test_audit_medium1_medium2_lunch_duplicate_nan_and_continuous_cum_amount():
    """Audit Medium-1 & Medium-2: reject lunch/duplicate bars, guard NaN orderbook/amount, align continuous_cum_amount."""
    cfg = IntradaySignalConfig(mode="continuation_broken_reseal")
    d = date(2026, 6, 2)
    st = IntradaySignalState()

    # Touch at 09:31
    st, dec = step_intraday_signal_state(
        st, _ev(ts=datetime.combine(d, time(9, 31)), open_px=10.80, high=11.00, low=10.80, close=11.00), cfg
    )
    assert dec is None and st.seen_limit_touch and not st.seen_divergence

    # Duplicate timestamp 09:31 and lunch bar 12:00 must NOT advance divergence state
    st_dup, dec_dup = step_intraday_signal_state(
        st, _ev(ts=datetime.combine(d, time(9, 31)), open_px=10.80, high=10.80, low=10.70, close=10.80), cfg
    )
    assert dec_dup is None and not st_dup.seen_divergence
    st_lunch, dec_lunch = step_intraday_signal_state(
        st, _ev(ts=datetime.combine(d, time(12, 0)), open_px=10.80, high=10.80, low=10.70, close=10.80), cfg
    )
    assert dec_lunch is None and not st_lunch.seen_divergence

    # Board aggregator: NaN/Inf bid1/ask1_volume, cross-day stale quote, NaN amount minute, 09:25 baseline excluded from continuous_cum_amount
    rows = [
        {"at": "2026-06-01T14:59:00", "published_at": "2026-06-02T09:30:10", "price": 10.0, "amount": 5_000_000.0, "volume": 50_000, "bid1_volume": 100, "ask1_volume": 0},
        {"at": "2026-06-02T09:25:00", "published_at": "2026-06-02T09:25:05", "price": 10.5, "amount": 10_000_000.0, "volume": 100_000, "bid1_volume": 100, "ask1_volume": 0},
        {"at": "2026-06-02T09:30:30", "published_at": "2026-06-02T09:30:35", "price": 10.6, "amount": 12_000_000.0, "volume": 120_000, "bid1_volume": float("nan"), "ask1_volume": float("inf")},
        {"at": "2026-06-02T09:31:30", "published_at": "2026-06-02T09:31:35", "price": 10.7, "amount": float("nan"), "volume": float("nan"), "bid1_volume": 100, "ask1_volume": 0},
        {"at": "2026-06-02T09:32:30", "published_at": "2026-06-02T09:32:35", "price": 10.8, "amount": 20_000_000.0, "volume": 200_000, "bid1_volume": 100, "ask1_volume": 0},
    ]
    bars = aggregate_series_to_synthetic_1m(rows, expected_day=d)
    assert len(bars) == 3
    # 09:31 bar_amount = 12M - 10M = 2M; continuous_cum_amount excludes the 09:25 10M baseline
    assert bars[0]["bar_amount"] == pytest.approx(2_000_000.0)
    assert bars[0]["continuous_cum_amount"] == pytest.approx(2_000_000.0)
    assert bars[0]["last_bid1_volume"] == 0 and bars[0]["last_ask1_volume"] == 0
    # 09:32 had NaN amount -> 09:33 must NOT fabricate a 2-minute 8M spike
    assert bars[1]["bar_amount"] == 0.0
    assert bars[2]["bar_amount"] == 0.0

    # Round-2 High-1: within same visible bucket, a late older quote must NOT overwrite newer quote close
    in_bucket_rows = [
        {"at": "2026-06-02T09:25:00", "published_at": "2026-06-02T09:25:05", "price": 10.0, "amount": 100.0, "volume": 10},
        {"at": "2026-06-02T09:30:40", "published_at": "2026-06-02T09:30:41", "price": 10.50, "amount": 200.0, "volume": 20},
        # Older quote (09:30:10) published later (09:30:50) in the same 09:31 visible bucket
        {"at": "2026-06-02T09:30:10", "published_at": "2026-06-02T09:30:50", "price": 11.00, "amount": 120.0, "volume": 12},
    ]
    ib_bars = aggregate_series_to_synthetic_1m(in_bucket_rows, expected_day=d)
    assert len(ib_bars) == 1
    assert ib_bars[0]["close"] == pytest.approx(10.50)
    assert ib_bars[0]["bar_amount"] == pytest.approx(100.0)

    # Round-2 High-2: missing pre-open baseline -> first 09:31 bar_amount must be 0.0 (fail-closed)
    no_preopen_rows = [
        {"at": "2026-06-02T09:30:45", "published_at": "2026-06-02T09:30:46", "price": 10.50, "amount": 50_000_000.0, "volume": 50_000},
    ]
    np_bars = aggregate_series_to_synthetic_1m(no_preopen_rows, expected_day=d)
    assert len(np_bars) == 1 and np_bars[0]["bar_amount"] == 0.0 and np_bars[0]["continuous_cum_amount"] == 0.0

    # Round-3 Blocker-1 & R4 Blocker-1: late-published auction baseline (09:35 and 23:59:59 midnight rollover) must NOT seed 09:31
    late_auction_rows = [
        {"at": "2026-06-02T09:25:00", "published_at": "2026-06-02T09:35:00", "price": 10.00, "amount": 10.0, "volume": 10},
        {"at": "2026-06-02T09:25:00", "published_at": "2026-06-02T23:59:59", "price": 10.00, "amount": 15.0, "volume": 15},
        {"at": "2026-06-02T09:30:45", "published_at": "2026-06-02T09:30:46", "price": 10.50, "amount": 30.0, "volume": 30},
    ]
    la_bars = aggregate_series_to_synthetic_1m(late_auction_rows, expected_day=d)
    assert len(la_bars) == 1 and la_bars[0]["bar_amount"] == 0.0

    # Round-3 High-1: stale cross-minute late quote (at=09:30:15 published at 09:31:40) must be dropped, not injected into 09:32 OHLC
    stale_cross_rows = [
        {"at": "2026-06-02T09:25:00", "published_at": "2026-06-02T09:25:05", "price": 10.00, "amount": 10.0, "volume": 10},
        {"at": "2026-06-02T09:30:45", "published_at": "2026-06-02T09:30:46", "price": 11.00, "amount": 30.0, "volume": 30},
        {"at": "2026-06-02T09:30:15", "published_at": "2026-06-02T09:31:40", "price": 10.10, "amount": 20.0, "volume": 20},
        {"at": "2026-06-02T09:31:45", "published_at": "2026-06-02T09:31:46", "price": 11.00, "amount": 40.0, "volume": 40},
    ]
    sc_bars = aggregate_series_to_synthetic_1m(stale_cross_rows, expected_day=d)
    assert len(sc_bars) == 2
    assert sc_bars[1]["low"] == pytest.approx(11.00)
