"""Structural V1.2 实盘执行质量只读归因（#804 阶段一）单元测试。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from datetime import date, datetime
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
