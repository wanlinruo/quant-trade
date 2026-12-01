"""Three-tier composite strategy: Structural V1.2 + Route A Dual Broad ETF + Layer-3 Overnight Repo.

Design invariants:
1. Composes (never mutates) frozen StructuralStrategy V1.2. When etf_overlay_enabled=False
   and repo_enabled=False, behavior is 100% identical to StructuralStrategy V1.2.
2. Layer 1 (P0): Structural V1.2 morning auction selection & exits (11:25 / 14:25 / 14:50).
3. Layer 2 (P1): 14:50 close-of-day Route A sniper on dual broad ETFs (510500.SH + 510300.SH):
   - Entry: prev_ret < 2.0%, today ret >= 3.0%, today amount >= 1.2 * 20d avg amount.
   - Sizing: split 50/50 of cap when both trigger, 100% of cap when one triggers, using ONLY idle cash.
   - Exit: hold 5 trading sessions then sell at 14:50; OR liquidate T+1 unlocked ETF at 09:25:10
     when V1.2 needs cash (zero crowding-out priority).
4. Layer 3 (P2): 14:55 overnight 1-day treasury repo (204001.SH / 131810.SZ) parking idle cash
   in 1,000-yuan lots (matures 09:00 next session, never blocks V1.2 morning auction).
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path

import structlog

from qsys.core.trading import Fill, OrderType, Side
from qsys.core.types import Symbol
from qsys.data.etf_daily import EtfDailyStore
from qsys.strategy.base import Strategy
from qsys.strategy.structural.strategy import StructuralStrategy

log = structlog.get_logger(__name__)

ROUTE_A_AT = time(14, 50)
REPO_AT = time(14, 55)


@dataclass(frozen=True, slots=True)
class RouteAConfig:
    enabled: bool = True
    symbols: tuple[str, ...] = ("510500.SH", "510300.SH")
    ret_min: float = 0.03
    amt_ratio_min: float = 1.2
    prev_ret_max: float = 0.02
    hold_days: int = 5
    max_cap: float = 0.80
    etf_parquet: Path | None = None


@dataclass(frozen=True, slots=True)
class RepoConfig:
    enabled: bool = False
    symbol: str = "204001.SH"
    lot_amount: float = 1000.0
    min_reserve_cash: float = 500.0


def _expected_prev_session(ctx, today: date) -> date | None:
    """Return the exchange trading session strictly preceding `today`, if calendar is available."""
    cal = getattr(ctx, "calendar", None)
    if cal is None:
        return None
    if hasattr(cal, "prev_session"):
        try:
            return cal.prev_session(today)
        except Exception:
            return None
    return None


class StructuralEtfOverlayStrategy(Strategy):
    """Three-tier wrapper composing frozen StructuralStrategy with Route A ETF & Layer-3 Repo."""

    def __init__(
        self,
        base_strategy: StructuralStrategy,
        *,
        route_a: RouteAConfig = RouteAConfig(),
        repo: RepoConfig = RepoConfig(),
        etf_store: EtfDailyStore | None = None,
    ) -> None:
        self._base = base_strategy
        self._route_a = route_a
        self._repo = repo
        if etf_store is not None:
            self._etf_store: EtfDailyStore | None = etf_store
        elif route_a.etf_parquet is not None:
            self._etf_store = EtfDailyStore(route_a.etf_parquet)
        else:
            self._etf_store = None
        self._etf_symbol_set = frozenset(route_a.symbols)

    def on_init(self, ctx) -> None:
        self._base.on_init(ctx)
        if self._repo.enabled:
            ctx.schedule.checkpoint(REPO_AT)
        ctx.state.setdefault("etf_lots", {})
        ctx.state.setdefault("repo_parked", [])

    def on_session_start(self, ctx) -> None:
        if hasattr(self._base, "on_session_start"):
            self._base.on_session_start(ctx)

    def on_auction(self, ctx) -> None:
        today = ctx.now.date()
        # Priority pre-liquidation: if V1.2 has candidates and idle cash is low while T+1 unlocked
        # Route A ETF is held, liquidate ETF first to release cash for V1.2.
        if self._route_a.enabled:
            self._maybe_preliquidate_etf_for_v12(ctx, today)
        self._base.on_auction(ctx)

    def on_checkpoint(self, ctx, at: time) -> None:
        today = ctx.now.date()
        if at != REPO_AT:
            self._base.on_checkpoint(ctx, at)
        if at == ROUTE_A_AT and self._route_a.enabled:
            self._run_route_a_close(ctx, today, at)
        if at == REPO_AT and self._repo.enabled:
            self._run_layer3_repo(ctx, today)

    def on_fill(self, ctx, fill: Fill) -> None:
        sym = str(fill.symbol)
        if sym in self._etf_symbol_set:
            self._record_etf_fill(ctx, fill)
            return
        if sym == self._repo.symbol:
            return
        self._base.on_fill(ctx, fill)

    def _record_etf_fill(self, ctx, fill: Fill) -> None:
        lots = ctx.state.setdefault("etf_lots", {})
        key = str(fill.symbol)
        if fill.side is Side.BUY:
            prev_qty = int(lots[key]["qty"]) if key in lots else 0
            lots[key] = {
                "qty": prev_qty + int(fill.qty),
                "entry_date": fill.filled_at.date().isoformat(),
                "days_held": 0,
            }
        elif fill.side is Side.SELL and key in lots:
            rem = int(lots[key]["qty"]) - int(fill.qty)
            if rem <= 0:
                del lots[key]
            else:
                lots[key]["qty"] = rem

    def _maybe_preliquidate_etf_for_v12(self, ctx, today: date) -> None:
        """Sell T+1 unlocked Route A ETF shares when V1.2 has cash demand exceeding idle cash."""
        lots = ctx.state.get("etf_lots", {})
        if not lots:
            return
        # Check whether any unlocked Route A ETF position exists
        unlocked: list[tuple[Symbol, int]] = []
        for sym_str, meta in list(lots.items()):
            if str(meta.get("entry_date", "")) >= today.isoformat():
                continue  # T+1 locked
            sym = Symbol.parse(sym_str)
            pos = ctx.portfolio.position(sym)
            if pos.available_qty > 0:
                unlocked.append((sym, pos.available_qty))
        if not unlocked:
            return

        # Estimate if V1.2 wants to buy today: if available cash < 50% of total equity,
        # pre-liquidate unlocked ETF so V1.2 morning auction is never crowded out.
        total_eq = float(ctx.portfolio.total_value)
        cash = float(ctx.portfolio.cash)
        if total_eq <= 0 or cash >= total_eq * 0.50:
            return

        sold_notes: list[str] = []
        for sym, qty in unlocked:
            ctx.order.submit(sym, Side.SELL, qty, order_type=OrderType.MARKET)
            sold_notes.append(f"{sym} {qty}股")
            log.info("overlay.priority_liquidate", symbol=str(sym), qty=qty, dt=str(today))
        if sold_notes:
            ctx.report(note=f"09:25 V1.2优先腾挪｜卖出已解锁ETF：{'、'.join(sold_notes)}")

    def _run_route_a_close(self, ctx, today: date, at: time) -> None:
        lots = ctx.state.setdefault("etf_lots", {})
        # 1. Advance holding days & exit expired Route A ETF lots (T+1 unlocked only)
        exited: list[str] = []
        for sym_str in list(lots):
            meta = lots[sym_str]
            if str(meta["entry_date"]) >= today.isoformat():
                continue
            meta["days_held"] = int(meta["days_held"]) + 1
            if meta["days_held"] >= self._route_a.hold_days:
                sym = Symbol.parse(sym_str)
                pos = ctx.portfolio.position(sym)
                if pos.available_qty > 0:
                    ctx.order.submit(sym, Side.SELL, pos.available_qty, order_type=OrderType.MARKET)
                    exited.append(f"{sym_str} {pos.available_qty}股(满{meta['days_held']}日)")
                    log.info("overlay.route_a_exit", symbol=sym_str, qty=pos.available_qty, dt=str(today))

        # 2. Check fresh Route A triggers across configured broad ETFs
        expected_prev = _expected_prev_session(ctx, today)
        quotes = ctx.market.intraday(list(self._route_a.symbols), today, at)
        triggered: list[tuple[str, float, float, float]] = []
        stale_notes: list[str] = []
        for sym_str in self._route_a.symbols:
            if sym_str in lots:
                continue  # Do not pyramid into an existing open Route A position
            q = quotes.get(sym_str)
            if q is None or q.price <= 0:
                continue
            if self._etf_store is None:
                stale_notes.append(f"{sym_str}(未配置ETF基线源)")
                continue
            baseline = self._etf_store.baseline_before(
                sym_str, today, expected_prev_session=expected_prev,
            )
            if baseline is None or baseline.prev_close <= 0 or baseline.avg_amount_20d <= 0:
                stale_notes.append(f"{sym_str}(基线缺失或过期,预期T-1={expected_prev})")
                log.warning(
                    "overlay.route_a_baseline_unavailable",
                    symbol=sym_str, dt=str(today), expected_prev=str(expected_prev),
                )
                continue
            today_ret = q.price / baseline.prev_close - 1.0
            # Estimate intraday amount from cumulative volume (lots) * price when amount unavailable
            today_amount = getattr(q, "amount", None)
            if not today_amount or today_amount <= 0:
                today_amount = float(q.volume) * 100.0 * float(q.price)
            amt_ratio = today_amount / baseline.avg_amount_20d
            if (
                baseline.prev_ret < self._route_a.prev_ret_max
                and today_ret >= self._route_a.ret_min
                and amt_ratio >= self._route_a.amt_ratio_min
            ):
                triggered.append((sym_str, float(q.price), today_ret, amt_ratio))

        bought: list[str] = []
        if triggered:
            total_eq = float(ctx.portfolio.total_value)
            idle_cash = float(ctx.portfolio.cash)
            budget = min(idle_cash, total_eq * self._route_a.max_cap)
            per_budget = budget / len(triggered)
            for sym_str, price, today_ret, amt_ratio in triggered:
                # Round down to 100-share board lot with 0.3% fee/slippage buffer
                qty = int(math.floor(per_budget / (price * 1.003) / 100.0)) * 100
                if qty <= 0:
                    continue
                ctx.order.submit(Symbol.parse(sym_str), Side.BUY, qty, order_type=OrderType.MARKET)
                bought.append(f"{sym_str} {qty}股@{price:.3f}(涨{today_ret:+.2%}/量{amt_ratio:.2f}x)")
                log.info("overlay.route_a_buy", symbol=sym_str, qty=qty, price=price, ret=today_ret, amt_ratio=amt_ratio)

        if exited or bought or stale_notes:
            parts = []
            if exited:
                parts.append("卖出 " + "、".join(exited))
            if bought:
                parts.append("买入 " + "、".join(bought))
            if stale_notes:
                parts.append("跳过 " + "、".join(stale_notes))
            ctx.report(note="14:50 路线A双宽基｜" + "；".join(parts))

    def _run_layer3_repo(self, ctx, today: date) -> None:
        """Layer 3: park remaining idle cash at 14:55 in 1-day treasury repo (1,000-yuan lots)."""
        idle_cash = float(ctx.portfolio.cash) - self._repo.min_reserve_cash
        lots_count = int(math.floor(idle_cash / self._repo.lot_amount))
        if lots_count <= 0:
            return
        parked_amount = lots_count * self._repo.lot_amount
        ctx.state.setdefault("repo_parked", []).append(
            {"dt": today.isoformat(), "symbol": self._repo.symbol, "amount": parked_amount}
        )
        log.info("overlay.layer3_repo_park", symbol=self._repo.symbol, amount=parked_amount, dt=str(today))
        ctx.report(note=f"14:55 第3层逆回购泊车｜{self._repo.symbol} 闲置现金 {parked_amount:,.0f} 元（次日 09:00 自动可用）")
