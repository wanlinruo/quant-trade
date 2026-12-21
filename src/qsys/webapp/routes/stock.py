from datetime import date
from pathlib import Path
import re

from fastapi import APIRouter, Request

from qsys.webapp.contracts.stock import StockResearch, StockUnavailable
from qsys.webapp.queries.sector import SectorQuery
from qsys.webapp.queries.stock import research


def stock_router(sector: SectorQuery | None, news_root: Path | None) -> APIRouter:
    from qsys.webapp.app import no_store

    router = APIRouter()

    @router.get("/api/app/stock", response_model=StockResearch | StockUnavailable)
    def stock(request: Request):
        params = request.query_params
        symbol, version = params.get("symbol", ""), params.get("version")
        invalid = StockUnavailable(reason="仅支持完整证券代码、盘后交易日与可选板块版本，不支持盘中回放")
        try:
            day = date.fromisoformat(params.get("day", ""))
        except ValueError:
            return no_store(invalid)
        if (params.get("day") != day.isoformat() or day.year < 1990
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol)
                or (version is not None and not re.fullmatch("[a-f0-9]{64}", version))
                or set(params) - {"day", "symbol", "version"}
                or any(len(params.getlist(key)) != 1 for key in params)):
            return no_store(invalid)
        if sector is None:
            return no_store(StockUnavailable(reason="未配置个股研究数据源"))
        return no_store(research(sector, news_root, symbol, day, version))

    return router
