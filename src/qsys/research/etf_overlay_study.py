"""Route A & Route B ETF overlay study and shared-cash portfolio simulator.

Evaluates:
- Route A: Close-of-day extreme volume surge broad-based ETF beta sniper (T+N hold)
- Route B: Close-of-day broad-based ETF trend / momentum rotation (permanent second leg)
- Portfolio Overlay: Combines Route A / B with Structural V1.2 baseline under:
    1. standalone (V1.2 only)
    2. split_budget (independent sub-accounts, e.g., 70/30, 80/20)
    3. shared_hard (shared cash pool, ETF occupies idle cash -> measures crowding-out)
    4. shared_v12_priority (09:25 pre-liquidation: sell T+1 unlocked ETF at 09:30 open
       whenever V1.2 needs cash -> zero V1.2 crowding-out, explicit liquidation friction)
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Any

import polars as pl

TRADING_DAYS_PER_YEAR = 242.0
ETF_COMMISSION_RATE = 0.000075
ETF_MIN_COMMISSION = 5.0


@dataclass(frozen=True, slots=True)
class CostConfig:
    commission_rate: float = ETF_COMMISSION_RATE
    min_commission: float = ETF_MIN_COMMISSION
    slippage_bps: float = 5.0  # one-way slippage in basis points

    def fee(self, notional: float) -> float:
        if notional <= 0:
            return 0.0
        return max(self.min_commission, notional * self.commission_rate)

    def buy_price(self, raw_price: float) -> float:
        return raw_price * (1.0 + self.slippage_bps / 10_000.0)

    def sell_price(self, raw_price: float) -> float:
        return raw_price * (1.0 - self.slippage_bps / 10_000.0)


@dataclass(frozen=True, slots=True)
class PerformanceSummary:
    name: str
    start: str
    end: str
    days: int
    total_return: float
    cagr: float
    annual_vol: float
    sharpe: float
    max_drawdown: float
    calmar: float
    avg_utilization: float
    empty_days_pct: float
    trades: int
    win_rate: float | None
    avg_trade_return: float | None
    extra: dict[str, Any]


def compute_metrics(
    name: str,
    dates: list[date],
    equities: list[float],
    utilizations: list[float],
    trade_returns: list[float],
    extra: dict[str, Any] | None = None,
) -> PerformanceSummary:
    n = len(equities)
    if n == 0:
        return PerformanceSummary(
            name=name, start="", end="", days=0,
            total_return=0.0, cagr=0.0, annual_vol=0.0, sharpe=0.0,
            max_drawdown=0.0, calmar=0.0, avg_utilization=0.0,
            empty_days_pct=1.0, trades=0, win_rate=None,
            avg_trade_return=None, extra=extra or {},
        )
    total_ret = equities[-1] / equities[0] - 1.0 if equities[0] > 0 else 0.0
    years = max(n / TRADING_DAYS_PER_YEAR, 1.0 / TRADING_DAYS_PER_YEAR)
    cagr = (1.0 + total_ret) ** (1.0 / years) - 1.0 if total_ret > -1.0 else -1.0

    daily_rets = [
        equities[i] / equities[i - 1] - 1.0
        for i in range(1, n)
        if equities[i - 1] > 0
    ]
    if len(daily_rets) >= 2:
        mean_r = sum(daily_rets) / len(daily_rets)
        var_r = sum((r - mean_r) ** 2 for r in daily_rets) / (len(daily_rets) - 1)
        std_r = math.sqrt(var_r)
        ann_vol = std_r * math.sqrt(TRADING_DAYS_PER_YEAR)
        sharpe = (mean_r / std_r * math.sqrt(TRADING_DAYS_PER_YEAR)) if std_r > 1e-12 else 0.0
    else:
        ann_vol = 0.0
        sharpe = 0.0

    peak = equities[0]
    max_dd = 0.0
    for eq in equities:
        if eq > peak:
            peak = eq
        if peak > 0:
            dd = eq / peak - 1.0
            if dd < max_dd:
                max_dd = dd
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else 0.0

    avg_util = sum(utilizations) / len(utilizations) if utilizations else 0.0
    empty_pct = sum(1 for u in utilizations if u < 0.01) / len(utilizations) if utilizations else 1.0
    win_rate = (
        sum(1 for r in trade_returns if r > 0) / len(trade_returns)
        if trade_returns else None
    )
    avg_tr = (sum(trade_returns) / len(trade_returns)) if trade_returns else None

    return PerformanceSummary(
        name=name,
        start=str(dates[0]),
        end=str(dates[-1]),
        days=n,
        total_return=total_ret,
        cagr=cagr,
        annual_vol=ann_vol,
        sharpe=sharpe,
        max_drawdown=max_dd,
        calmar=calmar,
        avg_utilization=avg_util,
        empty_days_pct=empty_pct,
        trades=len(trade_returns),
        win_rate=win_rate,
        avg_trade_return=avg_tr,
        extra=extra or {},
    )


def prepare_etf_features(
    etf_df: pl.DataFrame,
    market_regime: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """Compute strictly causal (<= T) daily indicators for each ETF."""
    df = etf_df.sort(["symbol", "dt"]).with_columns(
        (pl.col("adj_close") / pl.col("adj_close").shift(1).over("symbol") - 1.0).alias("ret"),
        (
            pl.col("amount")
            / pl.col("amount").shift(1).rolling_mean(20).over("symbol")
        ).alias("amt_ratio20"),
        pl.col("adj_close").rolling_mean(5).over("symbol").alias("ma5"),
        pl.col("adj_close").rolling_mean(20).over("symbol").alias("ma20"),
        (pl.col("adj_close") / pl.col("adj_close").shift(20).over("symbol") - 1.0).alias("mom20"),
    ).with_columns(
        pl.col("ret").shift(1).over("symbol").alias("prev_ret"),
        (
            pl.col("ret").rolling_std(20).over("symbol") * math.sqrt(TRADING_DAYS_PER_YEAR)
        ).alias("vol20"),
    )
    if market_regime is not None and market_regime.height > 0:
        cols = [c for c in ("dt", "market_advance_ratio", "market_median_return_1d") if c in market_regime.columns]
        if len(cols) > 1:
            df = df.join(market_regime.select(cols).unique(subset=["dt"]), on="dt", how="left")
    return df


def build_route_a_targets(
    features: pl.DataFrame,
    *,
    symbol: str,
    ret_min: float = 0.03,
    amt_ratio_min: float = 1.2,
    prev_ret_max: float | None = 0.02,
    breadth_min: float | None = None,
    hold_days: int = 5,
    stop_mid_bar: bool = False,
) -> dict[date, dict[str, float]]:
    """Route A: Close-of-day extreme volume surge broad-based ETF sniper.

    Returns {dt: {symbol: target_weight}} decided strictly at dt close (14:50-15:00).
    """
    sub = features.filter(pl.col("symbol") == symbol).sort("dt")
    targets: dict[date, dict[str, float]] = {}
    holding_days_left = 0
    stop_level: float | None = None

    for row in sub.iter_rows(named=True):
        dt = row["dt"]
        ret = row["ret"]
        prev_ret = row["prev_ret"]
        amt_r = row["amt_ratio20"]
        close = row["adj_close"]
        open_p = row["adj_open"]
        adv = row.get("market_advance_ratio")

        # Check exit of existing position first (T+1 already satisfied since entered on prior day)
        if holding_days_left > 0:
            holding_days_left -= 1
            if stop_mid_bar and stop_level is not None and close < stop_level:
                holding_days_left = 0
                stop_level = None

        # Check fresh entry signal (only when flat to avoid pyramiding into climax)
        if holding_days_left == 0:
            cond = (
                ret is not None
                and amt_r is not None
                and ret >= ret_min
                and amt_r >= amt_ratio_min
            )
            if cond and prev_ret_max is not None:
                cond = prev_ret is not None and prev_ret < prev_ret_max
            if cond and breadth_min is not None:
                cond = adv is not None and adv >= breadth_min
            if cond:
                holding_days_left = hold_days
                stop_level = 0.5 * (open_p + close) if stop_mid_bar else None

        targets[dt] = {symbol: 1.0} if holding_days_left > 0 else {}
    return targets


def build_route_a_dual_targets(
    features: pl.DataFrame,
    *,
    symbols: tuple[str, str] = ("510500.SH", "510300.SH"),
    ret_min: float = 0.03,
    amt_ratio_min: float = 1.2,
    prev_ret_max: float | None = 0.02,
    breadth_min: float | None = None,
    hold_days: int = 5,
    stop_mid_bar: bool = False,
) -> dict[date, dict[str, float]]:
    """Dual broad-based ETF Route A combiner: split 50/50 when both active, 100% when one active."""
    s1, s2 = symbols
    t1 = build_route_a_targets(
        features, symbol=s1, ret_min=ret_min, amt_ratio_min=amt_ratio_min,
        prev_ret_max=prev_ret_max, breadth_min=breadth_min,
        hold_days=hold_days, stop_mid_bar=stop_mid_bar,
    )
    t2 = build_route_a_targets(
        features, symbol=s2, ret_min=ret_min, amt_ratio_min=amt_ratio_min,
        prev_ret_max=prev_ret_max, breadth_min=breadth_min,
        hold_days=hold_days, stop_mid_bar=stop_mid_bar,
    )
    combined: dict[date, dict[str, float]] = {}
    for dt in sorted(set(t1) | set(t2)):
        a = bool(t1.get(dt))
        b = bool(t2.get(dt))
        if a and b:
            combined[dt] = {s1: 0.5, s2: 0.5}
        elif a:
            combined[dt] = {s1: 1.0}
        elif b:
            combined[dt] = {s2: 1.0}
        else:
            combined[dt] = {}
    return combined


def build_route_b_single_trend_targets(
    features: pl.DataFrame,
    *,
    symbol: str,
    require_ma5_above_ma20: bool = True,
    vol_target: float | None = None,
) -> dict[date, dict[str, float]]:
    """Route B1: Single broad ETF trend following at close."""
    sub = features.filter(pl.col("symbol") == symbol).sort("dt")
    targets: dict[date, dict[str, float]] = {}
    in_pos = False

    for row in sub.iter_rows(named=True):
        dt = row["dt"]
        close = row["adj_close"]
        ma5 = row["ma5"]
        ma20 = row["ma20"]
        vol20 = row["vol20"]

        if ma20 is None or (require_ma5_above_ma20 and ma5 is None):
            targets[dt] = {}
            continue

        if not in_pos:
            enter = close > ma20 and (not require_ma5_above_ma20 or ma5 > ma20)
            if enter:
                in_pos = True
        else:
            if close < ma20:
                in_pos = False

        if in_pos:
            w = 1.0
            if vol_target is not None and vol20 is not None and vol20 > 1e-6:
                w = min(1.0, vol_target / vol20)
            targets[dt] = {symbol: w}
        else:
            targets[dt] = {}
    return targets


def build_route_b_rotation_targets(
    features: pl.DataFrame,
    *,
    equity_symbols: list[str],
    rebalance_every: int = 5,
    defensive_gold: str | None = None,
    defensive_bond: str | None = None,
    vol_target: float | None = None,
) -> dict[date, dict[str, float]]:
    """Route B2/B3: Broad-based ETF 20-day momentum + MA20 trend rotation at close."""
    all_syms = set(equity_symbols)
    if defensive_gold:
        all_syms.add(defensive_gold)
    if defensive_bond:
        all_syms.add(defensive_bond)

    sub = features.filter(pl.col("symbol").is_in(sorted(all_syms))).sort(["dt", "symbol"])
    by_day: dict[date, dict[str, dict[str, Any]]] = {}
    for row in sub.iter_rows(named=True):
        by_day.setdefault(row["dt"], {})[row["symbol"]] = row

    dates = sorted(by_day)
    targets: dict[date, dict[str, float]] = {}
    current_target: dict[str, float] = {}

    for idx, dt in enumerate(dates):
        day_rows = by_day[dt]
        # Force defensive check daily if current equity holding breaks MA20
        broken = False
        for sym in list(current_target):
            if sym in equity_symbols:
                r = day_rows.get(sym)
                if r is None or r["ma20"] is None or r["adj_close"] < r["ma20"]:
                    broken = True

        if idx % rebalance_every == 0 or broken:
            candidates: list[tuple[float, str, float | None]] = []
            for sym in equity_symbols:
                r = day_rows.get(sym)
                if r is None:
                    continue
                mom = r["mom20"]
                ma20 = r["ma20"]
                close = r["adj_close"]
                if mom is not None and ma20 is not None and mom > 0 and close > ma20:
                    candidates.append((float(mom), sym, r["vol20"]))

            if candidates:
                candidates.sort(reverse=True)
                _, best_sym, best_vol = candidates[0]
                w = 1.0
                if vol_target is not None and best_vol is not None and best_vol > 1e-6:
                    w = min(1.0, vol_target / float(best_vol))
                current_target = {best_sym: w}
            else:
                # Defensive fallback if configured, else cash
                chosen_def: dict[str, float] = {}
                if defensive_gold and defensive_gold in day_rows:
                    gr = day_rows[defensive_gold]
                    if gr["ma20"] is not None and gr["adj_close"] > gr["ma20"]:
                        chosen_def = {defensive_gold: 1.0}
                if not chosen_def and defensive_bond and defensive_bond in day_rows:
                    chosen_def = {defensive_bond: 1.0}
                current_target = chosen_def

        targets[dt] = dict(current_target)
    return targets


def simulate_etf_standalone(
    name: str,
    features: pl.DataFrame,
    targets: dict[date, dict[str, float]],
    *,
    start: date,
    end: date,
    initial_cash: float = 100_000.0,
    cost: CostConfig = CostConfig(),
    exclude_window: tuple[date, date] | None = None,
) -> tuple[PerformanceSummary, list[dict[str, Any]]]:
    """Standalone T+1-compliant ETF close-to-close backtest."""
    sub = features.filter((pl.col("dt") >= start) & (pl.col("dt") <= end)).sort(["dt", "symbol"])
    prices: dict[date, dict[str, float]] = {}
    for row in sub.iter_rows(named=True):
        prices.setdefault(row["dt"], {})[row["symbol"]] = float(row["adj_close"])

    dates = sorted(prices)
    cash = initial_cash
    # symbol -> (shares, avg_cost, last_buy_dt)
    positions: dict[str, tuple[float, float, date]] = {}
    out_dates: list[date] = []
    equities: list[float] = []
    utils: list[float] = []
    trade_returns: list[float] = []
    daily_rows: list[dict[str, Any]] = []

    for dt in dates:
        if exclude_window and exclude_window[0] <= dt <= exclude_window[1]:
            # Skip opening new positions during excluded window, mark-to-market only
            desired: dict[str, float] = {}
        else:
            desired = targets.get(dt, {})

        day_px = prices[dt]
        mv = sum(sh * day_px[s] for s, (sh, _, _) in positions.items() if s in day_px)
        total_eq = cash + mv

        # 1. Sell symbols whose target weight decreased (only if T+1 unlocked: bought < dt)
        for sym in list(positions):
            if sym not in day_px:
                continue
            sh, avg_c, bought_dt = positions[sym]
            if bought_dt >= dt:
                continue  # T+1 lock
            target_val = total_eq * desired.get(sym, 0.0)
            cur_val = sh * day_px[sym]
            if cur_val > target_val + 1e-6:
                sell_val = cur_val - target_val
                sell_sh = min(sh, sell_val / day_px[sym])
                exec_px = cost.sell_price(day_px[sym])
                gross = sell_sh * exec_px
                fee = cost.fee(gross)
                cash += gross - fee
                if sell_sh >= sh - 1e-9:
                    trade_returns.append(exec_px / avg_c - 1.0)
                    del positions[sym]
                else:
                    positions[sym] = (sh - sell_sh, avg_c, bought_dt)

        # 2. Buy symbols whose target weight increased using available cash
        mv = sum(sh * day_px[s] for s, (sh, _, _) in positions.items() if s in day_px)
        total_eq = cash + mv
        for sym, w in desired.items():
            if w <= 0 or sym not in day_px:
                continue
            cur_sh, cur_avg, _ = positions.get(sym, (0.0, 0.0, dt))
            cur_val = cur_sh * day_px[sym]
            target_val = total_eq * w
            need_val = target_val - cur_val
            if need_val <= 100.0 or cash <= 100.0:
                continue
            spend = min(need_val, cash)
            fee = cost.fee(spend)
            if spend <= fee:
                continue
            net_spend = spend - fee
            exec_px = cost.buy_price(day_px[sym])
            add_sh = net_spend / exec_px
            new_sh = cur_sh + add_sh
            new_avg = (cur_sh * cur_avg + add_sh * exec_px) / new_sh
            cash -= spend
            positions[sym] = (new_sh, new_avg, dt)

        # 3. End-of-day mark-to-market
        mv = sum(sh * day_px[s] for s, (sh, _, _) in positions.items() if s in day_px)
        total_eq = cash + mv
        out_dates.append(dt)
        equities.append(total_eq)
        utils.append(mv / total_eq if total_eq > 0 else 0.0)
        daily_rows.append(
            {"dt": dt, "cash": cash, "mv": mv, "equity": total_eq, "util": utils[-1]}
        )

    summary = compute_metrics(name, out_dates, equities, utils, trade_returns)
    return summary, daily_rows


def simulate_portfolio_overlay(
    name: str,
    v12_equity: pl.DataFrame,
    v12_fills: pl.DataFrame,
    etf_features: pl.DataFrame,
    etf_targets: dict[date, dict[str, float]],
    *,
    mode: str,
    etf_max_cap: float = 0.50,
    split_etf_weight: float = 0.30,
    repo_annual_rate: float = 0.0,
    cost: CostConfig = CostConfig(),
) -> tuple[PerformanceSummary, dict[str, Any]]:
    """Simulate Structural V1.2 + ETF overlay under shared-cash or split-budget rules.

    Supported modes:
    - 'v12_only': Pure Structural V1.2 baseline
    - 'split_budget': Independent sub-accounts (1 - split_etf_weight) V1.2 + split_etf_weight ETF
    - 'shared_hard': Shared cash pool; ETF uses idle cash up to etf_max_cap; V1.2 morning buys
      are scaled down if cash is insufficient (measures crowding-out cost)
    - 'shared_v12_priority': Shared cash pool; ETF uses idle cash up to etf_max_cap; if V1.2
      needs cash at 09:30 open, T+1 unlocked ETF shares are liquidated at 09:30 open first
      (with full fee + slippage) so V1.2 executes 100% uncapped.
    """
    if mode not in ("v12_only", "split_budget", "shared_hard", "shared_v12_priority"):
        raise ValueError(f"Unsupported mode: {mode}")

    eq_df = v12_equity.sort("dt")
    dates = [
        d if isinstance(d, date) else date.fromisoformat(str(d))
        for d in eq_df["dt"].to_list()
    ]
    if not dates:
        raise ValueError("Empty v12_equity")

    start_dt, end_dt = dates[0], dates[-1]
    initial_cash = float(eq_df["total_value"][0])

    # Build V1.2 baseline daily buy/sell cashflows and mark-to-market return per day
    fills = v12_fills.with_columns(
        pl.col("filled_at").str.slice(0, 10).str.strptime(pl.Date, "%Y-%m-%d").alias("dt")
    )
    buys_by_day: dict[date, list[tuple[str, float, float]]] = {}
    sells_by_day: dict[date, list[tuple[str, float, float]]] = {}
    for row in fills.iter_rows(named=True):
        dt = row["dt"]
        sym = str(row["symbol"])
        notional = float(row["notional"])
        fee = float(row["fee"])
        if row["side"] == "buy":
            buys_by_day.setdefault(dt, []).append((sym, notional + fee, notional))
        else:
            sells_by_day.setdefault(dt, []).append((sym, notional - fee, notional))

    # Build baseline V1.2 daily market value & cash
    v12_base_mv: dict[date, float] = {}
    v12_base_cash: dict[date, float] = {}
    v12_base_eq: dict[date, float] = {}
    for row in eq_df.iter_rows(named=True):
        d = row["dt"] if isinstance(row["dt"], date) else date.fromisoformat(str(row["dt"]))
        v12_base_mv[d] = float(row["market_value"])
        v12_base_cash[d] = float(row["cash"])
        v12_base_eq[d] = float(row["total_value"])

    if mode == "v12_only":
        equities = [v12_base_eq[d] for d in dates]
        utils = [v12_base_mv[d] / v12_base_eq[d] if v12_base_eq[d] > 0 else 0.0 for d in dates]
        summary = compute_metrics(name, dates, equities, utils, [])
        peak = equities[0]
        dds = []
        for e in equities:
            if e > peak:
                peak = e
            dds.append(round(e / peak - 1.0, 5))
        return summary, {
            "crowded_buy_days": 0, "crowded_cash_shortfall": 0.0,
            "priority_liquidations": 0, "repo_interest": 0.0,
            "curve": {
                "dates": [str(d) for d in dates],
                "rets": [round(e / equities[0] - 1.0, 5) for e in equities],
                "dds": dds,
                "utils": [round(u, 4) for u in utils],
            },
        }

    if mode == "split_budget":
        v12_w = 1.0 - split_etf_weight
        _, etf_rows = simulate_etf_standalone(
            f"{name}_etf_sub",
            etf_features,
            etf_targets,
            start=start_dt,
            end=end_dt,
            initial_cash=initial_cash * split_etf_weight,
            cost=cost,
        )
        etf_by_dt = {r["dt"]: r for r in etf_rows}
        equities = []
        utils = []
        last_etf_eq = initial_cash * split_etf_weight
        last_etf_mv = 0.0
        for d in dates:
            er = etf_by_dt.get(d)
            if er is not None:
                last_etf_eq = er["equity"]
                last_etf_mv = er["mv"]
            v_eq = v12_base_eq[d] * v12_w
            v_mv = v12_base_mv[d] * v12_w
            tot = v_eq + last_etf_eq
            equities.append(tot)
            utils.append((v_mv + last_etf_mv) / tot if tot > 0 else 0.0)
        summary = compute_metrics(
            name, dates, equities, utils, [],
            extra={"mode": mode, "split_etf_weight": split_etf_weight},
        )
        return summary, {"crowded_buy_days": 0, "crowded_cash_shortfall": 0.0, "priority_liquidations": 0}

    # Shared cash pool modes ('shared_hard' & 'shared_v12_priority')
    etf_sub = etf_features.filter((pl.col("dt") >= start_dt) & (pl.col("dt") <= end_dt)).sort(["dt", "symbol"])
    etf_close: dict[date, dict[str, float]] = {}
    etf_open: dict[date, dict[str, float]] = {}
    for row in etf_sub.iter_rows(named=True):
        etf_close.setdefault(row["dt"], {})[row["symbol"]] = float(row["adj_close"])
        etf_open.setdefault(row["dt"], {})[row["symbol"]] = float(row["adj_open"])

    # Strictly cash-conserving replay of V1.2 sleeve alongside ETF sleeve.
    # For each day t, derive exact baseline V1.2 exposure, sell fraction, and sleeve return:
    #   base_eq[t] - base_eq[t-1] = base_pnl[t]
    #   base_active_capital[t] = prev_base_mv + base_buy_cost[t]
    #   base_sleeve_ret[t] = base_pnl[t] / base_active_capital[t] (when > 0)
    #   After intraday P&L, V1.2 releases base_sell_ratio of its active capital back to cash:
    #   base_post_pnl_val = base_active_capital[t] + base_pnl[t] = base_mv[t] + base_sell_net[t]
    #   sell_fraction[t] = base_sell_net[t] / base_post_pnl_val
    # This guarantees exact conservation: when etf_targets is empty, shared mode reproduces
    # v12_only equity to machine precision!
    cash = initial_cash
    etf_pos: dict[str, tuple[float, float, date]] = {}  # sym -> (shares, avg_cost, bought_dt)
    v12_mv = 0.0

    out_dates: list[date] = []
    equities: list[float] = []
    utils: list[float] = []
    etf_trade_returns: list[float] = []

    crowded_buy_days = 0
    crowded_cash_shortfall = 0.0
    total_v12_buy_need = 0.0
    total_v12_buy_filled = 0.0
    priority_liquidations = 0
    priority_liquidation_notional = 0.0
    priority_liquidation_fees = 0.0
    repo_interest_total = 0.0

    prev_base_mv = 0.0
    prev_base_eq = initial_cash
    prev_dt = dates[0]

    for idx_day, dt in enumerate(dates):
        # Layer 3: 14:55 overnight 1-day treasury repo (GC001/R-001) matures at 09:00 next session
        if idx_day > 0 and repo_annual_rate > 0.0 and cash >= 1000.0:
            cal_days = max(1, (dt - prev_dt).days)
            parked = int(cash // 1000) * 1000.0
            gross_interest = parked * repo_annual_rate * (cal_days / 365.0)
            net_interest = max(0.0, gross_interest - parked * 0.00001)
            cash += net_interest
            repo_interest_total += net_interest

        day_close = etf_close.get(dt, {})
        day_open = etf_open.get(dt, {})

        day_buys = buys_by_day.get(dt, [])
        day_sells = sells_by_day.get(dt, [])
        base_buy_cost = sum(cost_out for _, cost_out, _ in day_buys)
        base_sell_net = sum(net_in for _, net_in, _ in day_sells)
        cur_base_mv = v12_base_mv[dt]
        cur_base_eq = v12_base_eq[dt]
        base_pnl = cur_base_eq - prev_base_eq

        # Desired V1.2 buy scaled proportionally to current total portfolio equity vs baseline
        cur_etf_open_mv = sum(
            sh * day_open.get(s, day_close.get(s, avg_c))
            for s, (sh, avg_c, _) in etf_pos.items()
        )
        cur_total_open_eq = cash + v12_mv + cur_etf_open_mv
        eq_ratio = (cur_total_open_eq / prev_base_eq) if prev_base_eq > 0 else 1.0
        v12_buy_need = base_buy_cost * eq_ratio

        # Step 1: 09:30 Morning — V1.2 buy demand
        actual_v12_buy = 0.0
        if v12_buy_need > 1e-6:
            total_v12_buy_need += v12_buy_need

            # In priority mode, liquidate T+1 unlocked ETF at 09:30 open if cash < v12_buy_need
            if mode == "shared_v12_priority" and cash < v12_buy_need - 1e-6:
                shortfall = v12_buy_need - cash
                for sym in list(etf_pos):
                    if shortfall <= 1e-6:
                        break
                    sh, avg_c, bought_dt = etf_pos[sym]
                    if bought_dt >= dt or sym not in day_open:
                        continue  # T+1 locked
                    open_px = day_open[sym]
                    exec_px = cost.sell_price(open_px)
                    max_gross = sh * exec_px
                    target_gross = min(max_gross, shortfall * 1.002 + cost.min_commission)
                    sell_sh = min(sh, target_gross / exec_px)
                    gross = sell_sh * exec_px
                    fee = cost.fee(gross)
                    cash += max(0.0, gross - fee)
                    shortfall = max(0.0, v12_buy_need - cash)
                    priority_liquidations += 1
                    priority_liquidation_notional += gross
                    priority_liquidation_fees += fee
                    if sell_sh >= sh - 1e-9:
                        etf_trade_returns.append(exec_px / avg_c - 1.0)
                        del etf_pos[sym]
                    else:
                        etf_pos[sym] = (sh - sell_sh, avg_c, bought_dt)

            if cash >= v12_buy_need - 1e-6:
                actual_v12_buy = v12_buy_need
            else:
                actual_v12_buy = max(0.0, cash)
                crowded_buy_days += 1
                crowded_cash_shortfall += v12_buy_need - actual_v12_buy

            cash = max(0.0, cash - actual_v12_buy)
            total_v12_buy_filled += actual_v12_buy

        # Step 2: Apply exact baseline V1.2 daily return & intraday sell cash release
        base_active_cap = prev_base_mv + base_buy_cost
        actual_active_cap = v12_mv + actual_v12_buy
        if base_active_cap > 1e-6 and actual_active_cap > 1e-6:
            sleeve_ret = base_pnl / base_active_cap
            actual_post_pnl = max(0.0, actual_active_cap * (1.0 + sleeve_ret))
            base_post_pnl = base_active_cap + base_pnl
            if cur_base_mv <= 1e-6:
                sell_frac = 1.0
            elif base_post_pnl > 1e-6:
                sell_frac = min(1.0, max(0.0, base_sell_net / base_post_pnl))
            else:
                sell_frac = 0.0
            cash_released = actual_post_pnl * sell_frac
            cash += cash_released
            v12_mv = actual_post_pnl - cash_released
        else:
            v12_mv = 0.0

        # Step 3: 14:50 Close — ETF rebalancing using ONLY idle cash (capped by etf_max_cap)
        desired = etf_targets.get(dt, {})
        etf_mv = sum(sh * day_close[s] for s, (sh, _, _) in etf_pos.items() if s in day_close)
        total_eq = cash + v12_mv + etf_mv

        # 3a. Sell ETF if target weight decreased (T+1 unlocked only)
        for sym in list(etf_pos):
            if sym not in day_close:
                continue
            sh, avg_c, bought_dt = etf_pos[sym]
            if bought_dt >= dt:
                continue
            raw_w = desired.get(sym, 0.0)
            capped_w = min(raw_w, etf_max_cap)
            target_val = total_eq * capped_w
            cur_val = sh * day_close[sym]
            if cur_val > target_val + 1e-6:
                sell_sh = min(sh, (cur_val - target_val) / day_close[sym])
                exec_px = cost.sell_price(day_close[sym])
                gross = sell_sh * exec_px
                fee = cost.fee(gross)
                cash += max(0.0, gross - fee)
                if sell_sh >= sh - 1e-9:
                    etf_trade_returns.append(exec_px / avg_c - 1.0)
                    del etf_pos[sym]
                else:
                    etf_pos[sym] = (sh - sell_sh, avg_c, bought_dt)

        # 3b. Buy ETF with idle cash up to etf_max_cap
        etf_mv = sum(sh * day_close[s] for s, (sh, _, _) in etf_pos.items() if s in day_close)
        total_eq = cash + v12_mv + etf_mv
        total_target_w = sum(w for w in desired.values() if w > 0)
        scale_w = min(1.0, etf_max_cap / total_target_w) if total_target_w > 0 else 0.0

        for sym, w in desired.items():
            if w <= 0 or sym not in day_close:
                continue
            target_val = total_eq * (w * scale_w)
            cur_sh, cur_avg, _ = etf_pos.get(sym, (0.0, 0.0, dt))
            cur_val = cur_sh * day_close[sym]
            need_val = target_val - cur_val
            if need_val <= 100.0 or cash <= 100.0:
                continue
            spend = min(need_val, cash)
            fee = cost.fee(spend)
            if spend <= fee:
                continue
            exec_px = cost.buy_price(day_close[sym])
            add_sh = (spend - fee) / exec_px
            new_sh = cur_sh + add_sh
            new_avg = (cur_sh * cur_avg + add_sh * exec_px) / new_sh
            cash -= spend
            etf_pos[sym] = (new_sh, new_avg, dt)

        # Step 4: End-of-day mark-to-market
        etf_mv = sum(sh * day_close[s] for s, (sh, _, _) in etf_pos.items() if s in day_close)
        total_eq = cash + v12_mv + etf_mv
        out_dates.append(dt)
        equities.append(total_eq)
        parked_eff = (int(cash // 1000) * 1000.0) if repo_annual_rate > 0.0 else 0.0
        utils.append((v12_mv + etf_mv + parked_eff) / total_eq if total_eq > 0 else 0.0)
        prev_base_mv = cur_base_mv
        prev_base_eq = cur_base_eq
        prev_dt = dt

    peak = equities[0]
    dds = []
    for e in equities:
        if e > peak:
            peak = e
        dds.append(round(e / peak - 1.0, 5))

    diagnostics = {
        "mode": mode,
        "etf_max_cap": etf_max_cap,
        "repo_annual_rate": repo_annual_rate,
        "repo_interest": round(repo_interest_total, 2),
        "crowded_buy_days": crowded_buy_days,
        "crowded_cash_shortfall": round(crowded_cash_shortfall, 2),
        "v12_fill_ratio": (
            round(total_v12_buy_filled / total_v12_buy_need, 4)
            if total_v12_buy_need > 0 else 1.0
        ),
        "priority_liquidations": priority_liquidations,
        "priority_liquidation_notional": round(priority_liquidation_notional, 2),
        "priority_liquidation_fees": round(priority_liquidation_fees, 2),
        "curve": {
            "dates": [str(d) for d in out_dates],
            "rets": [round(e / equities[0] - 1.0, 5) for e in equities],
            "dds": dds,
            "utils": [round(u, 4) for u in utils],
        },
    }
    summary = compute_metrics(name, out_dates, equities, utils, etf_trade_returns, extra={k: v for k, v in diagnostics.items() if k != "curve"})
    return summary, diagnostics
