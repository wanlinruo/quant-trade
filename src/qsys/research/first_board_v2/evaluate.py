"""Path A vs Path B fair comparison and OOS verdict for First-Board v2 (#795)."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from qsys.research.first_board_v2.funnel import assign_split
from qsys.research.first_board_v2.portfolio import EventPortfolioConfig, simulate_event_portfolio


@dataclass(frozen=True)
class ComparisonConfig:
    """Dual-blind OOS gate (TEST + OBS must both pass on unrounded metrics)."""

    min_obs_trades: int = 30
    min_sharpe: float = 0.50
    max_drawdown: float = 0.15
    min_month_win_rate: float = 0.60
    max_top5_profit_share: float = 0.50
    bootstrap_samples: int = 2_000
    bootstrap_block_size: int = 5
    seed: int = 795


def paired_block_bootstrap_ci(
    returns_a: list[float],
    returns_b: list[float],
    *,
    block_size: int = 5,
    samples: int = 2_000,
    seed: int = 795,
) -> tuple[float, float, float]:
    """Paired moving block bootstrap on (returns_a - returns_b) over common sessions."""
    if len(returns_a) != len(returns_b):
        raise ValueError("paired series must have identical length")
    n = len(returns_a)
    if n == 0:
        return 0.0, 0.0, 0.0
    diffs = [a - b for a, b in zip(returns_a, returns_b, strict=True)]
    mean_diff = sum(diffs) / n
    b = max(1, min(block_size, n))
    num_blocks = math.ceil(n / b)
    rng = random.Random(seed)
    draws: list[float] = []
    for _ in range(samples):
        buf: list[float] = []
        for _ in range(num_blocks):
            start = rng.randrange(n - b + 1)
            buf.extend(diffs[start : start + b])
        draws.append(sum(buf[:n]) / n)
    draws.sort()
    low = draws[max(0, min(int(samples * 0.025), samples - 1))]
    high = draws[max(0, min(int(samples * 0.975), samples - 1))]
    return round(mean_diff, 6), round(low, 6), round(high, 6)


def _calendar_sessions_for_split(
    warehouse: Path | None,
    universe_split: pl.DataFrame,
    split_name: str,
) -> list[date]:
    """Use full authoritative SSE trading_calendar sessions for ``split_name`` (H-R2-1)."""
    targets = sorted(universe_split["target_session"].unique().to_list())
    if not targets:
        return []
    if warehouse is None:
        return targets
    cal_paths = sorted((Path(warehouse) / "trading_calendar").glob("year=*/part.parquet"))
    if not cal_paths:
        return targets
    lf = pl.scan_parquet(cal_paths)
    cols = set(lf.collect_schema().names())
    cond = pl.col("is_open").fill_null(False) & (pl.col("dt") >= targets[0])
    if "market" in cols:
        cond = cond & (pl.col("market") == "SSE")
    elif "exchange" in cols:
        cond = cond & (pl.col("exchange") == "SSE")
    cal_days = sorted(
        lf.filter(cond).select("dt").unique().collect()["dt"].to_list()
    )
    in_split = [d for d in cal_days if assign_split(d) == split_name]
    return in_split or targets


def _evaluate_single_path_verdict(
    split_raw: dict[str, dict[str, Any]],
    split_counts: dict[str, dict[str, int]],
    config: ComparisonConfig,
) -> dict[str, Any]:
    test_r = split_raw.get("TEST")
    obs_r = split_raw.get("OBS")
    if test_r is None or obs_r is None:
        return {
            "passed": False,
            "checks": {"test_and_obs_present": False},
        }
    test_c = split_counts["TEST"]
    obs_c = split_counts["OBS"]
    # L1: compare unrounded float metrics + require zero unclosed/missing exits.
    checks = {
        "test_and_obs_present": True,
        "test_zero_missing_exits": test_c["unclosed_or_missing_exit"] == 0,
        "test_positive_cum_return": test_r["cum_return"] > 0.0,
        "test_max_drawdown_within_limit": test_r["max_drawdown"] <= config.max_drawdown,
        "obs_zero_missing_exits": obs_c["unclosed_or_missing_exit"] == 0,
        "obs_sufficient_trades": obs_c["settled_in_split_trades"] >= config.min_obs_trades,
        "obs_positive_cum_return": obs_r["cum_return"] > 0.0,
        "obs_sharpe_above_floor": obs_r["annualised_sharpe"] >= config.min_sharpe,
        "obs_max_drawdown_within_limit": obs_r["max_drawdown"] <= config.max_drawdown,
        "obs_month_win_rate_ok": obs_r["month_win_rate"] >= config.min_month_win_rate,
        "obs_top5_profit_share_ok": obs_r["top5_profit_share"] <= config.max_top5_profit_share,
    }
    return {
        "passed": all(checks.values()),
        "checks": checks,
    }


def evaluate_dual_paths(
    universe: pl.DataFrame,
    path_a_trades: pl.DataFrame,
    path_b_trades: pl.DataFrame,
    *,
    warehouse: Path | None = None,
    portfolio_config: EventPortfolioConfig = EventPortfolioConfig(),
    comparison_config: ComparisonConfig = ComparisonConfig(),
) -> dict[str, Any]:
    """Evaluate Path A and Path B on identical authoritative split sessions with paired bootstrap."""
    splits_present = [
        sp for sp in ("VALID", "TEST", "OBS")
        if not universe.filter(pl.col("split") == sp).is_empty()
    ]
    path_a_by_split: dict[str, dict[str, Any]] = {}
    path_b_by_split: dict[str, dict[str, Any]] = {}
    path_a_raw: dict[str, dict[str, Any]] = {}
    path_b_raw: dict[str, dict[str, Any]] = {}
    path_a_counts: dict[str, dict[str, int]] = {}
    path_b_counts: dict[str, dict[str, int]] = {}
    paired_by_split: dict[str, dict[str, Any]] = {}
    split_sessions: dict[str, list[date]] = {}

    for sp in splits_present:
        sp_df = universe.filter(pl.col("split") == sp)
        sessions = _calendar_sessions_for_split(warehouse, sp_df, sp)
        split_sessions[sp] = sessions
        res_a = simulate_event_portfolio(path_a_trades, sessions, portfolio_config)
        res_b = simulate_event_portfolio(path_b_trades, sessions, portfolio_config)
        rets_a = [res_a["daily_returns"][d.isoformat()] for d in sessions]
        rets_b = [res_b["daily_returns"][d.isoformat()] for d in sessions]
        mean_diff, ci_low, ci_high = paired_block_bootstrap_ci(
            rets_a,
            rets_b,
            block_size=comparison_config.bootstrap_block_size,
            samples=comparison_config.bootstrap_samples,
            seed=comparison_config.seed,
        )
        path_a_raw[sp] = res_a["raw_metrics"]
        path_b_raw[sp] = res_b["raw_metrics"]
        path_a_counts[sp] = {
            "settled_in_split_trades": res_a["settled_in_split_trades"],
            "unclosed_or_missing_exit": res_a["unclosed_or_missing_exit"],
        }
        path_b_counts[sp] = {
            "settled_in_split_trades": res_b["settled_in_split_trades"],
            "unclosed_or_missing_exit": res_b["unclosed_or_missing_exit"],
        }
        strip = {"daily_returns", "accepted_keys", "raw_metrics"}
        path_a_by_split[sp] = {k: v for k, v in res_a.items() if k not in strip}
        path_b_by_split[sp] = {k: v for k, v in res_b.items() if k not in strip}
        paired_by_split[sp] = {
            "common_sessions": len(sessions),
            "mean_daily_diff_a_minus_b": mean_diff,
            "ci95_low": ci_low,
            "ci95_high": ci_high,
        }

    verdict_a = _evaluate_single_path_verdict(path_a_raw, path_a_counts, comparison_config)
    verdict_b = _evaluate_single_path_verdict(path_b_raw, path_b_counts, comparison_config)

    # Board-tier breakdown (main_10pct vs gem_20pct): standalone full-slot replay on the SAME
    # split calendar sessions as the combined portfolio (never shortened by late-appearing symbols).
    by_board_tier: dict[str, dict[str, Any]] = {}
    if "board_tier" in universe.columns:
        if not path_a_trades.is_empty() and "board_tier" not in path_a_trades.columns:
            raise ValueError("path_a_trades missing required 'board_tier' column")
        if not path_b_trades.is_empty() and "board_tier" not in path_b_trades.columns:
            raise ValueError("path_b_trades missing required 'board_tier' column")
        for tier in ("main_10pct", "gem_20pct"):
            u_tier = universe.filter(pl.col("board_tier") == tier)
            if u_tier.is_empty():
                continue
            ta = path_a_trades.filter(pl.col("board_tier") == tier) if not path_a_trades.is_empty() else pl.DataFrame()
            tb = path_b_trades.filter(pl.col("board_tier") == tier) if not path_b_trades.is_empty() else pl.DataFrame()
            tier_a: dict[str, Any] = {}
            tier_b: dict[str, Any] = {}
            for sp in splits_present:
                sessions = split_sessions[sp]
                ra = simulate_event_portfolio(ta, sessions, portfolio_config)
                rb = simulate_event_portfolio(tb, sessions, portfolio_config)
                strip = {"daily_returns", "accepted_keys", "raw_metrics"}
                tier_a[sp] = {k: v for k, v in ra.items() if k not in strip}
                tier_b[sp] = {k: v for k, v in rb.items() if k not in strip}
            by_board_tier[tier] = {
                "replay_mode": "standalone_full_slots",
                "path_a_early_ignition": tier_a,
                "path_b_intraday_breakout": tier_b,
            }

    return {
        "path_a_early_ignition": {
            "metrics": path_a_by_split,
            "verdict": verdict_a,
        },
        "path_b_intraday_breakout": {
            "metrics": path_b_by_split,
            "verdict": verdict_b,
        },
        "by_board_tier": by_board_tier,
        "paired_comparison_a_minus_b": paired_by_split,
        "any_path_ready_for_phase2_shadow": bool(verdict_a["passed"] or verdict_b["passed"]),
    }
