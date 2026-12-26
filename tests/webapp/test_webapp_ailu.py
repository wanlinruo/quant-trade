"""Tests for redesigned AI 涨停 v3 Web API (/api/app/ailu/overview, ledger, tick-trace) & old arena retirement."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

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
    append_premarket_chain(root, session=d1, frozen_at=datetime(2026, 9, 11, 9, 0, 10, tzinfo=BJ_TZ), snapshot_payload=snap)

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

    tr = client.get("/api/app/ailu/tick-trace", params={"day": "2026-09-11", "symbol": "000823.SZ"})
    assert tr.status_code == 200 and tr.json()["found"] is True

    # 3) Settled radar overrides intraday live
    atomic_write_json(root, "radar/radar_20260911.json", {
        "schema_version": 1,
        "session": "2026-09-11",
        "settled_at": "2026-09-11T20:10:02+08:00",
        "frozen_at": snap["frozen_at"],
        "sentiment": snap["sentiment"],
        "top_themes": [{"code": "PCB", "name": "PCB / AI硬件", "score": 10, "yiziban_count": 2, "strong_count": 4, "leader_text": ""}],
        "books": {
            "expanded": {
                "hot_threshold": 1200.0,
                "funnel_steps": [{"id": 1, "step": "① 监控池", "count": 1, "pass_count": 1, "drop_count": 0, "desc": "settled"}],
                "evaluated": [{"symbol": "000823.SZ", "name": "超声电子", "stage_reached": 5, "passed_final": True, "status": "buy", "theme_code": "PCB", "theme_name": "PCB / AI硬件", "open_pct": 3.5, "bid_amt_ratio_pct": 8.0, "rel_slope": 0.2, "rel_tail": 0.05, "hot_num": 4820, "reason": "绿灯买入 #1", "drop_note": "ok"}],
            }
        },
    })
    r3 = client.get("/api/app/ailu/overview")
    assert r3.status_code == 200
    assert r3.json()["stage"] == "settled"
