"""由旧策略和 Recorder 生成合成原件，验证离线历史入口。"""
import hashlib
import json
import os
from dataclasses import replace
from datetime import date, datetime, time
from types import SimpleNamespace

import pytest

from qsys.live.messages import MarketQuote, QuoteSnapshot
from qsys.paper import kpl_decision as capture
from qsys.paper.runtime import RealtimeBoundMarket, RealtimeMarketFeed
from qsys.research.kpl_auction_shadow import decision_history as history
from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ, append_premarket_chain, atomic_write_json, compute_payload_sha256,
)
from qsys.strategy import kpl_auction_resonance as original

DAY = date(2027, 1, 4)
A, B, C = "000001.SZ", "600001.SH", "600002.SH"
HALT, MISSING = "920001.BJ", "920002.BJ"
POOL = [C, A, B]
FILES = ("premarket_chain.jsonl", "snapshots/premarket_20270104.json",
         "live/decision_20270104.json", "live/intraday_20270104.json")


def pinned(root):
    ref = history.Reference(DAY, frozenset([*POOL, HALT, MISSING]), frozenset([HALT]))
    return history.Archive(root, DAY, *(hashlib.sha256((root / f).read_bytes()).hexdigest() for f in FILES), ref)


@pytest.fixture
def record(tmp_path, monkeypatch):
    def make(case="selected"):
        root = tmp_path.resolve() / "archive"
        frozen = datetime.combine(DAY, time(9), BJ_TZ)
        snap = dict(session=str(DAY), frozen_at=frozen.isoformat(), pools={"expanded": POOL},
                    prev_close=dict.fromkeys(POOL, 10), prev_amount=dict.fromkeys(POOL, 300_000_000),
                    t1_hot=dict.fromkeys(POOL, 0 if case == "empty" else 4000),
                    t1_themes_all={s: [["theme", "测试"]] for s in POOL}, hot_p80_threshold=1000,
                    sentiment=dict(regime="frozen" if case == "gated" else "strong",
                                   max_exposure=.9, max_slots=1, per_slot_budget=.3,
                                   n_zt=60, n_zb=12, n_dt=3, zb_rate=.1667))
        if case in ("pool_close", "theme_close"):
            del snap["prev_close"][A]
        atomic_write_json(root, FILES[1], snap)
        append_premarket_chain(root, session=DAY, frozen_at=frozen, snapshot_payload=snap)
        ctx = SimpleNamespace(now=frozen.replace(tzinfo=None), state={})
        clock = SimpleNamespace(now=lambda zone: ctx.now.replace(tzinfo=zone))
        monkeypatch.setattr(capture, "datetime", clock)
        monkeypatch.setattr(original, "datetime", clock)
        rows = {}

        def request(symbols):
            if case == "carry" and ctx.now.time() == time(9, 24):
                return {}
            values = {s: rows[s] for s in symbols}
            if case == "pool_close" and ctx.now.time() == time(9, 25, 15):
                values[A] = rows[A].model_copy(update={"prev_close": 10.9})
            return values

        def get_key(key):
            if case == "degraded":
                raise OSError("offline")
            frame = dict(rows)
            if case == "theme_close":
                frame[A] = rows[A].model_copy(update={"prev_close": 10.9})
            return QuoteSnapshot(request_id="test", published_at=ctx.now, quotes=frame).model_dump_json()

        quotes = SimpleNamespace(_s=SimpleNamespace(quote_latest="test"),
                                 _t=SimpleNamespace(get_key=get_key), request=request)
        feed = RealtimeMarketFeed(None, quotes)
        recorder = feed.kpl_recorder = capture.Recorder(root)
        limits = {A: 11., B: 11., C: 11.}
        if case == "limit":
            del limits[B]
            limits[C] = None
        market = SimpleNamespace(limit_up_price=lambda symbols, day: limits)
        strategy = original.KplAuctionResonanceStrategy(
            shadow_root=root,
            quote_latest_reader=original._build_default_quote_latest_reader(SimpleNamespace(market=feed)))
        strategy.on_session_start(ctx)
        for point in capture.POINTS:
            ctx.now = datetime.combine(DAY, point)
            rows = {s: MarketQuote(symbol=s, at=ctx.now, received_at=ctx.now, price=10.35, open=10.35,
                                   high=10.35, low=10.35, prev_close=10, amount=24_000_000,
                                   volume=2_400_000, bid1=bid, bid1_volume=5000)
                    for s, bid in [(A, 10.2), (B, 10.1), (C, 10.25)]}
            ctx.market = RealtimeBoundMarket(feed, market, ctx.now)
            recorder.start(ctx.now)
            strategy.on_checkpoint(ctx, point)
            recorder.committed(f"{DAY}:checkpoint:{point}", strategy)
        return pinned(root)
    return make


def change(archive, update):
    path = archive.root / FILES[2]
    payload = json.loads(path.read_text())["payload"]
    update(payload)
    path.write_text(json.dumps(dict(payload=payload, sha256=compute_payload_sha256(payload))))
    return pinned(archive.root)


@pytest.mark.parametrize("outcome", ["selected", "empty", "gated"])
def test_historical_only(record, outcome):
    archive = record(outcome)
    result = history.audit_history(archive)
    assert result["historical_outcome"] == outcome
    assert result["historical_selected"] == ([B] if outcome == "selected" else [])
    assert result["historical_waitlist"] == ([A, C] if outcome == "selected" else [])
    assert result["official"] is False and result["freshness"] == "unproven"
    assert not {"received_at", "available_at", "receipts"} & result.keys()
    assert result["coverage"] == dict(status="retrospective", expected=5, halted=[HALT],
                                      missing=[MISSING], extra=[], pool_halted=[], pool_outside=[])
    assert len(result["requests"]) == 6
    assert result["requests"][2]["quotes"][B]["flags"] == []
    assert pinned(archive.root) == archive


def test_reference_is_independent(record):
    archive = record()
    assert history.audit_history(replace(archive, reference=None))["coverage"]["status"] == "missing_reference"
    ref = replace(archive.reference, universe=frozenset([A, B, HALT]), halted=frozenset([B]))
    c = history.audit_history(replace(archive, reference=ref))["coverage"]
    assert c["extra"] == c["pool_outside"] == [C] and c["pool_halted"] == [B]
    for bad in (replace(ref, session=date(2027, 1, 5)), replace(ref, halted=frozenset([C])),
                replace(ref, universe=frozenset([A, B])), replace(ref, universe=ref.universe | {"900001.SH"})):
        with pytest.raises(ValueError, match="基准"):
            history.audit_history(replace(archive, reference=bad))


@pytest.mark.parametrize("case", ["carry", "degraded", "limit"])
def test_missing_is_not_empty(record, case):
    result = history.audit_history(record(case))
    calls = result["requests"]
    if case == "carry":
        assert result["carried_or_missing_0924"] == dict.fromkeys(POOL, "09:22:00")
        assert calls[2]["missing"] == sorted(POOL)
    elif case == "degraded":
        assert result["degraded"] and calls[-2]["missing_frame"] and calls[-2]["failed"]
        assert result["coverage"]["missing"] == sorted([*POOL, MISSING])
    else:
        assert calls[-1]["missing"] == [B] and calls[-1]["default_limit_risk"] == [B, C]
    assert not result["official"]


@pytest.mark.parametrize("field, value, flag", [
    ("received_at", None, "missing_gateway_time"),
    ("received_at", "2027-01-04T09:19:59", "gateway_outside_window"),
    ("at", "2027-01-03T15:00:00", "other_day"),
    ("at", "2027-01-04T09:19:59", "before_interval"),
    ("at", "2027-01-04T09:20:16", "future_source"),
    ("at", "2027-01-04T09:20:16", "source_after_gateway"),
])
def test_source_times(record, field, value, flag):
    archive = change(record(), lambda p: p["events"][0]["calls"][0]["data"][0][1].update({field: value}))
    result = history.audit_history(archive)
    assert flag in result["requests"][0]["quotes"][C]["flags"]
    assert result["freshness"] == "unproven"


def test_frame_is_not_per_symbol_receipt(record):
    def modify(p):
        frame = p["events"][-1]["calls"][1]["data"]
        frame["published_at"] = "2027-01-04T09:25:20"
        frame["quotes"][0][1].update(received_at=None, at="2027-01-04T09:24:59")
    result = history.audit_history(change(record(), modify))
    frame = result["requests"][-2]
    assert frame["frame_age_seconds"] == -5 and frame["outside_window"]
    assert frame["quotes"][A]["flags"] == ["before_interval", "missing_gateway_time"]


@pytest.mark.parametrize("fault", ["account", "session", "chain", "event", "reverse", "early", "copy",
                                   "wrong_day", "updated", "duplicate", "snapshot", "schema", "waitlist"])
def test_resigned_inconsistency(record, fault):
    archive = record()

    def modify(p):
        first = p["events"][0]
        if fault == "account":
            p["account_digest"] = "wrong"
        elif fault == "session":
            p["session"] = "2027-01-05"
        elif fault == "chain":
            p["chain_hash"] = "wrong"
        elif fault == "event":
            first["event_key"] = "other"
        elif fault == "reverse":
            first["calls"][0]["returned"] = "2027-01-04T09:22:01+08:00"
        elif fault == "early":
            first["calls"][0]["started"] = "2027-01-04T09:20:14+08:00"
        elif fault == "copy":
            (archive.root / FILES[3]).write_text("{}")
        elif fault == "wrong_day":
            p["events"][-1]["calls"][-1]["day"] = "2027-01-03"
        elif fault == "duplicate":
            first["calls"][0]["data"].append(first["calls"][0]["data"][0])
        elif fault == "snapshot":
            (archive.root / FILES[1]).write_text("{}")
        elif fault == "schema":
            p["schema"] = True
        else:
            if fault == "updated":
                p["decision"]["updated_at"] = "2027-01-04T09:24:00+08:00"
            else:
                p["decision"]["waitlist"].reverse()
            (archive.root / FILES[3]).write_text(json.dumps(p["decision"]))

    with pytest.raises(ValueError):
        history.audit_history(change(archive, modify))


@pytest.mark.parametrize("fault", ["root", "parent", "file", "pending", "hardlink", "empty", "mode",
                                   "writable", "fifo", "external", "json", "broken_chain"])
def test_unsafe_archive(record, fault):
    archive = record()
    root = archive.root
    raw = root / FILES[2]
    if fault == "root":
        alias = root.parent / "alias"
        alias.symlink_to(root)
        archive = replace(archive, root=alias)
    elif fault in ("parent", "file"):
        old = raw.parent if fault == "parent" else raw
        old.rename(root / "moved")
        old.symlink_to(root / "moved")
    elif fault == "pending":
        (raw.parent / ".decision-20270104.pending").symlink_to("missing")
    elif fault == "hardlink":
        os.link(raw, root / "other")
    elif fault == "empty":
        raw.write_bytes(b"")
    elif fault == "mode":
        raw.chmod(0o644)
    elif fault == "writable":
        root.chmod(0o777)
    elif fault == "fifo":
        raw.unlink()
        os.mkfifo(raw)
    elif fault == "external":
        archive = replace(archive, decision_sha256="0" * 64)
    elif fault == "json":
        raw.write_text('{"payload": {}, "payload": {}}')
        archive = pinned(root)
    else:
        chain = root / FILES[0]
        chain.write_text(chain.read_text() * 2)
        archive = pinned(root)
    with pytest.raises(ValueError):
        history.audit_history(archive)


@pytest.mark.parametrize("fault", ["replace", "pending", "directory"])
def test_change_during_replay(record, monkeypatch, fault):
    archive = record()
    original_replay = history.replay_record

    def replay(*args):
        result = original_replay(*args)
        live = archive.root / "live"
        if fault == "replace":
            raw = archive.root / FILES[2]
            tmp = live / "replacement"
            tmp.write_bytes(raw.read_bytes())
            tmp.chmod(0o600)
            tmp.replace(raw)
        elif fault == "pending":
            (live / ".decision-20270104.pending").touch()
        else:
            live.rename(archive.root / "moved")
            live.symlink_to(archive.root / "moved")
        return result

    monkeypatch.setattr(history, "replay_record", replay)
    with pytest.raises(ValueError):
        history.audit_history(archive)


def test_same_value_different_decision_type(record):
    archive = record()

    def modify(p):
        p["decision"]["degraded"] = 0
        (archive.root / FILES[3]).write_text(json.dumps(p["decision"]))

    with pytest.raises(ValueError, match="重放字段类型"):
        history.audit_history(change(archive, modify))


@pytest.mark.parametrize("case", ["pool_close", "theme_close"])
def test_default_limit_uses_distinct_closes(record, case):
    result = history.audit_history(record(case))
    assert result["missing_previous"] == [A]
    assert result["requests"][-1]["default_limit_risk"] == [A]


def test_price_fallback_does_not_hide_missing_open(record):
    def modify(p):
        p["events"][-1]["calls"][0]["data"][0][1].update(open=0)
    result = history.audit_history(change(record(), modify))
    assert "missing_open" in result["requests"][3]["quotes"][C]["flags"]
    assert result["historical_waitlist"] == [A, C]


def test_frame_clock_precedes_fetch(record):
    def modify(p):
        p["events"][-1]["calls"][1]["data"]["published_at"] = "2027-01-04T09:25:04"
    frame = history.audit_history(change(record(), modify))["requests"][-2]
    assert not frame["outside_window"] and frame["frame_age_seconds"] == 11
    assert frame["quotes"][B]["flags"] == ["source_after_frame_mark", "gateway_after_frame_mark"]
