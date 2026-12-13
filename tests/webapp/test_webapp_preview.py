from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

from qsys.webapp.preview import PREVIEW_MODE, create_readonly_preview_app


class FakeSession:
    trust_env = True

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs):
        self.calls.append((method, url, kwargs))
        response = requests.Response()
        response.status_code = 200
        response.headers = {"Content-Type": "application/json", "Set-Cookie": "forbidden=1"}
        response._content = b'{"schema_version":1}'  # noqa: SLF001 - requests 测试替身
        response._content_consumed = True  # noqa: SLF001
        return response


def _spa(tmp_path: Path, sha: str = "a" * 40) -> Path:
    root = tmp_path / sha / "spa_dist"
    root.mkdir(parents=True)
    index = b"<html>candidate</html>"
    (root / "index.html").write_bytes(index)
    digest = hashlib.sha256(index).hexdigest()
    (root / "build-info.json").write_text(json.dumps({
        "schema_version": 1,
        "files": {"index.html": digest},
        "index_sha256": digest,
    }), encoding="utf-8")
    return root


def test_preview_serves_candidate_spa_and_reports_mode(tmp_path: Path) -> None:
    app = create_readonly_preview_app(_spa(tmp_path), "http://127.0.0.1:8420", session=FakeSession())
    client = TestClient(app)

    assert client.get("/app/today").text == "<html>candidate</html>"
    health = client.get("/healthz").json()
    assert health == {"status": "ok", "mode": PREVIEW_MODE, "candidate_sha": "a" * 40}


def test_preview_forwards_only_read_api_requests(tmp_path: Path) -> None:
    session = FakeSession()
    client = TestClient(create_readonly_preview_app(
        _spa(tmp_path), "http://127.0.0.1:8420", session=session,
    ))

    response = client.get("/api/app/today?day=2026-11-24", headers={"Accept": "application/json"})
    assert response.status_code == 200 and response.json() == {"schema_version": 1}
    assert response.headers["x-qsys-preview-mode"] == PREVIEW_MODE
    assert "set-cookie" not in response.headers
    assert session.calls == [("GET", "http://127.0.0.1:8420/api/app/today?day=2026-11-24", {
        "headers": {"accept": "application/json", "accept-encoding": "identity"},
        "timeout": (2, 30),
        "stream": True,
        "allow_redirects": False,
    })]
    assert session.trust_env is False

    blocked = client.post("/api/app/backtests", json={"strategy_id": "x"})
    assert blocked.status_code == 405
    assert blocked.json()["error"]["code"] == "preview_read_only"
    assert len(session.calls) == 1


@pytest.mark.parametrize("upstream", [
    "https://127.0.0.1:8420",
    "http://localhost:8420",
    "http://10.0.0.16:8420",
    "http://127.0.0.1:8420/path",
    "http://user@127.0.0.1:8420",
])
def test_preview_rejects_non_loopback_or_ambiguous_upstream(tmp_path: Path, upstream: str) -> None:
    with pytest.raises(ValueError, match="127.0.0.1"):
        create_readonly_preview_app(_spa(tmp_path), upstream, session=FakeSession())


def test_cli_preview_mode_does_not_build_or_open_business_stores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from qsys.webapp import cli

    spa = _spa(tmp_path)
    captured: dict[str, object] = {}
    monkeypatch.setenv("QSYS_WEB_SPA_ROOT", str(spa))
    monkeypatch.setattr(cli, "build_app", lambda *a, **kw: pytest.fail("business stores opened"))
    monkeypatch.setattr(
        cli,
        "create_readonly_preview_app",
        lambda root, upstream: captured.update(root=root, upstream=upstream) or object(),
    )
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: captured.update(app=app, uvicorn=kw))
    monkeypatch.setattr(sys, "argv", [
        "qsys-web", "--host", "127.0.0.1", "--port", "8421",
        "--read-only-api-upstream", "http://127.0.0.1:8420",
    ])

    assert cli.main() == 0
    assert captured["root"] == spa
    assert captured["upstream"] == "http://127.0.0.1:8420"
    assert captured["uvicorn"] == {"host": "127.0.0.1", "port": 8421, "log_level": "info"}


def test_preview_emits_security_headers_and_gzip(tmp_path: Path) -> None:
    root = tmp_path / ("b" * 40) / "spa_dist"
    (root / "assets").mkdir(parents=True)
    index = b"<html>candidate</html>"
    big_js = b"console.log('preview-chunk');\n" * 200
    (root / "index.html").write_bytes(index)
    (root / "assets" / "big.js").write_bytes(big_js)
    files = {
        "index.html": hashlib.sha256(index).hexdigest(),
        "assets/big.js": hashlib.sha256(big_js).hexdigest(),
    }
    (root / "build-info.json").write_text(
        json.dumps({"schema_version": 1, "files": files, "index_sha256": files["index.html"]}),
        encoding="utf-8",
    )
    client = TestClient(create_readonly_preview_app(root, "http://127.0.0.1:8420", session=FakeSession()))

    for url in ("/app/today", "/healthz", "/api/app/today"):
        r = client.get(url)
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]

    blocked = client.post("/api/app/backtests", json={"strategy_id": "x"})
    assert blocked.status_code == 405
    assert blocked.headers["x-content-type-options"] == "nosniff"

    gzipped = client.get("/app/assets/big.js", headers={"Accept-Encoding": "gzip"})
    assert gzipped.status_code == 200
    assert gzipped.headers.get("content-encoding") == "gzip"
    assert gzipped.content == big_js

    app = create_readonly_preview_app(root, "http://127.0.0.1:8420", session=FakeSession())

    @app.get("/_boom")
    def _boom() -> None:
        raise RuntimeError("boom")

    boom = TestClient(app, raise_server_exceptions=False).get("/_boom")
    assert boom.status_code == 500
    assert boom.headers["x-content-type-options"] == "nosniff"
    assert boom.headers["x-frame-options"] == "DENY"
    assert boom.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in boom.headers["content-security-policy"]
