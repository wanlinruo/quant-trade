"""选股组装：候选池 -> 入场判定 -> S6 分类 -> S7 Gate。

**路由顺序照抄原文 L1152-L1190**：先判 LOW，命中即 `continue`，**不回落
去判 HIGH**。原作者的注释说得很清楚——两者开盘区间本就互斥，显式
continue 用于固定生命周期语义。`LOW_MAIN` 的竞价量过滤没过时同样不回落。

**WEAK 分支不实现**：V1.2 在 S7 Gate 之前把整个 WEAK 家族删掉了
（原文 L961 `_v12_keep_non_weak`），炸板池因此无人使用。

本模块只产出「哪天选中哪些票」，不下单、不持仓——选股是离散的，
错一只就看得出来，先把这一段对准再谈净值。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time

import polars as pl
import structlog

from qsys.data.feed import Adjustment, HistoricalFeed
from qsys.data.market_feed import MarketFeed
from qsys.data.query import WarehouseQuery
from qsys.strategy.structural.entry import (
    check_high_open,
    check_low_open,
    diagnose_high_open,
    diagnose_low_open,
)
from qsys.strategy.structural.gate import classify, gate_allow_policy
from qsys.strategy.structural.params import (
    LEFT_PRESSURE_HISTORY_DAYS,
    LOW_MAIN_AUCTION_VOL_RATIO_MIN,
)
from qsys.strategy.structural.universe import candidate_pool, strategy_tag

log = structlog.get_logger(__name__)

# 选股发生在开盘时刻：竞价已结算，当日 open 已确定
SELECTION_AT = time(9, 30)

# 取历史时向前多留的日历日。101 个交易日约合 145 个日历日，留足余量。
_HISTORY_CALENDAR_DAYS = 260
_REQUIRED_HISTORY_COLUMNS = ("open", "high", "low", "close", "volume", "amount")


@dataclass(frozen=True, slots=True)
class Selection:
    dt: date
    symbol: str
    tag: str
    state: str
    reason: str
    allow: bool


@dataclass(frozen=True, slots=True)
class SelectionFunnel:
    """一次选股的漏斗：池子 → 入档 → 闸门通过。只汇总本次已有的判定结果。

    `excluded` 是进入入档计算前由权威状态剔除的原因（例如全天停牌）；
    `skipped` 是**走到闸门之前**就被筛掉的原因（价格带、竞价量、数据缺失），
    `reasons` 是**闸门**拒绝的原因。两段分开，才看得出"没买"是哪一步决定的：
    2026-09-24 模拟盘 34 个池子标的全部在入档前被筛掉，页面却只显示
    「候选 34 → 通过 0」，看不出闸门根本没参与。
    """

    pool: int
    routed: int
    allowed: int
    reasons: dict[str, int]
    skipped: dict[str, int] = field(default_factory=dict)
    excluded: dict[str, int] = field(default_factory=dict)


class MissingAuctionDataError(ValueError):
    """严格策略候选缺少可用于入场判定的集合竞价成交量。"""


class StructuralSelection:
    def __init__(
        self,
        feed: HistoricalFeed,
        market: MarketFeed,
        query: WarehouseQuery,
        *,
        require_auction_volume: bool = True,
        gate_enabled: bool = True,
        gate_thresholds: Mapping[str, float] | None = None,
        disabled_gate_tags: Collection[str] = (),
        capture_candidate_traces: bool = False,
        research_gate_policy: str = "current",
    ) -> None:
        self._feed = feed
        self._market = market
        self._query = query
        # 忠实版：拿不到竞价量就剔除。近似版：跳过该条过滤。
        self._require_auction_volume = require_auction_volume
        # 关掉 S7 闸门只用于研究对照：判定照常记录，但一律放行，
        # 这样 gate_decisions 里仍能看出"本该拒"的是哪些。
        self._gate_enabled = gate_enabled
        self._gate_thresholds = dict(gate_thresholds or {})
        self._disabled_gate_tags = frozenset(disabled_gate_tags)
        # 单次选股的逐标的漏斗（self.traces）在每次 select() 重置，有界且供
        # 运行记录持久化（#740）；跨日累积的 50+ 列研究历史（self.trace_history）
        # 仅在有界回测研究显式开启 capture_candidate_traces=True 时累积。
        self._capture_candidate_traces = capture_candidate_traces
        self._research_gate_policy = research_gate_policy
        self._listing: dict[str, date] | None = None
        # decisions 是**最近一次**选股的判定；history 累计整段回测/运行的全部判定。
        # 落盘产物要的是后者：之前只写 decisions，gate_decisions.csv 因此永远
        # 只有最后一个交易日（2026-09-24 做闸门研究时发现，产物一直是空的）。
        self.decisions: list[Selection] = []
        self.history: list[Selection] = []
        # 候选级研究留痕：不参与交易决策，只把本次已经计算的
        # 原始值、原子判断和终止阶段展平，供全区间归因。
        self.traces: list[dict[str, object]] = []
        self.trace_history: list[dict[str, object]] = []
        self.funnel: SelectionFunnel | None = None

    def _listing_dates(self) -> dict[str, date]:
        if self._listing is None:
            self._listing = self._query.listing_dates()
        return self._listing

    def select(self, day: date, previous: date) -> list[Selection]:
        """当日通过 Gate 的候选。`decisions` 里留有全部判定（含被拒的）。

        `previous` 是上一个交易日。**生态因子取 previous 那天的**——
        原策略在 `before_trading_start` 里算生态因子（原文 L206-L209），
        用的是 T-1 的数据，只是以 T 为键存下来。我们的表按「因子所描述
        的那一天」存，所以在 T 日要读 T-1 的行。
        """
        self.decisions = []
        self.traces = []
        self.funnel = None
        as_of = datetime.combine(day, SELECTION_AT)
        market = self._market.bind(as_of)

        pool = candidate_pool(
            market.flags(self._all_symbols(), previous, previous),
            self._listing_dates(),
            day=day,
            previous=previous,
            delisting=self._query.delisting_symbols(day, announced_by=previous),
        )
        original_pool_size = len(pool.first_boards)
        suspended = market.suspended_symbols(pool.first_boards, day)
        excluded: Counter[str] = Counter()
        if suspended:
            excluded["权威确认停牌"] = len(suspended)
            for symbol in sorted(suspended):
                self._record_trace({
                    "date": day, "symbol": symbol, "in_pool": True,
                    "terminal_stage": "excluded",
                    "terminal_reason": "authoritative_suspension",
                    "routed_tag": None, "gate_allow": None,
                })
            pool = type(pool)(
                [s for s in pool.first_boards if s not in suspended],
                [s for s in pool.broken_boards if s not in suspended],
            )
        if not pool.first_boards:
            self.funnel = SelectionFunnel(
                pool=original_pool_size, routed=0, allowed=0, reasons={},
                excluded=dict(excluded),
            )
            return []
        skipped: Counter[str] = Counter()

        opens = market.session_open(pool.first_boards, day)
        auction_volumes = market.auction_volume(pool.first_boards, day)
        history = self._history(pool.first_boards, previous, as_of)
        valuations = self._valuations(market, pool.first_boards, previous)

        picks: list[Selection] = []
        for symbol in pool.first_boards:
            bars = history.get(symbol)
            auction_price = opens.get(symbol)
            trace: dict[str, object] = {
                "date": day, "symbol": symbol, "in_pool": True,
                "auction_price": auction_price,
                "auction_volume": auction_volumes.get(symbol),
                "strict_auction_input": auction_volumes.get(symbol) is not None,
                "routed_tag": None, "gate_allow": None,
            }
            if bars is None or bars.height == 0:
                skipped["缺历史日线"] += 1
                trace.update(terminal_stage="input", terminal_reason="missing_history")
                self._record_trace(trace)
                continue
            if auction_price is None:
                skipped["缺当日开盘价"] += 1
                trace.update(terminal_stage="input", terminal_reason="missing_open")
                self._record_trace(trace)
                continue
            missing = {
                column: bars[column].null_count()
                for column in _REQUIRED_HISTORY_COLUMNS
                if bars[column].null_count()
            }
            if missing:
                # D-9 改为 null 传播后，消费方必须显式跳过并留痕。继续做
                # max/除法会崩；drop_nulls 又会悄悄改变回看窗口，两者都不对。
                log.warning(
                    "selection.history_incomplete",
                    symbol=symbol,
                    rows=bars.height,
                    missing=missing,
                )
                skipped["历史日线有空值"] += 1
                trace.update(
                    terminal_stage="input", terminal_reason="history_has_nulls",
                    history_missing=",".join(sorted(missing)),
                )
                self._record_trace(trace)
                continue

            prev_volume = bars["volume"].to_list()[-1]
            low_volume_ratio = (
                auction_volumes.get(symbol) / prev_volume
                if auction_volumes.get(symbol) is not None and prev_volume > 0 else None
            )
            trace.update(
                low_auction_volume_ratio=low_volume_ratio,
                low_auction_volume_ok=(
                    None if low_volume_ratio is None
                    else low_volume_ratio >= LOW_MAIN_AUCTION_VOL_RATIO_MIN
                ),
            )

            decided = self._route(
                symbol, day, previous, bars, auction_price,
                auction_volumes.get(symbol), valuations.get(symbol), market,
                skipped=skipped,
                trace=trace,
            )
            self._record_trace(trace)
            if decided is None:
                continue
            self.decisions.append(decided)
            self.history.append(decided)
            if decided.allow:
                picks.append(decided)
        rejected = Counter(
            decision.reason for decision in self.decisions if not decision.allow
        )
        self.funnel = SelectionFunnel(
            pool=original_pool_size,
            routed=len(self.decisions),
            allowed=len(picks),
            reasons=dict(rejected),
            skipped=dict(skipped),
            excluded=dict(excluded),
        )
        return picks

    def _route(
        self, symbol, day, previous, bars, auction_price, auction_volume,
        valuation, market, *, skipped: Counter[str] | None = None,
        trace: dict[str, object] | None = None,
    ) -> Selection | None:
        """LOW 优先，命中即定；不回落去判 HIGH。

        入档前被筛掉的标的计入 `skipped`，页面才看得出是价格带还是竞价量拦的。
        """
        skipped = Counter() if skipped is None else skipped
        if trace is not None:
            low_diag = diagnose_low_open(bars, auction_price)
            trace["low_eligible"] = low_diag.pop("eligible")
            trace.update(low_diag)
            high_diag = diagnose_high_open(
                bars, auction_price, auction_volume, valuation,
                require_auction_volume=False,
            )
            trace["high_eligible_without_volume"] = high_diag.pop("eligible")
            trace.update(high_diag)
        if check_low_open(bars, auction_price):
            tag = strategy_tag("LOW", symbol)
            if tag == "LOW_MAIN" and self._require_auction_volume \
                    and auction_volume is None:
                self._raise_missing_auction(day, symbol)
            if tag == "LOW_MAIN" and not self._auction_volume_ok(
                bars, auction_volume
            ):
                # 原文 L1174：LOW 已命中时，附加过滤失败也不回落去查 HIGH
                skipped["低开·竞价量不足" if auction_volume is not None
                        else "低开·缺竞价量"] += 1
                if trace is not None:
                    trace.update(
                        candidate_tag=tag,
                        terminal_stage="route",
                        terminal_reason=("low_auction_volume_low" if auction_volume is not None
                                         else "low_auction_volume_missing"),
                    )
                return None
            factors = _stock_factors(bars) if tag == "LOW_MAIN" else {}
            if trace is not None:
                trace.update(routed_tag=tag)
            return self._gate(day, previous, symbol, tag, market, factors, trace=trace)

        high_without_volume = check_high_open(
            bars, auction_price, auction_volume, valuation,
            require_auction_volume=False,
        )
        if high_without_volume and self._require_auction_volume \
                and auction_volume is None:
            self._raise_missing_auction(day, symbol)
        if high_without_volume and (
            auction_volume is not None or not self._require_auction_volume
        ):
            tag = strategy_tag("HIGH", symbol)
            if trace is not None:
                trace["routed_tag"] = tag
            return self._gate(day, previous, symbol, tag, market, {}, trace=trace)
        skipped["高开·缺竞价量" if high_without_volume else "不在低开/高开价格带"] += 1
        if trace is not None:
            trace.update(
                terminal_stage="route",
                terminal_reason=("high_auction_volume_missing" if high_without_volume
                                 else _first_failed_route(trace)),
            )
        return None

    @staticmethod
    def _raise_missing_auction(day: date, symbol: str) -> None:
        raise MissingAuctionDataError(
            f"{day} 严格回测的候选缺少集合竞价成交量：{symbol}；"
            "该数据不能用付费 09:30 分钟线替代。"
            "请选择有 QMT 09:30 或竞价逐笔覆盖的区间，"
            "或显式关闭“要求竞价成交量”运行近似版"
        )

    def _auction_volume_ok(self, bars: pl.DataFrame, auction_volume) -> bool:
        prev_volume = bars["volume"].to_list()[-1]
        if auction_volume is None:
            # 近似版：无分钟线时跳过该条过滤，差异在对账时单独归因
            return not self._require_auction_volume
        if prev_volume <= 0:
            return False
        return auction_volume / prev_volume >= LOW_MAIN_AUCTION_VOL_RATIO_MIN

    def _gate(
        self, day, previous, symbol, tag, market, factors,
        *, trace: dict[str, object] | None = None,
    ) -> Selection:
        env = market.regime(previous, previous)
        row = env.row(0, named=True) if env.height else {}
        cls = classify(tag, row, factors, thresholds=self._gate_thresholds)
        allow = gate_allow_policy(
            tag, cls, row, factors, policy=self._research_gate_policy,
            thresholds=self._gate_thresholds,
        )
        if trace is not None:
            trace.update({
                "regime_date": previous,
                "index_ma20_slope_5d": row.get("index_ma20_slope_5d"),
                "prior_limitup_nextday_return_mean": row.get(
                    "prior_limitup_nextday_return_mean"
                ),
                "market_median_return_1d": row.get("market_median_return_1d"),
                "touched_limit_up_count": row.get("touched_limit_up_count"),
                "market_advance_ratio": row.get("market_advance_ratio"),
                "stock_return_10d": factors.get("stock_return_10d"),
                "distance_to_60d_high": factors.get("distance_to_60d_high"),
                "gate_state": cls.state,
                "gate_reason": cls.reason,
                "gate_known": cls.known,
                "gate_allow": allow,
                "terminal_stage": "allowed" if allow else "gate",
                "terminal_reason": "allowed" if allow else cls.reason,
            })
        if not self._gate_enabled:
            if trace is not None:
                trace.update(gate_allow=True, terminal_stage="allowed",
                             terminal_reason="gate_disabled")
            return Selection(day, symbol, tag, cls.state,
                             f"{cls.reason}|GATE_DISABLED", True)
        if tag in self._disabled_gate_tags:
            if trace is not None:
                trace.update(gate_allow=True, terminal_stage="allowed",
                             terminal_reason="gate_disabled_tag")
            return Selection(day, symbol, tag, cls.state,
                             f"{cls.reason}|GATE_DISABLED_TAG", True)
        if self._research_gate_policy != "current":
            return Selection(
                day, symbol, tag, cls.state,
                f"{cls.reason}|RESEARCH_POLICY={self._research_gate_policy}", allow,
            )
        return Selection(day, symbol, tag, cls.state, cls.reason, allow)

    def _record_trace(self, trace: dict[str, object]) -> None:
        row = dict(trace)
        self.traces.append(row)
        if self._capture_candidate_traces:
            self.trace_history.append(row)

    def _all_symbols(self) -> list[str]:
        return list(self._listing_dates())

    def _history(
        self, symbols: Sequence[str], through: date, as_of: datetime
    ) -> dict[str, pl.DataFrame]:
        """入场判定要的历史日线，**前复权**，锚在 as_of 可见的最后一根。

        入场的每一条都在跨日比价比量：`check_left_pressure` 拿今天的高点
        比 100 根前的高点，`check_low_open` 算 60 日相对位置。中间发生
        送转，不复权就完全不可比。

        实测 301379.SZ @ 2026-07-06：2026-06-05 是 10 送 4 派 0.2，不复权
        时 2026-05-20 的 high 是 42.30、复权后是 30.05。前者高于当日
        prev_high 32.16，后者低于——`matched_i` 从 21 变成 None，
        `zyts` 从 25 变成 105，整个左压窗口都不是同一段。

        前复权而非后复权：锚在最近一根，阈值（成交额 5.5 亿等）才与当下
        的价格量纲一致。
        """
        start = date.fromordinal(max(through.toordinal() - _HISTORY_CALENDAR_DAYS, 1))
        frame = self._feed.get(
            list(symbols), start, through, as_of=as_of,
            adjustment=Adjustment.FORWARD,
        )
        if frame.height == 0:
            return {}
        return {
            key[0] if isinstance(key, tuple) else key: group.sort("dt").tail(
                LEFT_PRESSURE_HISTORY_DAYS
            )
            for key, group in frame.group_by("symbol")
        }

    def _valuations(self, market, symbols, previous) -> dict[str, dict]:
        frame = market.valuation(list(symbols), previous, previous)
        return {
            row["symbol"]: {
                "market_cap": row["market_cap"],
                "circulating_market_cap": row["circulating_market_cap"],
            }
            for row in frame.iter_rows(named=True)
        }


def _stock_factors(bars: pl.DataFrame) -> dict[str, float | None]:
    """LOW_MAIN 的 S6 个股因子（原文 L2508、L2515）。"""
    closes = bars["close"].to_list()
    highs = bars["high"].to_list()
    factors: dict[str, float | None] = {
        "stock_return_10d": None,
        "distance_to_60d_high": None,
    }
    if len(closes) >= 11 and closes[-11]:
        factors["stock_return_10d"] = closes[-1] / closes[-11] - 1.0
    if len(highs) >= 60:
        peak = max(highs[-60:])
        if peak:
            factors["distance_to_60d_high"] = closes[-1] / peak - 1.0
    return factors


def _first_failed_route(trace: Mapping[str, object]) -> str:
    """返回第一个可解释的失败条件；全部字段仍保留供多失败分析。"""
    ordered = (
        "low_history_ok", "low_auction_price_ok", "low_relative_position_ok",
        "low_amount_ok", "low_open_band_ok", "high_history_ok",
        "high_auction_price_ok", "high_avg_inc_ok", "high_amount_ok",
        "high_market_cap_ok", "high_circulating_cap_ok",
        "high_open_band_ok", "high_left_pressure_ok",
    )
    for key in ordered:
        if trace.get(key) is False:
            return key
    return "route_not_matched"
