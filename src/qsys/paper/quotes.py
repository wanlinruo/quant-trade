"""Request/response bridge between paper workers and the Windows QMT gateway."""

from __future__ import annotations

import json
import math
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, time as dt_time
from statistics import median

from qsys.live.config import StreamConfig
from qsys.live.messages import (
    Heartbeat,
    MarketIndexQuote,
    MarketOverviewSnapshot,
    MarketQuote,
    MarketSchedule,
    QuoteRequest,
    ReturnBin,
    ReturnDistribution,
    QuoteSnapshot,
)
from qsys.live.order_book import order_book_counts
from qsys.live.transport import Transport
# 新股上市初期「无涨跌幅限制」时两边各用哨兵值表达（不是价格）。只认实测见过的组合，
# 其余形态一律按真实不一致报出（#283）。Tushare stk_limit：仓库实测 up=1,000,000
# （2,283 行，见 deferred-corrections）与 2026-10-13 盘前发布的 999999.999，down=0.01；
# QMT get_instrument_detail：UpStopPrice=100000.0、DownStopPrice=0.0。
TUSHARE_UNBOUNDED = ((1_000_000.0, 0.01), (999_999.999, 0.01))
QMT_UNBOUNDED = ((100_000.0, 0.0),)
LIMIT_CHECK_SAMPLE_LIMIT = 20
LIMIT_CHECK_MISSING_SAMPLE_LIMIT = 200


def _is_sentinel(pair, sentinels) -> bool:
    return any(abs(pair[0] - up) <= 1e-6 and abs(pair[1] - down) <= 1e-6
               for up, down in sentinels)


# 行情请求/响应流只承载即时报价，消费后即无用；不裁剪会让 Windows Redis 数据集与 AOF
# 无限增长（#535：11-12 两条流各约 70 万条，used_memory 748M）。交易审计流不在此列。
QUOTE_STREAM_MAXLEN = 20_000

MARKET_INDICES = {
    "000001.SH": "上证指数",
    "399001.SZ": "深证成指",
    "399006.SZ": "创业板指",
    "000300.SH": "沪深300",
}


class QuoteUnavailable(RuntimeError):
    """QMT 行情暂时拿不到：网关超时或网关回报错误。调用方可重试。"""


class QuoteTimeout(QuoteUnavailable, TimeoutError):
    pass


def _connection_errors() -> tuple[type[BaseException], ...]:
    """传输层断连（Redis 隧道随 Windows 重启断开等）。只认连接/超时，不吞协议或数据错误。"""
    import redis.exceptions

    return (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError,
            ConnectionError)


# 09:30 前后网关最忙：既要服务全市场报价请求，又要做当日涨跌停核对与全市场概览。
# 2026-09-21 影子核心以 5 秒超时请求 41 个标的失败，当日竞价事件被判过期跳过。
# 决策事件宁可多等，也不能因为一次拥塞丢掉当天的信号。
DECISION_TIMEOUT = 20.0


class QuoteClient:
    def __init__(
        self, transport: Transport, streams: StreamConfig, *,
        consumer: str, timeout: float = 5.0,
    ) -> None:
        self._t, self._s = transport, streams
        self._consumer, self._timeout = consumer, timeout
        self._group = f"paper-quotes-{consumer}"
        self._t.ensure_group(streams.quote_snapshots, self._group)

    def request(self, symbols: Sequence[str]) -> dict[str, MarketQuote]:
        unique = sorted(set(symbols))
        if not unique:
            return {}
        try:
            return self._request(unique)
        except _connection_errors() as exc:
            # 与网关超时同属暂时拿不到行情：调用方按行情中断时限重试并从库重建（#636）。
            raise QuoteUnavailable(f"Redis 连接中断：{exc}") from exc

    def _request(self, unique: list[str]) -> dict[str, MarketQuote]:
        # This stream fans every client's responses out to every consumer
        # group.  A long-idle/restarted client must not spend its five-second
        # request budget replaying thousands of responses that can no longer
        # belong to an outstanding call.  Reset before publishing our request,
        # so only responses created after this point are eligible.
        self._t.reset_group(self._s.quote_snapshots, self._group)
        request_id = uuid.uuid4().hex
        self._t.append(self._s.quote_requests, QuoteRequest(
            request_id=request_id, symbols=unique, requested_at=datetime.now()
        ).to_payload(), maxlen=QUOTE_STREAM_MAXLEN)
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            for message in self._t.read_group(
                self._s.quote_snapshots, self._group, self._consumer, count=100
            ):
                self._t.ack(self._s.quote_snapshots, self._group, message.id)
                snapshot = QuoteSnapshot.from_payload(message.payload)
                if snapshot.request_id == request_id:
                    return self._unwrap(snapshot)
            time.sleep(0.05)
        raise QuoteTimeout(f"QMT 行情请求超时（{len(unique)} 个标的）")

    @staticmethod
    def _unwrap(snapshot: QuoteSnapshot) -> dict[str, MarketQuote]:
        if snapshot.error:
            raise QuoteUnavailable(f"QMT 行情错误: {snapshot.error}")
        # ``at`` 是交易所源时间；集合竞价结束后的最终一笔会停在 09:25:00，
        # 不能拿它判断这次请求本身是否新鲜。把响应发布时间作为传输元数据随
        # quote 带回，定价层仍会分别校验源时间与响应时间。
        return {
            symbol: quote.model_copy(update={"received_at": snapshot.published_at})
            for symbol, quote in snapshot.quotes.items()
        }


class MarketGateway:
    """Read-only gateway. The provider callable is the only QMT-specific seam."""

    def __init__(
        self, transport: Transport, streams: StreamConfig,
        provider: Callable[[Sequence[str]], dict[str, MarketQuote]], *,
        group: str = "market-gateway", consumer: str = "market-1",
    ) -> None:
        self._t, self._s, self._provider = transport, streams, provider
        self._group, self._consumer = group, consumer
        self._t.ensure_group(streams.quote_requests, group)
        # 当日 stk_limit 与 QMT 的核对进度：(交易日, 待核对标的, 已核对结果)
        self._limit_check: tuple[date, list[str], list[dict]] | None = None
        # 最近一次全推快照的 (盘口覆盖比例, 快照时刻)，写入行情心跳（#651）。
        self._order_book: tuple[float, datetime] | None = None
        self._limit_checked: date | None = None

    def run_once(self) -> int:
        handled = 0
        for message in self._t.read_group(
            self._s.quote_requests, self._group, self._consumer, count=50
        ):
            handled += 1
            try:
                request = QuoteRequest.from_payload(message.payload)
                try:
                    quotes = self._provider(request.symbols)
                    response = QuoteSnapshot(
                        request_id=request.request_id, published_at=datetime.now(),
                        quotes=quotes,
                    )
                except Exception as exc:
                    response = QuoteSnapshot(
                        request_id=request.request_id, published_at=datetime.now(),
                        quotes={}, error=str(exc),
                    )
                self._t.append(self._s.quote_snapshots, response.to_payload(),
                               maxlen=QUOTE_STREAM_MAXLEN)
            finally:
                self._t.ack(self._s.quote_requests, self._group, message.id)
        return handled

    def check_limits_step(
        self, detail: Callable[[Sequence[str]], Mapping[str, tuple]], day: date,
        *, batch: int = 500, time_budget_s: float | None = None, sub_batch: int = 20,
        clock: Callable[[], float] = time.monotonic,
    ) -> bool:
        """把盘前发布的 Tushare stk_limit 与 QMT 合约详情逐只核对，每次只做一批。

        分批是为了不卡住行情请求：`get_instrument_detail` 实测约 0.6 ms/只，
        全市场一次做完约 3 秒，逼近模拟盘的 5 秒行情超时。若盘前 QMT RPC 变慢，
        可通过 ``time_budget_s`` 与 ``sub_batch`` 在预算耗尽后提前让出主循环，
        避免心跳与实时报价请求被饿死（#823）。QMT 只作核对，不替代直取价（D-19）。
        返回当日核对是否已完成。
        """
        if not isinstance(batch, int) or isinstance(batch, bool) or batch < 1:
            raise ValueError("batch must be an int >= 1")
        if not isinstance(sub_batch, int) or isinstance(sub_batch, bool) or sub_batch < 1:
            raise ValueError("sub_batch must be an int >= 1")
        if time_budget_s is not None and (
            isinstance(time_budget_s, bool)
            or not isinstance(time_budget_s, (int, float))
            or not math.isfinite(time_budget_s)
            or time_budget_s <= 0
        ):
            raise ValueError("time_budget_s must be finite and positive")
        if self._limit_checked == day:
            return True
        if self._limit_check is None or self._limit_check[0] != day:
            raw = self._t.get_key(f"{self._s.price_limits}:{day:%Y%m%d}")
            if not raw:
                return False
            published = json.loads(raw)
            self._limit_check = (day, sorted(published), [])
            self._limit_published = published
        _, pending, results = self._limit_check
        deadline = (clock() + time_budget_s) if time_budget_s is not None else None
        remaining_in_step = batch
        step_size = min(sub_batch, batch) if deadline is not None else batch
        while pending and remaining_in_step > 0:
            take = min(step_size, remaining_in_step, len(pending))
            chunk = pending[:take]
            qmt = detail(chunk)
            batch_rows = []
            for symbol in chunk:
                up, down = self._limit_published[symbol]
                got = qmt.get(symbol)
                batch_rows.append({"symbol": symbol, "tushare": [up, down],
                                   "qmt": list(got) if got else None})
            results.extend(batch_rows)
            del pending[:take]
            remaining_in_step -= take
            if deadline is not None and pending and clock() >= deadline:
                break
        if pending:
            return False
        if len(results) != len(self._limit_published):
            expected_count = len(self._limit_published)
            self._limit_check = None
            raise RuntimeError(
                f"limit check incomplete: checked {len(results)} != expected {expected_count}"
            )
        missing = [r for r in results if r["qmt"] is None or None in r["qmt"]]
        compared = [r for r in results if r not in missing]
        unbounded = [
            r for r in compared
            if _is_sentinel(r["tushare"], TUSHARE_UNBOUNDED) and _is_sentinel(r["qmt"], QMT_UNBOUNDED)
        ]
        mismatched = [
            r for r in compared if r not in unbounded
            and (abs(r["qmt"][0] - r["tushare"][0]) > 1e-6 or abs(r["qmt"][1] - r["tushare"][1]) > 1e-6)
        ]
        report = {"session": str(day), "checked_at": datetime.now().isoformat(timespec="seconds"),
                  "checked": len(results), "missing_in_qmt": len(missing),
                  "mismatched": len(mismatched), "unbounded_equivalent": len(unbounded),
                  "samples": mismatched[:LIMIT_CHECK_SAMPLE_LIMIT],
                  "missing_samples": missing[:LIMIT_CHECK_MISSING_SAMPLE_LIMIT]}
        self._t.set_key(f"{self._s.price_limits}_check:{day:%Y%m%d}", json.dumps(report))
        self._limit_checked, self._limit_check = day, None
        return True

    def beat(
        self,
        *,
        expected_interval_s: float | None = None,
        phase: str | None = None,
        at: datetime | None = None,
        activity: str | None = None,
        event_key: str | None = None,
        event_phase: str | None = None,
        event_started_at: datetime | None = None,
        event_timeout_s: float | None = None,
        event_timed_out: bool = False,
    ) -> None:
        ob = self._order_book
        self._t.set_key(
            f"{self._s.heartbeat}:market",
            Heartbeat(
                source="market", at=at or datetime.now(),
                expected_interval_s=expected_interval_s, phase=phase,
                activity=activity,
                event_key=event_key,
                event_phase=event_phase,
                event_started_at=event_started_at,
                event_timeout_s=event_timeout_s,
                event_timed_out=event_timed_out,
                order_book_ratio=ob[0] if ob else None,
                order_book_at=ob[1] if ob else None,
            ).model_dump_json(),
        )

    def publish_overview(
        self, quotes: dict[str, MarketQuote], *, now: datetime | None = None,
        expected_symbols: Sequence[str] | None = None,
        universe_source: str | None = None, universe_session: date | None = None,
    ) -> MarketOverviewSnapshot:
        moment = now or datetime.now()
        raw = self._t.get_key(f"{self._s.price_limits}:{moment:%Y%m%d}")
        limits = json.loads(raw) if raw else {}
        snapshot = build_market_overview(
            quotes, limits=limits, now=moment, expected_symbols=expected_symbols,
            universe_source=universe_source, universe_session=universe_session,
        )
        self._t.set_key(self._s.market_snapshot, snapshot.model_dump_json())
        return snapshot

    def publish_latest_quotes(
        self, quotes: dict[str, MarketQuote], *, now: datetime | None = None,
    ) -> QuoteSnapshot:
        """原子覆盖稳定实时快照；空响应不覆盖最后一份可审计状态。"""
        if not quotes:
            raise QuoteUnavailable("QMT 最新行情为空，保留上一快照")
        moment = now or datetime.now()
        snapshot = QuoteSnapshot(
            request_id="latest", published_at=moment, quotes=quotes,
        )
        booked, valid = order_book_counts(quotes)
        self._order_book = (booked / valid, moment) if valid else None
        self._t.set_key(self._s.quote_latest, snapshot.model_dump_json())
        return snapshot

    def publish_schedule(self, schedule: MarketSchedule) -> None:
        self._t.set_key(self._s.market_schedule, schedule.model_dump_json())


def build_market_schedule(
    now: datetime, sessions: Sequence[date],
) -> MarketSchedule:
    """Return the market-overview refresh window and its next useful start."""
    trading_days = sorted(set(sessions))
    today = now.date()
    is_trading_day = today in trading_days
    # Start before call auction so operators can confirm that the full market
    # feed is ready, and keep refreshing briefly after the close so the final
    # 15:00 ticks are guaranteed to replace the last intraday snapshot.
    morning = (datetime.combine(today, dt_time(9, 0)),
               datetime.combine(today, dt_time(11, 30)))
    afternoon = (datetime.combine(today, dt_time(13, 0)),
                 datetime.combine(today, dt_time(15, 30)))
    is_open = is_trading_day and (
        morning[0] <= now <= morning[1] or afternoon[0] <= now <= afternoon[1]
    )
    next_open: datetime | None = None
    if not is_open:
        if is_trading_day and now < morning[0]:
            next_open = morning[0]
        elif is_trading_day and morning[1] < now < afternoon[0]:
            next_open = afternoon[0]
        else:
            next_day = next((day for day in trading_days if day > today), None)
            if next_day is not None:
                next_open = datetime.combine(next_day, dt_time(9, 0))
    return MarketSchedule(
        checked_at=now, is_trading_day=is_trading_day,
        is_open=is_open, next_open_at=next_open,
    )


def build_market_overview(
    quotes: dict[str, MarketQuote], *,
    limits: Mapping[str, Sequence[float]] | None = None,
    now: datetime | None = None,
    expected_symbols: Sequence[str] | None = None,
    universe_source: str | None = None, universe_session: date | None = None,
) -> MarketOverviewSnapshot:
    """Aggregate one QMT full-market tick without persisting intraday facts.

    涨跌停价只认 `limits`——盘前发布的当日 Tushare stk_limit（D-19）。
    QMT get_full_tick 不给涨跌停价；缺直取价的标的不计入涨停/跌停/触板/炸板，
    只计入 `limit_price_missing_count`，不按板块档位自算。
    """
    published_at = now or datetime.now()
    from qsys.data.quality.market_coverage import equity_market, market_coverage, quote_state
    coverage = market_coverage(
        quotes, expected_symbols, universe_source=universe_source,
        universe_session=universe_session, now=published_at,
    )
    limits = limits or {}
    indices: list[MarketIndexQuote] = []
    for symbol, name in MARKET_INDICES.items():
        quote = quotes.get(symbol)
        if quote is None or quote.price <= 0 or quote.prev_close <= 0:
            continue
        indices.append(MarketIndexQuote(
            symbol=symbol, name=name, price=quote.price,
            change_pct=quote.price / quote.prev_close - 1.0,
            amount=quote.amount,
        ))

    stocks = []
    expected_set = set(expected_symbols) if expected_symbols is not None else None
    for symbol, quote in quotes.items():
        if symbol in MARKET_INDICES or quote.suspended:
            continue
        if expected_set is not None and (
            symbol not in expected_set or equity_market(symbol) is None
            or quote_state(symbol, quote, published_at) != "valid"
        ):
            continue
        if quote.price <= 0 or quote.prev_close <= 0:
            continue
        stocks.append(quote)

    if not stocks:
        # 缺行情不能发布为全零市场事实；保留旧快照及其真实时刻。
        raise QuoteUnavailable("本次请求没有有效股票报价，保留上一概览")

    returns = [q.price / q.prev_close - 1.0 for q in stocks]
    advance = sum(value > 0 for value in returns)
    decline = sum(value < 0 for value in returns)
    flat = len(returns) - advance - decline
    priced = [((float(limits[q.symbol][0]), float(limits[q.symbol][1])), q)
              for q in stocks if q.symbol in limits]
    # 价格落在涨停价但卖一仍有余量，不是封板（002631.SZ 2026-09-18）。
    # 封板须有直取盘口证据：卖一无量且买一挂在涨停价、买一有量（跌停对称）。
    # 两侧量都为 0 时无法区分"QMT 未给盘口"与"真实为 0"（全推设为最新价时
    # 五档恒为 0，#651），记为封板未知，不计入涨停/跌停，也不算炸板（#647）。
    up_states = [_limit_state(q, upper, side="up") for (upper, _), q in priced]
    down_states = [_limit_state(q, lower, side="down") for (_, lower), q in priced]
    sealed_up = {q.symbol for q, s in zip((q for _, q in priced), up_states, strict=True) if s == "sealed"}
    sealed_down = {q.symbol for q, s in zip((q for _, q in priced), down_states, strict=True) if s == "sealed"}
    limit_up = up_states.count("sealed")
    limit_down = down_states.count("sealed")
    touched = sum(q.high >= upper - 1e-6 for (upper, _), q in priced)
    broken = sum(
        q.high >= upper - 1e-6 and state not in ("sealed", "unknown")
        for ((upper, _), q), state in zip(priced, up_states, strict=True)
    )
    directional = advance + decline
    return MarketOverviewSnapshot(
        session=published_at.date(), published_at=published_at, indices=indices,
        valid_stock_count=len(stocks), advance_count=advance,
        decline_count=decline, flat_count=flat, limit_up_count=limit_up,
        limit_down_count=limit_down, touched_limit_up_count=touched,
        broken_board_count=broken,
        broken_board_rate=broken / touched if touched else 0.0,
        market_advance_ratio=advance / directional if directional else 0.0,
        market_median_return_1d=median(returns) if returns else 0.0,
        market_total_money=sum(q.amount for q in stocks),
        limit_price_missing_count=len(stocks) - len(priced),
        limit_up_unknown_count=up_states.count("unknown"),
        limit_down_unknown_count=down_states.count("unknown"),
        coverage=coverage,
        return_distribution=return_distribution(
            returns, [q.symbol in sealed_up for q in stocks], [q.symbol in sealed_down for q in stocks]),
    )


# 涨跌幅分布档位（#675，与 Web 原型一致）。数值档：(kind, label, lower, upper, lower_inc, upper_inc)。
RETURN_RANGES: tuple[tuple[str, str, float | None, float | None, bool, bool], ...] = (
    ("range", "−7%以下", None, -0.07, False, False),
    ("range", "−7~−5", -0.07, -0.05, True, False),
    ("range", "−5~−3", -0.05, -0.03, True, False),
    ("range", "−3~0", -0.03, 0.0, True, False),
    ("flat", "平", 0.0, 0.0, True, True),
    ("range", "0~3", 0.0, 0.03, False, False),
    ("range", "3~5", 0.03, 0.05, True, False),
    ("range", "5~7", 0.05, 0.07, True, False),
    ("range", "7%以上", 0.07, None, True, False),
)


def _in_range(value: float, lower, upper, lower_inc: bool, upper_inc: bool) -> bool:
    if lower is not None and (value < lower or (value == lower and not lower_inc)):
        return False
    if upper is not None and (value > upper or (value == upper and not upper_inc)):
        return False
    return True


def return_distribution(returns: Sequence[float], sealed_up: Sequence[bool],
                        sealed_down: Sequence[bool]) -> ReturnDistribution:
    """有效股票分档计数（直取价的纯派生）。封板涨停 / 跌停单列；其余按涨跌幅落入唯一数值档。"""
    counts = [0] * len(RETURN_RANGES)
    up = down = 0
    for value, is_up, is_down in zip(returns, sealed_up, sealed_down, strict=True):
        if is_up:
            up += 1
            continue
        if is_down:
            down += 1
            continue
        # 价格以分计，price/prev_close−1 的浮点表示误差会让恰在档界的值（如 9.5/10−1）越界；
        # 先舍入到 1e-10 再判档，这是确定性算术，不改变任何非边界值的归属。
        value = round(value, 10)
        hits = [i for i, (_, _, lo, hi, li, ui) in enumerate(RETURN_RANGES) if _in_range(value, lo, hi, li, ui)]
        if len(hits) != 1:
            raise ValueError(f"return {value!r} does not fall in exactly one bin")
        counts[hits[0]] += 1
    bins = [ReturnBin(kind="limit_down", label="跌停", lower=None, upper=None,
                      lower_inclusive=False, upper_inclusive=False, count=down)]
    bins += [ReturnBin(kind=k, label=label, lower=lo, upper=hi, lower_inclusive=li, upper_inclusive=ui, count=n)
             for (k, label, lo, hi, li, ui), n in zip(RETURN_RANGES, counts, strict=True)]
    bins.append(ReturnBin(kind="limit_up", label="涨停", lower=None, upper=None,
                          lower_inclusive=False, upper_inclusive=False, count=up))
    total = sum(b.count for b in bins)
    if total != len(returns):
        raise ValueError("distribution total differs from sample count")
    return ReturnDistribution(sample_count=total, bins=bins)


def _limit_state(quote: MarketQuote, price: float, *, side: str) -> str:
    """涨/跌停价上的封板状态：sealed / open / unknown / away。"""
    if abs(quote.price - price) > 1e-6:
        return "away"
    queue_price, queue, against = (
        (quote.bid1, quote.bid1_volume, quote.ask1_volume) if side == "up"
        else (quote.ask1, quote.ask1_volume, quote.bid1_volume))
    if against > 0:
        return "open"
    if queue > 0 and abs(queue_price - price) <= 1e-6:
        return "sealed"
    return "unknown"
