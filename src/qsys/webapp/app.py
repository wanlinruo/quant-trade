"""挂载新后端：错误处理、各领域路由，最后是 /app 单页应用（catch-all）。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from qsys.webapp.errors import install_error_handlers
from qsys.webapp.config import WebConfig
from qsys.webapp.legacy import mount_legacy_redirects
from qsys.webapp.spa import SPA_DIST, install_http_hardening, mount_spa

NO_STORE = {"Cache-Control": "no-store"}


def no_store(model: BaseModel) -> JSONResponse:
    return JSONResponse(model.model_dump(mode="json"), headers=NO_STORE)


@dataclass
class WebappDeps:
    live_kill: Any
    market: Any | None = None       # queries.market.MarketQuery
    arena: Any | None = None        # 涨停 v2 隔夜简报与影子赛马场只读读取器（默认关闭）
    name_lookup: Any | None = None  # 历史 PIT 证券名称查找器
    board: Any | None = None        # queries.board_reader.LimitUpBoardReader
    board_relay: Any | None = None  # () -> list[RelayDay]，见 queries.relay.relay_reader
    # 研究侧（R3）
    workbench: Any | None = None    # web.workbench.WorkbenchStore（合入时搬到 qsys.backtest）
    runs: Any | None = None         # queries.backtest_runs.BacktestRuns
    paper: Any | None = None        # paper.store.PaperStore
    research_jobs: Any | None = None  # web.research_jobs.ResearchJobConsole
    strategy_templates: Path | None = None
    shadow_lineage: Any | None = None
    core_label: str = "影子盘"
    # 数据组（R4）
    data_assets: Any | None = None   # queries.data_assets.DataAssets
    data_catalog: Any | None = None  # queries.data_catalog.DataCatalog
    data_quality: Any | None = None  # queries.data_quality.DataQuality
    # 告警中心（06a）
    alert_roots: tuple[Path, ...] = ()
    alert_acks: Path | None = None
    # 交易组（06c）
    trading: Any | None = None       # queries.trading.TradingQuery
    paper_activation: Any | None = None  # 恢复模拟账户时计算下一生效交易日
    operations: Any | None = None    # queries.operations.OperationsQuery
    health: Any | None = None        # HealthStoreReader（06b 链路采样）
    sector: Any | None = None     # queries.sector.SectorQuery
    spa_root: Path | None = None
    news_root: Path | None = None
    news_monitor: Any | None = None
    kpl_shadow_root: Path | None = None
    kpl_warehouse: Path | None = None


def create_app(deps: WebappDeps, config: WebConfig | None = None) -> FastAPI:
    """构造唯一的新 Web 应用，不装载旧模板或旧视图服务。"""
    settings = config or WebConfig()
    app = FastAPI(title=settings.title, docs_url=None, redoc_url=None)
    install_http_hardening(app)
    app.state.live_kill = deps.live_kill
    app.state.research_jobs_enabled = deps.research_jobs is not None

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    mount_legacy_redirects(app)
    mount_webapp(app, deps)
    return app


def mount_webapp(app: FastAPI, deps: WebappDeps) -> None:
    from qsys.webapp.queries.shell import ShellQuery
    from qsys.webapp.queries.board import BoardQuery
    from qsys.webapp.routes.ailu import ailu_router
    from qsys.webapp.queries.research import ResearchQuery
    from qsys.webapp.routes.stock import stock_router
    from qsys.webapp.routes.sector import sector_router
    from qsys.webapp.routes.news import news_router
    from qsys.webapp.routes.board import board_router
    from qsys.webapp.routes.data import data_router
    from qsys.webapp.routes.research import research_router
    from qsys.webapp.routes.market import market_router
    from qsys.webapp.routes.shell import shell_router

    install_error_handlers(app)
    app.state.webapp = deps
    from qsys.webapp.queries.alerts import AlertCenterQuery
    from qsys.webapp.routes.alerts import alerts_router
    from qsys.webapp.stores.alert_acks import AlertAckStore

    alerts = (AlertCenterQuery(deps.alert_roots, AlertAckStore(deps.alert_acks) if deps.alert_acks else None,
                               news_monitor=deps.news_monitor)
              if deps.alert_roots else None)
    app.state.alert_center = alerts
    from qsys.webapp.queries.today import TodayQuery
    from qsys.webapp.routes.today import today_router
    app.include_router(today_router(TodayQuery(
        trading=deps.trading, market=deps.market, alerts=alerts, health=deps.health,
        operations=deps.operations)))
    app.include_router(shell_router(ShellQuery(
        deps.live_kill, alerts=alerts.unhandled_count if alerts else None,
        nodes=deps.operations.nodes if deps.operations is not None else None)))
    app.include_router(alerts_router(alerts))
    app.include_router(market_router(deps.market))
    app.include_router(ailu_router(kpl_shadow_root=deps.kpl_shadow_root, name_lookup=deps.name_lookup,
                                   warehouse=deps.kpl_warehouse))
    app.include_router(stock_router(deps.sector, deps.news_root))
    app.include_router(sector_router(deps.sector))
    app.include_router(news_router(deps.news_root))
    app.include_router(board_router(BoardQuery(deps.board, deps.market, relay=deps.board_relay)))
    minute_coverage = None
    if deps.data_assets is not None:
        from qsys.backtest.coverage import CachedMinuteCoverageProvider
        minute_coverage = CachedMinuteCoverageProvider(deps.data_assets.query).snapshot
    research_query = ResearchQuery(
        workbench=deps.workbench, runs=deps.runs, paper=deps.paper, research_jobs=deps.research_jobs,
        strategy_templates=deps.strategy_templates, shadow_lineage=deps.shadow_lineage,
        core_label=deps.core_label, minute_coverage=minute_coverage)
    app.include_router(research_router(research_query))
    from qsys.webapp.routes.trading import trading_router
    app.include_router(trading_router(deps.trading, activation=deps.paper_activation))
    from qsys.webapp.routes.operations import operations_router
    app.include_router(operations_router(deps.operations))
    from qsys.webapp.queries.search import SearchQuery
    from qsys.webapp.routes.search import search_router
    app.include_router(search_router(SearchQuery(research=research_query, trading=deps.trading,
                                                  alerts=alerts, operations=deps.operations)))
    arrival = None
    if deps.operations is not None and deps.data_assets is not None:
        from datetime import datetime as _dt

        from qsys.data.catalog.types import DatasetLayer
        from qsys.webapp.queries.data_assets import DATASETS
        from qsys.webapp.queries.data_arrival import data_arrival as _arrival
        core = [d.id for d in DATASETS.values() if d.layer is not DatasetLayer.RAW]
        arrival = lambda: _arrival(deps.operations.runs_root, core, deps.operations.trading_days, _dt.now())  # noqa: E731
    data = data_router(deps.data_assets, deps.data_catalog, deps.data_quality, arrival)
    app.state.webapp_routers = [data]
    app.include_router(data)
    mount_spa(app, deps.spa_root if deps.spa_root is not None else SPA_DIST)
