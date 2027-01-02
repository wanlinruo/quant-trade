"""只读重放 KPL 模拟盘实际消费的行情，核对到 09:25:15 为止的决策，不撮合、不发单。"""
from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

from qsys.live.messages import MarketQuote, QuoteSnapshot
from qsys.paper.kpl_decision import POINTS
from qsys.paper.runtime import RealtimeBoundMarket, RealtimeMarketFeed
from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ, compute_payload_sha256, read_json_safe, verify_premarket_chain,
)
from qsys.strategy.kpl_auction_resonance import (
    KplAuctionResonanceStrategy, _build_default_quote_latest_reader,
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _quotes(rows):
    result = {}
    for sym, raw in rows:
        q = MarketQuote.model_validate(raw)
        require(sym == q.symbol and sym not in result, "证券代码冲突")
        result[sym] = q
    return result


class Inputs:
    """只用经过校验的记录，按调用顺序回放。主题异常由原策略捕获并降级。"""

    def __init__(self, event, scheduled):
        self.calls = list(event["calls"])
        self._s = SimpleNamespace(quote_latest="offline")
        self._t = self
        self.pool_reads = 0
        self.missing = set()
        self.latest_ms = 0
        self.stale_dates = set()
        self.scheduled = scheduled
        self.valid = True
        last = None
        for call in self.calls:
            start = datetime.fromisoformat(call["started"])
            end = datetime.fromisoformat(call["returned"])
            require(start.date() == end.date() == scheduled.date() and start <= end
                    and (last is None or last <= start), "请求时间错误")
            last = end
            self.latest_ms = max(self.latest_ms, round((end - scheduled).total_seconds() * 1000))

    def take(self, kind, symbols=None, day=None):
        # 策略会捕获主题读取异常，后续涨停价请求不能掩盖证据损坏。
        require(self.valid, "前序请求记录非法")
        self.valid = False
        require(self.calls and self.calls[0]["kind"] == kind, "请求顺序不符")
        item = self.calls.pop(0)
        require(item["symbols"] == symbols and item["day"] == day, "请求参数不符")
        require(item["failed"] is False or (kind == "themes" and item["failed"] is True
                                           and item["data"] is None), "调用状态错误")
        data = item["data"]
        self.valid = True
        return data

    def request(self, symbols):
        self.pool_reads += 1
        values = _quotes(self.take("pool", list(symbols)))
        self.missing.update(set(symbols) - values.keys())
        self.stale_dates.update(k for k, v in values.items() if v.at.date() != self.scheduled.date())
        return values

    def get_key(self, key):
        data = self.take("themes")
        if data is None:
            return None
        self.valid = False
        raw = QuoteSnapshot(request_id="offline", published_at=data["published_at"],
                            quotes=_quotes(data["quotes"])).model_dump_json()
        self.valid = True
        return raw

    def limit_up_price(self, symbols, day):
        pairs = self.take("limits", list(symbols), str(day))
        require(len(dict(pairs)) == len(pairs), "涨停价重复")
        return dict(pairs)


def replay_files(root: Path, day: date, identity: tuple[str, str, str]):
    ok, msg, entry = verify_premarket_chain(root, session=day)
    require(ok and entry, msg)
    snapshot = read_json_safe(root, f"snapshots/premarket_{day:%Y%m%d}.json")
    require(snapshot and compute_payload_sha256(snapshot) == entry["snapshot_sha256"], "盘前输入变化")
    pending = root / f"live/.decision-{day:%Y%m%d}.pending"
    require(not pending.exists() and not pending.is_symlink(), "决策快照同步未确认")
    doc = read_json_safe(root, f"live/decision_{day:%Y%m%d}.json")
    require(doc, "缺少已提交的决策快照")
    require(not pending.exists() and not pending.is_symlink(), "决策快照同步未确认")
    reported = read_json_safe(root, f"live/intraday_{day:%Y%m%d}.json")
    return replay_record(day, identity, entry, snapshot, doc, reported, strict_types=False)


def replay_record(day, identity, entry, snapshot, doc, reported, *, strict_types=True):
    """重放已由调用方校验盘前链及提交状态的一组输入。"""
    account, strategy_id, version = identity
    require(doc["sha256"] == compute_payload_sha256(doc["payload"]), "缺少决策快照或摘要不符")
    data = doc["payload"]
    require(data["session"] == str(day) and data["schema"] == 1 and data["chain_hash"] == entry["chain_hash"]
            and data["account_digest"] == account
            and data["strategy_id"] == strategy_id and data["version_id"] == version,
            "策略身份、日期或盘前链不符")
    require(len(data["events"]) == len(POINTS), "缺少已提交的采样事件")
    strategy = KplAuctionResonanceStrategy(backtest_snapshot_provider=lambda _: snapshot)
    ctx = SimpleNamespace(state={}, now=datetime.combine(day, POINTS[0]))
    strategy.on_session_start(ctx)
    stats = []
    hot = snapshot.get("t1_hot") or {}
    for point, event in zip(POINTS, data["events"], strict=True):
        require(event["point"] == str(point) and event["event_key"] == f"{day}:checkpoint:{point}",
                "检查点与事件不符")
        ctx.now = datetime.combine(day, point)
        source = Inputs(event, ctx.now.replace(tzinfo=BJ_TZ))
        feed = RealtimeMarketFeed(None, source)
        ctx.market = RealtimeBoundMarket(feed, source, ctx.now)
        strategy._quote_latest_reader = _build_default_quote_latest_reader(SimpleNamespace(market=feed))
        strategy.on_checkpoint(ctx, point)
        require(not source.calls and source.valid and source.pool_reads, "请求未完整重放")
        # 优先列出盘前热度最高的缺样标的，同热度按代码排序。
        missing = sorted(source.missing, key=lambda sym: (-float(hot.get(sym) or 0), sym))
        stats.append(dict(point=str(point), pool_reads=source.pool_reads, missing=missing,
                          other_source_dates=sorted(source.stale_dates), last_response_delay_ms=source.latest_ms))
    result = strategy._today_live_payload
    expected = data["decision"]
    require(result and result.keys() == expected.keys(), "决策字段变化")
    differences = [key for key in result if key != "updated_at" and result[key] != expected[key]]
    require(reported == expected, "快照与原模拟决策不一致")
    require(not differences, f"重放差异 {differences}")
    if strict_types:
        normalized = {**result, "updated_at": expected["updated_at"]}
        require(compute_payload_sha256(normalized) == compute_payload_sha256(expected), "重放字段类型不符")
    last = {sym: pts[-1]["t"] if pts else None for sym in strategy._pool_symbols()
            for pts in [result["traces"].get(sym)]}
    return dict(session=str(day), matched=True, degraded=result["degraded"], inputs=stats,
                carried_or_missing_0924={s: t for s, t in last.items() if t != "09:24:00"},
                themes=result["top_themes"], candidates=len(result["evaluated"]),
                selected=[r["symbol"] for r in result["selected"]])
