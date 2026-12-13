"""数据到达（#709 B4a）：服务登记表 + ServiceRun 纯派生。"""

from __future__ import annotations

import json
from datetime import date, datetime
from zoneinfo import ZoneInfo

from qsys.webapp.queries.data_arrival import data_arrival, producers

TZ = ZoneInfo("Asia/Shanghai")
DAY = date(2026, 11, 20)
CORE = ["price_limits_daily", "limit_list_daily", "suspend_daily"]


def write_run(root, service, *, status="succeeded", finished="2026-11-20T17:12:00+08:00", n=0):
    folder = root / service / "2026" / "11" / "20"
    folder.mkdir(parents=True, exist_ok=True)
    body = {"run_id": f"{service}-{n}", "service": service, "status": status,
            "session": DAY.isoformat(), "started_at": finished, "finished_at": finished}
    (folder / f"{service}-{n}.json").write_text(json.dumps(body), encoding="utf-8")


def days(_s, _e):
    return {date(2026, 11, 19): True, DAY: True, date(2026, 11, 21): False, date(2026, 11, 22): False}


def test_producers_only_daily_services_and_core_tables():
    m = producers(["price_limits_daily", "limit_list_daily", "not_a_table"])
    assert {s.id for s in m["price_limits_daily"]} == {"premarket-limits", "tushare-sync"}
    assert [s.id for s in m["limit_list_daily"]] == ["tushare-sync"]
    assert "not_a_table" not in m


def test_arrival_uses_latest_success_and_ignores_failures(tmp_path):
    write_run(tmp_path, "premarket-limits", finished="2026-11-20T09:01:00+08:00")
    write_run(tmp_path, "tushare-sync", finished="2026-11-20T17:30:00+08:00")
    write_run(tmp_path, "tushare-sync", status="failed", finished="2026-11-20T19:00:00+08:00", n=1)
    a = data_arrival(tmp_path, CORE, days, datetime(2026, 11, 22, 10, 0, tzinfo=TZ))
    assert a.available and a.session == DAY
    rows = {r.table: r for r in a.tables}
    # 两个服务都写涨跌停价：取最晚一次成功；失败的 19:00 不算
    assert rows["price_limits_daily"].by == "tushare-sync"
    assert rows["price_limits_daily"].arrived_at.hour == 17
    assert rows["limit_list_daily"].state == "arrived"
    assert a.latest is not None and a.latest.arrived_at.hour == 17
    assert a.arrived == a.expected == len(a.tables)


def test_missing_runs_split_pending_and_overdue_by_due(tmp_path):
    write_run(tmp_path, "premarket-limits", finished="2026-11-20T09:01:00+08:00")
    # 18:00：premarket 已到，tushare-sync 截止 19:30 未过 → 只写它的表为 pending
    a = data_arrival(tmp_path, CORE, lambda s, e: {DAY: True}, datetime(2026, 11, 20, 18, 0, tzinfo=TZ))
    rows = {r.table: r for r in a.tables}
    assert rows["price_limits_daily"].state == "arrived"
    assert rows["limit_list_daily"].state == "pending"
    a = data_arrival(tmp_path, CORE, lambda s, e: {DAY: True}, datetime(2026, 11, 20, 20, 0, tzinfo=TZ))
    assert {r.table: r for r in a.tables}["limit_list_daily"].state == "overdue"


def test_calendar_missing_or_failing_is_unavailable(tmp_path):
    now = datetime(2026, 11, 22, 10, 0, tzinfo=TZ)
    assert data_arrival(tmp_path, CORE, None, now).available is False

    def boom(s, e):
        raise OSError("warehouse busy")
    a = data_arrival(tmp_path, CORE, boom, now)
    assert a.available is False and "读取失败" in a.message and a.tables == []


def test_overdue_reasons_distinguish_task_failed_monitoring_missing_and_evidence_missing(tmp_path):
    """#852：区分监测缺证（无 run 目录/0 记录）、任务未成功、与无关服务有记录但目标服务无记录。"""
    late = datetime(2026, 11, 20, 20, 0, tzinfo=TZ)
    # 1) runs_root 不存在或当日 0 记录 → monitoring_missing
    missing_dir = data_arrival(tmp_path / "absent", CORE, lambda s, e: {DAY: True}, late)
    assert all(r.reason == "monitoring_missing" for r in missing_dir.tables)

    # 2) 其他服务有记录，但 tushare-sync 当日 0 记录 → evidence_missing（绝不误判为确定 task_failed）
    write_run(tmp_path, "premarket-limits", finished="2026-11-20T09:01:00+08:00")
    partial = {r.table: r for r in data_arrival(tmp_path, CORE, lambda s, e: {DAY: True}, late).tables}
    assert partial["price_limits_daily"].reason == "arrived"
    assert partial["limit_list_daily"].reason == "evidence_missing"

    # 3) 目标服务有非成功运行记录 → task_failed
    write_run(tmp_path, "tushare-sync", status="failed", finished="2026-11-20T19:00:00+08:00")
    failed = {r.table: r for r in data_arrival(tmp_path, CORE, lambda s, e: {DAY: True}, late).tables}
    assert failed["limit_list_daily"].reason == "task_failed"
