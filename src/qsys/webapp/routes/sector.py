from datetime import date

from fastapi import APIRouter, Request

from qsys.webapp.contracts.sector import SectorHistory, SectorResearch, SectorUnavailable
from qsys.webapp.queries.sector import SectorQuery


def sector_router(query: SectorQuery | None) -> APIRouter:
    from qsys.webapp.app import no_store

    router = APIRouter()

    @router.get("/api/app/sector", response_model=SectorHistory | SectorResearch | SectorUnavailable)
    def sector(request: Request, day: str):
        params = request.query_params
        history = set(params) == {"day", "view"} and params.getlist("view") == ["review"]
        try:
            selected = None if day == "latest" and history else date.fromisoformat(day)
        except ValueError:
            return no_store(SectorUnavailable(reason="无效交易日"))
        if ((not history and set(params) != {"day"}) or params.getlist("day") != [day]
                or (selected is not None and selected.isoformat() != day)):
            return no_store(SectorUnavailable(reason="仅支持按交易日查看盘后研究，不支持盘中回放"))
        if query is None:
            return no_store(SectorUnavailable(reason="板块复盘数据源未配置"))
        if history:
            return no_store(query.history(selected))
        return no_store(query.review(selected))

    return router
