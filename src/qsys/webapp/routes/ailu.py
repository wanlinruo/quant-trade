from __future__ import annotations

from datetime import date

from fastapi import APIRouter

from qsys.webapp.contracts.ailu import ArenaBoard, ArenaErrorLedger, ResearchBoard, ShadowBoard
from qsys.webapp.queries.ailu import arena_board, arena_error_ledger, research_board, shadow_board


def ailu_router(shadow, research, arena=None, name_lookup=None) -> APIRouter:
    from qsys.webapp.app import no_store

    router = APIRouter()

    @router.get("/api/app/ailu/shadow", response_model=ShadowBoard)
    def ailu_shadow(day: date | None = None):
        return no_store(shadow_board(shadow, day))

    @router.get("/api/app/ailu/research", response_model=ResearchBoard)
    def ailu_research(day: date | None = None):
        return no_store(research_board(research, day))

    @router.get("/api/app/ailu/arena/briefing", response_model=ArenaBoard)
    def ailu_arena_briefing(day: date | None = None):
        return no_store(arena_board(arena, day, name_lookup=name_lookup))

    @router.get("/api/app/ailu/arena/error-ledger", response_model=ArenaErrorLedger)
    def ailu_arena_error_ledger(
        day: date | None = None,
        lookback: int = 20,
        slot_key: str | None = None,
        model_id: str | None = None,
    ):
        return no_store(arena_error_ledger(
            arena, day, lookback=lookback, slot_key=slot_key,
            model_id=model_id, name_lookup=name_lookup,
        ))

    return router
