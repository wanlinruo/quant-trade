"""Purged walk-forward ablation engine and strict promotion verdict for limit-up v2."""

from __future__ import annotations

import math
import random
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Any, Literal

import numpy as np
import polars as pl

from qsys.research.limit_up_v2.auction_features import AUCTION_0925_FEATURES
from qsys.research.limit_up_v2.features import (
    BASE_FEATURE_COLUMNS,
    FEATURE_COLUMNS,
    TIER_COLUMN,
)
from qsys.research.limit_up_v2.theme_features import (
    THEME_ECHELON_FEATURES,
    THEME_ECHELON_PIT_SEMANTICS,
)
from qsys.research.limit_up_v2.models import (
    GatePolicy,
    MultiHeadLimitUpExpert,
    VALID_GATE_SELECTION_MODES,
    apply_regime_gate,
    classify_regime_series,
    fallback_gate_policy,
    select_gate_policy_on_valid,
    simulate_slot_constrained_daily_returns,
    validate_gate_selection_params,
    validate_robust_runtime_params,
    validate_robust_valid_frame,
)


VARIANT_LEGACY = "legacy_56_p_close"
VARIANT_LEGACY_GATED = "legacy_56_with_gate"
VARIANT_V2_SEAL = "v2_features_p_close"
VARIANT_V2_UTILITY = "v2_decay_multihead_utility"
ALL_VARIANTS = (
    VARIANT_LEGACY,
    VARIANT_LEGACY_GATED,
    VARIANT_V2_SEAL,
    VARIANT_V2_UTILITY,
)


@dataclass(frozen=True)
class EvaluationConfig:
    half_life_days: int = 120
    calibration_months: int = 3
    max_picks_per_day: int = 3
    position_weight: float = 0.10
    bootstrap_samples: int = 2_000
    bootstrap_block_size: int = 5
    random_seed: int = 260
    threads: int = 2
    n_estimators: int = 240
    min_child_samples: int = 40
    backend: Literal["lightgbm", "sklearn"] = "lightgbm"
    min_valid_fills: int = 15
    min_obs_fills: int = 30
    max_drawdown_limit: float = 0.15
    min_month_win_rate: float = 0.60
    max_top5_profit_share: float = 0.50
    include_auction_0925: bool = False
    include_theme_echelon: bool = False
    gate_selection_mode: Literal["legacy_sharpe", "robust_subperiod"] = "legacy_sharpe"
    min_utility_floor: float = 0.005


def resolve_v2_feature_columns(config: EvaluationConfig) -> tuple[str, ...]:
    """Return the canonical ordered v2 feature tuple for ``config``."""
    cols: list[str] = list(FEATURE_COLUMNS)
    if config.include_auction_0925:
        cols.extend(AUCTION_0925_FEATURES)
    if config.include_theme_echelon:
        cols.extend(THEME_ECHELON_FEATURES)
    return tuple(cols)


_FLOAT32_MAX = float(np.finfo(np.float32).max)


def _validate_extension_features(
    dataset: pl.DataFrame,
    columns: tuple[str, ...],
    group_label: str,
) -> None:
    missing = [c for c in columns if c not in dataset.columns]
    if missing:
        raise ValueError(f"dataset missing {group_label} feature columns: {missing}")
    if dataset.is_empty():
        return
    all_missing_cols: list[str] = []
    for c in columns:
        series = dataset[c]
        if not series.dtype.is_numeric():
            raise ValueError(
                f"{group_label} feature column {c!r} must be numeric (got {series.dtype})"
            )
        if series.dtype.is_float():
            if series.is_infinite().any():
                raise ValueError(f"{group_label} feature column {c!r} contains infinite values")
            finite_non_null = series.drop_nulls().drop_nans()
            if not finite_non_null.is_empty() and float(finite_non_null.abs().max()) > _FLOAT32_MAX:
                raise ValueError(
                    f"{group_label} feature column {c!r} overflows float32 finite range"
                )
            missing_cnt = int(series.null_count()) + int(series.is_nan().sum())
        else:
            missing_cnt = int(series.null_count())
        if missing_cnt == dataset.height:
            all_missing_cols.append(c)
    if len(all_missing_cols) == len(columns):
        raise ValueError(
            f"all {group_label} feature columns are 100% null/NaN; refusing silent no-op ablation"
        )


def _month_floor(day: date) -> date:
    return day.replace(day=1)


def _shift_month(day: date, months: int) -> date:
    index = day.year * 12 + day.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _build_robust_valid_day_axis(frame: pl.DataFrame, valid_cutoff: date) -> list[date]:
    """Single shared VALID day-axis builder used by both gate selection and ablation summary."""
    pred_days = frame["prediction_date"].unique().to_list()
    if not pred_days:
        return []
    min_valid_day = min(pred_days)
    settled_exit_days: list[date] = []
    if "outcome_exit_date" in frame.columns and "outcome_filled" in frame.columns:
        settled_exit_days = [
            d
            for d in frame.filter(
                pl.col("outcome_filled").fill_null(False)
                & pl.col("outcome_exit_date").is_not_null()
                & (pl.col("outcome_exit_date") < valid_cutoff)
            )["outcome_exit_date"].unique().to_list()
            if min_valid_day <= d < valid_cutoff
        ]
    return sorted(set(pred_days) | set(settled_exit_days))


def _evaluation_months(frame: pl.DataFrame, splits: tuple[str, ...]) -> list[date]:
    return sorted({
        _month_floor(day)
        for day, split in frame.select("prediction_date", "split").iter_rows()
        if split in splits
    })


def purge_before_cutoff(frame: pl.DataFrame, cutoff: date) -> pl.DataFrame:
    """Strictly purge samples whose target session or exit date reaches ``cutoff`` (P0-2/P0-3).

    Filled trades with unknown/null ``outcome_exit_date`` are also excluded so unclosed
    multi-day lots cannot leak across a split boundary.
    """
    cond = (pl.col("prediction_date") < cutoff) & (pl.col("target_session") < cutoff)
    if "outcome_exit_date" in frame.columns:
        if "outcome_filled" in frame.columns:
            filled = pl.col("outcome_filled").fill_null(False)
            cond = cond & (
                (~filled)
                | (pl.col("outcome_exit_date").is_not_null() & (pl.col("outcome_exit_date") < cutoff))
            )
        else:
            cond = cond & (
                pl.col("outcome_exit_date").is_null() | (pl.col("outcome_exit_date") < cutoff)
            )
    return frame.filter(cond)


def _attach_scores(
    target: pl.DataFrame,
    variant: str,
    scores: dict[str, np.ndarray],
    *,
    rank_by: str,
) -> pl.DataFrame:
    base_cols = [
        "prediction_date", "target_session", "symbol", "board", "market_state",
        "split", TIER_COLUMN, "actual_touch", "actual_close",
        "opened_at_limit", "one_price_limit",
        "outcome_filled", "outcome_fill_reason", "outcome_entry_price", "outcome_net_return",
        "outcome_exit_date", "outcome_exit_reason",
        "outcome_sell_blocked", "outcome_holding_days", "outcome_mae",
        "market_advance_ratio", "broken_board_rate", "prior_limitup_nextday_return_mean",
    ]
    present = [c for c in base_cols if c in target.columns]
    out = target.select(*present).with_columns(
        pl.lit(variant).alias("variant"),
        pl.Series("p_fill", scores["p_fill"], dtype=pl.Float64),
        pl.Series("expected_net_return", scores["expected_net_return"], dtype=pl.Float64),
        pl.Series("q10_return", scores["q10_return"], dtype=pl.Float64),
        pl.Series("p_touch", scores["p_touch"], dtype=pl.Float64),
        pl.Series("p_seal_given_touch", scores["p_seal_given_touch"], dtype=pl.Float64),
        pl.Series("p_close", scores["p_close"], dtype=pl.Float64),
        pl.Series("utility", scores["utility"], dtype=pl.Float64),
    )
    out = out.with_columns(classify_regime_series(out))
    return out.with_columns(
        pl.col(rank_by)
        .rank("ordinal", descending=True)
        .over("prediction_date")
        .cast(pl.Int64)
        .alias("rank")
    )


def run_walk_forward_ablation(
    dataset: pl.DataFrame,
    config: EvaluationConfig = EvaluationConfig(),
    *,
    entry_mode: str | None = None,
) -> tuple[pl.DataFrame, GatePolicy, dict[str, MultiHeadLimitUpExpert], date]:
    """Run purged expanding monthly walk-forward across VALID, TEST, and OBS.

    Returns ``(predictions, frozen_policy, last_models, last_prediction_month)``.
    """
    validate_gate_selection_params(config.gate_selection_mode, config.min_utility_floor)
    if config.gate_selection_mode == "robust_subperiod":
        validate_robust_runtime_params(
            max_picks_per_day=config.max_picks_per_day,
            position_weight=config.position_weight,
            min_fills=config.min_valid_fills,
            max_drawdown_cap=config.max_drawdown_limit,
        )
        if "outcome_exit_date" not in dataset.columns:
            raise ValueError(
                "gate_selection_mode='robust_subperiod' requires 'outcome_exit_date' column "
                "to enforce strict VALID purge boundary"
            )
        if dataset["outcome_exit_date"].dtype != pl.Date:
            raise ValueError(
                f"robust_subperiod requires outcome_exit_date dtype Date (got {dataset['outcome_exit_date'].dtype})"
            )
        # H1 (#830): validate split chronological separation on raw dataset BEFORE walk-forward
        # so skipped early TEST/OBS months can never slip past overlap checks.
        if "split" in dataset.columns:
            ds_valid = dataset.filter(pl.col("split") == "VALID")
            ds_later = dataset.filter(pl.col("split").is_in(["TEST", "OBS"]))
            if not ds_valid.is_empty() and not ds_later.is_empty():
                ds_max_valid = ds_valid["prediction_date"].max()
                ds_min_later = ds_later["prediction_date"].min()
                if isinstance(ds_max_valid, date) and isinstance(ds_min_later, date):
                    ds_valid_cutoff = _shift_month(_month_floor(ds_max_valid), 1)
                    if ds_min_later < ds_valid_cutoff:
                        raise ValueError(
                            f"robust_subperiod refuses TEST/OBS date {ds_min_later} overlapping VALID cutoff {ds_valid_cutoff}"
                        )
    if config.include_auction_0925:
        if entry_mode != "auction_limit_gate":
            raise ValueError(
                "include_auction_0925=True requires entry_mode='auction_limit_gate' "
                f"(got {entry_mode!r}); refusing potential look-ahead leakage"
            )
        _validate_extension_features(dataset, AUCTION_0925_FEATURES, "09:25 auction")
    if config.include_theme_echelon:
        _validate_extension_features(dataset, THEME_ECHELON_FEATURES, "theme echelon")
    v2_features = resolve_v2_feature_columns(config)

    eval_months = _evaluation_months(dataset, ("VALID", "TEST", "OBS"))
    if not eval_months:
        raise ValueError("dataset contains no VALID/TEST/OBS sessions for walk-forward")

    specs = (
        (VARIANT_LEGACY, BASE_FEATURE_COLUMNS, None, "p_close"),
        (VARIANT_V2_SEAL, v2_features, None, "p_close"),
        (VARIANT_V2_UTILITY, v2_features, config.half_life_days, "utility"),
    )

    frames: list[pl.DataFrame] = []
    last_models: dict[str, MultiHeadLimitUpExpert] = {}
    last_month = eval_months[0]

    for month in eval_months:
        cal_start = _shift_month(month, -config.calibration_months)
        # P0-2: strictly purge both train and calibration against leakage into next window.
        train = purge_before_cutoff(dataset, cal_start)
        calibration = purge_before_cutoff(
            dataset.filter(pl.col("prediction_date") >= cal_start), month,
        )
        predict_end = _shift_month(month, 1) - timedelta(days=1)
        target = dataset.filter(pl.col("prediction_date").is_between(month, predict_end))
        if config.gate_selection_mode == "robust_subperiod" and "split" in dataset.columns:
            # H1 (#830): any month containing VALID rows must exclude TEST/OBS from train/calibration.
            target_splits = set(target["split"].drop_nulls().unique().to_list())
            if "VALID" in target_splits:
                train = train.filter(~pl.col("split").is_in(["TEST", "OBS"]).fill_null(False))
                calibration = calibration.filter(~pl.col("split").is_in(["TEST", "OBS"]).fill_null(False))
        if train.is_empty() or target.is_empty():
            continue
        last_month = month
        for variant, features, half_life, rank_by in specs:
            expert = MultiHeadLimitUpExpert(
                feature_columns=features,
                half_life_days=half_life,
                seed=config.random_seed,
                threads=config.threads,
                n_estimators=config.n_estimators,
                min_child_samples=config.min_child_samples,
                backend=config.backend,
            )
            expert.fit(train, calibration if not calibration.is_empty() else None)
            scores = expert.predict(target)
            frames.append(_attach_scores(target, variant, scores, rank_by=rank_by))
            last_models[variant] = expert

    if not frames:
        raise ValueError("no walk-forward predictions were generated")

    raw = pl.concat(frames, how="vertical_relaxed")

    # Select frozen GatePolicy strictly on VALID OOS, purged before next split (P0-3 / #830).
    valid_utility = raw.filter(
        (pl.col("variant") == VARIANT_V2_UTILITY) & (pl.col("split") == "VALID")
    )
    valid_all_days: list[date] | None = None
    valid_settlement_cutoff: date | None = None
    if not valid_utility.is_empty():
        if config.gate_selection_mode == "robust_subperiod":
            # H1, H2, H3 (#830):
            # - Validate full VALID frame BEFORE settlement cutoff so dirty rows are never silently dropped.
            # - Derive VALID cutoff strictly from VALID months and reject mixed-month TEST/OBS overlap.
            # - Pass FULL decision-time VALID pool + settlement_cutoff so Top-K ranking matches final annotation.
            validate_robust_valid_frame(valid_utility, allow_null_unsettled_exit=True)
            max_valid_day = valid_utility["prediction_date"].max()
            min_valid_day = valid_utility["prediction_date"].min()
            assert isinstance(max_valid_day, date) and isinstance(min_valid_day, date)
            valid_cutoff = _shift_month(_month_floor(max_valid_day), 1)
            later_splits = raw.filter(pl.col("split").is_in(["TEST", "OBS"]))
            if not later_splits.is_empty():
                min_later = later_splits["prediction_date"].min()
                if isinstance(min_later, date) and min_later < valid_cutoff:
                    raise ValueError(
                        f"robust_subperiod refuses TEST/OBS date {min_later} overlapping VALID cutoff {valid_cutoff}"
                    )
            valid_settlement_cutoff = valid_cutoff
            valid_all_days = _build_robust_valid_day_axis(valid_utility, valid_cutoff)
        else:
            test_rows = raw.filter(pl.col("split") == "TEST")
            if not test_rows.is_empty():
                test_start = test_rows["prediction_date"].min()
                if isinstance(test_start, date):
                    valid_utility = purge_before_cutoff(valid_utility, test_start)
    frozen_policy = (
        select_gate_policy_on_valid(
            valid_utility,
            max_picks_per_day=config.max_picks_per_day,
            position_weight=config.position_weight,
            min_fills=config.min_valid_fills,
            max_drawdown_cap=config.max_drawdown_limit,
            gate_selection_mode=config.gate_selection_mode,
            min_utility_floor=config.min_utility_floor,
            all_days=valid_all_days,
            settlement_cutoff=valid_settlement_cutoff,
        )
        if not valid_utility.is_empty()
        else fallback_gate_policy(
            max_picks_per_day=config.max_picks_per_day,
            gate_selection_mode=config.gate_selection_mode,
            min_utility_floor=config.min_utility_floor,
        )
    )

    annotated: list[pl.DataFrame] = []
    for variant in (VARIANT_LEGACY, VARIANT_V2_SEAL, VARIANT_V2_UTILITY):
        sub = raw.filter(pl.col("variant") == variant)
        if sub.is_empty():
            continue
        if variant == VARIANT_V2_UTILITY:
            annotated.append(
                apply_regime_gate(
                    sub,
                    frozen_policy,
                    deterministic_tie_break=(config.gate_selection_mode == "robust_subperiod"),
                )
            )
        else:
            annotated.append(
                sub.with_columns(
                    (pl.col("rank") <= config.max_picks_per_day).alias("gate_passed"),
                    pl.when(pl.col("rank") <= config.max_picks_per_day)
                    .then(pl.col("rank"))
                    .otherwise(None)
                    .cast(pl.Int64)
                    .alias("gate_rank"),
                    (pl.col("rank") <= config.max_picks_per_day).alias("selected_for_trade"),
                )
            )
            # P1-8: add legacy_56_with_gate to separate regime-gate contribution from v2 model alpha.
            if variant == VARIANT_LEGACY:
                allowed_regime = (
                    pl.lit(True)
                    if frozen_policy.allow_freezing
                    else (pl.col("sentiment_regime") != "freezing")
                )
                passed = allowed_regime & (pl.col("rank") <= config.max_picks_per_day)
                annotated.append(
                    sub.with_columns(
                        pl.lit(VARIANT_LEGACY_GATED).alias("variant"),
                        passed.alias("gate_passed"),
                        pl.when(passed).then(pl.col("rank")).otherwise(None)
                        .cast(pl.Int64).alias("gate_rank"),
                        passed.alias("selected_for_trade"),
                    )
                )

    predictions = pl.concat(annotated, how="vertical_relaxed").sort(
        ["prediction_date", "variant", "rank"]
    )
    return predictions, frozen_policy, last_models, last_month


def _block_bootstrap_mean_ci(
    values: list[float],
    *,
    block_size: int = 5,
    samples: int = 2_000,
    seed: int = 260,
) -> tuple[float, float, float]:
    """Moving-block bootstrap CI to account for multi-day holding autocorrelation (P1-8)."""
    if not values:
        return 0.0, 0.0, 0.0
    n = len(values)
    mean_val = sum(values) / n
    b = max(1, min(block_size, n))
    num_blocks = math.ceil(n / b)
    rng = random.Random(seed)
    draws: list[float] = []
    for _ in range(samples):
        sample_vals: list[float] = []
        for _ in range(num_blocks):
            start = rng.randrange(n - b + 1)
            sample_vals.extend(values[start : start + b])
        trimmed = sample_vals[:n]
        draws.append(sum(trimmed) / n)
    draws.sort()
    lo = draws[int(samples * 0.025)]
    hi = draws[min(int(samples * 0.975), samples - 1)]
    return mean_val, lo, hi


def _max_drawdown(daily_returns: list[float]) -> float:
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in daily_returns:
        equity *= 1.0 + r
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    return max_dd


# Backwards-compatible alias kept for arena.py and existing callers (Blocker 2, #830).
_simulate_slot_constrained_daily_returns = simulate_slot_constrained_daily_returns


def summarise_ablation(
    predictions: pl.DataFrame,
    config: EvaluationConfig = EvaluationConfig(),
) -> pl.DataFrame:
    """Compute slot-constrained portfolio and calibration metrics for each (variant, split)."""
    rows: list[dict[str, Any]] = []
    for (variant, split), group in predictions.group_by("variant", "split"):
        all_days = sorted(group["prediction_date"].unique().to_list())
        total_days = len(all_days)
        selected = group.filter(pl.col("selected_for_trade"))
        filled_all = selected.filter(pl.col("outcome_filled").fill_null(False))
        trades = filled_all.filter(
            pl.col("outcome_net_return").is_not_null()
            & pl.col("outcome_net_return").is_finite()
        )
        forced_mtm_trades = (
            trades.filter(pl.col("outcome_exit_reason") == "forced_mark_to_market").height
            if "outcome_exit_reason" in trades.columns else 0
        )
        unclosed_trades = filled_all.height - trades.height

        traded_days = set(selected["prediction_date"].unique().to_list())
        no_trade_ratio = (total_days - len(traded_days)) / total_days if total_days else 0.0

        if config.gate_selection_mode == "robust_subperiod" and variant == VARIANT_V2_UTILITY:
            sim_days = all_days
            sim_cutoff: date | None = None
            sim_strict = False
            if split == "VALID" and all_days and "outcome_exit_date" in group.columns:
                sim_cutoff = _shift_month(_month_floor(all_days[-1]), 1)
                sim_days = _build_robust_valid_day_axis(group, sim_cutoff)
                sim_strict = True
            daily_series, accepted_trades = _simulate_slot_constrained_daily_returns(
                selected,
                sim_days,
                position_weight=config.position_weight,
                prefer_gate_rank=True,
                strict_booking=sim_strict,
                settlement_cutoff=sim_cutoff,
            )
            series_days = sim_days
        else:
            daily_series, accepted_trades = _simulate_slot_constrained_daily_returns(
                selected, all_days, position_weight=config.position_weight,
            )
            series_days = all_days
        cum_return = math.prod(1.0 + r for r in daily_series) - 1.0 if daily_series else 0.0
        mean_d, ci_low, ci_high = _block_bootstrap_mean_ci(
            daily_series,
            block_size=config.bootstrap_block_size,
            samples=config.bootstrap_samples,
            seed=config.random_seed,
        )
        std_d = float(np.std(daily_series, ddof=1)) if len(daily_series) > 1 else 0.0
        sharpe = (mean_d / std_d * math.sqrt(244)) if std_d > 1e-12 else 0.0
        max_dd = _max_drawdown(daily_series)

        month_totals: dict[date, float] = {}
        for d, r in zip(series_days, daily_series, strict=True):
            m = _month_floor(d)
            month_totals[m] = (1.0 + month_totals.get(m, 0.0)) * (1.0 + r) - 1.0
        pos_months = sum(1 for v in month_totals.values() if v > 0)
        month_win_rate = pos_months / len(month_totals) if month_totals else 0.0

        trade_rets = [float(x) for x in trades["outcome_net_return"].to_list()]
        wins = [x for x in trade_rets if x > 0]
        losses = [x for x in trade_rets if x <= 0]
        win_rate = len(wins) / len(trade_rets) if trade_rets else 0.0
        avg_win = sum(wins) / len(wins) if wins else 0.0
        avg_loss = abs(sum(losses) / len(losses)) if losses else 0.0
        payoff_ratio = avg_win / avg_loss if avg_loss > 1e-12 else (float("inf") if avg_win > 0 else 0.0)

        total_pos_profit = sum(wins)
        top5_share = (
            sum(sorted(wins, reverse=True)[:5]) / total_pos_profit
            if total_pos_profit > 1e-12
            else 0.0
        )

        brier_close = float(
            np.mean(
                (group["p_close"].to_numpy() - group["actual_close"].cast(pl.Float64).to_numpy()) ** 2
            )
        )
        brier_fill = float(
            np.mean(
                (
                    group["p_fill"].to_numpy()
                    - group["outcome_filled"].fill_null(False).cast(pl.Float64).to_numpy()
                ) ** 2
            )
        )
        seal_hit_rate = (
            float(selected["actual_close"].mean()) if selected.height else 0.0
        )

        rows.append({
            "variant": variant,
            "split": split,
            "sessions": total_days,
            "no_trade_day_ratio": round(no_trade_ratio, 4),
            "selected_signals": selected.height,
            "filled_trades": trades.height,
            "slot_accepted_trades": accepted_trades,
            "forced_mtm_trades": forced_mtm_trades,
            "unclosed_trades": unclosed_trades,
            "fill_rate": round(trades.height / selected.height, 4) if selected.height else 0.0,
            "seal_hit_rate": round(seal_hit_rate, 4),
            "win_rate": round(win_rate, 4),
            "payoff_ratio": round(payoff_ratio, 4) if math.isfinite(payoff_ratio) else None,
            "cum_return": round(cum_return, 6),
            "mean_daily_return": round(mean_d, 6),
            "daily_return_ci95_low": round(ci_low, 6),
            "daily_return_ci95_high": round(ci_high, 6),
            "annualised_sharpe": round(sharpe, 4),
            "max_drawdown": round(max_dd, 4),
            "month_win_rate": round(month_win_rate, 4),
            "top5_profit_share": round(top5_share, 4),
            "brier_close": round(brier_close, 6),
            "brier_fill": round(brier_fill, 6),
        })
    return pl.DataFrame(rows).sort(["split", "variant"])


def tier_breakdown(predictions: pl.DataFrame) -> pl.DataFrame:
    """Break down selected trade outcomes by structural pool tier."""
    selected = predictions.filter(pl.col("selected_for_trade"))
    if selected.is_empty():
        return pl.DataFrame()
    return (
        selected.group_by("split", "variant", TIER_COLUMN)
        .agg(
            pl.len().alias("signals"),
            pl.col("outcome_filled").fill_null(False).sum().alias("fills"),
            pl.col("actual_close").mean().alias("seal_hit_rate"),
            pl.col("outcome_net_return").drop_nulls().mean().alias("mean_net_return"),
            pl.col("outcome_sell_blocked").fill_null(False).mean().alias("sell_blocked_rate"),
        )
        .sort(["split", "variant", TIER_COLUMN])
    )


def build_verdict(
    summary: pl.DataFrame,
    frozen_policy: GatePolicy,
    config: EvaluationConfig = EvaluationConfig(),
    *,
    evaluation_split: str = "OBS",
) -> dict[str, Any]:
    """Produce a strict, machine-checkable Phase 3 readiness verdict across TEST and OBS."""
    if evaluation_split.upper() == "TEST":
        raise ValueError("evaluation_split must be distinct from TEST (e.g. 'OBS')")
    by_key = {
        (row["variant"], row["split"]): row
        for row in summary.to_dicts()
    }
    cand = by_key.get((VARIANT_V2_UTILITY, evaluation_split))
    base = by_key.get((VARIANT_LEGACY, evaluation_split))
    cand_test = by_key.get((VARIANT_V2_UTILITY, "TEST"))
    base_test = by_key.get((VARIANT_LEGACY, "TEST"))

    offline_research_only = bool(config.include_theme_echelon)
    pit_semantics = THEME_ECHELON_PIT_SEMANTICS if offline_research_only else "standard_v2"

    if cand is None or base is None:
        early: dict[str, Any] = {
            "ready_for_phase3_arena": False,
            "research_metrics_passed": False,
            "offline_research_only": offline_research_only,
            "pit_semantics": pit_semantics,
            "reason": f"missing {evaluation_split} metrics for candidate or legacy baseline",
            "frozen_policy": frozen_policy.as_dict(),
            "checks": {},
        }
        if offline_research_only:
            early["arena_block_reason"] = "offline_research_only_theme_echelon"
        return early
    has_test = cand_test is not None and base_test is not None
    checks: dict[str, bool] = {
        "gate_policy_not_fallback": not frozen_policy.fallback_used,
        "test_split_present": has_test,
        "sufficient_fills": int(cand["slot_accepted_trades"]) >= config.min_obs_fills,
        "positive_cum_return": float(cand["cum_return"]) > 0.0,
        "bootstrap_ci95_low_positive": float(cand["daily_return_ci95_low"]) > 0.0,
        "max_drawdown_within_limit": float(cand["max_drawdown"]) <= config.max_drawdown_limit,
        "month_win_rate_at_least_60pct": float(cand["month_win_rate"]) >= config.min_month_win_rate,
        "top5_profit_share_within_limit": float(cand["top5_profit_share"]) <= config.max_top5_profit_share,
        "beats_legacy_cum_return": float(cand["cum_return"]) > float(base["cum_return"]),
        "beats_legacy_sharpe": float(cand["annualised_sharpe"]) > float(base["annualised_sharpe"]),
        "test_positive_cum_return": bool(has_test and float(cand_test["cum_return"]) > 0.0),
        "test_max_drawdown_within_limit": bool(
            has_test and float(cand_test["max_drawdown"]) <= config.max_drawdown_limit
        ),
        "test_beats_legacy_cum_return": bool(
            has_test and float(cand_test["cum_return"]) > float(base_test["cum_return"])
        ),
    }

    research_metrics_passed = all(checks.values())
    offline_research_only = bool(config.include_theme_echelon)
    ready_for_arena = research_metrics_passed and not offline_research_only

    verdict: dict[str, Any] = {
        "ready_for_phase3_arena": ready_for_arena,
        "research_metrics_passed": research_metrics_passed,
        "offline_research_only": offline_research_only,
        "pit_semantics": (
            THEME_ECHELON_PIT_SEMANTICS if offline_research_only else "standard_v2"
        ),
        "evaluation_split": evaluation_split,
        "candidate_variant": VARIANT_V2_UTILITY,
        "baseline_variant": VARIANT_LEGACY,
        "frozen_policy": frozen_policy.as_dict(),
        "checks": checks,
        "candidate_metrics": cand,
        "baseline_metrics": base,
        "candidate_test_metrics": cand_test,
        "baseline_test_metrics": base_test,
    }
    if offline_research_only:
        verdict["arena_block_reason"] = "offline_research_only_theme_echelon"
    return verdict


def config_dict(config: EvaluationConfig) -> dict[str, Any]:
    return asdict(config)
