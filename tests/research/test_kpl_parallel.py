from dataclasses import replace
from datetime import date, datetime, time, timedelta

import polars as pl
import pytest

from qsys.research.kpl_auction_shadow import conditional as c
from qsys.research.kpl_auction_shadow.parallel import (
    Leader, Risk, Signals, Target, observe, summary,
)
from qsys.research.kpl_auction_shadow.parallel_store import _stage_observation
from qsys.research.kpl_auction_shadow.rules import classify_sentiment

D0, D1, D2 = [date(2026, 9, d) for d in (8, 9, 10)]
PICKS = tuple(Target(c.Symbol.parse(code), 1e9, 2e7)
              for code in ("600003.SH", "600001.SH", "600002.SH"))
S, T, U = [x.symbol for x in PICKS]
CALM = Risk("N", "N")
ALERT = Risk("N", "Y")
RISKS = (CALM,) * 3
STRONG = classify_sentiment(65, 15, 2)
FROZEN = classify_sentiment(10, 20, 26)


def sample(two=False, sessions=None):
    sessions = sessions or ((D0, D1, D2) if two else (D0, D1))
    prices, limits, regimes, signals = {}, {}, {}, {}
    rows = []
    for prev, day in zip(sessions, sessions[1:]):
        regimes[prev] = STRONG
        signals[day] = Signals(prev, "a" * 64, PICKS, RISKS, ())
        limits[day] = {}
        for s in (S, T, U):
            rows.append(dict(dt=day, symbol=str(s), open=10., high=11., low=9.,
                             close=10., volume=1e6, amount=1e9))
            limits[day][s] = (11., 9.)
            for t in c.DECISIONS:
                moment = datetime.combine(day, t)
                for dt in (moment, moment + c.DELAY):
                    prices[dt, s] = c.Minute(dt, 10., 100_000.)
    return c.History(list(sessions), pl.DataFrame(rows), prices, limits, {}, regimes, {}, set()), sessions, signals


def edit_bar(h, symbol, minute, *, day=D1, lots=100_000., px=10.):
    moment = datetime.combine(day, time(9, minute))
    h.minutes[moment, symbol] = c.Minute(moment, px, lots)


def ice(h, signals):
    h.regimes[D0] = FROZEN
    leaders = tuple(Leader(x, edge, 975, 1000, 995, 1001) for x, edge in zip(PICKS, (2, 1, 1)))
    signals[D1] = Signals(D0, "1" * 64, (), (), leaders)


def test_rank_slot_times_cash_and_equal_controls():
    days = observe(*sample())
    assert len(days[0]["books"]) == 10
    a, b, c1, d, e = days[0]["books"][:5]
    assert [x[1] for x in b["fills"]] == list(map(str, (S, T, U)))
    assert {x[0][-8:] for x in a["fills"]} == {"09:33:00"}
    assert [x[0][-8:] for x in b["fills"]] == ["09:33:00", "09:36:00", "09:46:00"]
    assert all(x["fills"] == b["fills"] for x in (c1, d, e))
    assert all(x["cash"] >= 0 for x in days[0]["books"])


@pytest.mark.parametrize("risk,possible", [(ALERT, 1), (Risk("?", "N"), 0)])
def test_branch_distinguishes_unknown_from_warning(risk, possible):
    h, sessions, signals = sample()
    signals[D1] = replace(signals[D1], risks=(CALM, risk, ALERT))
    rows = observe(h, sessions, signals)
    x = rows[0]["books"][2]
    assert len(x["fills"]) == 1
    first, second = x["windows"][1:]
    assert len(first["continuous"]) == 2 and "continuous" not in second
    assert first["possible"] == second["possible"] == 2900
    assert summary(rows)["days"][0]["books"][2]["possible"] == possible


def test_breakout_precedence_blocked_and_no_replacement():
    h, sessions, signals = sample()
    ice(h, signals)
    books = observe(h, sessions, signals)[0]["books"]
    assert not any(x["fills"] for x in books[:3])
    assert books[3]["fills"] == books[4]["fills"]
    assert books[3]["fills"][0][:4] == ("2026-09-09 09:46:00", str(S), "buy", 900)
    edit_bar(h, S, 46, px=11.)
    blocked = observe(h, sessions, signals)[0]["books"][3]
    assert not blocked["fills"] and len(blocked["rejects"]) == 1


def test_no_recycled_capacity_and_t1():
    h, sessions, signals = sample(True)
    edit_bar(h, S, 33, lots=0)
    edit_bar(h, T, 36, lots=50)
    edit_bar(h, U, 46, px=11.)
    rows = observe(h, sessions, signals)
    first, next_day = [x["books"][1] for x in rows]
    assert [x[3] for x in first["fills"]] == [200]
    assert first["positions"][0][2] == 0
    assert all(x[1] != str(T) for x in next_day["fills"] if x[2] == "buy")
    assert sum(x[3] for x in next_day["fills"] if x[2] == "sell") == 200


def test_missing_window_calendar_late_quote_and_unknown_risk():
    h, sessions, signals = sample()
    with pytest.raises(ValueError, match="日历"):
        observe(h, sessions + (D2,), signals)
    with pytest.raises(ValueError, match="截面"):
        observe(h, sessions, {D1: replace(signals[D1], risks=RISKS[:2])})
    moment = datetime.combine(D1, time(9, 35))
    h.minutes[moment, T] = c.Minute(moment + timedelta(seconds=1), 10., 1.)
    with pytest.raises(ValueError, match="可见"):
        observe(h, sessions, signals)


def test_atomic_prefix_resume_and_replay(tmp_path):
    root = tmp_path.resolve()
    old = _stage_observation(root, *sample())
    assert old == _stage_observation(root, *sample())
    h, sessions, signals = sample(True)
    moment = datetime.combine(D2, time(9, 36))
    bar = h.minutes.pop((moment, T))
    with pytest.raises(ValueError, match="可见"):
        _stage_observation(root, h, sessions, signals)
    assert [p.name for p in root.iterdir()] == [f"{D1}.json"]
    h.minutes[moment, T] = bar
    changed = signals.copy()
    changed[D1] = replace(signals[D1], source_sha256="b" * 64)
    with pytest.raises(ValueError, match="冻结"):
        _stage_observation(root, h, sessions, changed)
    new = _stage_observation(root, h, sessions, signals)
    assert old["days"] == new["days"][:1]
    assert len(new["days"]) == 2 and len(list(root.iterdir())) == 2


def test_e3_and_slot_can_execute_together_without_releasing_another_slot():
    last = D2 + timedelta(days=1)
    h, sessions, signals = sample(sessions=(D0, D1, D2, last))
    signals[D1] = replace(signals[D1], ranked=PICKS[:1])
    signals[D2] = replace(signals[D2], ranked=())
    # 前一天涨停锁仓留下高水位，次日 09:35 才能触发移动止盈。
    for t in c.DECISIONS:
        moment = datetime.combine(D2, t)
        h.minutes[moment, S] = c.Minute(moment, 11., 1e5)
    edit_bar(h, S, 35, day=last, px=9.1)
    b = observe(h, sessions, signals)[2]["books"][1]
    assert [(x[1], x[2]) for x in b["fills"] if x[0].endswith("09:36:00")] == [
        (str(S), "sell"), (str(U), "buy"),
    ]
    assert not any(x[0].endswith("09:46:00") for x in b["fills"])


def test_held_at_open_blocks_probe_and_no_signal_is_flat():
    h, sessions, signals = sample(True)
    h.regimes[D1] = FROZEN
    signals[D2] = Signals(D1, "b" * 64, (), (), (Leader(PICKS[1], 2., 975, 1000, 995, 1001),))
    signals[D1] = replace(signals[D1], ranked=PICKS[:1])
    assert not any(x[2] == "buy" for x in observe(h, sessions, signals)[1]["books"][4]["fills"])
    signals[D1] = replace(signals[D1], ranked=())
    assert all(not x["fills"] and x["cash"] == x["capital"] for x in observe(h, sessions, signals)[0]["books"])


def test_staging_failure_no_partial_book(tmp_path, monkeypatch):
    def fail(*args):
        raise OSError("publication failed")

    monkeypatch.setattr("os.link", fail)
    with pytest.raises(OSError, match="publication"):
        _stage_observation(tmp_path.resolve(), *sample())
    assert not list(tmp_path.iterdir())


def test_registered_recovery_after_link(tmp_path, monkeypatch):
    from qsys.research.kpl_auction_shadow import parallel_store as store
    root = tmp_path.resolve()
    old, new, wrong = [root / name for name in ("old", "new", "wrong")]
    for folder in (old, new, wrong):
        folder.mkdir(mode=0o700)
    store.register(old, (D0, D1))
    first = store.settle_observation(old, *sample())
    publish = store._publish

    def fail(*args):
        publish(*args)
        raise OSError("post link")

    with monkeypatch.context() as m:
        m.setattr(store, "_publish", fail)
        with pytest.raises(OSError, match="post link"):
            store.settle_observation(old, *sample(True))
    with pytest.raises(ValueError, match="未确认"):
        store.settle_observation(old, *sample(True))
    with pytest.raises(ValueError, match="断点"):
        store.register(wrong, (D1, D2), recover_from=old)
    store.register(new, (D0, D1, D2), recover_from=old)
    latest = store.settle_observation(new, *sample(True))
    assert latest["days"][:1] == first["days"]
    (new / "books" / f"{D1}.json").unlink()
    with pytest.raises(ValueError, match="清单"):
        store.settle_observation(new, *sample(True))


def test_first_unknown_and_slot_diagnostics():
    h, sessions, signals = sample()
    signals[D1] = replace(signals[D1], risks=(CALM, Risk("?", "N"), ALERT))
    edit_bar(h, T, 36, px=11.)
    days = observe(h, sessions, signals)
    book = summary(days)["days"][0]["books"][2]
    assert (book["warning"], book["unknown"]) == (0, 1)
    x = days[0]["books"][2]["windows"][1]
    assert x["attempt"]["rejects"] and x["released"]["e3"]
    assert (x["free"], x["vacant"]) == (2, 2)


def test_recovery_sync_failure_does_not_register(tmp_path, monkeypatch):
    import os
    import stat
    from qsys.research.kpl_auction_shadow import parallel_store as store
    root = tmp_path.resolve()
    old, new = root / "old", root / "new"
    old.mkdir(mode=0o700)
    new.mkdir(mode=0o700)
    store.register(old, (D0, D1))
    store.settle_observation(old, *sample())
    h, sessions, signals = sample(True)
    with pytest.raises(ValueError, match="日历"):
        store.settle_observation(old, h, sessions, {})
    sync = os.fsync

    def fail(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode) and os.path.samestat(info, (new / "books").stat()):
            raise OSError("directory sync failed")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail)
    with pytest.raises(OSError, match="directory sync"):
        store.register(new, sessions, recover_from=old)
    with pytest.raises(store.sqlite3.OperationalError, match="no such table"):
        store.settle_observation(new, h, sessions, signals)


def test_registered_missing_candidate_does_not_imply_plan():
    h, sessions, signals = sample()
    signals[D1] = replace(signals[D1], ranked=PICKS[:1])
    w = observe(h, sessions, signals)[0]["books"][2]["windows"][1]
    assert w["free"] == 2 and w["remaining"] == 0


def test_registry_durable_mode(tmp_path):
    from qsys.research.kpl_auction_shadow import parallel_store as store
    root = tmp_path.resolve()
    store.register(root, (D0, D1))
    with store._locked(root) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
        assert db.execute("PRAGMA synchronous").fetchone() == (3,)
