from __future__ import annotations

from datetime import date
from pathlib import Path

from fastapi import APIRouter

from qsys.webapp.contracts.ailu import AiluBook, AiluLedger, AiluOverview, AiluTickTrace
from qsys.webapp.queries.ailu import ailu_ledger, ailu_overview, ailu_tick_trace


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

    return router
