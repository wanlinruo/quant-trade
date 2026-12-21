from datetime import date
import os
from pathlib import Path

from fastapi import APIRouter, Request

from qsys.data.dragon.report import DragonReport
from qsys.data.events.snapshot import CompanyEvents, read
from qsys.webapp.contracts.news import NewsUnavailable, NewsView
from qsys.webapp.queries.news import read_news


def news_router(root: Path | None) -> APIRouter:
    from qsys.webapp.app import no_store

    router = APIRouter()

    @router.get("/api/app/news", response_model=NewsView | NewsUnavailable)
    def news(request: Request):
        params = request.query_params
        if not params:
            return no_store(read_news(root, None))
        try:
            day = date.fromisoformat(params.get("day", ""))
        except ValueError:
            return no_store(NewsUnavailable(reason="无效回看日期"))
        if params.multi_items() != [("day", day.isoformat())]:
            return no_store(NewsUnavailable(reason="仅支持单一回看日期"))
        return no_store(read_news(root, day))

    @router.get("/api/app/company-events", response_model=CompanyEvents | NewsUnavailable)
    def events(request: Request):
        if request.query_params:
            return no_store(NewsUnavailable(reason="公司事件不支持回看或筛选参数"))
        location = os.environ.get("QSYS_EVENTS_ROOT")
        if not location:
            return no_store(NewsUnavailable(reason="公司事件未配置"))
        try:
            return no_store(read(Path(location)))
        except (OSError, ValueError, RuntimeError, OverflowError):
            return no_store(NewsUnavailable(reason="公司事件快照缺失、过期或校验失败"))

    @router.get("/api/app/dragon", response_model=DragonReport | NewsUnavailable)
    def dragon(request: Request):
        from qsys.data.dragon.store import read as read_dragon

        if request.query_params:
            return no_store(NewsUnavailable(reason="龙虎榜仅提供最新盘后快照"))
        location = os.environ.get("QSYS_DRAGON_ROOT")
        if not location:
            return no_store(NewsUnavailable(reason="龙虎榜未配置"))
        try:
            return no_store(read_dragon(Path(location)))
        except (OSError, ValueError, RuntimeError, OverflowError):
            return no_store(NewsUnavailable(reason="龙虎榜快照缺失、过期或校验失败"))

    return router
