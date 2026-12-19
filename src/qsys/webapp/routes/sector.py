from datetime import date

from fastapi import APIRouter, Request

from qsys.webapp.contracts.sector import SectorResearch, SectorUnavailable
from qsys.webapp.queries.sector import SectorQuery


def sector_router(query: SectorQuery | None) -> APIRouter:
    from qsys.webapp.app import no_store

    router = APIRouter()

    @router.get("/api/app/sector", response_model=SectorResearch | SectorUnavailable)
    def sector(request: Request, day: date):
        if set(request.query_params) != {"day"} or request.query_params.getlist("day") != [day.isoformat()]:
            return no_store(SectorUnavailable(reason="仅支持按交易日查看盘后研究，不支持盘中回放"))
        if query is None:
            return no_store(SectorUnavailable(reason="板块复盘数据源未配置"))
        return no_store(query.review(day))

    return router
