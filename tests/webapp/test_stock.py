"""#882 真实 HTTP、Parquet，按证券和日期核验，不从相邻日补值。"""
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.pipeline.minute_repairs import expected_minute_times
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.contracts.sector import SectorUnavailable
from qsys.webapp.queries import stock
from tests.webapp.test_sector import DAY, NOW, U, Z, archive, change, client, read

D = date(2026, 12, 15)
S = "002305.SZ"
URL = f"/api/app/stock?symbol={S}&day={D}"


def write(wh, table, rows):
    year = None if table in ("instruments", "security_name_history") else D.year
    wh.write(table, pa.Table.from_pylist(rows, schema=schema.ALL[table]), year=year)


def minutes(wh, skip=0):
    rows = [dict(symbol=S, dt=dt, open=5, high=6, low=4, close=6, volume=10, amount=5000)
            for dt in expected_minute_times(D)]
    wh.write_day("minute_bars", pa.Table.from_pylist(rows[skip:], schema=schema.MINUTE_BARS), day=D)


@pytest.fixture
def fixture(warehouse, monkeypatch):
    monkeypatch.setattr(stock, "datetime", type("Clock", (datetime,), {
        "now": lambda tz: datetime(2026, 12, 20, 16, tzinfo=LOCAL_TZ)}))
    monkeypatch.delenv("QSYS_EVENTS_ROOT", raising=False)
    prev, after = D - timedelta(days=1), D + timedelta(days=1)
    write(warehouse, "instruments", [dict(symbol=S, list_date=prev, as_of=after, delist_date=after)])
    write(warehouse, "security_name_history", [
        dict(symbol=S, name="旧名", start_date=prev, end_date=prev),
        dict(symbol=S, name="新名", start_date=D)])
    write(warehouse, "security_status_daily", [dict(symbol=S, dt=d, is_suspended=d == prev, is_st=True)
                                                for d in (prev, D)])
    write(warehouse, "suspend_daily", [dict(symbol=S, dt=prev, suspend_type="S")])
    write(warehouse, "trading_calendar", [dict(market="SSE", dt=d, is_open=True) for d in (prev, D, after)])
    write(warehouse, "tushare_daily", [dict(symbol=S, dt=d, open=5, high=6, low=4, close=6,
                                            amount=1205000, volume=2410, pre_close=5, pct_change=20)
                                       for d in (D, after)])
    write(warehouse, "moneyflow_daily", [dict(symbol=S, dt=D, net_mf_amount=145, buy_sm_amount=5, sell_sm_amount=20),
                                          dict(symbol=S, dt=after, net_mf_amount=101)])
    minutes(warehouse)
    return client(stock.SectorQuery(warehouse, warehouse.root / "unused", warehouse.root))


def test_full_and_incomplete(fixture, warehouse):
    response = fixture.get(URL)
    assert response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["scope"] == "close" and data["name"] == "新名"
    assert data["flow"] == 145 and data["buckets"] == [None, None, None, -15]
    assert len(data["minutes"]) == 241 and data["amount_diff"] == data["volume_diff"] == 0
    assert data["candles"] == [data["daily"]] and data["daily"]["factor"] is None
    assert data["topics"] == [] and data["version"] is None and data["missing"]["topics"]
    minutes(warehouse, 1)
    gap = fixture.get(URL).json()
    assert gap["minutes"] == [] and gap["missing"]["minutes"] and gap["daily"] == data["daily"]


def test_identity_and_stop(fixture):
    suspended = fixture.get(URL.replace("12-15", "12-14")).json()
    assert suspended["name"] == "旧名" and suspended["status"] == "当日停牌"
    retired = fixture.get(URL.replace("12-15", "12-16")).json()
    assert "已退市" in retired["status"] and retired["name"] is None
    for item in (retired, suspended):
        assert item["daily"] is None and item["minutes"] == [] and item["flow"] is None


@pytest.mark.parametrize("url", [URL + "&at=10:01", URL + "&day=" + str(D), URL + "&symbol=" + S,
                                  URL.replace(S, "002305"), URL.replace("12-15", "12-21"),
                                  URL.replace("12-15", "12-20"), URL + "&version=" + "a"*64])
def test_reject(fixture, url):
    result = fixture.get(url).json()
    assert result["scope"] == "unavailable" and "daily" not in result


def test_read_conflict(fixture, warehouse, monkeypatch):
    def mutate(*args):
        minutes(warehouse, 2)
        return {}
    monkeypatch.setattr(stock, "_events", mutate)
    assert fixture.get(URL).json()["scope"] == "unavailable"


def test_reject_unverified_sector():
    sector = SimpleNamespace(history_for_stock=lambda *_: SectorUnavailable(reason="变更"))
    with pytest.raises(ValueError, match="unverified"):
        stock._review(sector, date(2026, 12, 21), S, None, lambda review: review)


@pytest.mark.parametrize("field", ["ok", "board", "sync", "metric_checks", "bar_daily", "daily_flags"])
def test_sector_and_stock_share_read_boundary(archive, monkeypatch, field):
    args, sector = archive
    wh = sector.warehouse
    monkeypatch.setattr(stock, "datetime", type("Clock", (datetime,), {"now": lambda tz: NOW}))
    write(wh, "instruments", [dict(symbol=U, list_date=D, as_of=DAY)])
    write(wh, "security_status_daily", [dict(row, is_suspended=False) for row in read(wh, "security_status_daily")])
    write(wh, "tushare_daily", [dict(row, open=10, high=11, low=10, volume=0, factor=1,
                                     pct_change=10 if row["symbol"] == U else 0) for row in read(wh, "tushare_daily")])
    version = sector.review(DAY).version
    url = f"/api/app/stock?symbol={U}&day={DAY}&version="
    api = client(sector)
    collected = []

    def during_read(*args_unused):
        if field == "board":
            change(args, "UPDATE concepts SET name='改名'")
        elif field == "sync":
            (sector.runs / "tushare-sync" / args["inventory"][0]).write_text("{}")
        elif field != "ok":
            write(wh, field, read(wh, field))
        collected.append(field)
        return {}

    monkeypatch.setattr(stock, "_events", during_read)
    data = api.get(url + version).json()
    assert collected == [field]
    if field == "ok":
        assert data["scope"] == "close" and data["version"] == version
        assert data["topics"][0]["name"] == "概念甲"
        assert [r["symbol"] for r in data["peers"]] == [U, Z]
        assert api.get(url + "0"*64).json()["scope"] == "unavailable"
        write(wh, "tushare_daily", [dict(r, pct_change=-99) for r in read(wh, "tushare_daily")])
        conflict = api.get(url + version).json()
        assert conflict["daily"]["pct_change"] == 10
        assert [p["change"] for p in conflict["peers"]] == [10, 0]
    else:
        assert data["scope"] == "unavailable" and "daily" not in data


def test_invalid_flow_rejected(fixture, warehouse):
    write(warehouse, "moneyflow_daily", [dict(symbol=S, dt=D, net_mf_amount=float("inf"))])
    assert fixture.get(URL).json()["scope"] == "unavailable"


def test_events_local_time_and_coverage(monkeypatch):
    from qsys.webapp.contracts.news import Article, NewsEdition, NewsView

    cutoff = datetime(2026, 12, 15, 20, tzinfo=LOCAL_TZ)
    editions = [NewsEdition(source="gov", channel="gov", revision=1, raw_time=None, first_received=cutoff,
                            received=cutoff, available=cutoff,
                            article=Article(link="https://www.gov.cn/a.html", title=title, category="公司",
                                            stage="正式发布", published=published, symbols=[S]))
                for title, published in [("同日", "2026-12-14T18:00Z"), ("前日", "2026-12-14T15:00Z")]]
    feed = NewsView(day=D, as_of=cutoff, items=editions, calendar=[], health=[], truncated=False)
    monkeypatch.setattr(stock, "read_news", lambda *_: feed)
    monkeypatch.delenv("QSYS_EVENTS_ROOT", raising=False)
    missing = {}
    assert stock._events(None, S, D, missing)["news"] == [("同日", "https://www.gov.cn/a.html")]
    assert "未配置" in missing["events"]
    monkeypatch.setenv("QSYS_EVENTS_ROOT", "unused")
    snapshot = SimpleNamespace(batches=[], scan=SimpleNamespace(session=D-timedelta(days=1), watches=[]))
    monkeypatch.setattr(stock, "read", lambda *_: snapshot)
    assert "watch" not in stock._events(None, S, D, missing)
    assert "覆盖范围" in missing["events"]
    batch = SimpleNamespace(announced=D, error="bad", items=[])
    snapshot.batches.append(batch)
    stock._events(None, S, D, missing)
    assert "失败" in missing["events"]
    batch.error = None
    missing = {}
    assert stock._events(None, S, D, missing)["disclosures"] == [] and "events" not in missing


def test_trades_after_suspension_and_auction_placeholder(fixture, warehouse):
    write(warehouse, "security_status_daily", [dict(symbol=S, dt=D, is_suspended=True, is_st=True)])
    write(warehouse, "suspend_daily", [dict(symbol=S, dt=D, suspend_type=t) for t in ("S", "R")])
    rows = [dict(symbol=S, dt=dt, open=5, high=6, low=4, close=6, volume=10, amount=5000)
            for dt in expected_minute_times(D)]
    rows[0].update(open=3, high=3, low=3, close=3, volume=0, amount=0)
    warehouse.write_day("minute_bars", pa.Table.from_pylist(rows, schema=schema.MINUTE_BARS), day=D)
    data = fixture.get(URL).json()
    assert data["status"] == "ST · 曾停牌" and data["daily"]["close"] == 6
    assert len(data["minutes"]) == 241 and data["volume_diff"] == -10
    rows[5]["amount"] = 0
    warehouse.write_day("minute_bars", pa.Table.from_pylist(rows, schema=schema.MINUTE_BARS), day=D)
    rejected = fixture.get(URL).json()
    assert not rejected["minutes"] and rejected["missing"]["minutes"] and rejected["daily"] == data["daily"]


@pytest.mark.parametrize("events", [[], [("S", "09:30-10:00")], [("S", None), ("R", None)]])
def test_missing_daily_does_not_imply_all_day_suspension(fixture, warehouse, events):
    day = D - timedelta(days=1)
    write(warehouse, "suspend_daily", [dict(symbol=S, dt=day, suspend_type=t, suspend_timing=timing)
                                       for t, timing in events])
    data = fixture.get(URL.replace("12-15", "12-14")).json()
    assert data["scope"] == "unavailable" and "status" not in data


def test_suspension_with_conflicting_daily(fixture, warehouse):
    write(warehouse, "security_status_daily", [dict(symbol=S, dt=D, is_suspended=True, is_st=False)])
    write(warehouse, "suspend_daily", [dict(symbol=S, dt=D, suspend_type="S")])
    assert fixture.get(URL).json()["scope"] == "unavailable"


def test_approved_rename_shared_with_stock_and_old_version_rejected(archive, monkeypatch):
    from dataclasses import replace
    import pyarrow.parquet as pq
    from qsys.webapp.queries import sector_archive as source

    _, sector = archive
    old_version = sector.review(DAY).version
    wh = sector.warehouse
    monkeypatch.setattr(stock, "datetime", type("Clock", (datetime,), {"now": lambda tz: NOW}))
    original = source._RENAME
    decision = replace(original, symbol=U, history=tuple((U, *r[1:]) for r in original.history))
    monkeypatch.setitem(source._RENAMED_DAYS, DAY, decision)
    monkeypatch.setattr(source, "_RECHECKED_AT", NOW.replace(tzinfo=None))
    history = pq.ParquetFile(wh.path_for("security_name_history")).read().to_pylist()
    rows = [r for r in history if r["symbol"] != U]
    names = schema.SECURITY_NAME_HISTORY.names
    rows.extend(dict(zip(names, r, strict=True)) for r in decision.history)
    write(wh, "security_name_history", rows)
    write(wh, "instruments", [dict(symbol=U, list_date=D, as_of=DAY)])
    write(wh, "security_status_daily", [dict(row, is_suspended=False) for row in read(wh, "security_status_daily")])
    write(wh, "tushare_daily", [dict(row, open=10, high=11, low=10, volume=0, factor=1,
                                     pct_change=10 if row["symbol"] == U else 0) for row in read(wh, "tushare_daily")])
    # 仅为合成夹具取一次完整摘要，旧绑定必须拒绝变更。
    observed = []
    digest = source._digest

    def capture(material):
        observed.append(digest(material))
        return observed[-1]

    with monkeypatch.context() as m:
        m.setattr(source, "_digest", capture)
        assert sector.review(DAY).scope == "unavailable"
    expected, = observed
    monkeypatch.setitem(source.APPROVED, DAY, expected)
    result = sector.review(DAY)
    assert result.version != old_version
    assert next(s.name for s in result.review.stocks if s.symbol == U) == decision.prior_name
    url = f"/api/app/stock?symbol={U}&day={DAY}&version="
    api = client(sector)
    assert api.get(url + old_version).json()["scope"] == "unavailable"
    assert api.get(url + result.version).json()["name"] == decision.prior_name
    monkeypatch.setitem(source._RENAMED_DAYS, DAY, replace(decision, source="changed"))
    assert sector.review(DAY).scope == "unavailable"
    assert api.get(url + result.version).json()["scope"] == "unavailable"


def test_stock_search(fixture, monkeypatch, warehouse):
    def search(q):
        return fixture.get("/api/app/stock/search", params={"q": q}).json()

    def clock(day, hour):
        monkeypatch.setattr(stock, "datetime", type("Clock", (datetime,), {
            "now": lambda tz: datetime(2026, 12, day, hour, 12, tzinfo=LOCAL_TZ)}))

    from tests.data.pipeline.test_sync_attempts import attempt, encode, path

    def publish(day, name, name_rows=1):
        run = attempt(datetime.combine(day, datetime.min.time()).replace(hour=15))
        run["session"] = run["steps"][0]["detail"] = str(day)
        for step in run["steps"]:
            step["progress"] = {}
            step["rows"] = name_rows if step["table"] == "name_history" else 1
        file = warehouse.root / "tushare-sync" / path(run)
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(encode(run))
        write(warehouse, "instruments", [dict(symbol=S, name=name, list_date=D,
                                              as_of=day, delist_date=D + timedelta(days=1))])

    clock(16, 10)
    assert search(S)["scope"] == "unavailable"
    publish(D, "新名", 0)
    assert search(S)["scope"] == "unavailable"
    publish(D, "旧名")
    assert search(S)["scope"] == "unavailable"
    publish(D, "新名")
    for q in ("002305", "002305.sz", "新名", "新"):
        result = search(q)
        assert result["day"] == str(D)
        assert result["items"] == [{"symbol": S, "name": "新名"}]
    resolve = f"/api/app/stock/resolve?symbol={S}&session=2026-12-16"
    assert fixture.get(resolve).json()["day"] == str(D)
    for suffix in ("&at=10:00", "&session=2026-12-16", "&symbol=000001.SZ"):
        assert fixture.get(resolve + suffix).json()["scope"] == "unavailable"
    assert fixture.get(resolve.replace("12-16", "12-17")).json()["scope"] == "unavailable"
    assert search("旧名")["items"] == []
    assert fixture.get("/api/app/stock/search?q=x&q=y").json()["scope"] == "unavailable"
    clock(16, 15)
    assert search(S)["scope"] == "unavailable"
    clock(16, 16)
    assert fixture.get(resolve.replace("12-16", "12-15")).json()["scope"] == "unavailable"
    publish(D + timedelta(days=1), "新名")
    assert search(S)["items"] == []
    clock(17, 10)
    assert search(S)["scope"] == "unavailable"
    publish(D, "新名")
    clock(15, 16)
    write(warehouse, "security_name_history", [dict(symbol=S, name=n, start_date=D) for n in ("甲", "乙")])
    assert search(S)["scope"] == "unavailable"
    assert search("甲")["items"] == []


def test_closed_day_weekend_and_missing_calendar(warehouse):
    friday = date(2026, 12, 18)
    monday = datetime(2026, 12, 21, 10, tzinfo=LOCAL_TZ)
    rows = [dict(market="SSE", dt=friday + timedelta(days=i), is_open=i in (0, 3)) for i in range(4)]
    for data in (rows, rows[:1] + rows[2:]):
        write(warehouse, "trading_calendar", data)
        query = stock.WarehouseQuery(warehouse)
        try:
            if data == rows:
                assert stock._closed_day(query, monday, monday.date()) == friday
                assert stock._closed_day(query, monday - timedelta(days=1), None) == friday
            else:
                with pytest.raises(KeyError):
                    stock._closed_day(query, monday, monday.date())
        finally:
            query._con.close()
