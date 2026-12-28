"""使用 PaperRuntime 的真实提交路径和隔离账本核验决策快照。"""
import json
from datetime import datetime, time
from types import SimpleNamespace

import pytest

from qsys.backtest.workbench import WorkbenchStore
from qsys.core.calendar import AShareCalendar
from qsys.core.clock import Phase
from qsys.live.messages import MarketQuote, QuoteSnapshot
from qsys.paper import kpl_decision as capture
from qsys.paper.runtime import PaperRuntime
from qsys.paper.store import PaperStore
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ, append_premarket_chain, atomic_write_json
from scripts import replay_kpl_decision as offline

SOURCE = """
from qsys.strategy.kpl_auction_resonance import create
"""

A, B = "000823.SZ", "002463.SZ"


class Quotes:
    def __init__(self, day):
        self._s = SimpleNamespace(quote_latest="offline")
        self._t = self
        self.n = self.redis = 0
        self.miss = set()
        self.failing = False
        self.ts = datetime.combine(day, time(9, 25, 2))
        self.rows = {s: MarketQuote(symbol=s, at=self.ts, received_at=self.ts, price=px, open=px,
                                    high=px, low=px, prev_close=pc, amount=24_000_000, volume=2_400_000,
                                    bid1=bid, bid1_volume=5000)
                     for s, px, pc, bid in [(B, 22, 20, 22), (A, 10.35, 10, 10.20)]}

    def request(self, syms):
        self.n += 1
        return {} if self.n in self.miss else {s: self.rows[s] for s in syms}

    def get_key(self, key):
        self.redis += 1
        if self.failing:
            raise OSError("offline")
        return QuoteSnapshot(request_id="one", published_at=self.ts, quotes=self.rows).model_dump_json()


@pytest.fixture
def paper(warehouse, tmp_path, monkeypatch):
    root = tmp_path.resolve() / "shadow"
    day = datetime.now(BJ_TZ).date()
    snap = dict(session=str(day), pools={"expanded": [A, B]}, prev_close={A: 10, B: 20},
                prev_amount={A: 300_000_000, B: 400_000_000}, t1_hot={A: 4820, B: 6000},
                t1_themes_all={s: [["pcb", "PCB"]] for s in (A, B)}, hot_p80_threshold=1000,
                sentiment=dict(regime="strong", max_exposure=.9, max_slots=3, per_slot_budget=.3,
                               n_zt=60, n_zb=12, n_dt=3, zb_rate=.1667))
    atomic_write_json(root, f"snapshots/premarket_{day:%Y%m%d}.json", snap)
    append_premarket_chain(root, session=day, frozen_at=datetime.combine(day, time(9), BJ_TZ),
                           snapshot_payload=snap)
    db = tmp_path / "workbench.sqlite3"
    wb = WorkbenchStore(db)
    strategy = wb.create_strategy("kpl", SOURCE)
    job = wb.enqueue(strategy.id, {"start": "2026-01-01", "end": "2026-02-01", "cash": 100000,
                                   "params": {"shadow_root": str(root)}, "jq_compat": False})
    wb.claim_next()
    wb.finish(job.id, "succeeded", run_name=job.id)
    store = PaperStore(db)
    account = store.create(job.id, "paper", 100000, day)
    monkeypatch.setattr(capture, "ROOT", root)
    for module in (capture, offline):
        monkeypatch.setattr(module, "ACCOUNT_DIGEST", capture.account_digest(account.id))
        monkeypatch.setattr(module, "_KPL_STRATEGY_ID", account.strategy_id)
        monkeypatch.setattr(module, "_KPL_VERSION_ID", account.version_id)
    quotes = Quotes(day)
    rt = PaperRuntime(account.id, store, warehouse.root, AShareCalendar([day]), quotes, tmp_path)
    market = SimpleNamespace(limit_up_price=lambda syms, d: {A: 11, B: 22})
    rt.market._historical = SimpleNamespace(bind=lambda now: market)

    def run(point, phase=Phase.CHECKPOINT):
        now = datetime.combine(day, point)
        key = f"{day}:{phase.value}:{point}"
        assert store.begin_event(account.id, key, now, phase.value)
        rt._run_event(key, now, phase)

    run(time(9, 15), Phase.SESSION_START)
    yield SimpleNamespace(rt=rt, run=run, quotes=quotes, root=root, day=day, account=account,
                          file=root / f"live/decision_{day:%Y%m%d}.json")
    store.close()


def test_committed_decision_and_replay(paper):
    for point in capture.POINTS:
        assert not paper.file.exists()
        paper.run(point)
    data = json.loads(paper.file.read_text())["payload"]
    assert [x[0] for x in data["events"][-1]["calls"][1]["data"]["quotes"]] == [B, A]
    assert data["events"][0]["calls"][0]["data"][0][1]["received_at"] == paper.quotes.ts.isoformat()
    assert paper.file.stat().st_mode & 0o077 == 0
    result = offline.replay(paper.root, paper.day)
    assert result["matched"] and not result["degraded"]
    assert result["selected"] == [A]
    assert result["candidates"] == 2 and result["themes"][0]["code"] == "pcb"
    assert (paper.quotes.n, paper.quotes.redis) == (4, 1)
    assert all(row["status"] == "completed" for row in paper.rt.store.rows(paper.account.id, "events"))
    data["decision"]["selected"] = []
    paper.file.write_text(json.dumps({"payload": data, "sha256": "wrong"}))
    with pytest.raises(ValueError, match="摘要"):
        offline.replay(paper.root, paper.day)


def test_missing_sample_and_fallback_reads(paper):
    paper.quotes.miss = {3, 4}
    paper.quotes.failing = True
    for point in capture.POINTS:
        paper.run(point)
    result = offline.replay(paper.root, paper.day)
    assert result["matched"] and result["degraded"]
    assert result["carried_or_missing_0924"] == {A: "09:22:00", B: "09:22:00"}
    assert result["inputs"][2]["missing"] == [B, A]
    assert result["inputs"][3]["pool_reads"] == 3
    assert (paper.quotes.n, paper.quotes.redis) == (6, 1)


@pytest.mark.parametrize("fault", ["duplicate", "link", "fsync"])
def test_archive_failure_does_not_change_decision(paper, monkeypatch, fault):
    for point in capture.POINTS[:-1]:
        paper.run(point)
    paper.file.parent.mkdir(exist_ok=True)
    other = paper.root / "old"
    other.write_text("old")
    if fault == "duplicate":
        paper.file.write_text("original")
    elif fault == "link":
        paper.file.symlink_to(other)
    else:
        def failed(*args):
            raise OSError("no space")
        monkeypatch.setattr(capture, "_publish", failed)
    paper.run(capture.AUCTION_DECIDE_TIME)
    assert [v["symbol"] for v in paper.rt.strategy._pending_buys] == [A]
    assert paper.rt.store.rows(paper.account.id, "events")[0]["status"] == "completed"
    assert other.read_text() == "old"
    if fault == "duplicate":
        assert paper.file.read_text() == "original"
    elif fault == "link":
        assert paper.file.is_symlink()
    else:
        assert not paper.file.exists()


def test_commit_failure_cannot_publish(paper, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("commit error")
    monkeypatch.setattr(paper.rt.store, "commit_event", fail)
    with pytest.raises(OSError, match="commit error"):
        paper.run(capture.AUCTION_DECIDE_TIME)
    assert not paper.file.exists()


def test_unmanaged_excluded(paper):
    assert capture.recorder_for(paper.account, paper.rt.strategy, SOURCE + " ") is None
    assert capture.recorder_for(paper.account, object(), SOURCE) is None
    paper.rt.strategy._shadow_root = paper.root.parent
    assert capture.recorder_for(paper.account, paper.rt.strategy, SOURCE) is None


def test_missing_event_rejected(paper):
    for point in capture.POINTS[1:]:
        paper.run(point)
    with pytest.raises(ValueError, match="缺少已提交"):
        offline.replay(paper.root, paper.day)


def test_fsync_failure_leaves_no_target(paper, monkeypatch):
    paper.file.parent.mkdir(exist_ok=True)

    def fail(fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(capture.os, "fsync", fail)
    with pytest.raises(OSError, match="fsync failed"):
        capture._publish(paper.root, paper.day, {"data": 1})
    assert not paper.file.exists() and not list(paper.file.parent.glob(".decision-*"))


@pytest.mark.parametrize("enabled", [True, False])
def test_same_entry_with_or_without_recording(paper, enabled):
    if not enabled:
        paper.rt.market.kpl_recorder = None
    for point in capture.POINTS:
        paper.run(point)
    orders = []
    market = SimpleNamespace(intraday=lambda *args: {A: SimpleNamespace(price=10.4)},
                             suspended_symbols=lambda *args: set(), limit_up_price=lambda *args: {A: 11})
    ctx = SimpleNamespace(now=datetime.combine(paper.day, time(9, 32)), market=market,
                          portfolio=SimpleNamespace(symbols=[], total_value=100000, cash=100000),
                          order=SimpleNamespace(submit=lambda *args: orders.append(args)))
    paper.rt.strategy.on_checkpoint(ctx, ctx.now.time())
    assert [(str(sym), qty) for sym, side, qty, kind in orders] == [(A, 2800)]
    assert paper.file.exists() is enabled


@pytest.mark.parametrize("fault", ["missing", "invalid"])
def test_degraded_cannot_mask_corrupt_theme_call(paper, fault):
    paper.quotes.failing = True
    for point in capture.POINTS:
        paper.run(point)
    doc = json.loads(paper.file.read_text())
    calls = doc["payload"]["events"][-1]["calls"]
    assert calls[1]["kind"] == "themes" and calls[1]["failed"]
    if fault == "missing":
        calls.pop(1)
    else:
        calls[1].update(failed=False, data={"published_at": paper.quotes.ts.isoformat(),
                                             "quotes": [[A, {}]]})
    doc["sha256"] = capture.compute_payload_sha256(doc["payload"])
    paper.file.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="前序请求记录非法"):
        offline.replay(paper.root, paper.day)


def test_other_account_rejected(paper):
    other = SimpleNamespace(id="other", strategy_id=paper.account.strategy_id,
                            version_id=paper.account.version_id)
    assert capture.recorder_for(other, paper.rt.strategy, SOURCE) is None


def test_directory_sync_failure_blocks_replay(paper, monkeypatch):
    import stat

    sync = capture.os.fsync

    def fail(fd):
        if stat.S_ISDIR(capture.os.fstat(fd).st_mode):
            raise OSError("directory fsync")
        sync(fd)

    for point in capture.POINTS[:-1]:
        paper.run(point)
    # 隔离注入，避免影响策略自身 intraday 文件的同步。
    publish = capture._publish

    def inject(*args):
        with monkeypatch.context() as patch:
            patch.setattr(capture.os, "fsync", fail)
            publish(*args)

    monkeypatch.setattr(capture, "_publish", inject)
    paper.run(capture.AUCTION_DECIDE_TIME)
    assert paper.file.stat().st_nlink == 2
    with pytest.raises(ValueError, match="同步未确认"):
        offline.replay(paper.root, paper.day)
    with pytest.raises(FileExistsError):
        publish(paper.root, paper.day, {"data": 2})


def test_directory_replacement_cannot_redirect(paper, monkeypatch):
    live = paper.file.parent
    live.mkdir(exist_ok=True)
    moved = paper.root / "moved"
    outside = paper.root.parent / "outside"
    outside.mkdir()
    original = capture.os.open

    def swap(path, *args, **kwargs):
        if path == "live":
            fd = original(path, *args, **kwargs)
            live.rename(moved)
            live.symlink_to(outside)
            return fd
        return original(path, *args, **kwargs)

    monkeypatch.setattr(capture.os, "open", swap)
    capture._publish(paper.root, paper.day, {"data": 1})
    assert not list(outside.iterdir())
    assert json.loads((moved / paper.file.name).read_text()) == {"data": 1}


def test_missing_theme_data_is_not_a_valid_empty_response(paper, monkeypatch):
    monkeypatch.setattr(paper.quotes, "get_key", lambda key: None)
    for point in capture.POINTS:
        paper.run(point)
    assert offline.replay(paper.root, paper.day)["degraded"]
    doc = json.loads(paper.file.read_text())
    theme = doc["payload"]["events"][-1]["calls"][1]
    assert theme.pop("data") is None
    doc["sha256"] = capture.compute_payload_sha256(doc["payload"])
    paper.file.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="前序请求记录非法"):
        offline.replay(paper.root, paper.day)
