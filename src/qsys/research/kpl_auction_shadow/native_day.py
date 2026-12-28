"""KPL 原生竞价单日研究。只读已核验的本地副本，不接入工作台或生产交易。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
import hashlib
import json
from math import isfinite
from pathlib import Path
from types import SimpleNamespace

import pyarrow.parquet as pq

from qsys.backtest.engine import BacktestEngine, BacktestResult
from qsys.backtest.runner import cost_model
from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Order, OrderIntent
from qsys.core.types import Symbol
from qsys.data.pipeline.auction_native import SCHEMA
from qsys.markets.ashare import ashare_pipeline, board_of
from qsys.strategy.kpl_auction_resonance import (
    AUCTION_DECIDE_TIME, AUCTION_SAMPLE_TIMES, ENTRY_TIME, EXIT_MONITOR_TIMES,
    KplAuctionResonanceStrategy,
)
from .conditional import History, _reconcile
from .rules import is_valid_limit_price
from .io_guard import BJ_TZ, compute_payload_sha256, read_json_safe, validate_managed_path, verify_premarket_chain

POINTS = (*AUCTION_SAMPLE_TIMES, AUCTION_DECIDE_TIME)
MATCH = time(9, 33)


@dataclass(frozen=True)
class DayReplay:
    decision: dict
    intents: tuple[OrderIntent, ...]
    result: BacktestResult


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _millis(day, at):
    return int(datetime.combine(day, at, BJ_TZ).timestamp()) * 1000


def _cutoffs(folder, day, expected, halted, pool):
    receipt = read_json_safe(folder, "receipt.json")
    _require(receipt and receipt["session"] == str(day) and receipt["schema"] == 1
             and receipt["status"] == "pending_review", "归档收据日期或状态错误")
    digest = hashlib.sha256(json.dumps(sorted(expected)).encode()).hexdigest()
    _require(receipt["expected_sha256"] == digest and receipt["expected"] == len(expected)
             and receipt["full_day_halts"] == sorted(halted) and not any(receipt[k] for k in (
                 "late_start", "early_finish", "missing", "extra", "missing_minutes",
                 "absent_final_nonhalt", "future_symbols")), "归档覆盖异常")
    stats = receipt["producer_stats"]
    _require(stats["incomplete"] == stats["future"] == stats["disorder"] == 0, "采集异常")
    path = validate_managed_path(folder, "quotes.parquet")
    start = _millis(day, time(9, 15))
    bounds = {t: (_millis(day, time(9, 25) if t == AUCTION_DECIDE_TIME else time(9, 20)),
                  _millis(day, t)) for t in POINTS}
    # 采样必须包含上一个检查点之后的源更新，禁止把旧价当成新的观测。
    for prev, point in zip(AUCTION_SAMPLE_TIMES, AUCTION_SAMPLE_TIMES[1:]):
        bounds[point] = (bounds[prev][1] + 1, bounds[point][1])
    latest = {t: {} for t in POINTS}
    seen = {}
    last_ns, last_line = 0, (-1, 0)
    with path.open("rb") as stream:
        _require(hashlib.file_digest(stream, "sha256").hexdigest() == receipt["parquet_sha256"],
                 "行情摘要不符")
        stream.seek(0)
        table = pq.ParquetFile(stream)
        _require(table.schema_arrow == SCHEMA and table.metadata.num_rows == receipt["rows"] == stats["rows"],
                 "行情结构或行数不符")
        for batch in table.iter_batches(8192, use_threads=False):
            for row in batch.to_pylist():
                s, ts, ns = row["symbol"], row["source_ms"], row["received_ns"]
                line = row["part"], row["line"]
                _require(start <= ts < start + 660000 and ts <= ns // 1000000 + 1000
                         and ns >= last_ns and line > last_line and ts >= seen.get(s, start),
                         "源时间、接收时间或分段行序异常")
                seen[s], last_ns, last_line = ts, ns, line
                # 已核定每股源时间单调，同源时间按分段行序，先选最新再判断有效性。
                for point, (lower, end) in bounds.items():
                    if lower <= ts <= end and ns <= end * 1000000 and (point == AUCTION_DECIDE_TIME or s in pool):
                        latest[point][s] = row
    final = latest[AUCTION_DECIDE_TIME]
    _require(set(seen) == expected and set(final) == expected - halted, "证券覆盖或终段可见性异常")
    for t in AUCTION_SAMPLE_TIMES:
        _require(set(latest[t]) == pool and all(isfinite(q["bidPrice"][0]) and q["bidPrice"][0] > 0
                 and q["bidVol"][0] >= 0 for q in latest[t].values()), f"{t} 竞价缺样")
    zero = set()
    for s, q in final.items():
        price, lots, amount = q["lastPrice"], q["volume"], q["amount"]
        if lots == amount == 0:
            zero.add(s)
        else:
            _require(all(isfinite(v) and v > 0 for v in (price, lots, amount, q["lastClose"])),
                     "终段成交无效")
    _require(not zero & pool and sorted(zero) == receipt["observed_without_positive_fill_by_cutoff"],
             "候选零成交或终段量额不符")
    for s in zero:
        del final[s]
    return latest, receipt


class _Market:
    def __init__(self, history, ticks):
        self.history = history
        self.ticks = ticks

    def bind(self, now):
        return _Bound(self, now)

    def themes(self, day):
        return ({s: dict(open=q["lastPrice"], price=q["lastPrice"], amount=q["amount"],
                         prev_close=q["lastClose"]) for s, q in self.ticks[AUCTION_DECIDE_TIME].items()},
                datetime.combine(day, AUCTION_DECIDE_TIME))


class _Bound:
    def __init__(self, market, now):
        self.market, self.now = market, now
        self._owner = self  # 原策略通过 bound._owner.get 读取候选池

    def get(self, symbols):
        rows = self.market.ticks[self.now.time()]
        return {s: SimpleNamespace(price=q["lastPrice"], open=q["lastPrice"], amount=q["amount"],
                                   prev_close=q["lastClose"], bid1=q["bidPrice"][0],
                                   bid1_volume=q["bidVol"][0]) for s in symbols for q in [rows[s]]}

    def limit_up_price(self, symbols, day):
        return {s: self.market.history.limits[day][Symbol.parse(s)][0] for s in symbols}

    def suspended_symbols(self, symbols, day):
        return {s for s in symbols if (day, Symbol.parse(s)) in self.market.history.suspended}

    def intraday(self, symbols, day, at):
        _require(self.now == datetime.combine(day, at), "错误的分钟时点")
        return {s: SimpleNamespace(price=self.market.history.quote(self.now, Symbol.parse(s)).close)
                for s in symbols}


class _DayStrategy(KplAuctionResonanceStrategy):
    def on_init(self, ctx):
        super().on_init(ctx)
        ctx.schedule.checkpoint(MATCH)
        self.intents = ()
        self.visited = []

    def on_checkpoint(self, ctx, at):
        self.visited.append(at)
        if at == MATCH:
            for order in self.intents:
                ctx.order.submit(order.symbol, order.side, order.qty, order.order_type, order.limit_price)
            return
        super().on_checkpoint(ctx, at)
        if at == ENTRY_TIME:
            self.intents = ctx.order.drain()


def replay_day(root: Path, archive: Path, history: History, cash: float, *,
               neutral_instead_of_frozen: bool = False) -> DayReplay:
    """仅接收相邻交易日 [前日, 当日]、空仓起步。情景组只替换冻结时的仓位规则。"""
    previous, day = history.calendar
    _require(previous < day and isfinite(cash) and cash > 0, "日期或资金无效")
    _require(not history.actions and not history.entries, "单日空仓实验不接受预设交易或公司行为")
    _require(root.resolve(strict=True) == root.absolute() and archive.resolve(strict=True) == archive.absolute(),
             "输入目录不规范")
    ok, message, entry = verify_premarket_chain(root, session=day)
    _require(ok and entry, message)
    snap = read_json_safe(root, f"snapshots/premarket_{day:%Y%m%d}.json")
    _require(snap and compute_payload_sha256(snap) == entry["snapshot_sha256"]
             and snap["schema_version"] == 1 and snap["session"] == str(day) and snap["prev_day"] == str(previous)
             and snap["frozen_at"] == entry["frozen_at"]
             and datetime.fromisoformat(entry["frozen_at"]).tzinfo is not None
             and datetime.fromisoformat(entry["frozen_at"]).astimezone(BJ_TZ).time() < time(9, 15),
             "盘前冻结时点或输入不符")
    pool = set(snap["pools"]["expanded"])
    limits = history.limits[day]
    expected = {str(s) for s in limits}
    halted = {str(s) for d, s in history.suspended if d == day}
    _require(pool and len(pool) == len(snap["pools"]["expanded"]) and pool <= expected - halted,
             "候选池为空、重复、停牌或缺限价")
    _require(all(isfinite(up) and isfinite(down) and up > down > 0 for up, down in limits.values()),
             "限价错误")
    ticks, receipt = _cutoffs(archive, day, expected, halted, pool)
    symbols = sorted(map(Symbol.parse, pool), key=str)
    _require(all(is_valid_limit_price(v) for s in symbols for v in limits[s]), "候选限价无效")
    for symbol in symbols:
        up, down = limits[symbol]
        auction = [ticks[t][str(symbol)]["bidPrice"][0] for t in AUCTION_SAMPLE_TIMES]
        auction.append(ticks[AUCTION_DECIDE_TIME][str(symbol)]["lastPrice"])
        _require(all(down <= round(px, 8) <= up for px in auction), "竞价价格超出限价范围")
    closes = {}
    for row in history.get(sorted(pool), day, day, as_of=datetime.combine(day, time(15))).iter_rows(named=True):
        key = day, Symbol.parse(row["symbol"])
        _require(key not in closes and isfinite(row["close"]) and row["close"] > 0, "收盘价异常")
        up, down = limits[key[1]]
        _require(down <= row["close"] <= up, "收盘价超出限价范围")
        closes[key] = row["close"]
    _require(len(closes) == len(pool), "候选收盘价缺失")
    prices = []
    for symbol in symbols:
        for t in (ENTRY_TIME, MATCH, *EXIT_MONITOR_TIMES):
            bar = history.quote(datetime.combine(day, t), symbol)
            up, down = limits[symbol]
            _require(down <= bar.close <= up and bar.lots > 0, "分钟价量异常")
            prices.append((str(symbol), str(t), bar.close, bar.lots))
    evidence = dict(limits=sorted((str(s), v) for s, v in limits.items()), minutes=prices,
                    closes=[(str(s), closes[day, s]) for s in symbols], halted=sorted(halted))
    params = dict(archive_status=receipt["status"], parquet=receipt["parquet_sha256"],
                  chain=entry["chain_hash"], market=compute_payload_sha256(evidence),
                  scenario="neutral_counterfactual" if neutral_instead_of_frozen else "original",
                  decision_time=str(ENTRY_TIME), match_time=str(MATCH))
    if neutral_instead_of_frozen:
        _require(snap["sentiment"]["regime"] == "frozen", "仅允许冰点日对照")
        snap["sentiment"] = dict(snap["sentiment"], regime="neutral", max_exposure=.5,
                                 max_slots=2, per_slot_budget=.25)
    market = _Market(history, ticks)
    strategy = _DayStrategy(backtest_snapshot_provider=lambda _: snap, quote_latest_reader=market.themes)
    fees, slippage, _ = cost_model(False)
    result = BacktestEngine(
        strategy, feed=history, calendar=AShareCalendar(history.calendar), universe=symbols,
        initial_cash=cash, pipeline=ashare_pipeline(), fees=fees, slippage=slippage,
        price_limits=lambda start, end: history.limits, market=market, intraday=history.prices,
        boards={s: board_of(s.code) for s in symbols}, volume_cap=.05, params=params,
    ).run(day, day)
    decision = strategy._today_live_payload
    _require(strategy.visited == [*POINTS, ENTRY_TIME, MATCH, *EXIT_MONITOR_TIMES]
             and decision and not decision["degraded"] and len(decision["evaluated"]) == len(pool),
             "检查点缺失或题材降级")
    ledger = [Order(f"intent-{i}", o.symbol, o.side, o.qty, o.order_type, o.limit_price,
                    datetime.combine(day, ENTRY_TIME)) for i, o in enumerate(strategy.intents)]
    _reconcile(history, result, ledger, closes, cash)
    # 原策略沿用模拟盘展示字段。离线输出标明来源，避免冒充当日实收快照。
    decision = dict(decision, stage="offline_research", theme_source="native_auction_cutoff",
                    scenario=params["scenario"], archive_status=receipt["status"])
    return DayReplay(decision, strategy.intents, result)
