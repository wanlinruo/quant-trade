from datetime import date
from pathlib import Path
import re

from fastapi import APIRouter, Request

from qsys.webapp.contracts.stock import StockLookup, StockResearch, StockUnavailable
from qsys.webapp.queries.sector import SectorQuery
from qsys.webapp.queries.stock import lookup, research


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

    @router.get("/api/app/stock/search", response_model=StockLookup | StockUnavailable)
    def search(request: Request):
        params = request.query_params
        term = params.get("q", "").strip().upper()
        if set(params) != {"q"} or len(params.getlist("q")) != 1 or not 1 <= len(term) <= 32:
            return no_store(StockUnavailable(reason="请输入股票代码或简称"))
        return no_store(lookup(sector, term))

    @router.get("/api/app/stock/resolve", response_model=StockLookup | StockUnavailable)
    def resolve(request: Request):
        params = request.query_params
        symbol = params.get("symbol", "")
        invalid = StockUnavailable(reason="证券代码或来源日期无效")
        try:
            session = date.fromisoformat(params.get("session", ""))
        except ValueError:
            return no_store(invalid)
        if (set(params) != {"symbol", "session"} or any(len(params.getlist(k)) != 1 for k in params)
                or session.isoformat() != params["session"] or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol)):
            return no_store(invalid)
        return no_store(lookup(sector, symbol, session))

    return router
