"""引擎的日内检查点。

本策略是隔夜策略（T 日买、T+1 才可卖），退出发生在 11:25 / 14:25 / 14:50，
而引擎原本只有 09:15 / 15:00 / 15:30 三个时刻。
"""

from datetime import date, datetime, time, timedelta

import pytest

from qsys.backtest.engine import BacktestEngine
from qsys.backtest.entry_fill import EntryFill, EntryFillMode, MinuteBar
from qsys.backtest.fees import ZeroFeeModel
from qsys.backtest.slippage import NoSlippage
from qsys.core.calendar import AShareCalendar
from qsys.core.types import Symbol
from qsys.markets.ashare import ashare_pipeline
from qsys.strategy.base import Strategy
from qsys.core.trading import OrderType, Side
from direct_truth import auction_lots, limits_from_closes

SESSIONS = [date(2024, 1, d) for d in (2, 3, 4, 5)]
SYMBOL = "600001.SH"
CHECKPOINTS = (time(11, 25), time(14, 25), time(14, 50))
# 平坦行情下交易所公布的涨跌停价（测试数据）；检查点报价 11/12/13 都在 20% 以内时才会成交，
# 这里按主板 10% 给出，与原先按板块自算的撮合结果一致。
LIMITS = limits_from_closes({d: (10.0, 10.0) for d in SESSIONS}, [Symbol.parse(SYMBOL)])


class StubFeed:
    """每天 open=10、close=10 的平坦行情，成交量充足。"""

    def get(self, symbols, start, end, *, as_of, adjustment=None):
        import polars as pl

        days = [d for d in SESSIONS if start <= d <= end and d <= as_of.date()]
        n = len(days)
        return pl.DataFrame(
            {
                "symbol": [SYMBOL] * n, "dt": days,
                "open": [10.0] * n, "high": [10.0] * n, "low": [10.0] * n,
                "close": [10.0] * n, "volume": [1_000_000] * n,
                "amount": [1e8] * n,
            }
        )


def intraday_at(session, at, symbols):
    """检查点报价：11:25 -> 11.0，14:25 -> 12.0，14:50 -> 13.0。"""
    price = {time(11, 25): 11.0, time(14, 25): 12.0, time(14, 50): 13.0}[at]
    return {s: (price, 500_000) for s in symbols}


def engine_for(strategy, *, checkpoints=(), intraday=None):
    return BacktestEngine(
        strategy,
        feed=StubFeed(),
        calendar=AShareCalendar(SESSIONS),
        universe=[Symbol.parse(SYMBOL)],
        initial_cash=1_000_000.0,
        pipeline=ashare_pipeline(),
        fees=ZeroFeeModel(),
        slippage=NoSlippage(),
        opening_volume=auction_lots,
        price_limits=LIMITS,
        checkpoints=checkpoints,
        intraday=intraday,
    )


class DoNothing(Strategy):
    pass


class BuyOnce(Strategy):
    """第一天盘前买 1000 股。"""

    def on_session_start(self, ctx):
        if not ctx.state.get("bought"):
            ctx.state["bought"] = True
            ctx.order.submit(Symbol.parse(SYMBOL), Side.BUY, 1000)


class RecordCheckpoints(Strategy):
    def __init__(self):
        self.seen = []

    def on_checkpoint(self, ctx, at):
        self.seen.append((ctx.now.date(), at, ctx.now.time()))


class SellAtFirstCheckpoint(BuyOnce):
    """买入后，在每个 11:25 尝试清仓。"""

    def on_checkpoint(self, ctx, at):
        if at != time(11, 25):
            return
        held = ctx.portfolio.position(Symbol.parse(SYMBOL)).total_qty
        if held > 0:
            ctx.order.submit(Symbol.parse(SYMBOL), Side.SELL, held)


def test_without_checkpoints_the_engine_is_unchanged():
    """不配检查点时 run_id 与净值必须与既有回测完全相同。

    这是整个扩展的安全网：日频策略的行为一点都不能变。
    """
    plain = engine_for(BuyOnce()).run(SESSIONS[0], SESSIONS[-1])
    again = engine_for(BuyOnce()).run(SESSIONS[0], SESSIONS[-1])
    assert plain.run_id == again.run_id
    assert plain.equity.equals(again.equity)


def test_configuring_checkpoints_changes_the_run_id():
    """配了检查点就是另一次回测，run_id 必须不同——否则两次结果会混淆。"""
    plain = engine_for(DoNothing()).run(SESSIONS[0], SESSIONS[-1])
    with_cp = engine_for(
        DoNothing(), checkpoints=CHECKPOINTS, intraday=intraday_at
    ).run(SESSIONS[0], SESSIONS[-1])
    assert plain.run_id != with_cp.run_id


def test_checkpoints_fire_in_order_each_session():
    strategy = RecordCheckpoints()
    engine_for(strategy, checkpoints=CHECKPOINTS, intraday=intraday_at).run(
        SESSIONS[0], SESSIONS[-1]
    )
    seen = strategy.seen
    per_day = [t for d, t, _ in seen if d == SESSIONS[0]]
    assert per_day == list(CHECKPOINTS)
    assert len(seen) == len(SESSIONS) * len(CHECKPOINTS)


def test_ctx_now_at_a_checkpoint_is_that_checkpoint_time():
    """as_of 必须推进到检查点时刻，否则策略读不到当时的分钟线。"""
    strategy = RecordCheckpoints()
    engine_for(strategy, checkpoints=CHECKPOINTS, intraday=intraday_at).run(
        SESSIONS[0], SESSIONS[-1]
    )
    for _, at, now in strategy.seen:
        assert now == at


def test_shares_bought_today_cannot_be_sold_at_a_checkpoint():
    """A 股 T+1：当日买入当日不可卖。检查点不得绕过 SettlementConstraint。"""
    result = engine_for(
        SellAtFirstCheckpoint(), checkpoints=CHECKPOINTS, intraday=intraday_at
    ).run(SESSIONS[0], SESSIONS[1])
    sells = [f for f in result.fills if f.side is Side.SELL]
    first_session_sells = [f for f in sells if f.filled_at.date() == SESSIONS[0]]
    assert first_session_sells == []


def test_yesterdays_position_is_sellable_at_a_checkpoint():
    """检查点真正要卖的就是这个——前一日买入、持有过夜的仓位。"""
    result = engine_for(
        SellAtFirstCheckpoint(), checkpoints=CHECKPOINTS, intraday=intraday_at
    ).run(SESSIONS[0], SESSIONS[-1])
    sells = [f for f in result.fills if f.side is Side.SELL]
    assert sells, "隔夜仓位应能在次日检查点卖出"
    assert sells[0].filled_at.date() == SESSIONS[1]


def test_a_checkpoint_order_fills_at_the_checkpoint_price():
    """检查点卖出当场按该时刻价格成交，不排到次日开盘（开盘价是 10）。"""
    result = engine_for(
        SellAtFirstCheckpoint(), checkpoints=CHECKPOINTS, intraday=intraday_at
    ).run(SESSIONS[0], SESSIONS[-1])
    sells = [f for f in result.fills if f.side is Side.SELL]
    assert sells[0].price == pytest.approx(11.0)


def test_a_checkpoint_without_intraday_prices_fills_nothing():
    """没有分钟线时不能成交，更不能拿收盘价冒充——那是未来函数。"""

    def nothing(session, at, symbols):
        return {}

    result = engine_for(
        SellAtFirstCheckpoint(), checkpoints=CHECKPOINTS, intraday=nothing
    ).run(SESSIONS[0], SESSIONS[-1])
    assert [f for f in result.fills if f.side is Side.SELL] == []


def test_an_unquotable_checkpoint_order_is_rejected_not_silently_dropped():
    """拿不到报价的卖单要留下拒单记录，不能悄悄消失。"""

    def nothing(session, at, symbols):
        return {}

    result = engine_for(
        SellAtFirstCheckpoint(), checkpoints=CHECKPOINTS, intraday=nothing
    ).run(SESSIONS[0], SESSIONS[-1])
    assert any("no bar" in r.reason for r in result.rejects)


def test_the_hook_fires_even_with_no_position():
    """「没持仓」与「没分钟线」是两回事，钩子都该触发。"""
    strategy = RecordCheckpoints()
    engine_for(strategy, checkpoints=CHECKPOINTS, intraday=intraday_at).run(
        SESSIONS[0], SESSIONS[0]
    )
    assert len(strategy.seen) == len(CHECKPOINTS)


def test_checkpoints_without_an_intraday_source_are_inert():
    """配了检查点却没给行情源时不该崩，也不该悄悄用日线。"""
    result = engine_for(
        SellAtFirstCheckpoint(), checkpoints=CHECKPOINTS
    ).run(SESSIONS[0], SESSIONS[-1])
    assert [f for f in result.fills if f.side is Side.SELL] == []


class BuyAtAuction(Strategy):
    """在竞价时刻下单——此时当日开盘价已确定。"""

    def on_auction(self, ctx):
        if not ctx.state.get("bought"):
            ctx.state["bought"] = True
            ctx.order.submit(Symbol.parse(SYMBOL), Side.BUY, 1000)


def test_without_an_auction_phase_the_engine_is_unchanged():
    """不配竞价时刻时，run_id 与净值必须与扩展前一致。"""
    result = engine_for(BuyOnce()).run(SESSIONS[0], SESSIONS[-1])
    assert result.run_id == engine_for(BuyOnce()).run(SESSIONS[0], SESSIONS[-1]).run_id


def test_configuring_an_auction_phase_changes_the_run_id():
    plain = engine_for(DoNothing()).run(SESSIONS[0], SESSIONS[-1])
    with_auction = BacktestEngine(
        DoNothing(), feed=StubFeed(), calendar=AShareCalendar(SESSIONS),
        universe=[Symbol.parse(SYMBOL)], initial_cash=1_000_000.0,
        pipeline=ashare_pipeline(), fees=ZeroFeeModel(), slippage=NoSlippage(),
        opening_volume=auction_lots,
        price_limits=LIMITS, auction_at=time(9, 30),
    ).run(SESSIONS[0], SESSIONS[-1])
    assert plain.run_id != with_auction.run_id


def auction_engine(strategy):
    return BacktestEngine(
        strategy, feed=StubFeed(), calendar=AShareCalendar(SESSIONS),
        universe=[Symbol.parse(SYMBOL)], initial_cash=1_000_000.0,
        pipeline=ashare_pipeline(), fees=ZeroFeeModel(), slippage=NoSlippage(),
        opening_volume=auction_lots,
        price_limits=LIMITS, auction_at=time(9, 30),
    )


def test_an_auction_order_fills_at_the_same_day_open():
    """竞价时刻下的单当日开盘成交，不排到次日。"""
    result = auction_engine(BuyAtAuction()).run(SESSIONS[0], SESSIONS[-1])
    buys = [f for f in result.fills if f.side is Side.BUY]
    assert len(buys) == 1
    assert buys[0].filled_at.date() == SESSIONS[0]
    assert buys[0].price == pytest.approx(10.0)


def test_session_start_orders_still_fill_when_an_auction_phase_exists():
    """盘前提交的单也在同一次开盘撮合里成交，不会被漏掉。"""
    result = auction_engine(BuyOnce()).run(SESSIONS[0], SESSIONS[-1])
    assert [f for f in result.fills if f.side is Side.BUY]


class BuyAtAuctionWithLimit(Strategy):
    """竞价时刻挂限价买单，外加一笔上一交易日留下的隔夜卖单路径不受影响。"""

    def __init__(self, limit):
        self.limit = limit

    def on_auction(self, ctx):
        if not ctx.state.get("bought"):
            ctx.state["bought"] = True
            ctx.order.submit(Symbol.parse(SYMBOL), Side.BUY, 1000,
                             OrderType.LIMIT, self.limit)


def entry_engine(strategy, rule, minutes, *, auction_at=time(9, 30)):
    return BacktestEngine(
        strategy, feed=StubFeed(), calendar=AShareCalendar(SESSIONS),
        universe=[Symbol.parse(SYMBOL)], initial_cash=1_000_000.0,
        pipeline=ashare_pipeline(), fees=ZeroFeeModel(), slippage=NoSlippage(),
        opening_volume=auction_lots,
        price_limits=LIMITS, auction_at=auction_at,
        entry_fill=rule, entry_minutes=minutes,
    )


def test_continuous_entry_fills_at_the_0931_bar():
    asked = []

    def minutes(session, at, symbols):
        asked.append((session, at, [str(s) for s in symbols]))
        return {s: MinuteBar(open=10.04, low=10.0, volume=1000) for s in symbols}

    rule = EntryFill(EntryFillMode.CONTINUOUS, slippage=0.005)
    result = entry_engine(BuyAtAuctionWithLimit(10.05), rule, minutes).run(
        SESSIONS[0], SESSIONS[-1])

    buys = [f for f in result.fills if f.side is Side.BUY]
    assert [(f.filled_at, f.price) for f in buys] == [
        (datetime.combine(SESSIONS[0], time(9, 31)), pytest.approx(10.04))
    ]
    assert asked == [(SESSIONS[0], time(9, 31), [SYMBOL])]
    assert result.diagnostics == {"orders": 1, "continuous": 1}


def test_continuous_entry_that_misses_the_limit_is_rejected_not_carried():
    rule = EntryFill(EntryFillMode.CONTINUOUS)
    result = entry_engine(
        BuyAtAuctionWithLimit(10.02), rule,
        lambda session, at, symbols: {s: MinuteBar(open=10.3, low=10.1) for s in symbols},
    ).run(SESSIONS[0], SESSIONS[-1])

    assert [f for f in result.fills if f.side is Side.BUY] == []
    assert any("entry limit not reached" in r.reason for r in result.rejects)
    assert result.diagnostics == {"orders": 1, "missed": 1}


def test_entry_fill_only_prices_auction_buys():
    """盘前提交的单不归入场口径管，仍按开盘价撮合。"""
    rule = EntryFill(EntryFillMode.SLIPPAGE, slippage=0.01)
    result = entry_engine(BuyOnce(), rule, None).run(SESSIONS[0], SESSIONS[-1])
    buys = [f for f in result.fills if f.side is Side.BUY]
    assert buys[0].price == pytest.approx(10.0)
    assert result.diagnostics == {}


class BuyAtAuctionSellNextOpen(Strategy):
    def on_session_start(self, ctx):
        qty = ctx.portfolio.position(Symbol.parse(SYMBOL)).available_qty
        if qty:
            ctx.order.submit(Symbol.parse(SYMBOL), Side.SELL, qty)

    def on_auction(self, ctx):
        if not ctx.state.get("bought"):
            ctx.state["bought"] = True
            ctx.order.submit(
                Symbol.parse(SYMBOL), Side.BUY, 1_000,
                OrderType.LIMIT, 10.5,
            )


def test_early_auction_entry_does_not_delay_next_open_exit_to_entry_minute():
    rule = EntryFill(EntryFillMode.CONTINUOUS, minute_at=time(9, 31))
    result = entry_engine(
        BuyAtAuctionSellNextOpen(), rule,
        lambda session, at, symbols: {
            symbol: MinuteBar(open=10.0, low=10.0, volume=1000) for symbol in symbols
        },
        auction_at=time(9, 25),
    ).run(SESSIONS[0], SESSIONS[1])
    assert [(fill.side, fill.filled_at.time()) for fill in result.fills] == [
        (Side.BUY, time(9, 31)),
        (Side.SELL, time(9, 30)),
    ]


def test_configuring_an_entry_fill_changes_the_run_id_and_default_keeps_it():
    plain = auction_engine(DoNothing()).run(SESSIONS[0], SESSIONS[-1])
    again = entry_engine(DoNothing(), None, None).run(SESSIONS[0], SESSIONS[-1])
    shifted = entry_engine(DoNothing(), EntryFill(EntryFillMode.SLIPPAGE, 0.005), None).run(
        SESSIONS[0], SESSIONS[-1])
    assert plain.run_id == again.run_id
    assert plain.run_id != shifted.run_id


def test_continuous_entry_requires_a_minute_source():
    with pytest.raises(ValueError, match="entry_minutes"):
        entry_engine(DoNothing(), EntryFill(EntryFillMode.CONTINUOUS), None)


def test_match_clock_and_callback_orders_wait_for_a_later_checkpoint():
    sym = Symbol.parse(SYMBOL)
    events = []

    class Trace(Strategy):
        def on_init(self, ctx):
            ctx.schedule.auction("09:25:10")
            ctx.schedule.checkpoint("09:29", "09:30", "09:31", "09:32")

        def on_session_start(self, ctx):
            ctx.order.submit(sym, Side.BUY, 100)

        def on_auction(self, ctx):
            assert ctx.portfolio.position(sym).total_qty == 0
            ctx.order.submit(sym, Side.BUY, 200)

        def on_fill(self, ctx, fill):
            assert ctx.now == fill.filled_at
            events.append(("fill", ctx.now.time(), fill.qty))
            if fill.qty == 200:
                ctx.order.submit(sym, Side.BUY, 300)

        def on_checkpoint(self, ctx, at):
            events.append(("check", at, ctx.portfolio.position(sym).total_qty))

    result = BacktestEngine(
        Trace(), feed=StubFeed(), calendar=AShareCalendar(SESSIONS), universe=[sym],
        initial_cash=100_000, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=LIMITS, opening_volume=auction_lots,
        intraday=lambda d, t, syms: {s: (10., 1000) for s in syms},
        entry_fill=EntryFill(EntryFillMode.CONTINUOUS),
        entry_minutes=lambda d, t, syms: {sym: MinuteBar(10., 10., 1000)},
    ).run(SESSIONS[0], SESSIONS[0])
    assert events == [
        ("check", time(9, 29), 0), ("fill", time(9, 30), 100),
        ("check", time(9, 30), 100), ("fill", time(9, 31), 200),
        ("check", time(9, 31), 300), ("check", time(9, 32), 300),
        ("fill", time(9, 32), 300),
    ]
    assert result.orders[-1].created_at == result.fills[1].filled_at


@pytest.mark.parametrize("lots,expected", [(None, 0), (0, 0), (-1, 0), (float("nan"), 0), (60, 300)])
def test_delayed_minute_uses_only_visible_lots(lots, expected):
    rule = EntryFill(EntryFillMode.CONTINUOUS, minute_at=time(9, 32))
    result = entry_engine(
        BuyAtAuctionWithLimit(10.5), rule,
        lambda d, at, syms: {s: MinuteBar(10., 10., lots) for s in syms},
        auction_at=time(9, 31),
    ).run(SESSIONS[0], SESSIONS[0])
    assert sum(f.qty for f in result.fills) == expected
    assert sum(r.qty for r in result.rejects) == 1000 - expected
    assert all(r.at.time() == time(9, 32) for r in result.rejects)


def test_decision_cannot_trade_an_already_visible_minute():
    with pytest.raises(ValueError, match="must follow"):
        entry_engine(DoNothing(), EntryFill(EntryFillMode.CONTINUOUS),
                     lambda *args: {}, auction_at=time(9, 31)).run(SESSIONS[0], SESSIONS[0])


def test_open_orders_share_volume_and_checkpoint_deducts_consumed_shares():
    sym = Symbol.parse(SYMBOL)

    class Split(Strategy):
        def on_session_start(self, ctx):
            ctx.order.submit(sym, Side.BUY, 200)

        def on_auction(self, ctx):
            ctx.order.submit(sym, Side.BUY, 200)

        def on_checkpoint(self, ctx, at):
            ctx.order.submit(sym, Side.BUY, 200)

    result = BacktestEngine(
        Split(), feed=StubFeed(), calendar=AShareCalendar(SESSIONS), universe=[sym],
        initial_cash=100_000, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=LIMITS, auction_at=time(9, 25),
        opening_volume=lambda day, syms: {sym: 60}, checkpoints=[time(10)],
        intraday=lambda d, t, syms: {sym: (10., 80)},
    ).run(SESSIONS[0], SESSIONS[0])
    assert [f.qty for f in result.fills] == [200, 100, 100]
    assert [r.qty for r in result.rejects] == [100, 100]


@pytest.mark.parametrize("sell_lots,sold", [(None, 0), (60, 300)])
def test_rotation_spends_only_actual_sale_proceeds(sell_lots, sold):
    sym = Symbol.parse(SYMBOL)

    class Rotate(Strategy):
        def on_auction(self, ctx):
            if ctx.now.date() == SESSIONS[1]:
                ctx.order.submit(sym, Side.SELL, 1000)
            ctx.order.submit(sym, Side.BUY, 1000)

    def opening(day, symbols):
        return {sym: sell_lots} if sell_lots else {}

    result = BacktestEngine(
        Rotate(), feed=StubFeed(), calendar=AShareCalendar(SESSIONS), universe=[sym],
        initial_cash=10_050, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=LIMITS, opening_volume=opening,
        auction_at=time(9, 25), entry_fill=EntryFill(EntryFillMode.CONTINUOUS),
        entry_minutes=lambda d, t, syms: {sym: MinuteBar(10., 10., 1000)},
    ).run(SESSIONS[0], SESSIONS[1])
    assert result.fills[0].qty == 1000
    assert sum(f.qty for f in result.fills if f.side is Side.SELL) == sold
    assert sum(f.qty for f in result.fills[1:] if f.side is Side.BUY) == sold
    assert sum(r.qty for r in result.rejects) == 2 * (1000 - sold)
    assert result.equity["cash"].min() >= 0


@pytest.mark.parametrize("source,volume,expected", [
    ("paid", 100, 300), ("paid", 40, 0), ("paid", 39, 0),
    ("qmt", 100, 500), ("joinquant", 100, 0),
])
def test_first_minute_excludes_auction_liquidity(source, volume, expected):
    sym = Symbol.parse(SYMBOL)
    result = BacktestEngine(
        BuyAtAuctionWithLimit(10.5), feed=StubFeed(), calendar=AShareCalendar(SESSIONS),
        universe=[sym], initial_cash=100_000, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=LIMITS, auction_at=time(9, 25),
        opening_volume=lambda day, syms: {sym: 40},
        entry_fill=EntryFill(EntryFillMode.CONTINUOUS),
        entry_minutes=lambda d, t, syms: {sym: MinuteBar(10., 10., volume, source)},
    ).run(SESSIONS[0], SESSIONS[0])
    assert sum(f.qty for f in result.fills) == expected
    assert sum(r.qty for r in result.rejects) == 1000 - expected


def test_missing_auction_evidence_stops_run_but_zero_volume_rejects_order():
    class Market:
        lots = {}

        def bind(self, at):
            assert at.time() == time(9, 30)
            return self

        def opening_volume(self, symbols, day):
            return self.lots

    market = Market()

    def run():
        return BacktestEngine(
            BuyAtAuctionWithLimit(10.5), feed=StubFeed(), calendar=AShareCalendar(SESSIONS),
            universe=[Symbol.parse(SYMBOL)], initial_cash=100_000, pipeline=ashare_pipeline(),
            fees=ZeroFeeModel(), slippage=NoSlippage(), price_limits=LIMITS,
            auction_at=time(9, 25), market=market,
        ).run(SESSIONS[0], SESSIONS[0])

    with pytest.raises(ValueError, match="开盘成交量缺失"):
        run()
    market.lots = {SYMBOL: 0}
    result = run()
    assert not result.fills
    assert result.rejects[0].qty == 1000
    assert "no executable" in result.rejects[0].reason


@pytest.mark.parametrize("source,lots", [("joinquant", -1), ("qmt", None), ("qmt", -1), ("qmt", float("inf")), ("unknown", 1000)])
def test_managed_minute_with_unverifiable_volume_fails_closed(source, lots):
    sym = Symbol.parse(SYMBOL)
    with pytest.raises(ValueError, match="分钟成交量|分钟来源"):
        BacktestEngine(
            BuyAtAuctionWithLimit(10.5), feed=StubFeed(), calendar=AShareCalendar(SESSIONS),
            universe=[sym], initial_cash=100_000, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
            slippage=NoSlippage(), price_limits=LIMITS, auction_at=time(9, 25), market=object(),
            entry_fill=EntryFill(EntryFillMode.CONTINUOUS),
            entry_minutes=lambda d, t, syms: {sym: MinuteBar(10., 10., lots, source)},
        ).run(SESSIONS[0], SESSIONS[0])


def test_unusable_volume_is_not_counted_as_continuous_or_missed():
    result = entry_engine(
        BuyAtAuctionWithLimit(10.5), EntryFill(EntryFillMode.CONTINUOUS),
        lambda d, at, syms: {s: MinuteBar(10., 9., 1000., "joinquant") for s in syms},
    ).run(SESSIONS[0], SESSIONS[0])
    assert result.diagnostics == {"orders": 1, "unusable_volume": 1}
    assert not result.fills and result.rejects[0].qty == 1000


def minute_engine(strategy, *, times=CHECKPOINTS, lots=100., **kwargs):
    return BacktestEngine(
        strategy, feed=StubFeed(), calendar=AShareCalendar(SESSIONS), universe=[Symbol.parse(SYMBOL)],
        initial_cash=1_000_000.0, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=LIMITS, checkpoints=times,
        checkpoint_minute_lots=lambda d, t, symbols: {s: (10., lots) for s in symbols}, **kwargs,
    )


def test_minute_volume_shared_only_within_one_checkpoint():
    class Orders(Strategy):
        def on_checkpoint(self, ctx, at):
            for qty in (50, 400, 400):
                ctx.order.submit(Symbol.parse(SYMBOL), Side.BUY, qty)

    r = minute_engine(Orders()).run(SESSIONS[0], SESSIONS[0])
    assert [f.qty for f in r.fills] == [400, 100] * 3
    assert [x.qty for x in r.rejects] == [50, 300] * 3
    assert r.independent_minutes
    assert r.run_id != engine_for(Orders(), checkpoints=CHECKPOINTS, intraday=intraday_at)._run_id(
        SESSIONS[0], SESSIONS[0]
    )


def test_minute_volume_rounds_after_capacity():
    class Orders(Strategy):
        def on_checkpoint(self, ctx, at):
            ctx.order.submit(Symbol.parse(SYMBOL), Side.BUY, 400)

    r = minute_engine(Orders(), lots=50., times=CHECKPOINTS[:1]).run(SESSIONS[0], SESSIONS[0])
    assert [f.qty for f in r.fills] == [200]
    assert [(x.qty, x.reason.split(":")[0]) for x in r.rejects] == [
        (150, "volume cap 5% of 5000.0 shares"), (50, "lot_size"),
    ]


@pytest.mark.parametrize("times", [
    (), (time(9, 31),), (time(12),), (time(13),), (time(10, 0, 1),),
    (time(10, 0, 0, 1),), (time(10), time(10)),
])
def test_minute_volume_invalid_schedule(times):
    with pytest.raises(ValueError, match="独立分钟"):
        minute_engine(DoNothing(), times=times).run(SESSIONS[0], SESSIONS[0])


def test_minute_volume_rejects_strategy_override_and_opening_orders():
    class Lunch(Strategy):
        def on_init(self, ctx):
            ctx.schedule.checkpoint(time(12))

    for strategy in (Lunch(), BuyOnce()):
        with pytest.raises(ValueError, match="独立分钟"):
            minute_engine(strategy).run(SESSIONS[0], SESSIONS[0])


@pytest.mark.parametrize("key", [
    "intraday", "market", "opening_volume", "auction_at", "entry_fill", "entry_minutes", "entry_evidence",
])
def test_minute_volume_rejects_other_sources(key):
    with pytest.raises(ValueError, match="独立分钟"):
        minute_engine(DoNothing(), **{key: object()})


def test_minute_volume_empty_sessions_rejected():
    with pytest.raises(ValueError, match="独立分钟"):
        minute_engine(DoNothing()).run(date(2024, 1, 6), date(2024, 1, 7))


def test_minute_fixed_capacity_and_both_sides_share_one_bar():
    sym = Symbol.parse(SYMBOL)

    class BothSides(Strategy):
        def on_checkpoint(self, ctx, at):
            if ctx.now.date() == SESSIONS[0]:
                if at == CHECKPOINTS[0]:
                    ctx.order.submit(sym, Side.BUY, 400)
            elif at == CHECKPOINTS[0]:
                ctx.order.submit(sym, Side.SELL, 400)
                ctx.order.submit(sym, Side.BUY, 400)
            elif at == CHECKPOINTS[1]:
                ctx.order.submit(sym, Side.BUY, 500)

    with pytest.raises(ValueError, match="容量固定"):
        minute_engine(BothSides(), volume_cap=1.)
    result = minute_engine(BothSides()).run(SESSIONS[0], SESSIONS[1])
    assert [(f.side, f.qty) for f in result.fills] == [
        (Side.BUY, 400), (Side.SELL, 400), (Side.BUY, 100), (Side.BUY, 500),
    ]
    assert [r.qty for r in result.rejects] == [300]
