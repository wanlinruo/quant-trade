from datetime import date
from pathlib import Path

from fastapi import APIRouter, Request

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

    return router
