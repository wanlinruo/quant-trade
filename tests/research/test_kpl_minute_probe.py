"""#971 只用内存中的 QMT 本地分钟形状，不导入或连接 Windows SDK。"""
from datetime import date, datetime, time, timedelta

import pandas as pd
import pytest

from qsys.research.kpl_auction_shadow import minute_probe as probe

DAY = date(2027, 1, 4)
SESSION = probe.Session(DAY, True, frozenset())
SH, SZ = "600000.SH", "000001.SZ"
FREEZE, FINAL = time(14, 30), time(14, 45)


def clock(monkeypatch, point=FREEZE, *, shift=0, step=1, wall=None, mono=None):
    values = []
    for i in range(7):
        t = datetime.combine(DAY, point, probe.BJ_TZ) + timedelta(
            seconds=shift + (wall or {}).get(i, i * step))
        values.append((t, (mono or {}).get(i, i * step) * 1_000_000_000))
    monkeypatch.setattr(probe, "_stamp", iter(values).__next__)


def native(point):
    ranges = [pd.date_range("2027-01-04 09:30", "2027-01-04 11:30", freq="min", tz="Asia/Shanghai"),
              pd.date_range("2027-01-04 13:01", f"2027-01-04 {point}", freq="min", tz="Asia/Shanghai")]
    ticks = ranges[0].append(ranges[1])
    return pd.DataFrame(dict(time=[int(t.timestamp()) * 1000 for t in ticks],
                             open=10., high=10.5, low=9.8, close=10.1, volume=120, amount=121200.),
                        index=ticks.strftime("%Y%m%d%H%M%S"))


def source(frame, calls):
    def get_local_data(**kwargs):
        calls.append(kwargs)
        symbol, = kwargs["stock_list"]
        return {symbol: frame if symbol == SH else native(FREEZE)}
    return get_local_data


@pytest.mark.parametrize("point, count", [(FREEZE, 211), (FINAL, 226)])
def test_one_window_read_only(monkeypatch, point, count):
    clock(monkeypatch, point)
    calls = []

    def get_local_data(**kwargs):
        calls.append(kwargs)
        symbol, = kwargs["stock_list"]
        return {symbol: native(point)}

    r = probe.observe(SESSION, point, get_local_data)
    assert r.status == "sample_complete" and not r.official
    assert r.started.time() == point and r.returned == r.started + timedelta(seconds=5)
    assert r.checked == r.started + timedelta(seconds=6)
    assert r.read_ns == 2_000_000_000 and r.total_ns == 6_000_000_000
    assert r.samples == tuple(probe.Sample(s, "complete", count) for s in (SH, SZ))
    assert calls == [dict(field_list=["time", "open", "high", "low", "close", "volume", "amount"],
                          stock_list=[s], period="1m", start_time="20270104",
                          end_time=f"20270104{point:%H%M%S}", count=-1, dividend_type="none", fill_data=False)
                     for s in (SH, SZ)]


def test_no_backfill_between_windows(monkeypatch):
    clock(monkeypatch, FINAL)
    calls = []
    get = source(native(FREEZE), calls)
    assert probe.observe(SESSION, FREEZE, get).status == "outside_window" and not calls
    clock(monkeypatch, FINAL)
    result = probe.observe(SESSION, FINAL, get)
    assert result.status == "insufficient"
    assert len(result.samples[0].missing) == 15 and result.samples[0].missing[-1] == "20270104144500"


def test_zero_volume_invalid_and_missing_are_distinct(monkeypatch):
    clock(monkeypatch)
    frame = native(FREEZE)
    frame.loc["20270104093000", ["volume", "amount"]] = 0
    frame.loc["20270104142900", "volume"] = 0
    frame = frame.drop("20270104143000")
    result = probe.observe(SESSION, FREEZE, source(frame, []))
    assert result.status == "insufficient"
    assert result.samples[0] == probe.Sample(SH, "incomplete", 210, ("20270104143000",),
                                             ("20270104093000",), ("20270104142900",))
    assert result.samples[1].status == "complete"


@pytest.mark.parametrize("column, value", [
    ("open", 0), ("high", 9.99), ("close", 10.111), ("low", 10.01),
    ("amount", -1), ("amount", float("inf")), ("amount", float("nan")),
    ("volume", True), ("volume", 1.1), ("volume", -10), ("volume", 2**63),
])
def test_invalid_bar(monkeypatch, column, value):
    clock(monkeypatch)
    frame = native(FREEZE).astype({column: object})
    frame.loc["20270104143000", column] = value
    result = probe.observe(SESSION, FREEZE, source(frame, []))
    assert result.status == "insufficient" and result.samples[0].invalid == ("20270104143000",)


@pytest.mark.parametrize("fault", ["duplicate", "reverse", "day", "noon", "epoch", "future", "columns", "missing"])
def test_structure_and_time(monkeypatch, fault):
    clock(monkeypatch)
    frame = native(FREEZE)
    if fault == "reverse":
        frame = frame.iloc[::-1]
    elif fault == "epoch":
        frame.loc["20270104143000", "time"] += 1
    elif fault == "columns":
        frame = pd.concat([frame, frame[["time"]]], axis=1)
    elif fault == "missing":
        frame = frame.drop(columns="high")
    else:
        label = {"duplicate": "20270104142900", "day": "20270103143000",
                 "noon": "20270104130000", "future": "20270104143100"}[fault]
        frame = frame.rename(index={"20270104143000": label})
    result = probe.observe(SESSION, FREEZE, source(frame, []))
    assert result.status == "insufficient"
    assert result.samples[0].status == ("invalid_frame" if fault in ("columns", "missing") else "invalid_time")


def test_halt_conflict_and_empty(monkeypatch):
    session = probe.Session(DAY, True, frozenset([SH]))
    clock(monkeypatch)
    assert probe.observe(session, FREEZE, source(native(FREEZE), [])).samples[0].status == "halt_conflict"
    clock(monkeypatch)
    result = probe.observe(session, FREEZE, source(native(FREEZE).iloc[:0], []))
    assert result.status == "insufficient" and result.samples[0].status == "halted"


@pytest.mark.parametrize("case", ["early", "end", "closed", "date", "unknown"])
def test_deny_before_read(monkeypatch, case):
    clock(monkeypatch, shift={"early": -1, "end": 60}.get(case, 0))
    calls = []
    get = source(None, calls)
    if case == "unknown":
        with pytest.raises(ValueError):
            probe.observe(SESSION, time(14, 55), get)
    else:
        session = probe.Session(date(2027, 1, 5) if case == "date" else DAY, case != "closed", frozenset())
        result = probe.observe(session, FREEZE, get)
        assert result.status == ("closed" if case == "closed" else "outside_window")
        assert result.returned is result.checked is None
    assert not calls


@pytest.mark.parametrize("wall, mono, status, calls", [
    ({2: 0}, {}, "clock_reversed", 1),
    ({}, {3: 1}, "clock_reversed", 1),
    ({2: 60}, {}, "late", 1),
    ({}, {2: 60}, "late", 1),
    ({4: 60}, {}, "late", 1),
    ({6: 60}, {}, "late", 2),
    ({}, {6: 60}, "late", 2),
])
def test_no_late_success(monkeypatch, wall, mono, status, calls):
    clock(monkeypatch, wall=wall, mono=mono)
    seen = []
    result = probe.observe(SESSION, FREEZE, source(native(FREEZE), seen))
    assert result.status == status and not result.official and len(seen) == calls


def test_wrong_identity_and_failure_no_retry(monkeypatch):
    clock(monkeypatch)
    wrong = probe.observe(SESSION, FREEZE, lambda **kw: {SZ: native(FREEZE)})
    assert wrong.status == "insufficient" and wrong.samples[0].status == "wrong_symbol"
    calls = []

    def fail(**kwargs):
        calls.append(kwargs)
        raise TimeoutError("private source details")

    clock(monkeypatch)
    result = probe.observe(SESSION, FREEZE, fail)
    assert len(calls) == 1 and result.samples[0].status == "read_failed"
    assert result.status == "insufficient" and "private" not in repr(result)


def test_late_before_next_read_keeps_completed_timestamps(monkeypatch):
    clock(monkeypatch, wall={4: 60})
    result = probe.observe(SESSION, FREEZE, source(native(FREEZE), []))
    assert result.status == "late" and len(result.samples) == 1
    assert result.returned == result.started + timedelta(seconds=2)
    assert result.checked == result.started + timedelta(seconds=3)
    assert result.read_ns == 1_000_000_000 and result.total_ns == 4_000_000_000
