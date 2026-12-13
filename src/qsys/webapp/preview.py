"""候选 SPA + 生产只读 API 的同机预览网关（#735）。

网关本身不打开任何生产文件，也不持有 Redis / 业务配置；它只把 GET / HEAD 转发给
回环地址上的生产 Web。所有写方法在转发前拒绝，因此测试进程无法借此改变生产状态。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.background import BackgroundTask

from qsys.webapp.legacy import mount_legacy_redirects
from qsys.webapp.spa import install_http_hardening, mount_spa

PREVIEW_MODE = "production-read-only-preview"
_ALLOWED_REQUEST_HEADERS = ("accept", "range", "if-none-match", "if-modified-since")
_ALLOWED_RESPONSE_HEADERS = (
    "cache-control", "content-disposition", "content-length", "content-range", "content-type",
    "etag", "last-modified",
)
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


def _loopback_upstream(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname != "127.0.0.1"
        or parsed.port is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("read-only preview upstream must be an explicit 127.0.0.1 HTTP origin")
    return f"http://127.0.0.1:{parsed.port}"


def _candidate_sha(spa_root: Path) -> str | None:
    try:
        name = spa_root.resolve(strict=True).parent.name
    except OSError:
        return None
    return name if len(name) == 40 and all(c in "0123456789abcdef" for c in name) else None


def create_readonly_preview_app(
    spa_root: Path,
    upstream: str,
    *,
    session: Any | None = None,
) -> FastAPI:
    """创建只读预览：候选 SPA 本地提供，API 只读转发至生产回环端口。"""
    origin = _loopback_upstream(upstream)
    client = session or requests.Session()
    if hasattr(client, "trust_env"):
        client.trust_env = False
    app = FastAPI(title="qsys 生产数据只读预览", docs_url=None, redoc_url=None)
    install_http_hardening(app)
    app.state.preview_mode = PREVIEW_MODE
    app.state.preview_upstream = origin

    @app.get("/healthz")
    def healthz() -> dict[str, str | None]:
        return {"status": "ok", "mode": PREVIEW_MODE, "candidate_sha": _candidate_sha(spa_root)}

    def proxy(request: Request, path: str = "") -> Response:
        if request.method == "OPTIONS":
            return Response(status_code=204, headers={"X-Qsys-Preview-Mode": PREVIEW_MODE})
        if request.method not in ("GET", "HEAD"):
            return JSONResponse(
                {"error": {"code": "preview_read_only", "message": "生产数据预览禁止写操作"}},
                status_code=405,
                headers={"Allow": "GET, HEAD, OPTIONS", "X-Qsys-Preview-Mode": PREVIEW_MODE},
            )
        target = f"{origin}/api/{path}" if path else f"{origin}/api"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        headers = {
            name: request.headers[name]
            for name in _ALLOWED_REQUEST_HEADERS
            if name in request.headers
        }
        # requests 默认声明 gzip 且 iter_content 会自动解压；强制 identity，避免把压缩前后的
        # Content-Length / 字节混在一起转发。
        headers["accept-encoding"] = "identity"
        try:
            upstream_response = client.request(
                request.method,
                target,
                headers=headers,
                timeout=(2, 30),
                stream=True,
                allow_redirects=False,
            )
        except requests.RequestException:
            return JSONResponse(
                {"error": {"code": "preview_upstream_unavailable", "message": "生产只读数据源不可用"}},
                status_code=502,
                headers={"X-Qsys-Preview-Mode": PREVIEW_MODE},
            )
        response_headers = {
            name: value
            for name, value in upstream_response.headers.items()
            if name.lower() in _ALLOWED_RESPONSE_HEADERS
        }
        response_headers["X-Qsys-Preview-Mode"] = PREVIEW_MODE
        if request.method == "HEAD":
            upstream_response.close()
            return Response(status_code=upstream_response.status_code, headers=response_headers)

        def chunks() -> Iterator[bytes]:
            yield from upstream_response.iter_content(chunk_size=1 << 16)

        return StreamingResponse(
            chunks(),
            status_code=upstream_response.status_code,
            headers=response_headers,
            background=BackgroundTask(upstream_response.close),
        )

    app.add_api_route("/api", proxy, methods=list(_METHODS), include_in_schema=False)
    app.add_api_route("/api/{path:path}", proxy, methods=list(_METHODS), include_in_schema=False)
    mount_legacy_redirects(app)
    mount_spa(app, spa_root)
    return app
