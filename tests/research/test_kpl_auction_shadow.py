"""Comprehensive positive & negative tests for kpl_auction_shadow (io_guard, rules, prepare, settle)."""

from __future__ import annotations

import os
import stat
from datetime import date, datetime, time
from pathlib import Path

import polars as pl
import pytest

from qsys.data.pipeline.kpl_concepts import KPL_CONCEPT_SCHEMA, partition_path
from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ,
    PremarketChainError,
    ShadowPathError,
    append_premarket_chain,
    atomic_write_json,
    verify_premarket_chain,
)
from qsys.research.kpl_auction_shadow.prepare import run_prepare
from qsys.research.kpl_auction_shadow.rules import (
    AuctionCandidateInput,
    classify_sentiment,
    evaluate_auction_funnel,
    evaluate_exit_e3,
    rank_top_themes,
)
from qsys.research.kpl_auction_shadow.settle import run_settle


def test_io_guard_rejects_symlinks_and_enforces_0644(tmp_path: Path):
    root = tmp_path / "shadow"
    out = atomic_write_json(root, "snapshots/a.json", {"ok": True})
    assert stat.S_IMODE(os.stat(out).st_mode) == 0o644

    # Symlink target rejected
    real_file = tmp_path / "outside.json"
    real_file.write_text("{}", encoding="utf-8")
    sym_link = root / "snapshots" / "evil.json"
    sym_link.symlink_to(real_file)
    with pytest.raises(ShadowPathError):
        atomic_write_json(root, "snapshots/evil.json", {"hack": 1})

    # Symlink root rejected
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(root)
    with pytest.raises(ShadowPathError):
        atomic_write_json(sym_root, "snapshots/b.json", {"x": 1})


def test_premarket_chain_rejects_late_freeze_and_tampering(tmp_path: Path):
    root = tmp_path / "shadow"
    session = date(2026, 9, 11)
    snap = {"session": "2026-09-11", "hot_p80_threshold": 1200}

    # Late freeze >= 09:25:00 CST must fail-closed
    with pytest.raises(PremarketChainError):
        append_premarket_chain(
            root,
            session=session,
            frozen_at=datetime(2026, 9, 11, 9, 25, 0, tzinfo=BJ_TZ),
            snapshot_payload=snap,
        )

    atomic_write_json(root, "snapshots/premarket_20260911.json", snap)
    append_premarket_chain(
        root,
        session=session,
        frozen_at=datetime(2026, 9, 11, 9, 0, 10, tzinfo=BJ_TZ),
        snapshot_payload=snap,
    )
    ok, msg, entry = verify_premarket_chain(root, session=session)
    assert ok and msg == "PASS" and entry is not None

    # Tamper snapshot content -> must fail
    atomic_write_json(root, "snapshots/premarket_20260911.json", {**snap, "hot_p80_threshold": 0})
    ok2, msg2, _ = verify_premarket_chain(root, session=session)
    assert not ok2 and "篡改" in msg2


def test_rules_normalized_10cm_20cm_and_e3_strict_t1():
    # Mainline 4 GO sentiment thresholds: strong >= 45, frozen if dt >= 25 or (zt < 25 and zb_rate > 0.40)
    sent = classify_sentiment(n_zt=45, n_zb=15, n_dt=3)
    assert sent.regime == "strong" and sent.max_slots == 3
    sent_frozen = classify_sentiment(n_zt=20, n_zb=20, n_dt=5)  # zb_rate=0.50 > 0.40 -> frozen
    assert sent_frozen.regime == "frozen" and sent_frozen.max_slots == 0

    # Theme requires score >= 3 (one yiziban >= 5M gives +3)
    themes = rank_top_themes(
        {"300009.SZ": {"open": 12.0, "amount": 8_000_000.0}},
        {"300009.SZ": (12.0, 8.0)},
        {"300009.SZ": 10.0},
        {"300009.SZ": [("TH1", "PCB / AI硬件")]},
    )
    assert len(themes) == 1 and themes[0].code == "TH1" and themes[0].score == 3

    c_good = AuctionCandidateInput(
        symbol="300001.SZ", name="好票20cm", prev_close=10.0, prev_amount=300_000_000.0,
        limit_up=12.0, limit_down=8.0, op_0925=10.8, bid_amt=24_000_000.0,
        p_0920=10.5, p_0924=10.75, themes=(("TH1", "PCB / AI硬件"),), hot_num=3000,
    )
    c_trap = AuctionCandidateInput(
        symbol="300002.SZ", name="爆量坑20cm", prev_close=10.0, prev_amount=150_000_000.0,
        limit_up=12.0, limit_down=8.0, op_0925=11.2, bid_amt=25_000_000.0,  # rel_bid=0.60, ratio=16.7% -> trap
        p_0920=11.0, p_0924=11.1, themes=(("TH1", "PCB / AI硬件"),), hot_num=4000,
    )
    res = evaluate_auction_funnel([c_good, c_trap], sentiment=sent, top_themes=themes, book="expanded", frozen_hot_p80=1000.0)
    assert [x["symbol"] for x in res.selected] == ["300001.SZ"]
    trap_row = next(x for x in res.evaluated if x["symbol"] == "300002.SZ")
    assert trap_row["reason"] == "高开巨量坑"

    # E3 strict T+1: same-day buy cannot sell even if drawdown hit
    d1, d2 = date(2026, 9, 11), date(2026, 9, 14)
    same_day = evaluate_exit_e3(
        cur_price=10.2, avg_cost=10.0, prev_peak_ret=0.08, limit_up=11.0,
        now_time=time(14, 55), buy_date=d1, today=d1, available_qty=0,
    )
    assert not same_day.should_sell

    # T+1 sealed limit-up -> hold overnight
    sealed = evaluate_exit_e3(
        cur_price=11.0, avg_cost=10.0, prev_peak_ret=0.10, limit_up=11.0,
        now_time=time(14, 55), buy_date=d1, today=d2, available_qty=1000,
    )
    assert not sealed.should_sell and sealed.reason == "涨停锁仓"

    # T+1 trailing stop triggered: peak +8% -> cur +4.5% (drawdown 3.5% >= 3%)
    trail = evaluate_exit_e3(
        cur_price=10.45, avg_cost=10.0, prev_peak_ret=0.08, limit_up=11.0,
        now_time=time(10, 15), buy_date=d1, today=d2, available_qty=1000,
    )
    assert trail.should_sell and "E3移动止盈" in trail.reason


def _build_synthetic_warehouse(wh: Path, kpl_root: Path) -> tuple[date, date, date]:
    d0, d1, d2 = date(2026, 9, 10), date(2026, 9, 11), date(2026, 9, 14)

    (wh / "trading_calendar/year=2026").mkdir(parents=True)
    pl.DataFrame({
        "market": ["SSE", "SSE", "SSE", "SSE", "SSE"],
        "dt": [d0, d1, date(2026, 9, 12), date(2026, 9, 13), d2],
        "is_open": [True, True, False, False, True],
    }).write_parquet(wh / "trading_calendar/year=2026/part.parquet")

    (wh / "tushare_daily/year=2026").mkdir(parents=True)
    pl.DataFrame({
        "dt": [d0, d1, d2, d0, d1, d2],
        "symbol": ["000823.SZ", "000823.SZ", "000823.SZ", "002463.SZ", "002463.SZ", "002463.SZ"],
        "close": [10.0, 10.5, 10.4, 20.0, 22.0, 22.5],
        "pre_close": [9.09, 10.0, 10.5, 18.18, 20.0, 22.0],
        "volume": [100_000.0, 120_000.0, 110_000.0, 200_000.0, 200_000.0, 200_000.0],
        "amount": [300_000_000.0, 320_000_000.0, 310_000_000.0, 400_000_000.0, 400_000_000.0, 400_000_000.0],
    }).write_parquet(wh / "tushare_daily/year=2026/part.parquet")

    (wh / "price_limits_daily/year=2026").mkdir(parents=True)
    pl.DataFrame({
        "dt": [d0, d1, d2, d0, d1, d2],
        "symbol": ["000823.SZ", "000823.SZ", "000823.SZ", "002463.SZ", "002463.SZ", "002463.SZ"],
        "limit_up": [10.0, 11.0, 11.55, 20.0, 22.0, 24.2],
        "limit_down": [8.18, 9.0, 9.45, 16.36, 18.0, 19.8],
    }).write_parquet(wh / "price_limits_daily/year=2026/part.parquet")

    (wh / "stock_st_daily/year=2026").mkdir(parents=True)
    pl.DataFrame({
        "dt": [d0, d1, d2, d0, d1, d2],
        "symbol": ["000823.SZ", "000823.SZ", "000823.SZ", "002463.SZ", "002463.SZ", "002463.SZ"],
        "is_st": [False, False, False, False, False, False],
    }).write_parquet(wh / "stock_st_daily/year=2026/part.parquet")

    (wh / "limit_list_daily/year=2026").mkdir(parents=True)
    pl.DataFrame({
        "dt": [d0, d1],
        "symbol": ["000823.SZ", "000823.SZ"],
        "limit_type": ["U", "U"],
    }).write_parquet(wh / "limit_list_daily/year=2026/part.parquet")

    # KPL concepts on d0 & d1 (002463.SZ acts as yiziban leader giving theme score >= 3)
    kpl_file = partition_path(kpl_root, 2026)
    kpl_file.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "dt": [d0, d1, d0, d1],
        "theme_code": ["PCB", "PCB", "PCB", "PCB"],
        "theme_name": ["PCB / AI硬件", "PCB / AI硬件", "PCB / AI硬件", "PCB / AI硬件"],
        "symbol": ["000823.SZ", "000823.SZ", "002463.SZ", "002463.SZ"],
        "hot_num": [4820, 5000, 6000, 6200],
    }).cast(KPL_CONCEPT_SCHEMA).write_parquet(kpl_file)

    # Minute bars with visible_at >= ts and ts=09:33 open for 09:32:00 physical fill
    for d, rows in [
        (d1, [
            ("002463.SZ", datetime(2026, 9, 11, 9, 30), 22.0, 22.0, 22.0, 22.0, 12_000_000.0),  # yiziban leader (+3)
            ("000823.SZ", datetime(2026, 9, 11, 9, 30), 10.35, 10.35, 10.35, 10.35, 24_000_000.0),
            ("000823.SZ", datetime(2026, 9, 11, 9, 31), 10.36, 10.42, 10.34, 10.39, 5_000_000.0),
            ("000823.SZ", datetime(2026, 9, 11, 9, 33), 10.40, 10.45, 10.38, 10.42, 5_000_000.0),
            ("000823.SZ", datetime(2026, 9, 11, 14, 55), 10.50, 10.52, 10.48, 10.50, 3_000_000.0),
        ]),
        (d2, [
            ("002463.SZ", datetime(2026, 9, 14, 9, 30), 24.2, 24.2, 24.2, 24.2, 12_000_000.0),
            ("000823.SZ", datetime(2026, 9, 14, 9, 30), 10.60, 10.60, 10.60, 10.60, 18_000_000.0),
            ("000823.SZ", datetime(2026, 9, 14, 9, 35), 11.15, 11.20, 11.10, 11.18, 6_000_000.0),  # +7.7% peak
            ("000823.SZ", datetime(2026, 9, 14, 9, 40), 10.82, 10.85, 10.78, 10.80, 4_000_000.0),  # drawdown > 3% -> E3
            ("000823.SZ", datetime(2026, 9, 14, 9, 41), 10.78, 10.80, 10.75, 10.77, 3_000_000.0),  # next bar open fill
            ("000823.SZ", datetime(2026, 9, 14, 14, 55), 10.40, 10.42, 10.38, 10.40, 2_000_000.0),
        ]),
    ]:
        p = wh / f"bar_minute_1m/year=2026/date={d:%Y%m%d}/part.parquet"
        p.parent.mkdir(parents=True, exist_ok=True)
        pl.DataFrame({
            "symbol": [r[0] for r in rows],
            "ts": [r[1] for r in rows],
            "visible_at": [r[1] for r in rows],
            "open": [r[2] for r in rows],
            "high": [r[3] for r in rows],
            "low": [r[4] for r in rows],
            "close": [r[5] for r in rows],
            "amount": [r[6] for r in rows],
        }).write_parquet(p)

    # Production layout: auction_ticks/year=2026/part.parquet with dt and bid_vol1
    p_ticks = wh / "auction_ticks/year=2026/part.parquet"
    p_ticks.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "dt": [d1, d1, d2, d2],
        "symbol": ["000823.SZ", "000823.SZ", "000823.SZ", "000823.SZ"],
        "ts": [
            datetime.combine(d1, time(9, 20, 10)), datetime.combine(d1, time(9, 24, 0)),
            datetime.combine(d2, time(9, 20, 10)), datetime.combine(d2, time(9, 24, 0)),
        ],
        "bid1": [10.15, 10.32, 10.50, 10.58],
        "bid_vol1": [5000, 8000, 6000, 7000],
    }).write_parquet(p_ticks)

    return d0, d1, d2


def test_prepare_and_settle_end_to_end_with_idempotency(tmp_path: Path):
    wh = tmp_path / "warehouse"
    kpl_root = wh / "kpl_concept_cons"
    shadow_root = tmp_path / "shadow"
    _, d1, d2 = _build_synthetic_warehouse(wh, kpl_root)

    # Non-trading day skipped cleanly
    skip_res = run_prepare(
        warehouse=wh, kpl_concept_root=kpl_root, shadow_root=shadow_root,
        session=date(2026, 9, 12), now=datetime(2026, 9, 12, 9, 0, 5, tzinfo=BJ_TZ),
    )
    assert skip_res["status"] == "skipped"

    # Day 1 prepare & settle -> buys 000823.SZ at 10.40, T+1 locked
    p1 = run_prepare(
        warehouse=wh, kpl_concept_root=kpl_root, shadow_root=shadow_root,
        session=d1, now=datetime(2026, 9, 11, 9, 0, 5, tzinfo=BJ_TZ),
    )
    assert p1["status"] == "ready"
    s1 = run_settle(warehouse=wh, shadow_root=shadow_root, session=d1)
    assert s1["status"] == "settled" and s1["closed_trades"] == 0

    # Idempotent re-run must not duplicate ledger/equity
    s1_again = run_settle(warehouse=wh, shadow_root=shadow_root, session=d1)
    assert s1_again["status"] == "already_settled"

    # Day 2 prepare & settle -> E3 trailing stop closes position at 10.78
    p2 = run_prepare(
        warehouse=wh, kpl_concept_root=kpl_root, shadow_root=shadow_root,
        session=d2, now=datetime(2026, 9, 14, 9, 0, 5, tzinfo=BJ_TZ),
    )
    assert p2["status"] == "ready"
    s2 = run_settle(warehouse=wh, shadow_root=shadow_root, session=d2)
    assert s2["status"] == "settled" and s2["closed_trades"] >= 1
    trades_lines = (shadow_root / "ledger/trades.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(trades_lines) == s2["closed_trades"]
    assert "E3移动止盈" in trades_lines[0]


@pytest.mark.parametrize("legacy", [True, False])
def test_settlement_uses_last_valid_bid_at_exact_checkpoints(tmp_path: Path, legacy: bool):
    from qsys.research.kpl_auction_shadow.settle import _load_auction_ticks

    day = date(2026, 12, 25)
    root = tmp_path / "auction_ticks/year=2026"
    if legacy:
        root /= "date=20261225"
    root.mkdir(parents=True)
    rows = [
        ("A", "09:24:00.000001", 99.0),
        ("A", "09:24:00", 13.0),
        ("A", "09:20:15", 10.5),
        ("A", "09:20:15", 11.0),
        ("A", "09:20:14.900000", 10.0),
        ("A", "09:20:15.000001", 12.0),
        ("B", "09:20:00", 5.0),
        ("B", "09:20:10", float("nan")),
        ("B", "09:20:11", float("inf")),
        ("B", "09:20:15", None),
        ("B", "09:23:59", 0.0),
        ("C", "09:19:59", 4.0),
        ("C", "09:20:16", 6.0),
        ("D", "09:20:01", -1.0),
    ]
    data = pl.DataFrame({
        "symbol": [s for s, _, _ in rows] + ["B"],
        "ts": [datetime.combine(day, time.fromisoformat(t)) for _, t, _ in rows]
        + [datetime(2026, 12, 24, 9, 20, 12)],
        "bid1": [v for _, _, v in rows] + [77.0],
    })
    if not legacy:
        data = data.with_columns(pl.lit(day).alias("dt"))
    data.write_parquet(root / "part.parquet")
    prices, traces = _load_auction_ticks(tmp_path, day, set("ABCD"))
    assert prices == {"A": (11.0, 13.0), "B": (5.0, 5.0), "C": (None, 6.0), "D": (None, None)}
    assert [p["price"] for p in traces["B"]] == [5.0]


def test_settle_and_prepare_skip_explicit_holiday_and_exit_zero(tmp_path: Path):
    from qsys.research.kpl_auction_shadow.prepare import main as prepare_main
    from qsys.research.kpl_auction_shadow.settle import main as settle_main

    wh = tmp_path / "warehouse"
    kpl_root = wh / "kpl_concept_cons"
    shadow_root = tmp_path / "shadow"
    cal_dir = wh / "trading_calendar/year=2027"
    cal_dir.mkdir(parents=True)
    pl.DataFrame({
        "market": ["SSE", "SSE", "SSE", "SSE"],
        "dt": [date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 4)],
        "is_open": [False, False, False, True],
    }).write_parquet(cal_dir / "part.parquet")

    holiday = date(2027, 1, 1)
    p_res = run_prepare(
        warehouse=wh,
        kpl_concept_root=kpl_root,
        shadow_root=shadow_root,
        session=holiday,
        now=datetime(2027, 1, 1, 9, 0, 5, tzinfo=BJ_TZ),
    )
    assert p_res == {"status": "skipped", "reason": "non_trading_day", "session": "2027-01-01"}

    s_res = run_settle(warehouse=wh, shadow_root=shadow_root, session=holiday)
    assert s_res == {"status": "skipped", "reason": "non_trading_day", "session": "2027-01-01"}
    assert not shadow_root.exists()

    assert prepare_main([
        "--warehouse", str(wh),
        "--kpl-concept-root", str(kpl_root),
        "--shadow-root", str(shadow_root),
        "--date", "2027-01-01",
    ]) == 0
    assert settle_main([
        "--warehouse", str(wh),
        "--shadow-root", str(shadow_root),
        "--date", "2027-01-01",
    ]) == 0

    # Top-level warehouse mount symlink (as in production /home/ubuntu/qsys/warehouse -> /data/qsys/warehouse) works
    wh_link = tmp_path / "warehouse_link"
    wh_link.symlink_to(wh)
    assert run_settle(warehouse=wh_link, shadow_root=shadow_root, session=holiday)["status"] == "skipped"

    # Existing settled state or premarket snapshot on a calendar holiday must fail-closed across both entrypoints
    atomic_write_json(shadow_root, "state/book_state_20270101.json", {"session": "2027-01-01"})
    with pytest.raises(PremarketChainError, match="与交易日历冲突"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=holiday)
    with pytest.raises(PremarketChainError, match="与交易日历冲突"):
        run_prepare(
            warehouse=wh, kpl_concept_root=kpl_root, shadow_root=shadow_root,
            session=holiday, now=datetime(2027, 1, 1, 9, 0, 5, tzinfo=BJ_TZ),
        )
    (shadow_root / "state/book_state_20270101.json").unlink()

    atomic_write_json(shadow_root, "snapshots/premarket_20270101.json", {"session": "2027-01-01"})
    with pytest.raises(PremarketChainError, match="与交易日历冲突"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=holiday)
    with pytest.raises(PremarketChainError, match="与交易日历冲突"):
        run_prepare(
            warehouse=wh, kpl_concept_root=kpl_root, shadow_root=shadow_root,
            session=holiday, now=datetime(2027, 1, 1, 9, 0, 5, tzinfo=BJ_TZ),
        )

    # Dangling symlink or regular file as shadow_root must fail-closed even on holidays
    dangling_root = tmp_path / "dangling_shadow"
    dangling_root.symlink_to(tmp_path / "nonexistent_target")
    with pytest.raises(ShadowPathError):
        run_settle(warehouse=wh, shadow_root=dangling_root, session=holiday)

    file_root = tmp_path / "file_shadow"
    file_root.write_text("not-a-dir", encoding="utf-8")
    with pytest.raises(ShadowPathError):
        run_settle(warehouse=wh, shadow_root=file_root, session=holiday)

    # Open trading day without premarket chain must still fail-closed
    with pytest.raises(PremarketChainError, match="盘前哈希链校验失败"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 4))


def test_trading_day_guard_fails_closed_on_missing_or_corrupt_calendar(tmp_path: Path):
    from qsys.research.kpl_auction_shadow.io_guard import resolve_trading_day

    wh = tmp_path / "warehouse"
    kpl_root = wh / "kpl_concept_cons"
    shadow_root = tmp_path / "shadow"

    # 1. Missing warehouse / trading_calendar directory -> fail-closed (not skipped)
    with pytest.raises(PremarketChainError, match="warehouse 路径无效"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))
    wh.mkdir(parents=True)
    with pytest.raises(PremarketChainError, match="缺少交易日历目录"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))
    with pytest.raises(PremarketChainError, match="缺少交易日历目录"):
        run_prepare(
            warehouse=wh, kpl_concept_root=kpl_root, shadow_root=shadow_root,
            session=date(2027, 1, 1), now=datetime(2027, 1, 1, 9, 0, 5, tzinfo=BJ_TZ),
        )

    # 2. Missing target year partition -> fail-closed
    cal_2026 = wh / "trading_calendar/year=2026"
    cal_2026.mkdir(parents=True)
    pl.DataFrame({"market": ["SSE"], "dt": [date(2026, 12, 31)], "is_open": [True]}).write_parquet(
        cal_2026 / "part.parquet"
    )
    with pytest.raises(PremarketChainError, match="缺少 2027 年交易日历分区"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    # 3. Missing target date inside range (gap) -> MUST fail-closed (never inferred as holiday)
    cal_2027 = wh / "trading_calendar/year=2027"
    cal_2027.mkdir(parents=True)
    pl.DataFrame({
        "market": ["SSE", "SSE"],
        "dt": [date(2027, 1, 4), date(2027, 1, 6)],
        "is_open": [True, True],
    }).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="缺少目标日期 2027-01-05"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 5))
    # Cross-gap prev_day resolution also fails closed (2027-01-06 missing 2027-01-05)
    with pytest.raises(PremarketChainError, match="缺少自然日 2027-01-05"):
        resolve_trading_day(wh, date(2027, 1, 6), need_prev_day=True)

    # 4. Cross-year prev_day succeeds when continuous, fails when previous year partition is missing
    pl.DataFrame({
        "market": ["SSE", "SSE", "SSE", "SSE"],
        "dt": [date(2027, 1, 1), date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 4)],
        "is_open": [False, False, False, True],
    }).write_parquet(cal_2027 / "part.parquet")
    assert resolve_trading_day(wh, date(2027, 1, 4), need_prev_day=True) == (True, date(2026, 12, 31))
    (cal_2026 / "part.parquet").unlink()
    with pytest.raises(PremarketChainError, match="缺少 2026 年交易日历分区"):
        resolve_trading_day(wh, date(2027, 1, 4), need_prev_day=True)

    # 5. Missing market column or non-string market dtype -> fail-closed
    pl.DataFrame({"dt": [date(2027, 1, 1)], "is_open": [False]}).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="缺少必需列"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))
    pl.DataFrame({"market": [1], "dt": [date(2027, 1, 1)], "is_open": [False]}).write_parquet(
        cal_2027 / "part.parquet"
    )
    with pytest.raises(PremarketChainError, match="market 列类型非法"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))
    pl.DataFrame({
        "market": ["SSE", None],
        "dt": [date(2027, 1, 1), date(2027, 1, 1)],
        "is_open": [False, True],
    }).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="空 market 记录"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))
    pl.DataFrame({
        "market": ["SSE", " SSE "],
        "dt": [date(2027, 1, 1), date(2027, 1, 1)],
        "is_open": [False, True],
    }).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="非规范 SSE market"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    # 6. Wrong year in partition, duplicate date, contradictory is_open, null dt/is_open, corrupt parquet
    pl.DataFrame({
        "market": ["SSE"],
        "dt": [date(2026, 12, 31)],
        "is_open": [True],
    }).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="年份归属错误"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    pl.DataFrame({
        "market": ["SSE", "SSE"],
        "dt": [date(2027, 1, 1), date(2027, 1, 1)],
        "is_open": [False, False],
    }).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="重复的日期记录"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    pl.DataFrame({
        "market": ["SSE", "SSE"],
        "dt": [date(2027, 1, 1), date(2027, 1, 1)],
        "is_open": [False, True],
    }).write_parquet(cal_2027 / "part.parquet")
    with pytest.raises(PremarketChainError, match="矛盾的开休市状态"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    pl.DataFrame({
        "market": ["SSE"],
        "dt": [date(2027, 1, 1)],
        "is_open": [None],
    }).cast({"market": pl.String, "dt": pl.Date, "is_open": pl.Boolean}).write_parquet(
        cal_2027 / "part.parquet"
    )
    with pytest.raises(PremarketChainError, match="存在空 dt 或 is_open"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    (cal_2027 / "part.parquet").write_bytes(b"not-a-parquet")
    with pytest.raises(PremarketChainError, match="读取交易日历分区失败"):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))

    # 7. Symlink inside trading_calendar -> ShadowPathError
    outside = tmp_path / "outside.parquet"
    pl.DataFrame({"market": ["SSE"], "dt": [date(2027, 1, 1)], "is_open": [False]}).write_parquet(outside)
    (cal_2027 / "part.parquet").unlink()
    (cal_2027 / "part.parquet").symlink_to(outside)
    with pytest.raises(ShadowPathError):
        run_settle(warehouse=wh, shadow_root=shadow_root, session=date(2027, 1, 1))


@pytest.mark.parametrize("directory", ["state", "snapshots"])
def test_holiday_rejects_file_in_place_of_artifact_directory(tmp_path, directory):
    wh = tmp_path / "warehouse"
    kpl = wh / "kpl_concept_cons"
    _build_synthetic_warehouse(wh, kpl)
    holiday = date(2026, 9, 12)
    shadow = tmp_path / "shadow"
    shadow.mkdir()
    invalid = shadow / directory
    invalid.write_text("invalid")
    with pytest.raises(ShadowPathError):
        run_prepare(warehouse=wh, kpl_concept_root=kpl, shadow_root=shadow, session=holiday)
    with pytest.raises(ShadowPathError):
        run_settle(warehouse=wh, shadow_root=shadow, session=holiday)
    assert list(shadow.iterdir()) == [invalid] and invalid.read_text() == "invalid"
