"""#971 从隔离 SQLite 留存、受管形状的跨年分区到工作台。"""
import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi.testclient import TestClient

from qsys.data.board import kpl_evidence as e
from qsys.data.board.store import RAW_SCHEMA
from qsys.research.kpl_auction_shadow import tail_result as t
from qsys.research.kpl_auction_shadow.io_guard import append_premarket_chain, atomic_write_json
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.live_kill_status import LiveKillReader
from qsys.webapp.queries import kpl_workbench as workbench

DAY = date(2099, 1, 5)
PREV = date(2098, 12, 31)
NOW = datetime.combine(DAY, time(18, 30, 1), e.ZONE)
SYMS = [f"{i:06}.SZ" for i in range(1, 101)]


def _write(table, day, frame):
    path = t.WAREHOUSE / table / f"year={day.year}"
    if table == "bar_minute_1m":
        path /= f"date={day:%Y%m%d}"
    path.mkdir(parents=True)
    frame.write_parquet(path / "part.parquet")


def _capture():
    db = e.RAW / f"{DAY:%Y%m%d}.sqlite3"
    with closing(sqlite3.connect(db)) as con, con:
        con.executescript(RAW_SCHEMA)
        for clock in [*e.TIMES, time(10, 15)]:
            stamp = datetime.combine(DAY, clock).isoformat()
            con.executemany("INSERT INTO raw VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
                (stamp, s, stamp, 10., 10., 10., 10., 10., 100, 1000., 10., 10., 1, 1, 0) for s in SYMS
            ])
    db.chmod(0o600)
    old = os.umask(0o077)
    try:
        assert e._capture(DAY, "a" * 32) == 0
    finally:
        os.umask(old)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    import grp

    base = tmp_path.resolve()
    monkeypatch.setattr(t, "ROOT", base / "shadow")
    monkeypatch.setattr(t, "WAREHOUSE", base / "warehouse")
    monkeypatch.setattr(e, "CALENDAR", t.WAREHOUSE / "trading_calendar")
    for name in ("RAW", "DEST"):
        path = base / name
        path.mkdir(mode=0o700)
        monkeypatch.setattr(e, name, path)
    monkeypatch.setattr(e, "MIN_ROWS", len(SYMS))
    monkeypatch.setattr(e, "MIN_FREE", 0)
    monkeypatch.setattr(e, "_now", lambda: datetime.combine(DAY, e.START, e.ZONE))
    for start, length in [(PREV, 1), (date(DAY.year, 1, 1), 5)]:
        days = [start + timedelta(days=n) for n in range(length)]
        _write("trading_calendar", start, pl.DataFrame(dict(
            market=["SSE"] * length, dt=days, is_open=[d in (PREV, DAY) for d in days])))
    _capture()
    monkeypatch.setattr(e, "_now", lambda: NOW)
    frozen = datetime.combine(DAY, time(9), e.ZONE)
    snap = dict(session=str(DAY), prev_day=str(PREV), schema_version=1, frozen_at=frozen.isoformat(),
                pools=dict(expanded=[], zt_only=[]), sentiment=dict(
                    regime="neutral", n_zt=10, n_zb=1, n_dt=2, max_slots=1,
                    max_exposure=0.5, per_slot_budget=0.5, zb_rate=0.1),
                t1_themes_all={s: [[str(i), f"主题{i}"] for i in range(5)] for s in SYMS[:20]})
    atomic_write_json(t.ROOT, f"snapshots/premarket_{DAY:%Y%m%d}.json", snap)
    append_premarket_chain(t.ROOT, session=DAY, frozen_at=frozen, snapshot_payload=snap)
    out = t.ROOT / "tail"
    out.mkdir()
    out.chmod(0o2750)
    monkeypatch.setattr(grp, "getgrnam", lambda name: SimpleNamespace(gr_gid=out.stat().st_gid))
    for name, day, key, value in [("stock_st_daily", PREV, "is_st", False),
                                  ("tushare_daily", PREV, "volume", 1.),
                                  ("price_limits_daily", DAY, "limit_up", 11.)]:
        _write(name, day, pl.DataFrame({"symbol": SYMS, "dt": day, key: value}))
    _write("suspend_daily", DAY, pl.DataFrame(schema=dict(
        symbol=pl.String, dt=pl.Date, suspend_type=pl.String, suspend_timing=pl.String)))
    _write("bar_minute_1m", PREV, pl.DataFrame(dict(
        symbol=SYMS, ts=datetime.combine(PREV, time(10)), source="qmt", volume=1.)))
    bars = []
    for n, s in enumerate(SYMS):
        for clock in t.screen._CLOCKS:
            stamp = datetime.combine(DAY, clock)
            close = (10.5 if clock == t.screen.FINAL else 10.4) if n < 52 else 10.
            bars.append((s, stamp, stamp, "qmt", close, close, 1., 1000.))
    _write("bar_minute_1m", DAY, pl.DataFrame(bars, orient="row", schema=[
        "symbol", "ts", "visible_at", "source", "high", "close", "volume", "amount"]))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW + timedelta(hours=1)

    monkeypatch.setattr(workbench, "datetime", Clock)
    return out / f"tail_{DAY:%Y%m%d}.json"


def test_capture_to_api(lab):
    t.main()
    original = lab.read_bytes()
    with pytest.raises(FileExistsError):
        t.main()
    assert lab.read_bytes() == original and list(lab.parent.iterdir()) == [lab]
    client = TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None), kpl_shadow_root=t.ROOT)))

    def read(clock):
        r = client.get(f"/api/app/ailu/workbench?day={DAY}&cutoff={clock}&book=zt_only")
        assert r.status_code == 200 and r.json()["stage"] == "premarket"
        return r.json()["tail"]

    assert read("14:46:00") is None and read("18:30:01") is None
    tail = read("18:30:02")
    assert tail["state"] == "完成" and tail["selected"] == SYMS[:20]
    assert tail["rows"][0]["tags"] == [False, True, False] and tail["fade"] == ["N"] * 5
    assert "inputs" not in tail and "chain_hash" not in tail
    other = lab.with_suffix(".link")
    os.link(lab, other)
    assert read("18:30:03") is None
    other.unlink()
    for mutation in ("chain_hash", "official", "selected", "digest"):
        obj = json.loads(original)
        del obj["sha256"]
        if mutation == "selected":
            obj["summary"]["selected"] = []
        elif mutation != "digest":
            obj[mutation] = True
        obj["sha256"] = "0" * 64 if mutation == "digest" else t.compute_payload_sha256(obj)
        lab.write_text(json.dumps(obj))
        assert read("18:30:03") is None


@pytest.mark.parametrize("kind", ["source", "calendar", "late_frame", "acl", "link", "chain", "change"])
def test_reject_before_publish(lab, kind, monkeypatch):
    receipt = e.DEST / f"{DAY:%Y%m%d}/receipt.json"
    if kind in ("source", "calendar", "late_frame"):
        r = json.loads(receipt.read_bytes())
        if kind == "late_frame":
            r["frames"][-1]["sha256"] = "0" * 64
        else:
            r["script_sha256" if kind == "source" else "calendar_sha256"] = "0" * 64
        receipt.write_text(json.dumps(r))
    elif kind == "acl":
        lab.parent.chmod(0o2770)
    elif kind == "link":
        lab.parent.rmdir()
        lab.parent.symlink_to(e.RAW)
    elif kind == "chain":
        (t.ROOT / "premarket_chain.jsonl").write_text("{}")
    else:
        original = t._summary

        def change(*args):
            receipt.touch()
            return original(*args)

        monkeypatch.setattr(t, "_summary", change)
    with pytest.raises((RuntimeError, ValueError)):
        t.main()
    assert not lab.exists()


def test_fade_and_source_time():
    stocks = [t.screen.Stock(s, (), 1000, 1000, 1100) for s in SYMS]

    def prices(n, size):
        return {s: 990 if i < n else 1000 for i, s in enumerate(SYMS[:size])}

    assert t._fade(stocks, prices(60, 100)) == "Y"
    assert t._fade(stocks, prices(59, 100)) == "N"
    assert t._fade(stocks, prices(59, 99)) == "?"
    with pytest.raises(ValueError, match="覆盖"):
        t._fade(stocks, prices(50, 90))
    cut = datetime.combine(DAY, time(9, 32))
    row = [cut.isoformat(), SYMS[0], (cut - timedelta(seconds=60)).isoformat(),
           4.850000000000001, 4.85, 5., 4., 4., 1, 100., 0]
    assert t._quote(row, cut) == 485
    assert t._quote(row, cut + timedelta(microseconds=1)) is None
    assert t._cents(99999.999, upper=True) is None
    with pytest.raises(ValueError, match="精度"):
        t._cents(4.855)


def test_late_file_never_retroactively_visible(lab):
    t.main()
    os.utime(lab, (NOW.timestamp() + 10,) * 2)
    view = workbench.kpl_workbench(t.ROOT, day=str(DAY), cutoff="18:30:11", book="expanded")
    assert view.stage == "premarket" and view.tail is None
    later = workbench.kpl_workbench(t.ROOT, day=str(DAY), cutoff="18:30:12", book="expanded")
    assert later.tail.selected == SYMS[:20]


def test_timer_and_writer_isolation():
    units = Path(__file__).resolve().parents[2] / "deploy/systemd"
    service = (units / "qsys-kpl-tail.service").read_text().splitlines()
    timer = (units / "qsys-kpl-tail.timer").read_text().splitlines()
    assert "OnCalendar=*-*-* 18:30:00 Asia/Shanghai" in timer and "Persistent=no" in timer
    assert "User=qsys-kpl-evidence" in service and "PrivateNetwork=yes" in service
    assert "ProtectSystem=strict" in service and "UMask=0027" in service
    assert [s for s in service if s.startswith("ReadWritePaths=")] == ["ReadWritePaths=/data/qsys/kpl-shadow/tail"]
    masked = {path for line in service if line.startswith("InaccessiblePaths=")
              for path in line.split("=", 1)[1].split()}
    for directory in ("live", "radar", "traces", "state", "ledger", "equity"):
        assert f"-/data/qsys/kpl-shadow/{directory}" in masked
    assert ("ExecStart=/opt/qsys/components/web/current/venv/bin/python -I -B -m "
            "qsys.research.kpl_auction_shadow.tail_result") in service


@pytest.mark.parametrize("event", ["全天", "临停", "复牌", "未知"])
def test_halt_preserves_denominator_and_only_excuses_confirmed_absence(lab, event):
    missing = SYMS[0]
    bars = t.WAREHOUSE / f"bar_minute_1m/year={DAY.year}/date={DAY:%Y%m%d}/part.parquet"
    pl.read_parquet(bars).filter(pl.col("symbol") != missing).write_parquet(bars)
    if event != "未知":
        events = t.WAREHOUSE / f"suspend_daily/year={DAY.year}/part.parquet"
        types = ["S", "R"] if event == "复牌" else ["S"]
        pl.DataFrame(dict(symbol=missing, dt=DAY, suspend_type=types,
                          suspend_timing="10:00-10:30" if event == "临停" else None),
                     schema_overrides={"suspend_timing": pl.String}).write_parquet(events)
    if event == "全天":
        with pytest.raises(ValueError, match="截面成交冲突"):
            t.main()
        db = e.RAW / f"{DAY:%Y%m%d}.sqlite3"

        def recapture(last, prefix):
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE raw SET volume=0, amount=0, suspended=1 WHERE symbol=? AND published_at<=?",
                            (missing, datetime.combine(DAY, last).isoformat()))
            e.DEST.rename(e.DEST.with_name("before-" + prefix))
            e.DEST.mkdir(mode=0o700)
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(e, "_now", lambda: datetime.combine(DAY, e.START, e.ZONE))
                old = os.umask(0o077)
                try:
                    assert e._capture(DAY, prefix * 32) == 0
                finally:
                    os.umask(old)

        recapture(time(15), "b")
        with pytest.raises(ValueError, match="截面成交冲突"):
            t.main()  # 仅 15:01 的截面仍显示成交。
        recapture(time(15, 1), "c")
        data = pl.read_parquet(bars)
        late = datetime.combine(DAY, time(14, 56))
        conflict = data.head(1).with_columns(symbol=pl.lit(missing), ts=pl.lit(late), visible_at=pl.lit(late))
        pl.concat([data, conflict]).write_parquet(bars)
        with pytest.raises(ValueError, match="分钟归档冲突"):
            t.main()
        data.write_parquet(bars)
        limits = t.WAREHOUSE / f"price_limits_daily/year={DAY.year}/part.parquet"
        pl.read_parquet(limits).filter(pl.col("symbol") != missing).write_parquet(limits)
    t.main()
    result = json.loads(lab.read_bytes())["summary"]
    if event == "全天":
        # 题材恰好 20 人。若从分母删除停牌股，五个板块会全部失去排名资格。
        assert result["state"] == "完成" and result["selected"] == SYMS[1:20]
        assert result["freeze_gaps"] == 0
    else:
        assert result["state"] == "冻结缺证" and result["selected"] is None


def test_same_source_omission_is_not_a_smaller_universe(lab, monkeypatch):
    monkeypatch.setattr(e, "MIN_ROWS", len(SYMS) - 1)
    for name in ("tushare_daily", "stock_st_daily"):
        path = t.WAREHOUSE / f"{name}/year={PREV.year}/part.parquet"
        pl.read_parquet(path).filter(pl.col("symbol") != SYMS[-1]).write_parquet(path)
    with pytest.raises(ValueError, match="前日成交股票集合不符"):
        t.main()
    assert not lab.exists()


def test_above_limit_quote_cannot_trigger_fade():
    opening = datetime.combine(DAY, time(9, 25, 15))
    row = [opening.isoformat(), SYMS[-1], opening.isoformat(), 11.01, 11.01, 11.01, 10., 10., 1, 100., 0]
    invalid = t._quote(row, opening, 1100)
    assert invalid is None
    assert t._quote(row, opening, 1101) == 1101
    stocks = [t.screen.Stock(s, (), 1000, 1000, 1100) for s in SYMS[:-1]]
    stocks.append(t.screen.Stock(SYMS[-1], (), 1000, invalid, 1100))
    current = {s: 990 if i < 59 else 1000 for i, s in enumerate(SYMS)}
    assert t._fade(stocks, current) == "?"
    morning = datetime.combine(DAY, time(9, 32))
    row[0] = row[2] = morning.isoformat()
    assert t._quote(row, morning, 1100) is None


def test_review_gap_does_not_hide_independent_tail(lab):
    review = e.DEST / "review-20990105"
    (review / "receipt.json").rename(e.DEST / "detached")
    with pytest.raises(ValueError, match="非完整归档"):
        e._verify_day(DAY, DAY, DAY)
    review.rename(e.DEST / "detached-review")
    with pytest.raises(FileNotFoundError):
        e._verify_day(DAY, DAY, DAY)
    t.main()
    summary = json.loads(lab.read_bytes())["summary"]
    assert summary["state"] == "完成" and summary["selected"] == SYMS[:20]


def test_review_cutoff_and_partition_replacement(lab):
    t.main()
    client = TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None), kpl_shadow_root=t.ROOT,
                                              kpl_warehouse=t.WAREHOUSE)))
    url = "/api/app/ailu/workbench"
    params = dict(day=str(DAY), cutoff="18:30:02", book="expanded")
    view = client.get(url, params=params).json()
    review = view["review"]
    assert review["total"] == 100 and len(review["points"]) == 9
    point = review["points"][0]
    assert (point["seen"], point["rise"], point["fall"]) == (100, .52, 0)
    assert point["sectors"][0]["rise"] == 1 and point["cap"] == [50, 50]
    assert review["points"][-1]["rise"] is None and review["metrics"][SYMS[0]]["amount"] is None
    assert client.get(url, params=dict(params, cutoff="15:00:00")).json()["review"] is None
    params["symbol"] = SYMS[0]
    url += "/minutes"
    assert client.get(url, params=dict(params, cutoff="18:30:01")).json()["minutes"] is None
    assert client.get(url, params=dict(params, symbol=SYMS[-1])).json()["minutes"] is None
    duplicate = client.get(url, params=[*params.items(), ("day", str(DAY))])
    assert duplicate.status_code == 422
    trace = client.get(url, params=params).json()["minutes"]
    assert len(trace) == 241 and trace[1]["price"] == 10.4 and trace[-1]["price"] is None
    assert client.get(url, params=params).json()["minutes"] == trace
    path = t.WAREHOUSE / "bar_minute_1m/year=2099/date=20990105/part.parquet"
    saved = path.with_suffix(".saved")
    path.rename(saved)
    path.symlink_to(saved)
    assert client.get(url, params=params).json()["minutes"] is None
    path.unlink()
    path.write_bytes(b"changed")
    assert client.get(url, params=params).json()["minutes"] is None


def test_review_size_fallback_and_original_hash():
    record = {"summary": "盘后"}
    small = json.loads(t._encode(record, {"points": []}))
    assert small["review"]["points"] == []
    digest = small.pop("sha256")
    assert digest == t.compute_payload_sha256(small)
    assert t._encode(record, {"name": "证" * 1400000}) == t._encode(record, None)


def test_review_post_final_never_enters_screen(lab):
    inputs = t.Inputs()
    snap, _, prev = t._snapshot(inputs, DAY)
    sample, names, fade = t._sample(inputs, DAY, prev, snap["t1_themes_all"])
    calendar = t.AShareCalendar([prev, DAY])
    frame = t._minute_frame(inputs, sample)
    def run(data):
        return t.screen.reconstruct(sample, t._minutes(inputs, sample, data), calendar,
                                    datetime.combine(DAY, t.screen.FINAL, t.BJ_TZ))
    result = run(frame)
    stamp = datetime.combine(DAY, time(15))
    extra = frame.filter(pl.col("ts").dt.time() == t.screen.FINAL).with_columns(
        ts=pl.lit(stamp), visible_at=pl.lit(stamp), close=pl.lit(9.9))
    changed = pl.concat([frame, extra])
    assert run(changed) == result
    review = t.workbench_review.aggregate(changed, sample, calendar, snap, names, fade, result, t._cents)
    assert review["points"][-1]["fall"] == 1
    assert review["metrics"][SYMS[0]]["recent"] == pytest.approx(9.9 / 10.5 - 1)
    with pytest.raises(ValueError, match="重复"):
        t.workbench_review.valid_bars(pl.concat([changed, extra]), DAY)


def test_review_names_require_unique_valid_interval(lab):
    def _read(path, day):
        return t._historical_names(path, day, t.Inputs())

    path = t.WAREHOUSE / "security_name_history/part.parquet"
    path.parent.mkdir()
    pl.DataFrame(dict(symbol=[*SYMS[:3], SYMS[1]], name=["中文简称", "冲突", "晚到", "重复"],
                      start_date=[PREV, PREV, DAY + timedelta(days=1), DAY],
                      ann_date=[PREV, PREV, PREV, DAY], end_date=[DAY, None, None, None])).write_parquet(path)
    assert _read(path, DAY) == {SYMS[0]: "中文简称"}


def test_leaders_require_twenty_peers_and_personal_edge():
    from qsys.research.kpl_auction_shadow.workbench_review import _leaders

    pool = SYMS[:1]
    universe = set(SYMS)
    groups = {str(i): set(SYMS[:21]) for i in range(5)}
    stocks = {s: t.screen.Stock(s, tuple(groups) if s in groups["0"] else (), 1000, 1000, 1100) for s in SYMS}
    prices = {s: 1010 if s in groups["0"] else 990 for s in SYMS}
    prices[pool[0]] = 1020

    def read(early):
        market = t.screen._market(stocks, groups, prices)
        return _leaders(pool, stocks, groups, market, prices, early, universe, set(SYMS[:21]),
                        set(SYMS[:21]), universe)

    assert read({}) is None
    assert read({pool[0]: 1000}) == []
    assert read({pool[0]: 1001}) == [dict(symbol=pool[0], code="0", change=.02, edge=1.)]
    for group in groups.values():
        group.remove(SYMS[20])
    assert read({pool[0]: 1001}) == []


def test_missing_market_does_not_create_flat_breadth(lab):
    inputs = t.Inputs()
    snap, _, prev = t._snapshot(inputs, DAY)
    sample, names, fade = t._sample(inputs, DAY, prev, snap["t1_themes_all"])
    frame = t._minute_frame(inputs, sample).filter(~pl.col("symbol").is_in(SYMS[:10]))
    result = t.screen.Result(DAY, "冻结缺证", None)
    point = t.workbench_review.aggregate(frame, sample, t.AShareCalendar([prev, DAY]), snap, names,
                                          fade, result, t._cents)["points"][0]
    assert point["seen"] == 90 and point["rise"] is None and point["fall"] is None
    assert point["sectors"] == [] and point["signals"]["expanded"]["leaders"] is None


def test_first_confirmed_repair_waits_but_uncertainty_breaks_sequence():
    from fractions import Fraction

    def budget(leaders, previous=False, lock=False):
        auction, rising = Fraction(1, 4), Fraction(3, 5)
        return t.workbench_review._budget("frozen", (auction, auction), (rising, rising),
                                         (rising, rising), leaders, previous, lock)

    assert budget([]) == (None, True)
    assert budget([], True) == ([30, 30], True)
    assert budget(None) == (None, False)
    assert budget([], True, True) == ([0, 0], False)
    assert budget([], True, None) == (None, False)
    assert t._encode({}, {"amount": float("inf")}) == t._encode({}, None)

def test_names_frozen_at_publish_and_late_announcements_excluded(lab):
    path = t.WAREHOUSE / "security_name_history/part.parquet"
    path.parent.mkdir()
    history = pl.DataFrame(dict(symbol=SYMS[:3], name=["原名", "未来公告", "未知公告"], start_date=PREV,
                                end_date=[DAY] * 3, ann_date=[DAY, DAY + timedelta(days=1), None]))
    history.write_parquet(path)
    t.main()
    history.with_columns(name=pl.lit("事后变更")).write_parquet(path)
    view = workbench.kpl_workbench(t.ROOT, day=str(DAY), cutoff="18:30:02", book="expanded",
                                    warehouse=t.WAREHOUSE)
    assert [view.review.metrics[s].name for s in SYMS[:3]] == ["原名", None, None]
    path.unlink()
    path.symlink_to(path)
    review = {"metrics": {SYMS[0]: {}}}
    assert t._freeze_names(review, DAY) == review


def test_minute_duplicates_are_isolated_by_symbol(lab):
    import hashlib

    from qsys.webapp.queries.kpl_minutes import minutes

    path = t.WAREHOUSE / "bar_minute_1m/year=2099/date=20990105/part.parquet"
    bars = pl.read_parquet(path)
    pl.concat([bars, bars.head(1)]).write_parquet(path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert minutes(t.WAREHOUSE, DAY, digest, SYMS[0]) is None
    assert minutes(t.WAREHOUSE, DAY, digest, SYMS[1])[1].price == 10.4


@pytest.mark.parametrize("unsafe", ["directory", "file", "world_writable"])
def test_minutes_trust_only_warehouse_root_symlink(lab, unsafe):
    import hashlib

    from qsys.webapp.queries.kpl_minutes import minutes

    root = t.WAREHOUSE.parent / "warehouse-link"
    root.symlink_to(t.WAREHOUSE, target_is_directory=True)
    path = t.WAREHOUSE / "bar_minute_1m/year=2099/date=20990105/part.parquet"
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    trace = minutes(root, DAY, digest, SYMS[1])
    assert trace is not None and len(trace) == 241 and trace[1].price == 10.4

    if unsafe == "world_writable":
        t.WAREHOUSE.chmod(0o777)
    else:
        target = path.parent if unsafe == "directory" else path
        outside = t.WAREHOUSE.parent / target.name
        target.rename(outside)
        target.symlink_to(outside, target_is_directory=unsafe == "directory")
    assert minutes(root, DAY, digest, SYMS[1]) is None
