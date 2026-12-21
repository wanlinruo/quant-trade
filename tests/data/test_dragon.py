from datetime import date, timedelta
from pathlib import Path

import pytest

from qsys.data.dragon import store
from qsys.data.dragon.report import DragonReport, match, performance, period
from qsys.data.events.snapshot import clock, writer
from tests.webapp.test_news_api import client

STAMP = "20261217"
ITEM = dict(trade_date=STAMP, ts_code="000001.SZ", reason="日涨幅偏离", name="甲", l_buy=2.2, l_sell=1)
SEAT = dict(trade_date=STAMP, ts_code="000001.SZ", reason="日涨幅偏离", side="0",
            exalter="机构专用", buy=1.1, sell=None)


def test_preserve_multiplicity_and_period():
    extra = "连续三个交易日内累计偏离"
    entries = match(STAMP, [ITEM, dict(ITEM, reason=extra)],
                    [SEAT, SEAT, dict(SEAT, reason=extra, side="1", buy=None, sell=1)])
    assert [e.period for e in entries] == ["单日", "多日"]
    assert [s.buy for s in entries[0].seats] == ["1.1", "1.1"]
    assert entries[1].seats[0].buy is None
    assert period("连续30个交易日内") == "分类披露"
    assert period("其他") == "待核"


@pytest.mark.parametrize("bad", [dict(side="2"), dict(buy=None), dict(trade_date="20261216"),
                                  dict(reason="多日"), dict(buy=float("nan")), dict(buy=-1)])
def test_invalid_or_mismatched(bad):
    with pytest.raises(ValueError):
        match(STAMP, [ITEM], [dict(SEAT, **bad)])


def test_ambiguous():
    with pytest.raises(ValueError):
        match(STAMP, [ITEM, ITEM], [SEAT, SEAT])


def window(length, count=7, missing=False):
    days = [(clock().date() - timedelta(days=25-i)).strftime("%Y%m%d") for i in range(26)]
    events = {d: set(range(count)) for d in days}
    prices = {d: dict.fromkeys(events[d], 1.01) for d in days}
    prices[days[1]] = dict.fromkeys(events[days[1]], 2)
    if missing:
        prices[days[2]].pop(0)
    return performance(days, events, prices, dict.fromkeys(days, 1.005), length)


def test_next_close_and_exclusions():
    w = window(20, missing=True)
    assert (w.valid, w.eligible, w.starts, w.wins) == (33, 35, 5, 33)
    assert w.average == pytest.approx(1.01**20 - 1)
    assert w.index_mean == pytest.approx(1.005**20 - 1)
    assert window(20, 5).average is None


def test_snapshot_and_api(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    now = clock()
    report = DragonReport(schema_version=1, created=now, session=now.date(),
                          start=now.date() - timedelta(days=40), fingerprint="f"*64,
                          entries=match(STAMP, [ITEM], [SEAT]), directory=[dict(name="甲", orgs=[])],
                          windows=[window(n) for n in (5, 10, 20)])
    with writer(root) as fd:
        store.publish(root, fd, report)
        with pytest.raises(ValueError):
            store.publish(root, fd, report)
        with pytest.raises(BlockingIOError):
            with writer(root):
                pytest.fail("并发写入")
    monkeypatch.setenv("QSYS_DRAGON_ROOT", str(root))
    with client(root) as api:
        url = "/api/app/dragon"
        res = api.get(url)
        assert res.headers["cache-control"] == "no-store"
        assert res.json()["entries"][0]["seats"][0]["sell"] is None
        assert "reason" in api.get(url + "?day=2026-12-17").json()
        monkeypatch.setattr(store, "clock", lambda: now + timedelta(hours=25))
        assert "reason" in api.get(url).json()
    target = root / store.CURRENT
    target.write_bytes(b"wrong\n{}")
    with pytest.raises(ValueError):
        store.read(root, fresh=False)
    target.unlink()
    target.symlink_to(next(root.glob("*.json")))
    with pytest.raises(OSError):
        store.read(root, fresh=False)


def test_timer_isolation():
    units = Path(__file__).resolve().parents[2] / "deploy/systemd"
    service = (units / "qsys-dragon.service").read_text()
    assert "User=qsys-dragon" in service and "ReadWritePaths=/var/lib/qsys-dragon" in service
    assert "qsys-events" not in service and "ProtectSystem=strict" in service
    assert "21:35:00 Asia/Shanghai" in (units / "qsys-dragon.timer").read_text()


def test_unrecognized_period():
    assert period("未知分类的日成交额") == "待核"
    assert period("日内交易统计") == "待核"
    assert period("连续3个交易日内日涨幅达到15%的前5只证券") == "多日"
    assert period("有价格涨跌幅限制的日收盘价格涨幅偏离值达到7%的前五只证券") == "单日"


@pytest.mark.parametrize("change", [dict(valid=-1), dict(valid=36), dict(wins=36),
                                    dict(starts=4), dict(eligible=200), dict(cutoff="2099-01-01")])
def test_rehashed_inconsistent_snapshot(tmp_path, change):
    import hashlib
    import json

    root = tmp_path.resolve()
    now = clock()
    report = DragonReport(schema_version=1, created=now, session=now.date(),
                          start=now.date() - timedelta(days=40), fingerprint="a"*64,
                          entries=match(STAMP, [ITEM], [SEAT]), directory=[dict(name="甲", orgs=[])],
                          windows=[window(n) for n in (5, 10, 20)])
    obj = report.model_dump(mode="json")
    obj["windows"][-1].update(change)
    body = json.dumps(obj).encode()
    store.create(root / store.CURRENT, hashlib.sha256(body).hexdigest().encode() + b"\n" + body)
    with pytest.raises(ValueError):
        store.read(root)


def test_build_complete_batches_and_reject_wrong_day():
    from qsys.data.dragon.report import build

    anchor = date.fromisoformat(STAMP)
    broken = set()

    def query(name, params, fields, cap):
        d = params.get("trade_date")
        if name == "trade_cal":
            return [dict(cal_date=str(anchor - timedelta(days=i)).replace("-", ""), is_open=1)
                    for i in range(65 if name in broken else 66)]
        if name == "index_daily":
            return [dict(ts_code="000300.SH", trade_date=(anchor-timedelta(days=i)).strftime("%Y%m%d"),
                         close=100, pre_close=100) for i in range(25 if name in broken else 26)]
        if name == "top_list":
            return [dict(ITEM, trade_date=STAMP if name in broken else d, ts_code=code)
                    for code in ("000001.SZ", "689001.SH", "920001.BJ")]
        if name == "daily":
            return [dict(ts_code=f"{i:06}.SZ", trade_date=d, close=100, pre_close=100) for i in range(5000)]
        if name == "top_inst":
            return [dict(SEAT, ts_code=code) for code in ("000001.SZ", "689001.SH", "920001.BJ")]
        assert name == "hm_list"
        return [dict(name="甲", orgs='["同名"]')]

    now = clock().replace(year=2026, month=12, day=17)
    report = build(query, anchor, lambda: now)
    assert report.directory[0].orgs == ["同名"]
    assert report.windows[-1].eligible == 5
    assert report.windows[-1].valid == 5
    for name in ("trade_cal", "index_daily", "top_list"):
        broken.clear()
        broken.add(name)
        with pytest.raises(ValueError):
            build(query, anchor, lambda: now)
