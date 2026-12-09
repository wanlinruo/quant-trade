"""Structural V1.2 实盘执行质量只读归因（#804 阶段一）单元测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.storage import Warehouse
from scripts import live_execution_attribution as lea

REPO_ROOT = Path(__file__).resolve().parents[2]


def _init_live_db(path: Path, *, wal: bool = False, include_optional_cols: bool = True) -> sqlite3.Connection:
    con = sqlite3.connect(path)
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    opt = ", broker_order_id TEXT, broker_trade_id TEXT" if include_optional_cols else ""
    con.executescript(f"""
        CREATE TABLE live_orders (
            order_id TEXT PRIMARY KEY, event_key TEXT NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
            remaining_qty INTEGER NOT NULL, order_type TEXT NOT NULL,
            limit_price REAL, status TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE live_order_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL,
            state TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
            at TEXT NOT NULL
        );
        CREATE TABLE live_runtime_fills (
            id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
            price REAL NOT NULL, fee REAL NOT NULL, filled_at TEXT NOT NULL{opt}
        );
        CREATE TABLE live_runtime_rejects (
            id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL,
            symbol TEXT NOT NULL, side TEXT NOT NULL, qty INTEGER NOT NULL,
            reason TEXT NOT NULL, at TEXT NOT NULL
        );
        CREATE TABLE live_strategy_runs (
            event_key TEXT PRIMARY KEY, session TEXT NOT NULL,
            phase TEXT NOT NULL, started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL, duration_ms INTEGER NOT NULL,
            cash REAL NOT NULL, market_value REAL NOT NULL,
            total_value REAL NOT NULL, position_count INTEGER NOT NULL,
            candidates INTEGER, routed INTEGER, passed INTEGER,
            orders INTEGER NOT NULL, rejects INTEGER NOT NULL,
            summary TEXT NOT NULL, reasons_json TEXT NOT NULL DEFAULT '{{}}',
            note TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
            details_json TEXT NOT NULL DEFAULT '[]'
        );
    """)
    con.commit()
    return con


def _write_test_warehouse(root: Path) -> Warehouse:
    wh = Warehouse(root)
    # tushare_daily (2026)
    base_daily = {
        "symbol": ["002275.SZ", "510300.SH", "300607.SZ"],
        "dt": [date(2026, 11, 26), date(2026, 11, 26), date(2026, 12, 1)],
        "open": [13.50, 4.00, 34.80],
        "high": [13.90, 4.05, 35.50],
        "low": [13.20, 3.95, 34.50],
        "close": [13.60, 4.02, 35.00],
        "volume": [100000.0, 200000.0, 50000.0],
        "amount": [1350000.0, 800000.0, 1740000.0],
        "pre_close": [13.00, 3.98, 34.00],
    }
    daily_cols = {
        field.name: base_daily.get(field.name, [None, None, None])
        for field in schema.TUSHARE_DAILY
    }
    daily_table = pa.table(daily_cols, schema=schema.TUSHARE_DAILY)
    wh.write("tushare_daily", daily_table, year=2026)

    # bar_minute_1m for 2026-11-27:
    # - 002275.SZ 11:25 visible at 11:25:00 (valid exact checkpoint)
    # - 002275.SZ 11:26 visible at 11:26:00 (must NOT be peeked by 11:25)
    # - 002275.SZ 14:25 visible at 14:25:00.000001 (1us late -> bar_not_visible_yet)
    # - 002275.SZ 14:50 visible at 14:50:00 (valid)
    # - 510300.SH 11:25 visible at 11:25:00 (valid; also tests cross-lunch stale at 13:00:30)
    m_table = pa.table(
        {
            "symbol": ["002275.SZ", "002275.SZ", "002275.SZ", "002275.SZ", "510300.SH"],
            "ts": [
                datetime(2026, 11, 27, 11, 25, 0),
                datetime(2026, 11, 27, 11, 26, 0),
                datetime(2026, 11, 27, 14, 25, 0),
                datetime(2026, 11, 27, 14, 50, 0),
                datetime(2026, 11, 27, 11, 25, 0),
            ],
            "open": [13.70, 13.99, 13.60, 13.55, 4.10],
            "high": [13.75, 14.10, 13.65, 13.60, 4.12],
            "low": [13.68, 13.95, 13.55, 13.50, 4.08],
            "close": [13.70, 14.05, 13.62, 13.58, 4.11],
            "volume": [100.0, 120.0, 80.0, 90.0, 300.0],
            "amount": [137000.0, 168600.0, 108960.0, 122220.0, 123300.0],
            "source": ["paid", "paid", "paid", "paid", "paid"],
            "visible_at": [
                datetime(2026, 11, 27, 11, 25, 0),
                datetime(2026, 11, 27, 11, 26, 0),
                datetime(2026, 11, 27, 14, 25, 0, 1),  # 1us late!
                datetime(2026, 11, 27, 14, 50, 0),
                datetime(2026, 11, 27, 11, 25, 0),
            ],
        },
        schema=schema.BAR_MINUTE_1M,
    )
    wh.write_day("bar_minute_1m", m_table, day=date(2026, 11, 27))

    # corporate_actions
    ca_table = pa.table(
        {
            "symbol": ["002275.SZ"],
            "ex_date": [date(2026, 11, 27)],
            "cash_per_share": [0.2],
            "stock_per_share": [0.0],
            "rights_per_share": [0.0],
            "rights_price": [0.0],
        },
        schema=schema.CORPORATE_ACTIONS,
    )
    wh.write("corporate_actions", ca_table)
    return wh


def test_wal_online_snapshot_preserves_uncheckpointed_updates(tmp_path: Path):
    src = tmp_path / "src.sqlite3"
    con = _init_live_db(src, wal=True)
    con.execute(
        "INSERT INTO live_orders VALUES ('o1','2026-11-26:auction:09:25:10','002275.SZ','buy',200,200,'limit',13.5,'submitted','2026-11-26T09:25:10','2026-11-26T09:25:10')"
    )
    con.commit()
    # 在 WAL 模式下更新但不做 checkpoint，确保备份含已提交 WAL 更新
    con.execute("UPDATE live_orders SET remaining_qty=0, status='filled' WHERE order_id='o1'")
    con.commit()
    # 保持读事务以阻止自动 checkpoint
    reader = sqlite3.connect(src)
    reader.execute("BEGIN")
    reader.execute("SELECT COUNT(*) FROM live_orders").fetchone()

    dst = tmp_path / "offline-copy.sqlite3"
    try:
        receipt = lea.snapshot_sqlite_with_row_digests(src, dst)
    finally:
        reader.close()
        con.close()

    assert receipt["integrity_check"] == "ok"
    assert receipt["mode_octal"] == "0o400"
    assert receipt["snapshot_file_sha256"]
    # 拒绝向已存在路径覆盖或软链接父目录/目标导出
    with pytest.raises(FileExistsError):
        lea.snapshot_sqlite_with_row_digests(src, dst)
    link_dir = tmp_path / "symdir"
    link_dir.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        lea.snapshot_sqlite_with_row_digests(src, link_dir / "out.sqlite3")
    check = sqlite3.connect(f"{dst.as_uri()}?mode=ro", uri=True)
    try:
        row = check.execute("SELECT remaining_qty, status FROM live_orders WHERE order_id='o1'").fetchone()
    finally:
        check.close()
    assert row == (0, "filled")


def test_full_attribution_with_real_warehouse_and_visibility_contracts(tmp_path: Path):
    db_path = tmp_path / "live.sqlite3"
    wh_root = tmp_path / "warehouse"
    _write_test_warehouse(wh_root)
    con = _init_live_db(db_path)

    # 1) 股票买入 002275.SZ 200股 @ 13.40 (限价 13.43, 日线开盘 13.50 -> 价格改善 -74.07 bps)
    con.execute(
        "INSERT INTO live_orders VALUES ('o_buy','2026-11-26:auction:09:25:10','002275.SZ','buy',200,0,'limit',13.43,'filled','2026-11-26T09:25:10','2026-11-26T09:30:00')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_buy','created','','2026-11-26T09:25:10')")
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at,broker_order_id,broker_trade_id) "
        "VALUES ('o_buy','002275.SZ','buy',200,13.40,5.03,'2026-11-26T09:30:00','b1','t1')"
    )

    # 2) 股票卖出 002275.SZ 100股 @ 13.72 (11:25检查点, bar close=13.70 visible_at=11:25:00 -> 价格改善)
    con.execute(
        "INSERT INTO live_orders VALUES ('o_sell_1125','2026-11-27:checkpoint:11:25:00','002275.SZ','sell',100,0,'limit',13.70,'filled','2026-11-27T11:25:00','2026-11-27T11:25:03')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_sell_1125','created','','2026-11-27T11:25:00')")
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at,broker_order_id,broker_trade_id) "
        "VALUES ('o_sell_1125','002275.SZ','sell',100,13.72,5.70,'2026-11-27T11:25:03','b2','t2')"
    )

    # 3) 股票卖出 002275.SZ 100股 @ 13.60 (14:25检查点, bar visible_at 晚 1us -> bar_not_visible_yet -> null!)
    con.execute(
        "INSERT INTO live_orders VALUES ('o_sell_1425','2026-11-27:checkpoint:14:25:00','002275.SZ','sell',100,0,'limit',13.60,'filled','2026-11-27T14:25:00','2026-11-27T14:25:05')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_sell_1425','created','','2026-11-27T14:25:00')")
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at,broker_order_id,broker_trade_id) "
        "VALUES ('o_sell_1425','002275.SZ','sell',100,13.60,5.69,'2026-11-27T14:25:05','b3','t3')"
    )

    # 4) ETF 卖出 510300.SH 750股 @ 4.00 (= 3000元, ETF免印花税 -> 5.03;
    #    14:50检查点晚于13:00:30成交 -> decision_after_fill_or_as_of；13:00:30 代理跨午休 -> cross_session_stale)
    con.execute(
        "INSERT INTO live_orders VALUES ('o_etf_sell','2026-11-27:checkpoint:14:50:00','510300.SH','sell',750,0,'limit',4.00,'filled','2026-11-27T14:50:00','2026-11-27T13:00:30')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_etf_sell','created','','2026-11-27T11:00:00')")
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at,broker_order_id,broker_trade_id) "
        "VALUES ('o_etf_sell','510300.SH','sell',750,4.00,5.03,'2026-11-27T13:00:30','b4','t4')"
    )
    con.commit()
    con.close()

    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    orders_map = {str(o["order_id"]): o for o in snap.orders}
    bench = lea.load_market_benchmarks(
        wh_root,
        snap.fills,
        orders_map,
        as_of=datetime(2026, 11, 27, 23, 59, 59, tzinfo=lea.SHANGHAI),
    )

    # 验证 14:25 晚 1us 的 bar 被严格判为 bar_not_visible_yet
    assert bench.decision_by_fill_id[3]["price"] is None
    assert bench.decision_by_fill_id[3]["unavailable_reason"] == "bar_not_visible_yet"
    # 验证 14:50 检查点晚于 13:00:30 成交被判 decision_after_fill_or_as_of
    assert bench.decision_by_fill_id[4]["price"] is None
    assert bench.decision_by_fill_id[4]["unavailable_reason"] == "decision_after_fill_or_as_of"
    # 验证 11:25 精确命中 13.70（绝不偷看 11:26 的 14.05）
    assert bench.decision_by_fill_id[2]["price"] == 13.70
    # 验证 510300.SH 13:00:30 成交匹配到上午 11:25 bar 被判 cross_session_stale
    assert bench.proxy_by_fill_id[4]["price"] is None
    assert bench.proxy_by_fill_id[4]["unavailable_reason"] == "cross_session_stale"

    report = lea.compute_attribution(
        snap,
        start=date(2026, 11, 26),
        end=date(2026, 11, 27),
        as_of=datetime(2026, 11, 27, 23, 59, 59, tzinfo=lea.SHANGHAI),
        benchmarks=bench,
    )
    assert report["calibration_gate"]["calibration_ready"] is False
    # 4 笔有效成交，其中 2 笔（buy 002275 + sell_1125 002275）有 decision_benchmark
    dec = report["slippage"]["decision_benchmark"]
    assert dec["eligible_fills"] == 4
    assert dec["covered_fills"] == 2
    assert dec["coverage_count_ratio"] == pytest.approx(0.5)
    assert dec["coverage_qty_ratio"] == pytest.approx(300 / 1150)

    # 验证 ETF 3000元卖出模型费 = 5.03（免印花税，显式传 Side.SELL + symbol）
    fee_by_oid = {x["order_id"]: x for x in report["fee_attribution"]["by_order"]}
    assert fee_by_oid["o_etf_sell"]["model_fee_with_min"] == 5.03
    assert fee_by_oid["o_etf_sell"]["min_commission_drag"] == round(5.03 - 0.26, 2)

    # 买卖双侧整数分守恒 + 除权日命中提示
    cons = report["descriptive_fifo"]["fee_conservation_cents"]
    assert cons["buy_conserved"] is True
    assert cons["sell_conserved"] is True
    assert len(report["descriptive_fifo"]["round_trips"][0]["observed_ex_date_hits"]) == 1
    assert any(f["dataset"] == "tushare_daily" for f in report["metadata"]["warehouse_files_read"])


def test_as_of_cutoff_created_transition_and_in_progress_strategy_run(tmp_path: Path):
    db_path = tmp_path / "cutoff.sqlite3"
    con = _init_live_db(db_path)
    # 计划 created_at=09:25:10，但实际 created transition=09:25:12
    con.execute(
        "INSERT INTO live_orders VALUES ('o_late','2026-12-01:auction:09:25:10','300607.SZ','buy',100,100,'limit',34.86,'submitted','2026-12-01T09:25:10','2026-12-01T09:25:12')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_late','created','','2026-12-01T09:25:12+08:00')")
    # 同批次两笔 100 股成交，首笔 transition state='filled' detail='t1'（非 200/200），截点在两笔之间应判 filled_partial_open
    con.execute(
        "INSERT INTO live_orders VALUES ('o_part','2026-12-01:auction:09:25:10','001318.SZ','buy',200,0,'limit',12.78,'filled','2026-12-01T09:25:00','2026-12-01T09:30:05')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_part','created','','2026-12-01T09:25:01')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_part','filled','t1','2026-12-01T09:25:05')")
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) "
        "VALUES ('o_part','001318.SZ','buy',100,12.75,5.01,'2026-12-01T09:25:05')"
    )
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) "
        "VALUES ('o_part','001318.SZ','buy',100,12.75,0.02,'2026-12-01T09:30:05')"
    )
    # strategy_run started 09:25:00, finished 09:25:20 -> as_of=09:25:11 绝不放行 summary/error/orders
    con.execute(
        "INSERT INTO live_strategy_runs VALUES ('2026-12-01:auction:09:25:10','2026-12-01','auction','2026-12-01T09:25:00','2026-12-01T09:25:20',20000,100000,0,100000,0,10,2,1,2,0,'SECRET_SUMMARY','{}','','SECRET_ERR','[]')"
    )
    con.commit()
    con.close()

    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    report = lea.compute_attribution(
        snap,
        start=date(2026, 12, 1),
        end=date(2026, 12, 1),
        as_of=datetime(2026, 12, 1, 9, 25, 11, tzinfo=lea.SHANGHAI),
    )
    oids = {o["order_id"]: o for o in report["orders_summary"]["orders"]}
    assert "o_late" not in oids  # created transition=09:25:12 > 09:25:11
    assert oids["o_part"]["classification"] == "filled_partial_open"
    # 未终结委托不送入整单最低佣金拆解
    assert "o_part" in report["fee_attribution"]["incomplete_orders_excluded"]
    assert report["fee_attribution"]["orders_evaluated"] == 0

    run = report["strategy_runs"][0]
    assert run["in_progress_at_as_of"] is True
    assert "summary" not in run and "error" not in run and "orders" not in run


def test_broker_mismatch_conflicting_propagation_reject_side_and_cross_window_fees(tmp_path: Path):
    db_path = tmp_path / "edge.sqlite3"
    con = _init_live_db(db_path)
    # 1) 柜台回报 200/200 但仅 100 股逐笔成交 -> filled_partial_with_broker_mismatch
    con.execute(
        "INSERT INTO live_orders VALUES ('o_mis','2026-12-02:auction:09:25:10','001318.SZ','buy',200,0,'limit',12.78,'filled','2026-12-02T09:25:10','2026-12-02T09:30:00')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_mis','created','','2026-12-02T09:25:10')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_mis','filled','200/200','2026-12-02T09:30:01')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_mis','001318.SZ','buy',100,12.75,5.01,'2026-12-02T09:30:00')")

    # 2) 冲突委托（filled_qty=300 > order_qty=100）-> 排除出完成率与逐成交统计
    con.execute(
        "INSERT INTO live_orders VALUES ('o_bad','2026-12-02:auction:09:25:10','600743.SH','buy',100,0,'limit',1.91,'filled','2026-12-02T09:25:10','2026-12-02T09:30:00')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_bad','created','','2026-12-02T09:25:10')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_bad','600743.SH','buy',300,1.91,5.01,'2026-12-02T09:30:00')")

    # 3) 跨日迟到卖出拒单：前一日卖出委托头，次日拒单库列默认写 BUY -> resolved_side='sell' 且保留 raw_side='buy'
    con.execute(
        "INSERT INTO live_orders VALUES ('o_prev_sell','2026-12-01:checkpoint:14:25:00','300607.SZ','sell',100,100,'limit',34.50,'rejected','2026-12-01T14:25:00','2026-12-02T09:00:00')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_prev_sell','created','','2026-12-01T14:25:00')")
    con.execute("INSERT INTO live_runtime_rejects(order_id,symbol,side,qty,reason,at) VALUES ('o_prev_sell','300607.SZ','buy',100,'late reject','2026-12-02T09:00:00')")
    # 孤儿拒单 -> resolved_side='unknown'
    con.execute("INSERT INTO live_runtime_rejects(order_id,symbol,side,qty,reason,at) VALUES ('o_ghost','300607.SZ','buy',100,'ghost','2026-12-02T09:05:00')")

    # 4) 跨窗委托（12-01 成交 100 股，12-02 成交 100 股）-> 12-02 窗口内排除出整单最低佣金
    con.execute(
        "INSERT INTO live_orders VALUES ('o_cross','2026-12-01:auction:09:25:10','002275.SZ','buy',200,0,'limit',13.50,'filled','2026-12-01T09:25:10','2026-12-02T09:30:00')"
    )
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_cross','created','','2026-12-01T09:25:10')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_cross','002275.SZ','buy',100,13.40,5.01,'2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_cross','002275.SZ','buy',100,13.40,0.02,'2026-12-02T09:30:00')")
    con.commit()
    con.close()

    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    report = lea.compute_attribution(
        snap,
        start=date(2026, 12, 2),
        end=date(2026, 12, 2),
        as_of=datetime(2026, 12, 2, 23, 59, 59, tzinfo=lea.SHANGHAI),
    )
    osym = report["orders_summary"]
    by_oid = {o["order_id"]: o for o in osym["orders"]}
    assert by_oid["o_mis"]["classification"] == "filled_partial_with_broker_mismatch"
    assert by_oid["o_bad"]["classification"] == "conflicting_state"
    assert osym["conflicting_orders"] == 1
    assert len(osym["conflicting_fills"]) == 1
    # o_bad 的成交已从 eligible_fills 排除，仅剩 o_mis 与 o_cross 两笔
    assert report["slippage"]["decision_benchmark"]["eligible_fills"] == 2
    assert "o_cross" in report["fee_attribution"]["cross_window_orders_excluded"]

    rejs = {r["order_id"]: r for r in report["rejects_summary"]["items"]}
    assert rejs["o_prev_sell"]["raw_side"] == "buy"
    assert rejs["o_prev_sell"]["resolved_side"] == "sell"
    assert rejs["o_ghost"]["resolved_side"] == "unknown"


def test_stock_sell_stamp_duty_and_fifo_sell_side_cent_conservation(tmp_path: Path):
    db_path = tmp_path / "fee_fifo.sqlite3"
    con = _init_live_db(db_path, include_optional_cols=False)  # N-1 缺可选列
    # 买入两批 100+100，卖出一笔 300 股 @ 10.00 (= 3000元，股票卖出：佣金5 + 过户0.03 + 印花税1.50 = 6.53)
    # 其中 200 股配对、100 股未匹配，检验卖侧整数分守恒
    con.execute("INSERT INTO live_orders VALUES ('b1','2026-12-01:auction:09:25:10','002275.SZ','buy',100,0,'limit',-5.0,'filled','2026-12-01T09:25:10','2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_orders VALUES ('b2','2026-12-01:auction:09:25:10','002275.SZ','buy',100,0,'limit',10.0,'filled','2026-12-01T09:25:10','2026-12-01T09:30:01')")
    con.execute("INSERT INTO live_orders VALUES ('s1','2026-12-02:checkpoint:11:25:00','002275.SZ','sell',300,0,'limit',10.0,'filled','2026-12-02T11:25:00','2026-12-02T11:25:05')")
    for oid, ts in (("b1", "2026-12-01T09:25:10"), ("b2", "2026-12-01T09:25:10"), ("s1", "2026-12-02T11:25:00")):
        con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES (?,'created','',?)", (oid, ts))
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('b1','002275.SZ','buy',100,9.50,5.01,'2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('b2','002275.SZ','buy',100,9.60,5.01,'2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('s1','002275.SZ','sell',300,10.00,6.53,'2026-12-02T11:25:05')")
    con.commit()
    con.close()

    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    assert snap.optional_columns["live_runtime_fills"] == []
    report = lea.compute_attribution(
        snap,
        start=date(2026, 12, 1),
        end=date(2026, 12, 2),
        as_of=datetime(2026, 12, 2, 23, 59, 59, tzinfo=lea.SHANGHAI),
    )
    fee_by_oid = {x["order_id"]: x for x in report["fee_attribution"]["by_order"]}
    assert fee_by_oid["s1"]["model_fee_with_min"] == 6.53
    assert report["slippage"]["limit_improvement"]["invalid_limit_price_fills"] == 1
    cons = report["descriptive_fifo"]["fee_conservation_cents"]
    assert cons["buy_conserved"] is True
    assert cons["sell_conserved"] is True
    assert cons["total_sell_fee_cents"] == 653
    assert cons["closed_sell_fee_cents"] + cons["unmatched_sell_fee_cents"] == 653
    assert report["descriptive_fifo"]["unmatched_sells_count"] == 1


def test_fail_closed_missing_dangling_and_external_cwd_direct_execution(tmp_path: Path):
    # 缺失文件与悬空软链
    snap, err, _ = lea.load_live_snapshot(tmp_path / "nope.sqlite3")
    assert snap is None and err == "missing_db"

    dangling = tmp_path / "dangling.sqlite3"
    dangling.symlink_to(tmp_path / "nonexistent-target.sqlite3")
    snap2, err2, _ = lea.load_live_snapshot(dangling)
    assert snap2 is None and err2 == "dangling_symlink"

    # 外部 cwd 仅设 PYTHONPATH=src 直接执行脚本
    empty_db = tmp_path / "empty.sqlite3"
    _init_live_db(empty_db).close()
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")}
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/live_execution_attribution.py"),
            "--state",
            str(empty_db),
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["available"] is True
    assert payload["orders_summary"]["overall_qty_fill_rate"] is None
    assert payload["slippage"]["decision_benchmark"]["total_slippage_bps"] is None
    assert payload["calibration_gate"]["calibration_ready"] is False

    # 非法费率 nan 与反向日期必须优雅返回 exit 2 且输出合法 JSON
    for extra in (["--commission-rate", "nan"], ["--start", "2026-12-05", "--end", "2026-12-01"]):
        bad_proc = subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "scripts/live_execution_attribution.py"),
                "--state",
                str(empty_db),
                *extra,
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad_proc.returncode == 2
        err_payload = json.loads(bad_proc.stdout)
        assert err_payload["available"] is False


def test_symbol_mismatch_conflict_and_missing_fee_fails_conservation(tmp_path: Path):
    db_path = tmp_path / "conflict_fee.sqlite3"
    con = _init_live_db(db_path)
    # 1) 委托为股票 002275.SZ，成交却是 ETF 510300.SH -> conflicting_state
    con.execute("INSERT INTO live_orders VALUES ('o_sym','2026-12-01:auction:09:25:10','002275.SZ','buy',100,0,'limit',10.0,'filled','2026-12-01T09:25:10','2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_sym','created','','2026-12-01T09:25:10')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_sym','510300.SH','buy',100,4.0,5.01,'2026-12-01T09:30:00')")
    # 2) 合法买单但 fee=-1.0（非法缺费）-> 排除出代理费拆解，且 buy_conserved 必为 False
    con.execute("INSERT INTO live_orders VALUES ('o_nofee','2026-12-01:auction:09:25:10','002275.SZ','buy',100,0,'limit',10.0,'filled','2026-12-01T09:25:10','2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_nofee','created','','2026-12-01T09:25:10')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_nofee','002275.SZ','buy',100,10.0,-1.0,'2026-12-01T09:30:00')")
    # 3) 孤儿拒单同 order_id 但不同标的成交 -> resolved_side='side_conflict'
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_orphan_sym','510300.SH','sell',100,4.0,5.01,'2026-12-01T09:35:00')")
    con.execute("INSERT INTO live_runtime_rejects(order_id,symbol,side,qty,reason,at) VALUES ('o_orphan_sym','002275.SZ','weird',100,'diff sym','2026-12-01T09:36:00')")
    con.commit()
    con.close()

    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    report = lea.compute_attribution(
        snap,
        start=date(2026, 12, 1),
        end=date.max,
        as_of=datetime(2026, 12, 1, 23, 59, 59, tzinfo=lea.SHANGHAI),
    )
    by_oid = {o["order_id"]: o for o in report["orders_summary"]["orders"]}
    assert by_oid["o_sym"]["classification"] == "conflicting_state"
    assert "o_nofee" in report["fee_attribution"]["incomplete_orders_excluded"]
    cons = report["descriptive_fifo"]["fee_conservation_cents"]
    assert cons["buy_conserved"] is False
    assert cons["missing_buy_fee_fills"] == 1
    assert cons["conflicting_buy_fills"] == 1
    rej = report["rejects_summary"]["items"][0]
    assert rej["raw_side"] == "invalid:weird"
    assert rej["resolved_side"] == "side_conflict"


# =====================================================================
# PR 2a: 内置受审 Structural V1.2 只读参考回测对齐（v2）单测与端到端测试
# =====================================================================


def _build_structural_e2e_warehouse(
    wh_dir: Path, write_daily_bars, *, drop_candidate_open: bool = False
):
    """构造可驱动真实 BacktestEngine 触发 Structural V1.2 LOW_MAIN 买入的离线只读仓库。"""
    import polars as pl
    import pyarrow as pa
    from qsys.data import schema
    from qsys.data.pipeline.delisting import build_delisting_pool
    from qsys.data.storage import Warehouse

    wh = Warehouse(wh_dir)
    start_day = date(2024, 1, 2)
    days = [start_day + timedelta(days=i) for i in range(120)]
    yesterday, today = days[-2], days[-1]
    sym = "600001.SH"
    n = len(days)

    # 1) 权威 SSE 交易日历（覆盖 start_day ~ today，含周末/连续每日）
    wh.write(
        "trading_calendar",
        pa.table(
            {
                "market": ["SSE"] * n,
                "dt": list(days),
                "is_open": [True] * n,
                "pretrade_date": [None] + list(days[:-1]),
            },
            schema=schema.TRADING_CALENDAR,
        ),
        year=2024,
    )

    # 2) instruments（主板非 ST：双股 600001.SH + 600002.SH，使 drop_candidate_open=True 仅缺单股开盘价，
    #    不触发前置整日无日线拦截，从而真实验证 _check_tradable_candidate_open_coverage）
    sym2 = "600002.SH"
    wh.write(
        "instruments",
        pa.table(
            {
                "symbol": [sym, sym2],
                "name": ["测试主板", "测试主板2"],
                "market": ["SH", "SH"],
                "board": ["main", "main"],
                "list_date": [date(2020, 1, 2), date(2020, 1, 2)],
                "delist_date": [None, None],
                "as_of": [today, today],
            },
            schema=schema.INSTRUMENTS,
        ),
    )

    # 3) 日线（写进 tushare_daily）：sym2 当日日线完整，drop_candidate_open=True 仅剔除 sym 当日行
    closes = [12.0] * (n - 1) + [10.0]
    closes[-2] = 10.0
    opens: list[float | None] = [12.0] * (n - 1) + [None if drop_candidate_open else 9.6]
    bars_df1 = pl.DataFrame({
        "symbol": [sym] * n,
        "dt": list(days),
        "open": opens,
        "high": [14.0] * n,
        "low": [9.5] * n,
        "close": closes,
        "volume": [100000.0] * n,
        "amount": [2e8] * n,
    })
    if drop_candidate_open:
        bars_df1 = bars_df1.filter(pl.col("dt") != today)
    bars_df2 = pl.DataFrame({
        "symbol": [sym2] * n,
        "dt": list(days),
        "open": [10.0] * n,
        "high": [10.5] * n,
        "low": [9.8] * n,
        "close": [10.2] * n,
        "volume": [100000.0] * n,
        "amount": [1e8] * n,
    })
    write_daily_bars(wh, pl.concat([bars_df1, bars_df2]))

    # 4) daily_flags
    wh.write(
        "daily_flags",
        pa.table(
            {
                "dt": list(days),
                "symbol": [sym] * n,
                "prev_close": [10.0] * n,
                "adj_prev_close": [10.0] * n,
                "limit_up": [11.0] * n,
                "limit_down": [9.0] * n,
                "is_limit_up": [d == yesterday for d in days],
                "is_limit_down": [False] * n,
                "touched_limit_up": [d == yesterday for d in days],
                "is_broken_board": [False] * n,
                "is_first_board": [d == yesterday for d in days],
                "limit_pct": [0.10] * n,
                "is_st": [False] * n,
                "st_source": ["paid"] * n,
            },
            schema=schema.DAILY_FLAGS,
        ),
        year=2024,
    )

    # 5) price_limits_daily
    wh.write(
        "price_limits_daily",
        pa.table(
            {
                "dt": list(days),
                "symbol": [sym] * n,
                "pre_close": [10.0] * n,
                "limit_up": [11.0] * n,
                "limit_down": [9.0] * n,
            },
            schema=schema.PRICE_LIMITS_DAILY,
        ),
        year=2024,
    )

    # 6) adj_factors
    wh.write(
        "adj_factors",
        pa.table(
            {
                "symbol": [sym] * n,
                "dt": list(days),
                "cum_factor": [1.0] * n,
                "cum_share_factor": [1.0] * n,
            },
            schema=schema.ADJ_FACTORS,
        ),
    )

    # 7) market_regime
    wh.write(
        "market_regime",
        pa.table(
            {
                "dt": list(days),
                "limit_up_count": [1] * n,
                "limit_down_count": [1] * n,
                "limit_up_down_ratio": [1.0] * n,
                "touched_limit_up_count": [200] * n,
                "broken_board_count": [0] * n,
                "broken_board_rate": [0.0] * n,
                "first_board_count": [1] * n,
                "market_advance_ratio": [0.9] * n,
                "market_median_return_1d": [0.5] * n,
                "market_total_money": [1e10] * n,
                "prior_limitup_nextday_return_mean": [-0.5] * n,
                "prior_limitup_nextday_return_median": [-0.5] * n,
                "valid_stock_count": [100] * n,
                "index_ma20_slope_5d": [-0.5] * n,
            },
            schema=schema.MARKET_REGIME,
        ),
        year=2024,
    )

    # 8) valuation_snapshot
    wh.write(
        "valuation_snapshot",
        pa.table(
            {
                "dt": list(days),
                "symbol": [sym] * n,
                "close": [10.0] * n,
                "market_cap": [100.0] * n,
                "circulating_market_cap": [300.0] * n,
                "turnover_ratio": [1.0] * n,
            },
            schema=schema.VALUATION_SNAPSHOT,
        ),
        year=2024,
    )

    # 9) minute_bars（竞价 09:30 + 盘中检查点 11:25 / 14:25 / 14:50，保证分钟覆盖完整）
    minute_dts = []
    for d in (yesterday, today):
        for hh, mm in ((9, 30), (11, 25), (14, 25), (14, 50)):
            minute_dts.append(datetime.combine(d, dtime(hh, mm)))
    m_n = len(minute_dts)
    wh.write(
        "minute_bars",
        pa.table(
            {
                "symbol": [sym] * m_n,
                "dt": minute_dts,
                "open": [9.6] * m_n,
                "high": [9.8] * m_n,
                "low": [9.5] * m_n,
                "close": [9.7] * m_n,
                "volume": [100000.0] * m_n,
                "amount": [9.6e5] * m_n,
            },
            schema=schema.MINUTE_BARS,
        ),
        year=2024,
    )
    build_delisting_pool(wh, start_day, today)
    return sym, yesterday, today


def test_pr2a_param_validation_and_security_guards(tmp_path: Path):
    # 非法策略白名单
    with pytest.raises(ValueError, match="不支持的参考策略标识"):
        lea._load_reference_params(
            strategy_key="arbitrary_file.py",
            params_file=None,
            params_json=None,
            max_position_value=None,
        )

    # 字面量 NaN / Infinity / 1e309 / "NaN" / bool 冒充 float 均拒绝
    for bad in (
        '{"entry_price_buffer": NaN}',
        '{"entry_price_buffer": Infinity}',
        '{"entry_price_buffer": 1e309}',
        '{"entry_price_buffer": "NaN"}',
        '{"entry_price_buffer": false}',
    ):
        with pytest.raises(ValueError):
            lea._load_reference_params(
                strategy_key="structural_v1_2",
                params_file=None,
                params_json=bad,
                max_position_value=None,
            )

    # 参数文件软链接拒绝
    real_p = tmp_path / "params.json"
    real_p.write_text('{"entry_price_buffer": 0.03}', encoding="utf-8")
    link_p = tmp_path / "params_link.json"
    link_p.symlink_to(real_p)
    with pytest.raises(ValueError, match="软链接"):
        lea._load_reference_params(
            strategy_key="structural_v1_2",
            params_file=link_p,
            params_json=None,
            max_position_value=None,
        )

    # 互斥拒绝
    with pytest.raises(ValueError, match="互斥"):
        lea._load_reference_params(
            strategy_key="structural_v1_2",
            params_file=real_p,
            params_json="{}",
            max_position_value=None,
        )

    # 合法参数 + 独立 max_position_value
    ok = lea._load_reference_params(
        strategy_key="structural_v1_2",
        params_file=real_p,
        params_json=None,
        max_position_value=10000.0,
    )
    assert ok["entry_price_buffer"] == pytest.approx(0.03)
    assert ok["max_position_value"] == pytest.approx(10000.0)


def test_pr2a_audit_live_orders_as_of_and_dispatch_split(tmp_path: Path):
    db_path = tmp_path / "split.sqlite3"
    con = _init_live_db(db_path)
    # 1) 正常派发并成交
    con.execute("INSERT INTO live_orders VALUES ('o_pub','2026-12-01:auction:09:25:10','600001.SH','buy',100,0,'limit',9.8,'filled','2026-12-01T09:25:10','2026-12-01T09:30:00')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_pub','created','','2026-12-01T09:25:10')")
    con.execute("INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES ('o_pub','600001.SH','buy',100,9.62,5.01,'2026-12-01T09:30:00')")
    # 2) 本地拦截（不应入 published）
    con.execute("INSERT INTO live_orders VALUES ('o_blk','2026-12-01:checkpoint:11:25:00','600001.SH','sell',100,100,'market',NULL,'rejected','2026-12-01T11:25:00','2026-12-01T11:25:00')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_blk','created','','2026-12-01T11:25:00')")
    con.execute("INSERT INTO live_runtime_rejects(order_id,symbol,side,qty,reason,at) VALUES ('o_blk','600001.SH','sell',100,'kill_switch:active','2026-12-01T11:25:00')")
    con.commit()
    con.close()

    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None

    # 盘中 as_of 必须拒绝
    audited, a_err, _ = lea._audit_live_orders_for_alignment(
        snap,
        start=date(2026, 12, 1),
        end=date(2026, 12, 1),
        as_of=datetime(2026, 12, 1, 14, 0, 0, tzinfo=lea.SHANGHAI),
        last_session=date(2026, 12, 1),
        now_sh=datetime(2026, 12, 2, 10, 0, 0, tzinfo=lea.SHANGHAI),
    )
    assert audited is None and a_err == "intraday_or_unsettled_orders_at_as_of"

    # 未来 as_of（即使仅 +2s）必须严格拒绝（H3）
    audited, a_err, _ = lea._audit_live_orders_for_alignment(
        snap,
        start=date(2026, 12, 1),
        end=date(2026, 12, 1),
        as_of=datetime(2026, 12, 2, 10, 0, 2, tzinfo=lea.SHANGHAI),
        last_session=date(2026, 12, 1),
        now_sh=datetime(2026, 12, 2, 10, 0, 0, tzinfo=lea.SHANGHAI),
    )
    assert audited is None and a_err == "future_as_of_rejected"

    # 收盘后 as_of 精确分流
    audited, a_err, _ = lea._audit_live_orders_for_alignment(
        snap,
        start=date(2026, 12, 1),
        end=date(2026, 12, 1),
        as_of=datetime(2026, 12, 1, 16, 0, 0, tzinfo=lea.SHANGHAI),
        last_session=date(2026, 12, 1),
        now_sh=datetime(2026, 12, 2, 10, 0, 0, tzinfo=lea.SHANGHAI),
    )
    assert a_err is None and audited is not None
    assert [o["order_id"] for o in audited["published"]] == ["o_pub"]
    assert [o["order_id"] for o in audited["locally_blocked"]] == ["o_blk"]
    assert audited["unknown_dispatch"] == []


def test_pr2a_corporate_action_isolates_symbol_until_flat():
    from types import SimpleNamespace

    # Day 1 买入 100 股；Day 2 发生送转（ex_date=Day 2）；Day 2 仍持仓；Day 3 清仓；Day 4 新买新卖恢复干净 FIFO
    d1, d2, d3, d4 = date(2024, 5, 6), date(2024, 5, 7), date(2024, 5, 8), date(2024, 5, 9)
    fills = [
        SimpleNamespace(order_id="o1", symbol="600001.SH", side="buy", qty=100, price=10.0, fee=5.0, filled_at=datetime.combine(d1, dtime(9, 30))),
        SimpleNamespace(order_id="o2", symbol="600001.SH", side="sell", qty=150, price=7.0, fee=5.0, filled_at=datetime.combine(d3, dtime(11, 25))),
        SimpleNamespace(order_id="o3", symbol="600001.SH", side="buy", qty=100, price=8.0, fee=5.0, filled_at=datetime.combine(d4, dtime(9, 30))),
        SimpleNamespace(order_id="o4", symbol="600001.SH", side="sell", qty=100, price=9.0, fee=5.0, filled_at=datetime.combine(d4, dtime(14, 25))),
    ]
    order_meta = {
        "o1": {"branch_tag": "HIGH_MAIN"},
        "o2": {"branch_tag": "HIGH_MAIN"},
        "o3": {"branch_tag": "LOW_MAIN"},
        "o4": {"branch_tag": "LOW_MAIN"},
    }
    # 使用 runner.corporate_actions 真实返回形状 dict[date, list[CorporateAction]]（B1）
    ca_dict = {d2: [SimpleNamespace(symbol="600001.SH", ex_date=d2)]}
    # Day 2 故意不写入 eod_pos（验证 M3：缺收盘快照不误解除隔离），Day 3 明确清仓为 0
    eod_pos = {d1: {"600001.SH": 100}, d3: {}, d4: {}}

    res = lea._build_backtest_audit_fifo(fills, order_meta, ca_dict, eod_pos)
    assert res["corporate_action_affected_symbols"] == ["600001.SH"]
    # 仅 Day 4 清仓后重新建仓的干净闭环计入 round_trips，且标签为 LOW_MAIN
    assert len(res["round_trips"]) == 1
    assert res["round_trips"][0]["branch_tag"] == "LOW_MAIN"
    assert res["round_trips"][0]["gross_pnl"] == pytest.approx(100.0)


def test_pr2a_real_cli_and_backtest_engine_e2e_and_h2_missing_open(tmp_path: Path, write_daily_bars):
    """真实 CLI（外部 cwd）+ 真实 BacktestEngine 端到端对齐，以及 H2 单独缺开盘价 fail-closed 负例。"""
    wh_dir = tmp_path / "warehouse_ok"
    sym, _yesterday, today = _build_structural_e2e_warehouse(
        wh_dir, write_daily_bars, drop_candidate_open=False
    )

    # 构造实盘 live-state.sqlite3：同日 09:25:10 买入同一标的 600001.SH
    db_path = tmp_path / "live_e2e.sqlite3"
    con = _init_live_db(db_path)
    ev_key = f"{today.isoformat()}:auction:09:25:10"
    con.execute(
        "INSERT INTO live_orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ("o_live_1", ev_key, sym, "buy", 1000, 0, "limit", 9.8, "filled", f"{today.isoformat()}T09:25:10", f"{today.isoformat()}T09:30:00"),
    )
    con.execute(
        "INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_live_1','created','',?)",
        (f"{today.isoformat()}T09:25:10",),
    )
    con.execute(
        "INSERT INTO live_runtime_fills(order_id,symbol,side,qty,price,fee,filled_at) VALUES (?,?,?,?,?,?,?)",
        ("o_live_1", sym, "buy", 1000, 9.65, 5.10, f"{today.isoformat()}T09:30:00"),
    )
    con.commit()
    con.close()

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    as_of_str = f"{today.isoformat()}T16:00:00+08:00"

    # 1) 真实 CLI 外部 cwd 跑 reference 模式（JSON）
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/live_execution_attribution.py"),
            "--state",
            str(db_path),
            "--warehouse",
            str(wh_dir),
            "--backtest-mode",
            "reference",
            "--start",
            today.isoformat(),
            "--end",
            today.isoformat(),
            "--as-of",
            as_of_str,
            "--reference-strategy",
            "structural_v1_2",
            "--reference-entry-fill",
            "open",
            "--reference-initial-cash",
            "100000",
            "--format",
            "json",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["schema_version"] == "live_execution_attribution.v2"
    assert payload["calibration_gate"]["calibration_ready"] is False
    align = payload["backtest_alignment"]
    assert align["alignment_available"] is True, align
    assert align["warehouse_digest_mode"] == "metadata_stat"
    assert align["summary"]["matched_both_count"] == 1
    assert align["matched_both"][0]["branch_tag"] == "LOW_MAIN"
    assert align["by_branch_exact"]["LOW_MAIN"]["matched_orders"] == 1
    assert align["by_branch_group"]["LOW"]["matched_orders"] == 1

    # 2) 验证 v2 Markdown 渲染包含第 5 节
    md = lea.render_markdown(payload)
    assert "同区间严格回测参考对齐（PR 2a · v2）" in md
    assert "双侧配对 `1`" in md

    # 3) R5 H2 编码放行条件负例：分钟数据仍在，但非停牌可交易候选缺当日开盘价 -> 拒绝对齐
    wh_missing_open = tmp_path / "warehouse_missing_open"
    _build_structural_e2e_warehouse(wh_missing_open, write_daily_bars, drop_candidate_open=True)
    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    res_missing = lea._run_reference_backtest_alignment(
        snap,
        warehouse=wh_missing_open,
        start=today,
        end=today,
        as_of=datetime.combine(today, dtime(16, 0), tzinfo=lea.SHANGHAI),
        strategy_key="structural_v1_2",
        entry_fill="open",
        initial_cash=100000.0,
        params_file=None,
        params_json=None,
        max_position_value=None,
        now_sh=datetime.combine(today + timedelta(days=1), dtime(10, 0), tzinfo=lea.SHANGHAI),
    )
    assert res_missing["alignment_available"] is False
    assert res_missing["unavailable_reason"] == "missing_required_market_data"
    assert "非停牌可交易候选缺当日开盘价" in res_missing["detail"]

    # 4) --backtest-mode reference 与 --snapshot-to 互斥
    bad_combo = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts/live_execution_attribution.py"),
            "--state",
            str(db_path),
            "--warehouse",
            str(wh_dir),
            "--backtest-mode",
            "reference",
            "--snapshot-to",
            str(tmp_path / "snap.sqlite3"),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad_combo.returncode == 2
    assert json.loads(bad_combo.stdout)["available"] is False


def test_pr2a_warehouse_mutation_detected_during_backtest(tmp_path: Path, write_daily_bars, monkeypatch):
    """H8 负例：回测期间 Warehouse 目录新增/修改文件时 fail-closed 返回 warehouse_mutated_during_backtest。"""
    wh_dir = tmp_path / "warehouse_mut"
    sym, _yesterday, today = _build_structural_e2e_warehouse(
        wh_dir, write_daily_bars, drop_candidate_open=False
    )
    db_path = tmp_path / "live_mut.sqlite3"
    con = _init_live_db(db_path)
    con.commit()
    con.close()
    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None

    orig_on_session_end = lea._ReferenceStrategyProxy.on_session_end

    def _mutate_on_end(self, ctx):
        orig_on_session_end(self, ctx)
        (wh_dir / "concurrent_injected.parquet").write_bytes(b"mutated")

    monkeypatch.setattr(lea._ReferenceStrategyProxy, "on_session_end", _mutate_on_end)
    res = lea._run_reference_backtest_alignment(
        snap,
        warehouse=wh_dir,
        start=today,
        end=today,
        as_of=datetime.combine(today, dtime(16, 0), tzinfo=lea.SHANGHAI),
        strategy_key="structural_v1_2",
        entry_fill="open",
        initial_cash=100000.0,
        params_file=None,
        params_json=None,
        max_position_value=None,
        now_sh=datetime.combine(today + timedelta(days=1), dtime(10, 0), tzinfo=lea.SHANGHAI),
    )
    assert res["alignment_available"] is False
    assert res["unavailable_reason"] == "warehouse_mutated_during_backtest"
    assert res["warehouse_before"]["digest_mode"] == "metadata_stat"

    # 同时验证显式开启 verify_warehouse_content_sha256=True 走 content_sha256 模式且能捕获字节篡改
    d_meta = lea._snapshot_warehouse_tree_digest(wh_dir, verify_content_sha256=False)
    d_sha_1 = lea._snapshot_warehouse_tree_digest(wh_dir, verify_content_sha256=True)
    assert d_meta["digest_mode"] == "metadata_stat"
    assert d_sha_1["digest_mode"] == "content_sha256"
    assert d_meta["file_count"] == d_sha_1["file_count"]
    (wh_dir / "concurrent_injected.parquet").write_bytes(b"mutated2")
    d_sha_2 = lea._snapshot_warehouse_tree_digest(wh_dir, verify_content_sha256=True)
    assert d_sha_2["tree_sha256"] != d_sha_1["tree_sha256"]

    # 验证 CLI --verify-warehouse-content-sha256 透传
    parsed = lea._build_parser().parse_args([
        "--state", str(db_path), "--warehouse", str(wh_dir),
        "--backtest-mode", "reference", "--verify-warehouse-content-sha256",
    ])
    assert parsed.verify_warehouse_content_sha256 is True


def test_pr2a_unknown_dispatch_blocks_slot_and_non_sequential_binding(tmp_path: Path):
    """H5 非顺序 order_id 绑定 + H7 仅 sent/unknown 派发阻断同槽配对。"""
    from types import SimpleNamespace

    # H5：乱序 orders 精确绑定四类分支标签，同键不同标签记 unknown_branch
    t0 = datetime(2024, 5, 6, 9, 30)
    intents = [
        lea._CapturedIntent(date(2024, 5, 6), "auction", "09:30:00", t0, "600001.SH", "buy", 100, 10.0, "LOW_MAIN"),
        lea._CapturedIntent(date(2024, 5, 6), "auction", "09:30:00", t0, "300001.SZ", "sell", 200, None, "HIGH_CHINEXT"),
    ]
    # 模拟引擎先撮合卖单再撮合买单的顺序重排
    orders = [
        SimpleNamespace(order_id="o1", symbol="300001.SZ", side="sell", qty=200, limit_price=None, created_at=t0),
        SimpleNamespace(order_id="o2", symbol="600001.SH", side="buy", qty=100, limit_price=10.0, created_at=t0),
    ]
    bound, amb = lea._bind_backtest_orders_to_intents(orders, intents)
    assert amb == 0
    assert bound["o1"]["branch_tag"] == "HIGH_CHINEXT"
    assert bound["o2"]["branch_tag"] == "LOW_MAIN"

    # H7：仅有 created + sent + rejected(无明确券商/本地前缀) 时不得归为 published_to_transport
    db_path = tmp_path / "unk_dispatch.sqlite3"
    con = _init_live_db(db_path)
    con.execute("INSERT INTO live_orders VALUES ('o_unk','2026-12-01:checkpoint:11:25:00','600001.SH','sell',100,100,'market',NULL,'rejected','2026-12-01T11:25:00','2026-12-01T11:25:01')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_unk','created','','2026-12-01T11:25:00')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_unk','sent','','2026-12-01T11:25:00')")
    con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o_unk','rejected','','2026-12-01T11:25:01')")
    con.commit()
    con.close()
    snap, err, _ = lea.load_live_snapshot(db_path)
    assert err is None and snap is not None
    audited, a_err, _ = lea._audit_live_orders_for_alignment(
        snap,
        start=date(2026, 12, 1),
        end=date(2026, 12, 1),
        as_of=datetime(2026, 12, 1, 16, 0, tzinfo=lea.SHANGHAI),
        last_session=date(2026, 12, 1),
        now_sh=datetime(2026, 12, 2, 10, 0, tzinfo=lea.SHANGHAI),
    )
    assert a_err is None and audited is not None
    assert audited["published"] == []
    assert [o["order_id"] for o in audited["unknown_dispatch"]] == ["o_unk"]

    # H5 同键多标签污染全桶（首末两笔均须为 unknown_branch）
    dup_intents = [
        lea._CapturedIntent(date(2024, 5, 6), "auction", "09:30:00", t0, "600001.SH", "buy", 100, 10.0, "LOW_MAIN"),
        lea._CapturedIntent(date(2024, 5, 6), "auction", "09:30:00", t0, "600001.SH", "buy", 100, 10.0, "HIGH_MAIN"),
    ]
    dup_orders = [
        SimpleNamespace(order_id="d1", symbol="600001.SH", side="buy", qty=100, limit_price=10.0, created_at=t0),
        SimpleNamespace(order_id="d2", symbol="600001.SH", side="buy", qty=100, limit_price=10.0, created_at=t0),
    ]
    dup_bound, dup_amb = lea._bind_backtest_orders_to_intents(dup_orders, dup_intents)
    assert dup_bound["d1"]["branch_tag"] == "unknown_branch"
    assert dup_bound["d2"]["branch_tag"] == "unknown_branch"
    assert dup_amb == 2


def test_pr2a_legacy_live_events_and_cli_negative_guards(tmp_path: Path):
    """B3 旧版精简 live_events 在 off 模式零回归 + M4 CLI 必填参数/超窗/bytecode 恢复负例。"""
    db_path = tmp_path / "legacy.sqlite3"
    con = _init_live_db(db_path)
    # 模拟不含 scheduled_at 列的旧版精简 live_events 表
    con.execute("CREATE TABLE live_events (event_key TEXT PRIMARY KEY, status TEXT)")
    con.execute("INSERT INTO live_events VALUES ('2026-12-01:auction:09:25:10', 'completed')")
    con.commit()
    con.close()

    # off 模式必须零回归正常加载
    snap, err, detail = lea.load_live_snapshot(db_path)
    assert err is None, detail
    assert snap is not None and len(snap.live_events) == 1

    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
    # 缺 --warehouse / 缺 --start / 缺 --reference-initial-cash / 超 180 天均返回 exit 2
    bad_arg_sets = [
        ["--backtest-mode", "reference", "--start", "2024-04-30", "--end", "2024-04-30", "--reference-initial-cash", "100000"],
        ["--backtest-mode", "reference", "--warehouse", str(tmp_path), "--reference-initial-cash", "100000"],
        ["--backtest-mode", "reference", "--warehouse", str(tmp_path), "--start", "2024-04-30", "--end", "2024-04-30"],
        ["--backtest-mode", "reference", "--warehouse", str(tmp_path), "--start", "2024-01-01", "--end", "2024-12-31", "--reference-initial-cash", "100000"],
    ]
    for extra in bad_arg_sets:
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts/live_execution_attribution.py"), "--state", str(db_path), *extra],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 2, f"expected exit 2 for {extra}, got {proc.returncode}: {proc.stdout} {proc.stderr}"
        assert json.loads(proc.stdout)["available"] is False

    # sys.dont_write_bytecode 在异常后完整恢复
    orig_dbc = sys.dont_write_bytecode
    with pytest.raises(ValueError):
        lea._run_reference_backtest_alignment(
            snap,
            warehouse=tmp_path,
            start=date(2024, 1, 1),
            end=date(2024, 12, 31),
            as_of=datetime(2024, 12, 31, 16, 0, tzinfo=lea.SHANGHAI),
            strategy_key="structural_v1_2",
            entry_fill="open",
            initial_cash=100000.0,
            params_file=None,
            params_json=None,
            max_position_value=None,
        )
    assert sys.dont_write_bytecode is orig_dbc
