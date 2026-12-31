from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request

from qsys.webapp.contracts.ailu import AiluBook, AiluLedger, AiluOverview, AiluTickTrace, KplWorkbench
from qsys.webapp.queries.ailu import ailu_ledger, ailu_overview, ailu_tick_trace
from qsys.webapp.queries.kpl_workbench import kpl_workbench


def ailu_router(kpl_shadow_root: Path | None = None, name_lookup=None) -> APIRouter:
    from qsys.webapp.app import no_store

    router = APIRouter()

    @router.get("/api/app/ailu/overview", response_model=AiluOverview)
    def get_ailu_overview(day: date | None = None, book: AiluBook = "expanded"):
        return no_store(ailu_overview(kpl_shadow_root, day=day, book=book, name_lookup=name_lookup))

    @router.get("/api/app/ailu/ledger", response_model=AiluLedger)
    def get_ailu_ledger(book: AiluBook = "expanded"):
        return no_store(ailu_ledger(kpl_shadow_root, book=book, name_lookup=name_lookup))

    @router.get("/api/app/ailu/tick-trace", response_model=AiluTickTrace)
    def get_ailu_tick_trace(day: date, symbol: str, book: AiluBook | None = None):
        return no_store(ailu_tick_trace(kpl_shadow_root, day=day, symbol=symbol, book=book, name_lookup=name_lookup))

    @router.get("/api/app/ailu/workbench", response_model=KplWorkbench)
    def get_workbench(request: Request, day: str | None = None, cutoff: str | None = None, book: AiluBook = "expanded"):
        params = request.query_params
        if set(params) - {"day", "cutoff", "book"} or len(params.multi_items()) != len(params):
            raise HTTPException(status_code=422, detail="工作台查询参数重复或未知")
        try:
            view = kpl_workbench(kpl_shadow_root, day=day, cutoff=cutoff, book=book)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="日期或上海截止时间不合法，或尚未到达") from exc
        return no_store(view)

    return router
