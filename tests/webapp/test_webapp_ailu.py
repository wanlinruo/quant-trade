"""Tests for redesigned AI 涨停 v3 Web API (/api/app/ailu/overview, ledger, tick-trace) & old arena retirement."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ, append_premarket_chain, atomic_write_json
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.live_kill_status import LiveKillReader


def _make_client(shadow_root: Path | None) -> TestClient:
    app = create_app(WebappDeps(live_kill=LiveKillReader(None, None), kpl_shadow_root=shadow_root))
    return TestClient(app)


def test_old_arena_routes_are_removed_and_uninitialized_returns_200():
    client = _make_client(None)
    assert client.get("/api/app/ailu/arena/briefing").status_code == 404
    assert client.get("/api/app/ailu/arena/error-ledger").status_code == 404

    ov = client.get("/api/app/ailu/overview")
    assert ov.status_code == 200
    body = ov.json()
    assert body["stage"] == "uninitialized"
    assert body["book"] == "expanded"

    lg = client.get("/api/app/ailu/ledger")
    assert lg.status_code == 200
    assert lg.json()["trades"] == []


def test_premarket_intraday_and_settled_stages_priority_and_tick_trace(tmp_path: Path):
    root = tmp_path / "shadow"
    d1 = date(2026, 9, 11)
    snap = {
        "schema_version": 1,
        "session": "2026-09-11",
        "prev_day": "2026-09-10",
        "frozen_at": "2026-09-11T09:00:10+08:00",
        "sentiment": {"regime": "strong", "max_exposure": 0.9, "max_slots": 3, "per_slot_budget": 0.3, "n_zt": 60, "n_zb": 12, "n_dt": 3, "zb_rate": 0.1667},
        "hot_p80_threshold": 1200.0,
        "pools": {"expanded": ["000823.SZ"], "zt_only": ["000823.SZ"]},
        "t1_hot": {"000823.SZ": 4820},
        "t1_themes_all": {"000823.SZ": [["PCB", "PCB / AI硬件"]]},
        "prev_close": {"000823.SZ": 10.0},
        "prev_amount": {"000823.SZ": 300_000_000.0},
    }
    atomic_write_json(root, "snapshots/premarket_20260911.json", snap)
    entry = append_premarket_chain(root, session=d1, frozen_at=datetime(2026, 9, 11, 9, 0, 10, tzinfo=BJ_TZ), snapshot_payload=snap)

    client = _make_client(root)

    # 1) Premarket ready
    r1 = client.get("/api/app/ailu/overview")
    assert r1.status_code == 200
    assert r1.json()["stage"] == "premarket_ready"
    assert r1.json()["chain_verified"] is True

    # 2) Intraday live overrides premarket
    atomic_write_json(root, "live/intraday_20260911.json", {
        "schema_version": 1,
        "session": "2026-09-11",
        "updated_at": "2026-09-11T09:25:16+08:00",
        "book": "expanded",
        "stage": "intraday_live",
        "theme_source": "full_market_quote_latest",
        "degraded": False,
        "sentiment": snap["sentiment"],
        "hot_threshold": 1200.0,
        "top_themes": [{"code": "PCB", "name": "PCB / AI硬件", "score": 10, "yiziban_count": 2, "strong_count": 4, "leader_text": "先锋：沪电股份(一字)"}],
        "funnel_steps": [{"id": 1, "step": "① 监控池", "count": 1, "pass_count": 1, "drop_count": 0, "desc": "test"}],
        "evaluated": [{"symbol": "000823.SZ", "name": "超声电子", "stage_reached": 5, "passed_final": True, "status": "buy", "theme_code": "PCB", "theme_name": "PCB / AI硬件", "open_pct": 3.5, "bid_amt_ratio_pct": 8.0, "rel_slope": 0.2, "rel_tail": 0.05, "hot_num": 4820, "reason": "绿灯买入 #1", "drop_note": "ok"}],
        "selected": [],
        "waitlist": [],
        "traces": {"000823.SZ": [{"t": "09:20:15", "price": 10.2, "vol": 5000}]},
    })
    r2 = client.get("/api/app/ailu/overview")
    assert r2.status_code == 200
    assert r2.json()["stage"] == "intraday_live"
    assert len(r2.json()["current_signals"]) == 1

    tr = client.get("/api/app/ailu/tick-trace", params={"day": "2026-09-11", "symbol": "000823.SZ", "book": "expanded"})
    assert tr.status_code == 200 and tr.json()["found"] is True

    # 3) Settled radar overrides intraday live
    final = {"total_equity": 100000, "settled_days": 1, "closed_trades": 0}
    atomic_write_json(root, "radar/radar_20260911.json", {
        "chain_hash": entry["chain_hash"],
        "schema_version": 1,
        "session": "2026-09-11",
        "settled_at": "2026-09-11T20:10:02+08:00",
        "frozen_at": snap["frozen_at"],
        "sentiment": snap["sentiment"],
        "top_themes": [{"code": "PCB", "name": "PCB / AI硬件", "score": 10, "yiziban_count": 2, "strong_count": 4, "leader_text": ""}],
        "books": {
            "expanded": {
                "book": "expanded", **final,
                "hot_threshold": 1200.0,
                "funnel_steps": [{"id": 1, "step": "① 监控池", "count": 1, "pass_count": 1, "drop_count": 0, "desc": "settled"}],
                "evaluated": [{"symbol": "000823.SZ", "name": "超声电子", "stage_reached": 5, "passed_final": True, "status": "buy", "theme_code": "PCB", "theme_name": "PCB / AI硬件", "open_pct": 3.5, "bid_amt_ratio_pct": 8.0, "rel_slope": 0.2, "rel_tail": 0.05, "hot_num": 4820, "reason": "绿灯买入 #1", "drop_note": "ok"}],
            }
        },
    })
    atomic_write_json(root, "state/book_state_20260911.json", {
        "session": str(d1), "books": {"expanded": final},
    })
    r3 = client.get("/api/app/ailu/overview")
    assert r3.status_code == 200
    assert r3.json()["stage"] == "settled"


def _two_books(root: Path):
    day = date(2026, 12, 30)
    frozen = datetime(2026, 12, 30, 9, tzinfo=BJ_TZ)
    pools = {"expanded": ["A", "B", "C"], "zt_only": ["A", "B"]}
    snap = {"schema_version": 1, "session": str(day), "frozen_at": frozen.isoformat(), "pools": pools}
    atomic_write_json(root, "snapshots/premarket_20261230.json", snap)
    entry = append_premarket_chain(root, session=day, frozen_at=frozen, snapshot_payload=snap)
    books = {
        book: {"book": book, "evaluated": [{"symbol": s, "theme_code": "T", "status": "buy" if s == symbols[-1] else "drop",
                                       "stage_reached": 5 if s == symbols[-1] else 1} for s in symbols],
               "selected": [{"symbol": symbols[-1]}], "total_equity": 100, "settled_days": 1, "closed_trades": 0}
        for book, symbols in pools.items()
    }
    live = {"schema_version": 1, "session": str(day), "stage": "intraday_live", **deepcopy(books["expanded"]),
            "traces": {"A": [{"t": "09:22", "price": 10}]}}
    atomic_write_json(root, "live/intraday_20261230.json", live)
    radar = {"schema_version": 1, "session": str(day), "books": books, "chain_hash": entry["chain_hash"],
             "live_reconcile": {"live_selected": ["C"], "settled_selected": ["C"], "matched": True}}
    return _make_client(root), live, radar


def test_original_pool_has_no_expanded_intraday_signals_or_trace(tmp_path):
    client, live, _ = _two_books(tmp_path)
    ov = client.get("/api/app/ailu/overview?book=zt_only").json()
    assert ov["stage"] == "premarket_ready" and ov["degraded"]
    assert ov["schema_version"] == 2
    assert "仅盘前" in ov["message"]
    assert [x["symbol"] for x in ov["all_pool"]] == ["A", "B"]
    assert not ov["current_signals"] and not ov["top_themes"]
    assert [s["count"] for s in ov["funnel_steps"]] == [2]
    request = "/api/app/ailu/tick-trace?day=2026-12-30&symbol=A"
    legacy = client.get(request)
    assert legacy.status_code == 200
    assert legacy.json()["book"] is None and not legacy.json()["found"]
    assert not legacy.json()["points"] and not legacy.json()["brothers"]
    trace = request + "&book=expanded"
    assert client.get(trace).json()["found"]
    missing = client.get(request + "&book=zt_only").json()
    assert not missing["found"] and not missing["brothers"]
    for patch in ({"book": None}, {"session": "2026-12-29"}, {"schema_version": 2},
                  {"book": "zt_only"}, {"evaluated": [{"symbol": "C"}]}):
        atomic_write_json(tmp_path, "live/intraday_20261230.json", live | patch)
        assert client.get("/api/app/ailu/overview").json()["stage"] != "intraday_live"
        assert not client.get(trace).json()["found"]


def test_settled_reconciliation_and_brothers_are_scoped_to_the_actual_book(tmp_path):
    client, _, radar = _two_books(tmp_path)
    atomic_write_json(tmp_path, "radar/radar_20261230.json", radar)
    assert client.get("/api/app/ailu/overview?book=zt_only").json()["stage"] != "settled"
    state = {"total_equity": 100, "settled_days": 1, "closed_trades": 0}
    atomic_write_json(tmp_path, "state/book_state_20261230.json",
                      {"session": radar["session"], "books": dict.fromkeys(radar["books"], state)})
    atomic_write_json(tmp_path, "traces/tick_trace_20261230.json",
                      {"session": radar["session"], "traces": {"A": [{"t": "09:24", "price": 11}]}})
    assert client.get("/api/app/ailu/overview").json()["live_reconcile"]["matched"]
    original = client.get("/api/app/ailu/overview?book=zt_only").json()
    assert original["stage"] == "settled" and original["live_reconcile"] is None
    assert {x["symbol"] for x in original["all_pool"]} == {"A", "B"}
    trace = "/api/app/ailu/tick-trace?day=2026-12-30&book=zt_only&symbol="
    result = client.get(trace + "A").json()
    assert result["schema_version"] == 2 and result["book"] == "zt_only"
    assert result["points"][0]["price"] == 11
    assert len(result["brothers"]) == 1 and result["brothers"][0].startswith("B ")
    assert not client.get(trace + "C").json()["found"]
    radar["live_reconcile"]["settled_selected"] = ["B"]
    atomic_write_json(tmp_path, "radar/radar_20261230.json", radar)
    assert client.get("/api/app/ailu/overview").json()["live_reconcile"] is None
    del radar["books"]["zt_only"]
    atomic_write_json(tmp_path, "radar/radar_20261230.json", radar)
    assert client.get("/api/app/ailu/overview?book=zt_only").json()["stage"] != "settled"


def test_missing_or_changed_snapshot_cannot_supply_a_book(tmp_path):
    client, _, _ = _two_books(tmp_path)
    missing = client.get("/api/app/ailu/overview?day=2026-12-29").json()
    assert missing["stage"] == "degraded" and not missing["chain_verified"]
    assert missing["available_days"] == ["2026-12-30"]
    atomic_write_json(tmp_path, "snapshots/premarket_20261230.json",
                      {"schema_version": 1, "session": "2026-12-30", "pools": {"expanded": ["A", "B", "C"]}})
    ov = client.get("/api/app/ailu/overview").json()
    assert not ov["chain_verified"] and not ov["all_pool"]
    assert not client.get("/api/app/ailu/tick-trace?day=2026-12-30&symbol=A").json()["found"]
    assert not client.get("/api/app/ailu/tick-trace?day=2026-12-30&symbol=A&book=expanded").json()["found"]


def test_incomplete_radar_cannot_claim_settlement_even_with_a_state_file(tmp_path):
    client, _, radar = _two_books(tmp_path)
    state = {"total_equity": 100, "settled_days": 1, "closed_trades": 0}
    atomic_write_json(tmp_path, "state/book_state_20261230.json",
                      {"session": radar["session"], "books": {"expanded": state}})
    for patch in ({"chain_hash": "stale"}, {"session": "2026-12-29"},
                  {"books": {"expanded": radar["books"]["zt_only"]}}):
        atomic_write_json(tmp_path, "radar/radar_20261230.json", radar | patch)
        assert client.get("/api/app/ailu/overview").json()["stage"] != "settled"
    del radar["chain_hash"]
    del radar["books"]["expanded"]["book"]
    atomic_write_json(tmp_path, "radar/radar_20261230.json", radar)
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "premarket_ready" and ov["degraded"] and ov["live_reconcile"] is None


def test_unusable_live_evidence_does_not_invalidate_verified_radar(tmp_path):
    client, live, radar = _two_books(tmp_path)
    live["evaluated"][0].update(status="buy", stage_reached=4)
    atomic_write_json(tmp_path, "live/intraday_20261230.json", live)
    pending = client.get("/api/app/ailu/overview").json()
    assert pending["stage"] == "premarket_ready" and not pending["current_signals"]
    state = {"total_equity": 100, "settled_days": 1, "closed_trades": 0}
    atomic_write_json(tmp_path, "state/book_state_20261230.json",
                      {"session": radar["session"], "books": {"expanded": state}})
    atomic_write_json(tmp_path, "radar/radar_20261230.json", radar)
    assert client.get("/api/app/ailu/overview").json()["live_reconcile"] is None
    live["evaluated"][0].update(status="drop", stage_reached=1)
    live["evaluated"][-1]["status"] = "drop"
    atomic_write_json(tmp_path, "live/intraday_20261230.json", live)
    assert client.get("/api/app/ailu/overview").json()["live_reconcile"] is None
    (tmp_path / "live/intraday_20261230.json").write_text("{", encoding="utf-8")
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "settled" and ov["live_reconcile"] is None
    assert [item["symbol"] for item in ov["current_signals"]] == ["C"]


def _write_settlement(root, radar, **state_patch):
    state = {"total_equity": 100, "settled_days": 1, "closed_trades": 0, **state_patch}
    atomic_write_json(root, "radar/radar_20261230.json", radar)
    atomic_write_json(root, "state/book_state_20261230.json",
                      {"session": radar["session"], "books": {"expanded": state}})
    atomic_write_json(root, "traces/tick_trace_20261230.json",
                      {"session": radar["session"], "traces": {"A": [{"t": "09:24", "price": 11}]}})


_TRACE = "/api/app/ailu/tick-trace?day=2026-12-30&book=expanded&symbol=A"


@pytest.mark.parametrize("invalid", [
    {"stage_reached": 5}, {"stage_reached": 5, "status": "drop"},
    {"stage_reached": 4, "status": "drop"}, {"stage_reached": 3, "status": "wait"},
    {"stage_reached": True, "status": "drop"}, {"stage_reached": 5.0, "status": "buy"},
    {"stage_reached": 5, "status": "buy", "passed_final": False},
    {"stage_reached": 1, "status": "drop", "passed_final": 0},
])
def test_invalid_evaluation_cannot_certify_a_stage_or_trace(tmp_path, invalid):
    client, live, radar = _two_books(tmp_path)
    for data in (live, radar["books"]["expanded"]):
        data["evaluated"][-1] = {"symbol": "C", **invalid}
        data["selected"] = []
    radar["live_reconcile"].update(live_selected=[], settled_selected=[])
    atomic_write_json(tmp_path, "live/intraday_20261230.json", live)
    assert client.get("/api/app/ailu/overview").json()["stage"] == "premarket_ready"
    assert not client.get(_TRACE).json()["found"]
    _write_settlement(tmp_path, radar)
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "premarket_ready" and ov["live_reconcile"] is None
    assert not client.get(_TRACE).json()["found"]


@pytest.mark.parametrize("version", [True, 1.0])
def test_schema_version_requires_an_integer_even_with_a_valid_chain(tmp_path, version):
    client, live, radar = _two_books(tmp_path)
    atomic_write_json(tmp_path, "live/intraday_20261230.json", live | {"schema_version": version})
    assert client.get("/api/app/ailu/overview").json()["stage"] == "premarket_ready"
    _write_settlement(tmp_path, radar | {"schema_version": version})
    assert client.get("/api/app/ailu/overview").json()["stage"] != "settled"

    root = tmp_path / "new"
    frozen = datetime(2026, 12, 30, 9, tzinfo=BJ_TZ)
    snap = {"session": live["session"], "schema_version": version, "pools": {"expanded": ["A", "B", "C"]}}
    atomic_write_json(root, "snapshots/premarket_20261230.json", snap)
    append_premarket_chain(root, session=frozen.date(), frozen_at=frozen, snapshot_payload=snap)
    atomic_write_json(root, "live/intraday_20261230.json", live)
    ov = _make_client(root).get("/api/app/ailu/overview").json()
    assert ov["stage"] == "degraded" and not ov["chain_verified"]


@pytest.mark.parametrize("field,radar_value,state_value", [
    ("settled_days", 0, 0), ("settled_days", True, 1), ("settled_days", 1, True),
    ("closed_trades", -1, -1), ("closed_trades", 0, 0.0), ("closed_trades", False, 0),
    ("total_equity", "invalid", "invalid"), ("total_equity", -1, -1),
    ("total_equity", float("inf"), float("inf")), ("total_equity", 1, True),
    ("settled_days", 1, 2), ("closed_trades", 1, 0), ("total_equity", 100, 99.99),
])
def test_invalid_settlement_values_cannot_be_confirmed_by_equality(tmp_path, field, radar_value, state_value):
    client, _, radar = _two_books(tmp_path)
    radar["books"]["expanded"][field] = radar_value
    _write_settlement(tmp_path, radar, **{field: state_value})
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "premarket_ready" and ov["degraded"] and ov["live_reconcile"] is None
    assert not client.get(_TRACE).json()["found"]


@pytest.mark.parametrize("patch", [
    {"status": "wait"}, {"stage_reached": 4}, {"stage_reached": 5.0},
    {"passed_final": False}, {"passed_final": 1},
])
def test_contradictory_selected_metadata_only_invalidates_reconciliation(tmp_path, patch):
    client, live, radar = _two_books(tmp_path)
    for side in ("live", "settled"):
        before, after = deepcopy(live), deepcopy(radar)
        data = before if side == "live" else after["books"]["expanded"]
        data["selected"][0].update(patch)
        atomic_write_json(tmp_path, "live/intraday_20261230.json", before)
        _write_settlement(tmp_path, after)
        ov = client.get("/api/app/ailu/overview").json()
        assert ov["stage"] == "settled" and ov["live_reconcile"] is None
        assert client.get(_TRACE).json()["found"]


@pytest.mark.parametrize("patch", [{"live_theme_source": {}}, {"unexpected": True}])
def test_bad_reconciliation_metadata_preserves_settlement(tmp_path, patch):
    client, _, radar = _two_books(tmp_path)
    radar["live_reconcile"].update(patch)
    _write_settlement(tmp_path, radar)
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "settled" and ov["live_reconcile"] is None
    assert [item["symbol"] for item in ov["current_signals"]] == ["C"]


def test_confirmed_empty_selection_is_distinct_from_missing_evidence(tmp_path):
    client, live, radar = _two_books(tmp_path)
    for data in (live, radar["books"]["expanded"]):
        data["evaluated"][-1].update(stage_reached=4, status="wait", passed_final=False)
        data["selected"] = []
    radar["live_reconcile"].update(live_selected=[], settled_selected=[])
    atomic_write_json(tmp_path, "live/intraday_20261230.json", live)
    _write_settlement(tmp_path, radar)
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "settled" and ov["live_reconcile"]["matched"] is True
    assert [item["status"] for item in ov["current_signals"]] == ["wait"]

    del live["selected"]
    atomic_write_json(tmp_path, "live/intraday_20261230.json", live)
    ov = client.get("/api/app/ailu/overview").json()
    assert ov["stage"] == "settled" and ov["live_reconcile"] is None


def test_verified_fifth_stage_and_real_reconciliation_mismatch(tmp_path):
    client, _, radar = _two_books(tmp_path)
    before = client.get("/api/app/ailu/overview").json()
    assert before["stage"] == "intraday_live"
    assert [(x["symbol"], x["passed_final"]) for x in before["current_signals"]] == [("C", True)]

    book = radar["books"]["expanded"]
    book["evaluated"][1].update(stage_reached=5, status="buy")
    book["evaluated"][2].update(stage_reached=4, status="wait")
    book["selected"] = [{"symbol": "B"}]
    radar["live_reconcile"].update(settled_selected=["B"], matched=False)
    _write_settlement(tmp_path, radar)
    after = client.get("/api/app/ailu/overview").json()
    assert after["stage"] == "settled" and after["live_reconcile"]["matched"] is False
    assert [(x["symbol"], x["passed_final"]) for x in after["current_signals"]] == [("B", True), ("C", False)]
