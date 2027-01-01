"""新交易日每次查原轮证据，并验证实际文件替换、失败及恢复。"""

import json
from datetime import datetime, timedelta
from time import monotonic

import pytest

from qsys.webapp.queries import sector_sessions as sessions
from tests.board.test_close_readback import read, write
from tests.board.test_reconcile_evidence import DAY, change
from tests.data.pipeline.test_sync_attempts import START, attempt, path
from tests.webapp.test_sector import later_sync
from tests.webapp.test_sector_candidate import material  # noqa: F401


@pytest.fixture
def session(material, tmp_path, monkeypatch):
    root = tmp_path / "runs"
    for name, raw in material["records"].items():
        p = root / "tushare-sync" / name
        p.parent.mkdir(parents=True)
        p.write_bytes(raw)
    monkeypatch.setattr(sessions, "FIRST_SESSION", DAY)
    monkeypatch.setattr(sessions, "datetime", type("Clock", (datetime,), {
        "now": lambda tz: datetime(2026, 12, 19, 20, tzinfo=tz),
    }))
    return material["warehouse"], material["board_path"], root, DAY


def version(session):
    with sessions.read_candidates(*session, monotonic()+15) as rows:
        row, = rows
        assert row.archive.inputs.snapshot.day == DAY
        return row.version


def add(session, run):
    p = session[2] / "tushare-sync" / path(run)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(run))
    return p


def test_changed_amount_and_exact_recovery(session):
    warehouse = session[0]
    before = version(session)
    rows = read(warehouse, "bar_daily")
    write(warehouse, "bar_daily", [dict(r, amount=99.) for r in rows])
    with pytest.raises(ValueError):
        version(session)
    write(warehouse, "bar_daily", rows)
    assert version(session) == before


@pytest.mark.parametrize("fault", ["failed", "cross", "backfill", "missing", "early"])
def test_retry_or_unproven_write_blocks_old_result(session, material, fault):
    if fault == "failed":
        run = attempt(START + timedelta(minutes=15))
        run.update(status="failed", error="failed")
        add(session, run)
    elif fault == "cross":
        add(session, attempt(START + timedelta(days=1)))
    elif fault == "early":
        change(material, "UPDATE day_meta SET reconciled_at=?", (f"{DAY}T17:30:01",))
    else:
        run = later_sync()
        progress = run["steps"][8]["progress"]
        if fault == "missing":
            progress.clear()
        else:
            days = progress["limit_list_evidence"]["days"]
            days[str(DAY)] = days[run["session"]]
        add(session, run)
    with pytest.raises(ValueError):
        version(session)


@pytest.mark.parametrize("mutation", ["later", "board", "warehouse", "status"])
def test_read_window(session, material, mutation):
    p = add(session, later_sync())
    if mutation == "status":
        with sessions.read_candidates(*session, monotonic()+15) as rows:
            session[1].with_name("status.json").write_text("{}")
        assert rows[0].archive.differences >= 0
        return
    with pytest.raises(ValueError, match="changed"):
        with sessions.read_candidates(*session, monotonic()+15):
            if mutation == "later":
                p.write_bytes(p.read_bytes() + b" ")
            elif mutation == "board":
                change(material, "DELETE FROM concept_members")
            else:
                write(session[0], "bar_daily", read(session[0], "bar_daily"))


def test_failed_attempt_then_new_sync_requires_fresh_reconciliation(session, material):
    from contextlib import closing

    from qsys.data.pipeline.sync_evidence import _verification
    from qsys.data.query import WarehouseQuery
    from tests.board.test_reconcile_evidence import record

    before = version(session)
    failed = attempt(START + timedelta(minutes=12))
    failed.update(status="failed", error="failed")
    failed["steps"] = failed["steps"][:2]
    failed["steps"][-1]["status"] = "failed"
    failure = add(session, failed)
    with pytest.raises(ValueError):
        version(session)

    start = START + timedelta(minutes=22)
    new = record(start)
    old = json.loads(next(iter(material["records"].values())))
    summary = new["steps"][-1]["progress"]["sync_consistency"]
    original = old["steps"][-1]["progress"]["sync_consistency"]
    for key in ("valid_prices", "valid_amounts", "daily_sha256", "st_sha256"):
        summary[key] = original[key]
    vid = summary["verification_run_id"]
    rows = read(session[0], "metric_checks")
    write(session[0], "metric_checks", rows + [dict(r, run_id=vid, checked_at=start) for r in rows])
    query = WarehouseQuery(session[0])
    with closing(query._con):
        summary["verification"] = _verification(query.metric_checks(run_id=vid), query, DAY, vid, 3)
    add(session, new)
    with pytest.raises(ValueError, match="stale_reconciliation"):
        version(session)
    change(material, "UPDATE day_meta SET reconciled_at=?", (f"{DAY}T19:30:01",))
    assert version(session) != before
    assert json.loads(failure.read_bytes())["status"] == "failed"


@pytest.mark.parametrize("rows", [True, 2.0, 4, None])
def test_later_write_must_account_for_all_rows(session, rows):
    run = later_sync()
    run["steps"][8]["rows"] = rows
    add(session, run)
    with pytest.raises(ValueError, match="unresolved later write"):
        version(session)


def test_rejected_previous_session_still_checked(session, material, monkeypatch):
    from qsys.webapp.queries.sector_archive import HistoryRead, HistoryReadError

    previous = DAY - timedelta(days=1)
    monkeypatch.setattr(sessions, "FIRST_SESSION", previous)
    original = sessions._validate_history

    def history(observed, day, cutoff):
        if day != previous:
            original(observed, day, cutoff)

    monkeypatch.setattr(sessions, "_validate_history", history)
    deadline = monotonic() + 15
    live = HistoryRead(session[1], DAY + timedelta(days=1), deadline)
    with pytest.raises(HistoryReadError, match="history changed"):
        with sessions.read_candidates(*session, deadline, live_board=live) as candidates:
            assert len(candidates) == 1 and previous in live.rows
            change(material, "INSERT INTO concepts VALUES (?, '885001.TI', '补录', 1, 1)", (str(previous),))


def _holiday_sync(material, start: datetime, *, mutate: str | None = None):
    from contextlib import closing

    from qsys.data.pipeline.sync_evidence import _verification
    from qsys.data.query import WarehouseQuery
    from tests.board.test_reconcile_evidence import record

    old = json.loads(next(iter(material["records"].values())))
    original = old["steps"][-1]["progress"]["sync_consistency"]
    orig_vid = original["verification_run_id"]
    new = record(start)
    if mutate == "cross_end_open":
        end_open = (start + timedelta(days=1)).replace(hour=0, minute=5, second=0).isoformat(timespec="seconds")
        new["finished_at"] = end_open
        new["steps"][-1]["finished_at"] = end_open
    summary = new["steps"][-1]["progress"]["sync_consistency"]
    for key in ("valid_prices", "valid_amounts", "daily_sha256", "st_sha256"):
        summary[key] = original[key]
    if mutate == "daily_sha":
        summary["daily_sha256"] = "0" * 64
    elif mutate == "st_sha":
        summary["st_sha256"] = "f" * 64
    elif mutate == "failed":
        new.update(status="failed", error="failed")
        new["steps"][-1]["status"] = "failed"
    elif mutate == "extra_limit_day":
        ll_step = next(s for s in new["steps"] if s["table"] == "limit_list_daily")
        days = ll_step["progress"]["limit_list_evidence"]["days"]
        earlier = (DAY - timedelta(days=1)).isoformat()
        days[earlier] = {
            "requests": {
                "U": {"rows": 1, "sha256": "1" * 64, "error": None},
                "Z": {"rows": 1, "sha256": "2" * 64, "error": None},
            },
            "error": "readback_mismatch",
        }
        ll_step["rows"] += 2
    vid = summary["verification_run_id"]
    rows = read(material["warehouse"], "metric_checks")
    base_rows = [r for r in rows if r["run_id"] == orig_vid]
    if mutate != "missing_qc":
        write(material["warehouse"], "metric_checks",
              rows + [dict(r, run_id=vid, checked_at=start) for r in base_rows])
    query = WarehouseQuery(material["warehouse"])
    with closing(query._con):
        if mutate == "missing_qc":
            summary["verification"] = dict(original["verification"])
        else:
            summary["verification"] = _verification(query.metric_checks(run_id=vid), query, DAY, vid, 3)
            if mutate == "bad_qc_sha":
                summary["verification"] = dict(summary["verification"], results_sha256="0" * 64)
    return new


def test_holiday_noop_sync_preserves_session_and_binds_version(session, material, monkeypatch):
    holiday = DAY + timedelta(days=1)
    write(material["warehouse"], "trading_calendar", [
        dict(market="SSE", dt=DAY - timedelta(days=1), is_open=True),
        dict(market="SSE", dt=DAY, is_open=True),
        dict(market="SSE", dt=holiday, is_open=False),
    ])
    before = version(session)
    monkeypatch.setattr(sessions, "datetime", type("Clock", (datetime,), {
        "now": lambda tz: datetime(holiday.year, holiday.month, holiday.day, 20, tzinfo=tz),
    }))
    add(session, _holiday_sync(material, datetime(holiday.year, holiday.month, holiday.day, 17, 2)))
    add(session, _holiday_sync(material, datetime(holiday.year, holiday.month, holiday.day, 19, 2)))
    after = version(session)
    assert after != before


@pytest.mark.parametrize("fault", [
    "open_day", "missing_calendar", "intervening_open", "cross_end_open",
    "daily_sha", "st_sha", "failed_between", "missing_qc", "bad_qc_sha", "extra_limit_day",
])
def test_cross_day_sync_rejects_non_holiday_or_changed_payload(session, material, monkeypatch, fault):
    next_day = DAY + timedelta(days=1)
    day2 = DAY + timedelta(days=2)
    cal = [
        dict(market="SSE", dt=DAY - timedelta(days=1), is_open=True),
        dict(market="SSE", dt=DAY, is_open=True),
    ]
    if fault == "open_day":
        cal.append(dict(market="SSE", dt=next_day, is_open=True))
        now_dt = datetime(next_day.year, next_day.month, next_day.day, 20)
        sync_dt = datetime(next_day.year, next_day.month, next_day.day, 17, 2)
    elif fault == "intervening_open":
        cal.append(dict(market="SSE", dt=next_day, is_open=True))
        cal.append(dict(market="SSE", dt=day2, is_open=False))
        now_dt = datetime(day2.year, day2.month, day2.day, 20)
        sync_dt = datetime(day2.year, day2.month, day2.day, 17, 2)
    elif fault == "cross_end_open":
        cal.append(dict(market="SSE", dt=next_day, is_open=False))
        cal.append(dict(market="SSE", dt=day2, is_open=True))
        now_dt = datetime(day2.year, day2.month, day2.day, 10)
        sync_dt = datetime(next_day.year, next_day.month, next_day.day, 23, 55)
    else:
        if fault != "missing_calendar":
            cal.append(dict(market="SSE", dt=next_day, is_open=False))
        now_dt = datetime(next_day.year, next_day.month, next_day.day, 20)
        sync_dt = datetime(next_day.year, next_day.month, next_day.day, 17, 2)
    write(material["warehouse"], "trading_calendar", cal)
    monkeypatch.setattr(sessions, "datetime", type("Clock", (datetime,), {
        "now": lambda tz: now_dt.replace(tzinfo=tz),
    }))
    if fault == "failed_between":
        add(session, _holiday_sync(material, sync_dt, mutate="failed"))
        add(session, _holiday_sync(material, sync_dt.replace(hour=19), mutate=None))
    else:
        mutate = fault if fault in (
            "daily_sha", "st_sha", "missing_qc", "bad_qc_sha", "extra_limit_day", "cross_end_open",
        ) else None
        add(session, _holiday_sync(material, sync_dt, mutate=mutate))
    with pytest.raises(ValueError):
        version(session)
