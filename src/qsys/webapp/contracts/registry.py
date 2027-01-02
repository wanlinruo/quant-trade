"""对外契约清单：前端类型由这里列出的模型生成（scripts/gen_frontend_contracts.py）。

新增或修改接口的响应模型后，必须登记到 EXPORTED 并重新生成前端类型；
测试会校验路由的响应模型都已登记、生成物与仓库一致。
"""

from __future__ import annotations

from qsys.webapp.contracts.alerts import AckResult, AlertCenter, AlertDetail, AlertsDisabled
from qsys.webapp.contracts.ailu import AiluLedger, AiluOverview, AiluTickTrace, KplTrace, KplWorkbench
from qsys.webapp.contracts.board import (
    Board, BoardRelay, BoardSentimentLatest, BoardSeries, BoardUnavailable,
)
from qsys.webapp.contracts.base import Contract, ErrorBody
from qsys.webapp.contracts.data import (
    DataArrival, DataDisabled, DataOverview, DataTableDetail, DataTableList, MetricDetail, MetricList, QualitySummary, RuleDetail,
    TableSample,
)
from qsys.webapp.contracts.market import MarketDisabled, MarketOverview
from qsys.webapp.contracts.operations import NodesView, OperationsDisabled, ReleasesView, ServicesView
from qsys.webapp.contracts.research import (
    BacktestList, BacktestPending, BacktestReport, Cancelled, Created, ResearchDisabled, ResearchJobList,
    Resubmitted, StrategyDetail, StrategyList,
)
from qsys.webapp.contracts.stock import StockLookup, StockResearch, StockUnavailable
from qsys.webapp.contracts.sector import SectorHistory, SectorOfficial, SectorResearch, SectorReviewed, SectorUnavailable
from qsys.data.dragon.report import DragonReport
from qsys.data.events.snapshot import CompanyEvents
from qsys.webapp.contracts.news import NewsUnavailable, NewsView
from qsys.webapp.contracts.shell import ShellStatus
from qsys.webapp.contracts.search import SearchIndex
from qsys.webapp.contracts.today import TodayDisabled, TodayView
from qsys.webapp.contracts.trading import (
    LiveTradingOverview, PaperAccountDetail, PaperAccounts, PaperActionResult,
    HoldingSymbols, TradingDisabled, TradingOrders, TradingReconciliation, TradingRuns,
)

EXPORTED: tuple[type[Contract], ...] = (
    NewsView, NewsUnavailable, CompanyEvents, DragonReport,
    ErrorBody,
    ShellStatus,
    SearchIndex,
    MarketOverview,
    MarketDisabled,
    AiluOverview,
    AiluLedger,
    AiluTickTrace,
    KplTrace,
    KplWorkbench,
    Board,
    BoardUnavailable,
    BoardSeries,
    BoardSentimentLatest,
    StockLookup,
    StockResearch,
    StockUnavailable,
    SectorHistory,
    SectorOfficial,
    SectorResearch,
    SectorReviewed,
    SectorUnavailable,
    BoardRelay,
    ResearchDisabled,
    StrategyList,
    StrategyDetail,
    BacktestList,
    BacktestReport,
    BacktestPending,
    ResearchJobList,
    Created,
    Cancelled,
    Resubmitted,
    DataDisabled,
    DataOverview,
    DataArrival,
    DataTableList,
    DataTableDetail,
    TableSample,
    MetricList,
    MetricDetail,
    QualitySummary,
    RuleDetail,
    AlertsDisabled,
    AlertCenter,
    AlertDetail,
    AckResult,
    HoldingSymbols,
    TradingDisabled,
    LiveTradingOverview,
    TradingOrders,
    TradingReconciliation,
    TradingRuns,
    PaperAccounts,
    PaperAccountDetail,
    PaperActionResult,
    OperationsDisabled,
    ServicesView,
    NodesView,
    ReleasesView,
    TodayDisabled,
    TodayView,
)
