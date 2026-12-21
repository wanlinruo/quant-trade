"""板块复盘只读接口，真实 SQLite、Parquet、锁与 Web 查询预算。"""

import fcntl
import json
import sqlite3
from time import monotonic
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, timedelta

import polars as pl
import pyarrow as pa
import pytest
from fastapi.testclient import TestClient

from qsys.data import schema
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.queries import sector, sector_archive as source
from tests.board.test_close_readback import populate, read, write
from tests.board.test_concept_breadth import sample
from tests.board.test_reconcile_evidence import DAY, EXTRA, U, Z, arguments, change

NOW = datetime(2026, 12, 19, 20, tzinfo=LOCAL_TZ)
URL = f"/api/app/sector?day={DAY}"


@pytest.fixture
def archive(tmp_path, warehouse, monkeypatch):
    args = populate(arguments(tmp_path, warehouse))
    change(args, "UPDATE day_meta SET concept_fetched_at=?, concept_sha='test'",
           (f"{DAY}T08:30:00",))
    change(args, "INSERT INTO concepts VALUES (?, '885001.TI', '概念甲', 2, 2)", (str(DAY),))
    for s in (U, Z):
        change(args, "INSERT INTO concept_members VALUES (?, '885001.TI', ?)", (str(DAY), s))
    warehouse.write("security_name_history", pa.Table.from_pylist(
        [dict(symbol=s, name="股票"+s, start_date=DAY) for s in (U, Z, EXTRA)],
        schema=schema.SECURITY_NAME_HISTORY))
    root = tmp_path / "runs"
    for name, raw in args["records"].items():
        file = root / "tushare-sync" / name
        file.parent.mkdir(parents=True)
        file.write_bytes(raw)
    # 在合成仓库封存一次，以下所有测试使用该固定版本。生产代码不生成准入清单。
    for module in (sector, source):
        monkeypatch.setattr(module, "datetime", type("Clock", (datetime,), {"now": lambda tz: NOW}))
    for key in list(source.APPROVED):
        monkeypatch.delitem(source.APPROVED, key)
    monkeypatch.setitem(source.APPROVED, DAY, "pending")
    digest = source._digest
    observed = []

    def capture(material):
        observed.append(digest(material))
        return observed[-1]

    with monkeypatch.context() as m:
        m.setattr(source, "_digest", capture)
        with pytest.raises(ValueError, match="archive changed"):
            with source.read_archive(warehouse, args["board_path"], root, DAY, monotonic() + 15):
                pytest.fail("unapproved")
    source.APPROVED[DAY], = observed
    return args, sector.SectorQuery(warehouse, args["board_path"], root)


def client(query):
    return TestClient(create_app(WebappDeps(live_kill=None, sector=query)))


def test_route_research_only_and_replay_guard(archive, monkeypatch, tmp_path):
    args, query = archive
    for key, value in {"TEMP_ROOT": str(tmp_path / "temp"), "MEMORY_MB": "256",
                       "MAX_TEMP_MB": "512", "THREADS": "1"}.items():
        monkeypatch.setenv("QSYS_QUERY_" + key, value)
    before = args["board_path"].read_bytes()
    api = client(query)
    response = api.get(URL)
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["scope"] == "research"
    review = data["review"]
    assert review["version"] == data["version"] and review["day"] == str(DAY)
    assert review["summary"] == dict(valid=2, advancing=1, ratio=0.5, up=1, broken=1, withUp=1, majority=0)
    assert review["concepts"][0]["metrics"]["change"]["rank"] is None
    assert {s["kind"] for s in review["stocks"]} == {"U", "Z"}
    assert args["board_path"].read_bytes() == before
    for url in (URL + "&at=09:30", URL + "&day=" + str(DAY), URL + "&view=live",
                "/api/app/sector?day=2026-12-21"):
        assert api.get(url).json()["scope"] == "unavailable"
    assert api.post(URL).status_code == 405
    assert client(None).get(URL).json()["scope"] == "unavailable"


@pytest.mark.parametrize("field", ["amount", "st", "qc", "sync", "new", "concept", "wal"])
def test_no_research_after_change_even_when_lists_unchanged(archive, field):
    args, query = archive
    wh = query.warehouse
    if field == "amount":
        for table in ("bar_daily", "tushare_daily"):
            rows = read(wh, table)
            rows[0]["amount"] = 123.
            write(wh, table, rows)
    elif field == "st":
        populate(args, st=())
    elif field == "qc":
        rows = read(wh, "metric_checks")
        rows[0]["detail"] = "changed"
        write(wh, "metric_checks", rows)
    elif field == "sync":
        extra = query.runs / args["inventory"][0]
        extra.parent.mkdir(parents=True)
        extra.write_text("{}")
    elif field == "new":
        change(args, "INSERT INTO concept_evidence VALUES (?,1,'[]','bad')", (str(DAY),))
    elif field == "concept":
        change(args, "UPDATE concepts SET name='改名'")
    else:
        with closing(sqlite3.connect(query.board)) as con:
            assert con.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    assert query.review(DAY).scope == "unavailable"


def test_writer_can_commit_during_computation_and_result_is_rejected(archive, monkeypatch):
    args, query = archive
    present = sector._present
    committed = []

    def write_during_read(days, checked):
        with args["lock"].open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with closing(sqlite3.connect(query.board, timeout=0)) as con, con:
                con.execute("UPDATE day_meta SET reconcile_error='changed'")
            committed.append(True)
        return present(days, checked)

    monkeypatch.setattr(sector, "_present", write_during_read)
    assert query.review(DAY).scope == "unavailable"
    assert committed == [True]


def test_budget_time_and_concurrency(archive, monkeypatch):
    _, query = archive
    with query._busy:
        assert query.review(DAY).scope == "unavailable"
    clock = iter([0., 16.])
    monkeypatch.setattr(sector, "monotonic", lambda: next(clock))
    assert "超时" in query.review(DAY).reason
    assert sector._write_window(datetime(2026, 12, 18, 19, 3))
    assert not sector._write_window(NOW)


def test_name_intervals_bind_every_row_and_reject_conflicts():
    def history(*records):
        return pl.DataFrame(records, schema=["symbol", "name", "start_date", "end_date"], orient="row")
    a = (U, "甲", DAY, None)
    b = (U, "甲", DAY - timedelta(days=1), None)
    assert source._names(history(a, b), DAY, {U: None}) == ({U: "甲"}, [b, a])
    for other in (a, (U, "乙", b[2], None), (U, "", b[2], None)):
        with pytest.raises(ValueError):
            source._names(history(a, other), DAY, {U: None})


def test_history_ties_and_common_turnover():
    days = []
    for d in sorted(source.APPROVED):
        x = sample(d)
        inputs = replace(x, limits=x.limits.with_columns(pl.lit(0).alias("open_times")))
        days.append(source.ArchiveDay(inputs, {}, {k: k for k in x.snapshot.members},
                                      datetime.combine(d, NOW.time()), 1))
    result = sector._present(days, NOW)
    a, b, c = result.review.concepts
    assert a.metrics.up.rank == b.metrics.up.rank == 1 and c.metrics.up.rank == 3
    assert a.metrics.change.value == 0 and a.comparable == 3
    assert [p.day for p in a.history] == [date(2026, 12, 17), date(2026, 12, 18)]
    assert result.version != sector._present(days[:1], NOW).version
    assert result.review.summary.valid == 4
    assert result.review.summary.up == 2


@pytest.mark.parametrize("status", ["running", "failed", "succeeded"])
def test_cross_day_retry_invalidates_same_session(archive, status):
    args, query = archive
    run = json.loads(next(iter(args["records"].values())))
    run.update(run_id="tushare-sync-010000-123", status=status, started_at="2026-12-17T01:00:00",
               finished_at=None if status == "running" else "2026-12-17T01:02:00")
    folder = query.runs / "tushare-sync/2026/12/17"
    folder.mkdir()
    (folder / "tushare-sync-010000-123.json").write_text(json.dumps(run))
    assert query.review(DAY).scope == "unavailable"


def test_cross_day_retry_during_ranking(archive, monkeypatch):
    args, query = archive
    present = sector._present
    folder = query.runs / "2026/12/18"
    folder.mkdir(parents=True)

    def retry(days, now):
        run = json.loads(next(iter(args["records"].values())))
        run.update(run_id="tushare-sync-010000-123", started_at="2026-12-18T01:00:00",
                   finished_at="2026-12-18T01:02:00")
        (folder / "tushare-sync-010000-123.json").write_text(json.dumps(run))
        return present(days, now)

    monkeypatch.setattr(sector, "_present", retry)
    assert "已变更" in query.review(DAY).reason
    assert len(list(folder.iterdir())) == 1


def test_deadline_after_first_day_skips_second_and_ranking(archive, monkeypatch):
    _, query = archive
    tomorrow = DAY + timedelta(days=1)
    monkeypatch.setitem(source.APPROVED, tomorrow, "other")
    reads = []

    def first_only(q, d, board, runs, deadline):
        reads.append(d)
        monkeypatch.setattr(source, "monotonic", lambda: deadline)

    monkeypatch.setattr(source, "_read_day", first_only)
    monkeypatch.setattr(sector, "_present", lambda *_: pytest.fail("no ranking after deadline"))
    assert "超时" in query.review(tomorrow).reason
    assert reads == [DAY]


@pytest.mark.parametrize("field", ["run", "board", "partition"])
def test_last_inventory_detects_changes_during_scan(archive, monkeypatch, field):
    args, query = archive
    original = source.Path.read_bytes
    seen = []

    def change_after_read(path):
        raw = original(path)
        if path.is_relative_to(query.runs):
            seen.append(path)
            if seen.count(path) == 2:
                if field == "run":
                    (path.parent / "tushare-sync-late.json").write_bytes(raw)
                elif field == "board":
                    change(args, "UPDATE concepts SET name='变更'")
                else:
                    partition = next((query.warehouse.root / "bar_daily").glob("year=*/part.parquet"))
                    replacement = partition.with_suffix(".new")
                    replacement.write_bytes(original(partition))
                    replacement.replace(partition)
        return raw

    monkeypatch.setattr(source.Path, "read_bytes", change_after_read)
    assert "已变更" in query.review(DAY).reason
    assert seen.count(seen[0]) == 2


def test_board_sql_interrupt_releases_reader_before_writer_timeout(archive, monkeypatch):
    _, query = archive
    with closing(sqlite3.connect(query.board, timeout=0)) as writer:
        writer.executemany("INSERT INTO concept_members VALUES (?, '885001.TI', ?)",
                           [(str(DAY), str(i)) for i in range(2000)])
        writer.commit()
        original = source._budget
        checks = []

        def expire_in_members(stop):
            checks.append(stop)
            original(stop)
            if len(checks) == 5:
                # 前三张表已读，写者能更新但尚不能提交。在较大的成分查询中触发中断。
                writer.execute("UPDATE concepts SET name='新名称'")
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    writer.commit()
                monkeypatch.setattr(source, "monotonic", lambda: stop)

        monkeypatch.setattr(source, "_budget", expire_in_members)
        start = monotonic()
        with pytest.raises(sqlite3.OperationalError, match="interrupted"):
            source._board_rows(query.board, (DAY,), start + 15)
        assert len(checks) == 5 and checks[0] < start + 10
        writer.commit()
        assert writer.execute("SELECT name FROM concepts").fetchone() == ("新名称",)


@pytest.mark.parametrize("legacy", [False, True])
def test_late_archive_shares_sync_folder_only_with_verified_identity(archive, legacy):
    _, query = archive
    root = query.runs if legacy else query.runs / "tushare-sync"
    for day in (DAY, DAY + timedelta(days=1)):
        folder = root / day.strftime("%Y/%m/%d")
        folder.mkdir(parents=True, exist_ok=True)
        run = dict(run_id="daily-archive-171201-321", pid=321, service="daily-archive", status="succeeded",
                   started_at=f"{day}T17:12:01", finished_at=f"{day}T17:12:04", session=str(day), steps=[])
        path = folder / (run["run_id"] + ".json")
        path.write_text(json.dumps(run))
    assert query.review(DAY).scope == "research"
    for delta in ({"service": "tushare-sync"}, {"pid": 322}, {"finished_at": None}, {"run_id": "other"}):
        path.write_text(json.dumps(run | delta))
        assert query.review(DAY).scope == "unavailable"
    path.write_text("{")
    assert query.review(DAY).scope == "unavailable"


def test_writer_windows_reject_before_board_access(archive, monkeypatch):
    _, query = archive
    monkeypatch.setattr(source, "_board_rows", lambda *_: pytest.fail("board reader started"))
    for h, m in ((8, 30), (10, 0), (14, 0), (15, 5), (15, 10), (17, 30), (18, 9), (20, 20)):
        moment = NOW.replace(day=21, hour=h, minute=m)  # 审定后的首个工作日
        monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: moment}))
        assert "更新或核验中" in query.review(DAY).reason
    assert not sector._write_window(NOW.replace(day=18, hour=20, minute=15))
    assert not sector._write_window(NOW.replace(hour=10))


def later_sync():
    from tests.data.pipeline.test_sync_attempts import attempt

    run = attempt(datetime(2026, 12, 18, 19))
    run["session"] = run["steps"][0]["detail"] = "2026-12-18"
    receipt = run["steps"][8]["progress"]["limit_list_evidence"]
    receipt["days"][run["session"]] = receipt["days"].pop(str(DAY))
    receipt["session"] = run["steps"][-1]["progress"]["sync_consistency"]["session"] = run["session"]
    return run


def test_conflicting_later_sync_identity_rejected(archive):
    _, query = archive
    folder = query.runs / "tushare-sync/2026/12/18"
    folder.mkdir()
    path = folder / (later_sync()["run_id"] + ".json")
    for error in ("invalid_context", "observation_failed"):
        run = later_sync()
        run["steps"][8]["progress"]["limit_list_evidence"] = {"version": 1, "error": error}
        del run["steps"][-1]["progress"]["sync_consistency"]
        path.write_text(json.dumps(run))
        assert query.review(DAY).scope == "research"
    for field in ("selection", "limit", "summary", "duplicate"):
        run = later_sync()
        if field == "selection":
            run["steps"][0]["detail"] = str(DAY)
        elif field == "limit":
            run["steps"][8]["progress"]["limit_list_evidence"]["session"] = str(DAY)
        elif field == "summary":
            run["steps"][-1]["progress"]["sync_consistency"]["session"] = str(DAY)
        raw = json.dumps(run)
        if field == "duplicate":
            raw = '{"session": "2026-12-16", ' + raw[1:]
        path.write_text(raw)
        assert query.review(DAY).scope == "unavailable"


@pytest.mark.parametrize("stage", ["config", "calendar", "skip"])
def test_before_sync_failure_is_not_a_retry(archive, monkeypatch, stage):
    from qsys.ops import services

    _, query = archive
    folder = query.runs / "tushare-sync"
    start = datetime(2026, 12, 18, 17)
    monkeypatch.setattr(services, "datetime", type("Clock", (datetime,), {"now": lambda: start}))
    # 复现真实入口的落盘顺序。
    if stage == "skip":
        with services.ServiceRun.open(folder, "tushare-sync") as run:
            with run.step("确定交易日", interface="Tushare trade_cal") as step:
                step.detail = "最近 30 天没有交易日"
            run.skip(step.detail)
    else:
        with pytest.raises(OSError, match="unavailable"):
            with services.ServiceRun.open(folder, "tushare-sync") as run:
                if stage == "config":
                    raise OSError("unavailable")
                with run.step("确定交易日", interface="Tushare trade_cal"):
                    raise OSError("unavailable")
    later = later_sync()
    (run.path.parent / (later["run_id"] + ".json")).write_text(json.dumps(later))
    assert query.review(DAY).scope == "research"
    original = json.loads(run.path.read_bytes())
    if stage == "calendar":
        step, = original["steps"]
        for stamp in ("2026-12-18T17:00:0X", 0, "2026-12-18T17:00:09", "2026-12-18T17:00:00Z"):
            wrong = step | {"started_at": stamp, "finished_at": "2026-12-18T17:00:08"}
            run.path.write_text(json.dumps(original | {"finished_at": "2026-12-18T17:00:10", "steps": [wrong]}))
            assert query.review(DAY).scope == "unavailable"
    for delta in ({"pid": 0}, {"session": str(DAY)}, {"status": "running"}, {"error": "contradiction",
                   "steps": original["steps"] + [{"name": "日线", "table": "bar_daily"}]}):
        run.path.write_text(json.dumps(original | delta))
        assert query.review(DAY).scope == "unavailable"


def test_offset_reconciliation_blocks_before_board_read(archive, monkeypatch):
    _, query = archive
    path = query.board.with_name("status.json")
    now = NOW.replace(day=21, hour=18, minute=15)
    monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: now}))
    base = dict(phase="idle", day="2026-12-21", loop_at="2026-12-21T18:14:58", error=None)
    with monkeypatch.context() as m:
        m.setattr(source, "_board_rows", lambda *_: pytest.fail("board reader started during retry"))
        for change in ({"phase": "reconciling"}, {"loop_at": "2026-12-21T18:05:00"}, {"error": "error"}):
            path.write_text(json.dumps(base | change))
            assert "对账" in query.review(DAY).reason
    path.write_text(json.dumps(base))
    assert query.review(DAY).scope == "research"


def test_deadline_in_final_status_read(archive, monkeypatch):
    _, query = archive
    checks = []

    def delayed_status(board, now):
        checks.append(board)
        if len(checks) == 2:
            monkeypatch.setattr(sector, "monotonic", lambda: float("inf"))
        return False

    monkeypatch.setattr(sector, "_collector_busy", delayed_status)
    assert "超时" in query.review(DAY).reason
    assert checks == [query.board, query.board]


def test_later_receipt_dates_and_recovery(archive):
    _, query = archive
    run = later_sync()
    folder = query.runs / "tushare-sync/2026/12/18"
    folder.mkdir()
    path = folder / (run["run_id"] + ".json")
    progress = run["steps"][8]["progress"]
    receipt = progress["limit_list_evidence"]
    target = receipt["days"][run["session"]]
    history = {f"2026-12-{d}": dict(target, error="request_rejected") for d in range(14, 18)}
    valid = {**history, run["session"]: target}
    for days in (None, [], {}, history, {**valid, "2026-12-13": target},
                 {run["session"]: target, "2026-12-19": target},
                 {run["session"]: target, "20261217": target},
                 {run["session"]: target, "2026-02-30": target}):
        receipt["days"] = days
        path.write_text(json.dumps(run))
        result = query.review(DAY)
        assert result.scope == "unavailable" and "review" not in result.model_dump()
    receipt.update(days=valid, error="invalid_context")
    path.write_text(json.dumps(run))
    assert query.review(DAY).scope == "unavailable"
    del receipt["error"]
    path.write_text(json.dumps(run))
    assert query.review(DAY).scope == "research"
    del progress["limit_list_evidence"]
    path.write_text(json.dumps(run))
    assert query.review(DAY).scope == "research"


def test_managed_entry_bound_for_both_sector_queries(archive, monkeypatch, tmp_path):
    from qsys.data.storage import Warehouse

    _, query = archive
    real = query.warehouse.root
    entry = tmp_path / "managed"
    entry.symlink_to(real)
    monkeypatch.setattr(sector, "_ENTRY", entry)
    monkeypatch.setattr(sector, "_TARGET", real)
    bound = sector.SectorQuery(Warehouse(entry), query.board, query.runs)
    assert bound.review(DAY).scope == "research"
    assert bound.history(None).result.scope == "research"
    assert bound.warehouse.root == entry
    other = tmp_path / "other"
    other.symlink_to(real)
    assert sector.SectorQuery(Warehouse(other), query.board, query.runs).review(DAY).scope == "unavailable"
    entry.unlink()
    entry.symlink_to(other)
    assert bound.history(None).scope == "unavailable"
    entry.unlink()
    entry.symlink_to(real)
    present = sector._present

    def swapped(*args, **kwargs):
        entry.unlink()
        entry.symlink_to(other)
        return present(*args, **kwargs)

    monkeypatch.setattr(sector, "_present", swapped)
    assert bound.history(None).scope == "unavailable"


def test_managed_entry_rejects_parent_link(tmp_path, monkeypatch):
    base = tmp_path / "actual"
    base.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(base)
    target = alias / "warehouse"
    target.mkdir()
    entry = tmp_path / "entry"
    entry.symlink_to(target)
    monkeypatch.setattr(sector, "_ENTRY", entry)
    monkeypatch.setattr(sector, "_TARGET", target)
    with pytest.raises(ValueError):
        sector._binding(entry)


def test_daytime_history_while_collector_updates_today(archive, monkeypatch):
    args, query = archive
    api = client(query)
    moment = NOW.replace(day=21, hour=8, minute=20)
    monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: moment}))
    present = sector._present

    def collecting(*args_, **kwargs):
        change(args, "INSERT OR REPLACE INTO concepts VALUES (?, '885001.TI', '今日', 1, 1)",
               (str(moment.date()),))
        return present(*args_, **kwargs)

    monkeypatch.setattr(sector, "_present", collecting)
    url = "/api/app/sector?view=review&day="
    for hour, minute, day in ((8, 20, "latest"), (12, 30, str(DAY)), (15, 4, "latest")):
        moment = moment.replace(hour=hour, minute=minute)
        page = api.get(url + day).json()
        assert page["days"] == [str(DAY)] and page["selected_day"] == str(DAY)
        assert page["result"]["scope"] == "research"
        assert page["result"]["review"]["summary"]["valid"] == 2
    for param in (str(moment.date()), "latest&at=09:30"):
        assert api.get(url + param).json()["scope"] == "unavailable"
    for hour, minute in ((15, 5), (15, 20), (17, 0)):
        moment = moment.replace(hour=hour, minute=minute)
        assert "更新或核验中" in api.get(url + "latest").json()["reason"]


@pytest.mark.parametrize("mutation", ["history", "replace", "boundary", "read_failure"])
def test_daytime_history_rejects_changes(archive, monkeypatch, mutation):
    args, query = archive
    moment = NOW.replace(day=21, hour=15, minute=4)
    monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: moment}))
    present = sector._present

    def mutate(*args_, **kwargs):
        nonlocal moment
        if mutation == "history":
            change(args, "DELETE FROM concept_members")
        elif mutation == "replace":
            board = args["board_path"]
            copy = board.with_suffix(".copy")
            copy.write_bytes(board.read_bytes())
            copy.replace(board)
        elif mutation == "boundary":
            moment = moment.replace(minute=5)
        else:
            change(args, "DROP TABLE concepts")
        return present(*args_, **kwargs)

    monkeypatch.setattr(sector, "_present", mutate)
    assert query.history(None).scope == "unavailable"


def test_archive_sync_changed_during_board_recheck(archive, monkeypatch):
    _, query = archive
    moment = NOW.replace(day=21, hour=10)
    monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: moment}))
    run = next(query.runs.rglob("*.json"))
    verify = source.HistoryRead.verify

    def replace_run(self):
        verify(self)
        run.write_bytes(run.read_bytes() + b" ")

    monkeypatch.setattr(source.HistoryRead, "verify", replace_run)
    page = query.history(None)
    assert page.result.scope == "unavailable"


def test_archive_cannot_cross_daytime_start(archive, monkeypatch):
    _, query = archive
    moment = NOW.replace(day=21, hour=8, minute=19)
    monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: moment}))
    present = sector._present

    def cross(*args, **kwargs):
        nonlocal moment
        moment = moment.replace(minute=20)
        return present(*args, **kwargs)

    monkeypatch.setattr(sector, "_present", cross)
    assert "进入数据更新时段" in query.history(None).reason


def test_reviewed_rename_is_scoped_and_binds_both_names():
    evidence = source._RENAME
    day = date(2026, 12, 18)
    fields = ["symbol", "name", "start_date", "end_date", "ann_date", "change_reason"]
    history = pl.DataFrame(evidence.history, schema=fields, orient="row")
    symbols = {evidence.symbol: None}
    names, material, stamp = source._archive_names(history.reverse(), day, symbols)
    assert names[evidence.symbol] == "海亮股份"
    assert material["display"] == names and len(material["names"]) == 2
    assert material["decision"]["history"] == evidence.history
    assert stamp > source.REVIEWED_AT
    with pytest.raises(ValueError, match="ambiguous"):
        source._names(history, day, symbols)
    with pytest.raises(ValueError, match="ambiguous"):
        source._archive_names(history, day - timedelta(days=2), symbols)
    assert source._names(history, evidence.effective, symbols)[0][evidence.symbol] == "海亮材料"

    for i in range(3):
        row = history.slice(i, 1)
        for altered in (pl.concat([history, row]), history.filter(pl.col("start_date") != row[0, 2])):
            with pytest.raises(ValueError, match="rename history changed"):
                source._archive_names(altered, day, symbols)
    for field in fields:
        altered = history.with_columns(pl.when(pl.col("start_date") == evidence.effective)
                                       .then(pl.lit(day if field.endswith("date") else "changed"))
                                       .otherwise(pl.col(field)).alias(field))
        with pytest.raises(ValueError, match="rename history changed"):
            source._archive_names(altered, day, symbols)
    conflict = history.with_columns(pl.lit(U).alias("symbol"))
    with pytest.raises(ValueError, match="ambiguous"):
        source._archive_names(pl.concat([history, conflict]), day, {**symbols, U: None})
