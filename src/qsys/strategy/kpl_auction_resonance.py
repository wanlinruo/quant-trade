"""KPL 主线共振 × 竞价微观 × E3 移动止盈标准化策略（双模式：BacktestEngine + PaperRuntime）。

安全与合规不变量：
- 严格遵守 A 股 T+1：所有卖出仅对 position.available_qty > 0 且 buy_date < today 的持仓生效；
- 除权安全：E3 收益率基准一律读 portfolio.position(sym).avg_cost，state 只存无量纲 peak_ret；
- 多检查点防重：ctx.state['pending_exit_symbols'] 防止盘中 12 个检查点重复下卖单；
- 盘前零下单：09:20~09:25 采样检查点只读采样并落盘 live/intraday_YYYYMMDD.json，绝不提交订单；
- 09:25:15 风口聚合优先读只读 Redis quote_latest 全市场快照，不可用时显式降级标记 degraded。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

from qsys.core.trading import OrderType, Side
from qsys.core.types import Symbol
from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ,
    append_jsonl_safe,
    atomic_write_json,
    ensure_safe_dir,
    read_json_safe,
    verify_premarket_chain,
)
from qsys.research.kpl_auction_shadow.rules import (
    DEFAULT_EOD_CHECK_TIME,
    DEFAULT_TRAIL_DRAWDOWN,
    DEFAULT_TRAIL_TRIGGER,
    AuctionCandidateInput,
    SentimentDecision,
    classify_sentiment,
    compute_entry_qty,
    evaluate_auction_funnel,
    evaluate_exit_e3,
    rank_top_themes,
)
from qsys.strategy.base import Strategy

AUCTION_SAMPLE_TIMES = (time(9, 20, 15), time(9, 22, 0), time(9, 24, 0))
AUCTION_DECIDE_TIME = time(9, 25, 15)
ENTRY_TIME = time(9, 32, 0)
EXIT_MONITOR_TIMES = (
    time(9, 35), time(9, 40), time(9, 45), time(9, 55),
    time(10, 10), time(10, 30), time(11, 0), time(11, 25),
    time(13, 15), time(13, 45), time(14, 15), time(14, 40),
    time(14, 55),
)


def _pos_float(*values: Any) -> float:
    for val in values:
        if val is not None:
            num = float(val)
            if num > 0:
                return num
    return -1.0


def _nonneg_float(val: Any) -> float:
    return float(val) if val is not None else -1.0


def _nonneg_int(val: Any) -> int:
    return int(val) if val is not None else -1


class KplAuctionResonanceStrategy(Strategy):
    """Unified strategy for BacktestEngine and PaperRuntime."""

    def __init__(
        self,
        *,
        shadow_root: Path | None = None,
        book: str = "expanded",
        trail_trigger: float = DEFAULT_TRAIL_TRIGGER,
        trail_drawdown: float = DEFAULT_TRAIL_DRAWDOWN,
        hard_stop_pct: float | None = None,
        quote_latest_reader: Callable[[date], tuple[dict[str, dict[str, float]], datetime | None]] | None = None,
        backtest_snapshot_provider: Callable[[date], dict[str, Any] | None] | None = None,
        backtest_micro_provider: Callable[[date, list[str]], dict[str, tuple[float | None, float | None]]] | None = None,
    ) -> None:
        self._shadow_root = Path(shadow_root) if shadow_root is not None else None
        self._book = book
        self._trail_trigger = float(trail_trigger)
        self._trail_drawdown = float(trail_drawdown)
        self._hard_stop_pct = float(hard_stop_pct) if hard_stop_pct is not None else None
        self._quote_latest_reader = quote_latest_reader
        self._backtest_snapshot_provider = backtest_snapshot_provider
        self._backtest_micro_provider = backtest_micro_provider

        # Per-session ephemeral buffers (rebuilt on session start)
        self._snapshot: dict[str, Any] | None = None
        self._p0920: dict[str, float] = {}
        self._p0924: dict[str, float] = {}
        self._trace_pts: dict[str, list[dict[str, Any]]] = {}
        self._pending_buys: list[dict[str, Any]] = []
        self._exit_reasons: dict[str, str] = {}
        self._today_live_payload: dict[str, Any] | None = None

    def on_init(self, ctx: Any) -> None:
        if ctx.schedule is not None:
            all_pts = (*AUCTION_SAMPLE_TIMES, AUCTION_DECIDE_TIME, ENTRY_TIME, *EXIT_MONITOR_TIMES)
            ctx.schedule.checkpoint(*all_pts)
        ctx.state.setdefault("buy_dates", {})
        ctx.state.setdefault("peak_rets", {})
        ctx.state.setdefault("pending_exit_symbols", [])

    def on_session_start(self, ctx: Any) -> None:
        today = ctx.now.date()
        self._snapshot = None
        self._p0920.clear()
        self._p0924.clear()
        self._trace_pts.clear()
        self._pending_buys.clear()
        self._exit_reasons.clear()
        self._today_live_payload = None
        ctx.state["pending_exit_symbols"] = []

        if self._shadow_root is not None:
            ok, msg, _ = verify_premarket_chain(self._shadow_root, session=today)
            if ok:
                self._snapshot = read_json_safe(self._shadow_root, f"snapshots/premarket_{today:%Y%m%d}.json")
            else:
                ctx.log.warning("kpl_strategy.premarket_chain_invalid", session=str(today), reason=msg)
        if self._snapshot is None and self._backtest_snapshot_provider is not None:
            self._snapshot = self._backtest_snapshot_provider(today)

    def on_checkpoint(self, ctx: Any, at: time) -> None:
        today = ctx.now.date()
        # 1) Premarket auction sampling (09:20~09:24): NEVER submit orders (INT-M-1)
        if at in AUCTION_SAMPLE_TIMES:
            self._sample_auction(ctx, today, at)
            return

        # 2) 09:25:15 auction funnel decision & live UI write: NEVER submit orders
        if at == AUCTION_DECIDE_TIME:
            self._decide_auction(ctx, today)
            return

        # 3) 09:32:00 entry execution
        if at == ENTRY_TIME:
            self._execute_entries(ctx, today)
            return

        # 4) 09:35~14:55 E3 trailing-stop & 14:55 EOD exit (strict T+1)
        if at >= time(9, 35):
            self._evaluate_exits(ctx, today, at)

    def _pool_symbols(self) -> list[str]:
        if not self._snapshot:
            return []
        return list((self._snapshot.get("pools") or {}).get(self._book, []))

    def _fetch_live_quotes(self, ctx: Any, symbols: list[str]) -> dict[str, Any]:
        if not symbols or ctx.market is None:
            return {}
        owner = getattr(ctx.market, "_owner", None)
        if owner is not None and hasattr(owner, "get"):
            return dict(owner.get(symbols))
        return {}

    def _sample_auction(self, ctx: Any, today: date, at: time) -> None:
        syms = self._pool_symbols()
        if not syms:
            return
        quotes = self._fetch_live_quotes(ctx, syms)
        if not quotes:
            return
        ts_label = at.strftime("%H:%M:%S")
        for sym, q in quotes.items():
            px = _pos_float(getattr(q, "bid1", None), getattr(q, "price", None))
            if px <= 0:
                continue
            if at == time(9, 20, 15) and sym not in self._p0920:
                self._p0920[sym] = px
            if at <= time(9, 24, 0):
                self._p0924[sym] = px
            raw_vol = getattr(q, "bid1_volume", None)
            self._trace_pts.setdefault(sym, []).append({
                "t": ts_label,
                "price": px,
                "vol": int(raw_vol) if raw_vol is not None else -1,
            })

    def _decide_auction(self, ctx: Any, today: date) -> None:
        if not self._snapshot:
            return
        syms = self._pool_symbols()
        if not syms:
            return

        # Backtest micro provider fallback when running inside BacktestEngine
        if not self._p0920 and self._backtest_micro_provider is not None:
            micro = self._backtest_micro_provider(today, syms)
            for sym, (p20, p24) in micro.items():
                if p20 is not None:
                    self._p0920[sym] = p20
                if p24 is not None:
                    self._p0924[sym] = p24

        # Fetch 09:25 pool quotes
        pool_quotes_raw = self._fetch_live_quotes(ctx, syms)
        pool_quotes: dict[str, dict[str, float]] = {}
        if pool_quotes_raw:
            for sym, q in pool_quotes_raw.items():
                pool_quotes[sym] = {
                    "open": _pos_float(getattr(q, "open", None), getattr(q, "price", None)),
                    "price": _pos_float(getattr(q, "price", None), getattr(q, "open", None)),
                    "amount": _nonneg_float(getattr(q, "amount", None)),
                    "prev_close": _pos_float(getattr(q, "prev_close", None)),
                }
        elif ctx.market is not None:
            opens = ctx.market.session_open(syms, today)
            vols = ctx.market.auction_volume(syms, today)
            for sym in syms:
                op = _pos_float(opens.get(sym))
                if op > 0:
                    vol_lots = _nonneg_float(vols.get(sym))
                    amt = (vol_lots * 100.0 * op) if vol_lots > 0 else -1.0
                    pool_quotes[sym] = {"open": op, "price": op, "amount": amt}

        # Read full-market quote_latest for Top-5 theme ranking (INT-B-2)
        theme_source = "full_market_quote_latest"
        degraded = False
        theme_quotes: dict[str, dict[str, float]] = {}
        if self._quote_latest_reader is not None:
            try:
                latest_map, pub_at = self._quote_latest_reader(today)
                if latest_map and pub_at is not None and pub_at.date() == today and pub_at.time() >= time(9, 25, 0):
                    theme_quotes = latest_map
                else:
                    theme_source = "degraded_pool_only"
                    degraded = True
                    theme_quotes = pool_quotes
            except Exception:
                theme_source = "degraded_pool_only"
                degraded = True
                theme_quotes = pool_quotes
        else:
            theme_source = "degraded_pool_only"
            degraded = True
            theme_quotes = pool_quotes

        # Limits for pool + theme symbols
        limit_syms = sorted(set(syms) | set(theme_quotes.keys()))
        limits_up_map = ctx.market.limit_up_price(limit_syms, today) if ctx.market is not None else {}
        limits_map = {s: (float(up), 0.0) for s, up in limits_up_map.items() if up is not None}

        t1_themes_all = {
            sym: [(t[0], t[1]) for t in items]
            for sym, items in (self._snapshot.get("t1_themes_all") or {}).items()
        }
        prev_close_map = {k: float(v) for k, v in (self._snapshot.get("prev_close") or {}).items()}
        prev_amount_map = {k: float(v) for k, v in (self._snapshot.get("prev_amount") or {}).items()}
        t1_hot_map = {k: int(v) for k, v in (self._snapshot.get("t1_hot") or {}).items()}

        top_themes = rank_top_themes(theme_quotes, limits_map, prev_close_map, t1_themes_all, top_n=5)

        sent_raw = self._snapshot["sentiment"]
        sentiment = SentimentDecision(
            regime=str(sent_raw["regime"]),
            max_exposure=float(sent_raw["max_exposure"]),
            max_slots=int(sent_raw["max_slots"]),
            per_slot_budget=float(sent_raw["per_slot_budget"]),
            n_zt=int(sent_raw["n_zt"]),
            n_zb=int(sent_raw["n_zb"]),
            n_dt=int(sent_raw["n_dt"]),
            zb_rate=float(sent_raw["zb_rate"]),
        )

        cands: list[AuctionCandidateInput] = []
        for sym in syms:
            q = pool_quotes.get(sym, {})
            lim = limits_map.get(sym, (None, None))
            th_pairs = tuple((t[0], t[1]) for t in t1_themes_all.get(sym, []))
            pc_val = prev_close_map[sym] if sym in prev_close_map else _pos_float(q.get("prev_close"))
            pa_val = prev_amount_map[sym] if sym in prev_amount_map else -1.0
            hot_val = t1_hot_map[sym] if sym in t1_hot_map else -1
            cands.append(AuctionCandidateInput(
                symbol=sym,
                name=sym,
                prev_close=pc_val,
                prev_amount=pa_val,
                limit_up=lim[0],
                limit_down=lim[1],
                op_0925=_pos_float(q.get("open")),
                bid_amt=_nonneg_float(q.get("amount")),
                p_0920=self._p0920.get(sym),
                p_0924=self._p0924.get(sym),
                themes=th_pairs,
                hot_num=hot_val,
            ))

        raw_p80 = self._snapshot.get("hot_p80_threshold")
        funnel = evaluate_auction_funnel(
            cands,
            sentiment=sentiment,
            top_themes=top_themes,
            book=self._book,
            frozen_hot_p80=float(raw_p80) if raw_p80 is not None else -1.0,
        )
        self._pending_buys = list(funnel.selected)

        self._today_live_payload = {
            "schema_version": 1,
            "session": today.isoformat(),
            "updated_at": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
            "book": self._book,
            "stage": "intraday_live",
            "theme_source": theme_source,
            "degraded": degraded,
            "sentiment": self._snapshot["sentiment"],
            "hot_threshold": funnel.hot_threshold,
            "top_themes": [
                {
                    "code": t.code,
                    "name": t.name,
                    "score": t.score,
                    "yiziban_count": t.yiziban_count,
                    "strong_count": t.strong_count,
                    "leader_text": t.leader_text,
                }
                for t in top_themes
            ],
            "funnel_steps": funnel.funnel_steps,
            "evaluated": funnel.evaluated,
            "selected": funnel.selected,
            "waitlist": funnel.waitlist,
            "traces": self._trace_pts,
        }
        self._flush_live_state(today)

    def _execute_entries(self, ctx: Any, today: date) -> None:
        if not self._snapshot or not self._pending_buys:
            return
        max_slots = int(self._snapshot["sentiment"]["max_slots"])
        per_slot = float(self._snapshot["sentiment"]["per_slot_budget"])
        held_syms = {str(s) for s in ctx.portfolio.symbols if ctx.portfolio.position(s).total_qty > 0}
        free_slots = max(0, max_slots - len(held_syms))
        if free_slots <= 0:
            return

        targets = [item for item in self._pending_buys if item["symbol"] not in held_syms][:free_slots]
        target_syms = [item["symbol"] for item in targets]
        intraday = ctx.market.intraday(target_syms, today, ENTRY_TIME) if ctx.market is not None else {}
        suspended = ctx.market.suspended_symbols(target_syms, today) if ctx.market is not None else set()
        limits_up = ctx.market.limit_up_price(target_syms, today) if ctx.market is not None else {}
        prev_amount_map = self._snapshot.get("prev_amount") or {}

        budget_per = ctx.portfolio.total_value * per_slot
        avail_cash = ctx.portfolio.cash
        for item in targets:
            sym = item["symbol"]
            if sym in suspended:
                continue
            q = intraday.get(sym)
            px = _pos_float(getattr(q, "price", None)) if q is not None else -1.0
            if px <= 0:
                continue
            qty = compute_entry_qty(
                budget=budget_per,
                avail_cash=avail_cash * 0.995,
                buy_price=px,
                prev_amount=_nonneg_float(prev_amount_map.get(sym)),
                bid_amt=_nonneg_float(item.get("bid_amt_rmb")),
                limit_up=limits_up.get(sym),
                limit_down=None,
            )
            if qty <= 0:
                continue
            ctx.order.submit(Symbol.parse(sym), Side.BUY, qty, OrderType.MARKET)
            avail_cash -= qty * px

    def _evaluate_exits(self, ctx: Any, today: date, at: time) -> None:
        held_syms = [s for s in ctx.portfolio.symbols if ctx.portfolio.position(s).total_qty > 0]
        if not held_syms:
            return
        sym_strs = [str(s) for s in held_syms]
        intraday = ctx.market.intraday(sym_strs, today, at) if ctx.market is not None else {}
        limits_up = ctx.market.limit_up_price(sym_strs, today) if ctx.market is not None else {}
        pending_exits: set[str] = set(ctx.state.get("pending_exit_symbols", []))
        buy_dates: dict[str, str] = dict(ctx.state.get("buy_dates", {}))
        peak_rets: dict[str, float] = dict(ctx.state.get("peak_rets", {}))

        for s in held_syms:
            sym = str(s)
            if sym in pending_exits:
                continue
            pos = ctx.portfolio.position(s)
            if pos.available_qty <= 0:
                continue
            bdate_str = buy_dates.get(sym)
            bdate = date.fromisoformat(bdate_str) if bdate_str else date(2000, 1, 1)
            q = intraday.get(sym)
            cur_px = _pos_float(getattr(q, "price", None)) if q is not None else -1.0
            if cur_px <= 0:
                continue
            prev_peak = float(peak_rets[sym]) if sym in peak_rets else float("-inf")
            decision = evaluate_exit_e3(
                cur_price=cur_px,
                avg_cost=float(pos.avg_cost),
                prev_peak_ret=prev_peak,
                limit_up=limits_up.get(sym),
                now_time=at,
                buy_date=bdate,
                today=today,
                available_qty=int(pos.available_qty),
                trail_trigger=self._trail_trigger,
                trail_drawdown=self._trail_drawdown,
                hard_stop_pct=self._hard_stop_pct,
                eod_check_time=DEFAULT_EOD_CHECK_TIME,
            )
            peak_rets[sym] = round(decision.new_peak_ret, 6)
            if decision.should_sell:
                pending_exits.add(sym)
                self._exit_reasons[sym] = decision.reason
                ctx.order.submit(s, Side.SELL, int(pos.available_qty), OrderType.MARKET)

        ctx.state["peak_rets"] = peak_rets
        ctx.state["pending_exit_symbols"] = sorted(pending_exits)

    def on_fill(self, ctx: Any, fill: Any) -> None:
        sym = str(fill.symbol)
        today = ctx.now.date()
        buy_dates: dict[str, str] = dict(ctx.state.get("buy_dates", {}))
        peak_rets: dict[str, float] = dict(ctx.state.get("peak_rets", {}))
        pending_exits: set[str] = set(ctx.state.get("pending_exit_symbols", []))

        if fill.side == Side.BUY:
            buy_dates[sym] = today.isoformat()
            peak_rets[sym] = 0.0
        elif fill.side == Side.SELL:
            pending_exits.discard(sym)
            reason = self._exit_reasons.pop(sym, "E3/14:55 平仓")
            bdate = buy_dates.pop(sym, today.isoformat())
            peak_rets.pop(sym, None)
            if self._shadow_root is not None:
                ensure_safe_dir(self._shadow_root, "live")
                append_jsonl_safe(self._shadow_root, "live/live_trades.jsonl", {
                    "book": self._book,
                    "symbol": sym,
                    "buy_date": bdate,
                    "sell_date": today.isoformat(),
                    "sell_time": ctx.now.strftime("%H:%M:%S"),
                    "qty": int(fill.qty),
                    "sell_price": float(fill.price),
                    "fee": float(getattr(fill, "fee", 0.0)),
                    "exit_reason": reason,
                })

        ctx.state["buy_dates"] = buy_dates
        ctx.state["peak_rets"] = peak_rets
        ctx.state["pending_exit_symbols"] = sorted(pending_exits)

    def _flush_live_state(self, today: date) -> None:
        if self._shadow_root is None or self._today_live_payload is None:
            return
        ensure_safe_dir(self._shadow_root, "live")
        atomic_write_json(self._shadow_root, f"live/intraday_{today:%Y%m%d}.json", self._today_live_payload)


def _build_default_quote_latest_reader(
    deps: Any,
) -> Callable[[date], tuple[dict[str, dict[str, float]], datetime | None]] | None:
    """Wire read-only Redis quote_latest reader automatically under PaperRuntime (2A-H-1)."""
    market = getattr(deps, "market", None)
    quote_client = getattr(market, "_quotes", None)
    transport = getattr(quote_client, "_t", None)
    streams = getattr(quote_client, "_s", None)
    if transport is None or streams is None or not hasattr(transport, "get_key"):
        return None

    from qsys.live.messages import QuoteSnapshot

    def _load_latest() -> QuoteSnapshot | None:
        raw = transport.get_key(streams.quote_latest)
        return QuoteSnapshot.model_validate_json(raw) if raw else None

    def _read_latest(_today: date) -> tuple[dict[str, dict[str, float]], datetime | None]:
        rec = getattr(market, "kpl_recorder", None)
        snap = rec.read("themes", _load_latest) if rec is not None else _load_latest()
        if snap is None:
            return {}, None
        out = {
            sym: {
                "open": _pos_float(q.open, q.price),
                "price": _pos_float(q.price, q.open),
                "amount": _nonneg_float(q.amount),
                "prev_close": _pos_float(q.prev_close),
            }
            for sym, q in snap.quotes.items()
        }
        return out, snap.published_at

    return _read_latest


def create(deps: Any) -> KplAuctionResonanceStrategy:
    """Factory used by qsys.strategy.loader (both BacktestEngine and PaperRuntime)."""
    params: Mapping[str, Any] = (getattr(deps, "params", None) or {})
    shadow_root = params.get("shadow_root")
    return KplAuctionResonanceStrategy(
        shadow_root=Path(shadow_root) if shadow_root else None,
        book=str(params.get("book", "expanded")),
        trail_trigger=float(params.get("trail_trigger", DEFAULT_TRAIL_TRIGGER)),
        trail_drawdown=float(params.get("trail_drawdown", DEFAULT_TRAIL_DRAWDOWN)),
        hard_stop_pct=(
            float(params["hard_stop_pct"])
            if params.get("hard_stop_pct") is not None
            else None
        ),
        quote_latest_reader=_build_default_quote_latest_reader(deps),
    )
