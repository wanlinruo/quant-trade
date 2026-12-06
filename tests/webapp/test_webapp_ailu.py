"""AI 预测涨停路由与退役回归测试（#785 PR 3）。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.cli import build_app
from qsys.webapp.config import WebConfig
from qsys.webapp.live_kill_status import LiveKillReader


def _client(arena=None) -> TestClient:
    cfg = WebConfig()
    deps = WebappDeps(live_kill=LiveKillReader(None, None), arena=arena)
    return TestClient(create_app(deps, cfg))


def test_legacy_shadow_and_research_routes_return_404():
    c = _client()
    assert c.get("/api/app/ailu/shadow").status_code == 404
    assert c.get("/api/app/ailu/shadow", params={"day": "2026-11-13"}).status_code == 404
    assert c.get("/api/app/ailu/research").status_code == 404
    assert c.get("/api/app/ailu/research", params={"day": "2026-10-30"}).status_code == 404


def test_arena_routes_and_legacy_bookmark_redirect_remain_active():
    c = _client()
    briefing = c.get("/api/app/ailu/arena/briefing")
    assert briefing.status_code == 200
    assert briefing.headers["cache-control"] == "no-store"
    assert briefing.json()["state"] == "unavailable"

    ledger = c.get("/api/app/ailu/arena/error-ledger")
    assert ledger.status_code == 200
    assert ledger.headers["cache-control"] == "no-store"
    assert ledger.json()["state"] == "unavailable"

    redir = c.get("/market/limit-up-shadow", follow_redirects=False)
    assert redir.status_code == 308
    assert redir.headers["location"] == "/app/ailu"


def test_build_app_accepts_deprecated_shadow_and_research_paths(tmp_path):
    app = build_app(
        warehouse_root=tmp_path / "wh",
        config=WebConfig(),
        config_path=None,
        runs_dir=tmp_path / "runs",
        workspace_dir=tmp_path / "ws",
        service_runs_dir=tmp_path / "service-runs",
        limit_up_shadow_state_path=tmp_path / "nonexistent-shadow.sqlite3",
        limit_up_research_run_path=tmp_path / "nonexistent-research",
        alert_roots=(),
        alert_acks=None,
    )
    c = TestClient(app)
    assert c.get("/api/app/ailu/shadow").status_code == 404
    assert c.get("/api/app/ailu/research").status_code == 404
    assert c.get("/api/app/ailu/arena/briefing").status_code == 200
