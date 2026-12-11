"""Time-decayed multi-head GBDT expert, native TreeSHAP attribution, and RegimeGate."""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import date
from itertools import product
from typing import Any, Literal, Sequence

import numpy as np
import polars as pl

from qsys.research.limit_up_ranking import _ProbabilityCalibrator
from qsys.research.limit_up_v2.features import FEATURE_COLUMNS


@dataclass(frozen=True, slots=True)
class GatePolicy:
    """Frozen decision-time gate parameters selected once on VALID."""

    min_fill_prob: float = 0.25
    min_utility: float = 0.002
    max_tail_loss: float = 0.08
    lambda_tail: float = 0.35
    tail_tolerance: float = 0.04
    allow_freezing: bool = False
    max_picks_per_day: int = 3
    fallback_used: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class _ConstantBinaryModel:
    def __init__(self, prob: float) -> None:
        self.prob = float(np.clip(prob, 0.0, 1.0))

    def predict_proba(self, x: np.ndarray) -> np.ndarray:
        p = np.full(len(x), self.prob, dtype=np.float64)
        return np.column_stack([1.0 - p, p])


class _ConstantRegressor:
    def __init__(self, value: float) -> None:
        self.value = float(value)

    def predict(self, x: np.ndarray) -> np.ndarray:
        return np.full(len(x), self.value, dtype=np.float64)


def compute_time_decay_weights(
    dates: Sequence[date],
    half_life_days: int | None,
) -> np.ndarray:
    """Compute exponential time-decay sample weights by trading-session rank.

    When ``half_life_days`` is ``None`` or non-positive, returns uniform weights.
    """
    n = len(dates)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    if half_life_days is None or half_life_days <= 0:
        return np.ones(n, dtype=np.float64)
    unique_days = sorted(set(dates))
    pos = {d: idx for idx, d in enumerate(unique_days)}
    latest = len(unique_days) - 1
    ages = np.fromiter((latest - pos[d] for d in dates), dtype=np.float64, count=n)
    weights = np.power(0.5, ages / float(half_life_days))
    return weights.astype(np.float64, copy=False)


def classify_regime_series(frame: pl.DataFrame) -> pl.Series:
    """Classify T-day market sentiment regime using strictly PIT regime features."""
    adv = pl.col("market_advance_ratio").fill_null(0.5)
    broken = pl.col("broken_board_rate").fill_null(0.25)
    prem = pl.col("prior_limitup_nextday_return_mean").fill_null(0.0)
    expr = (
        pl.when((adv < 0.28) | ((broken > 0.45) & (prem < -0.015)))
        .then(pl.lit("freezing"))
        .when((adv < 0.42) | (prem < -0.005))
        .then(pl.lit("weak"))
        .when((adv > 0.62) & (broken < 0.30) & (prem > 0.01))
        .then(pl.lit("strong"))
        .otherwise(pl.lit("neutral"))
        .alias("sentiment_regime")
    )
    return frame.select(expr)["sentiment_regime"]


def _feature_matrix(frame: pl.DataFrame, feature_columns: Sequence[str]) -> np.ndarray:
    return (
        frame.select(feature_columns)
        .cast(pl.Float32)
        .to_numpy()
        .astype(np.float32, copy=False)
    )


def compute_utility(
    p_fill: np.ndarray,
    expected_return: np.ndarray,
    q10_return: np.ndarray,
    *,
    lambda_tail: float = 0.35,
    tail_tolerance: float = 0.04,
) -> np.ndarray:
    """Risk-adjusted overnight expected utility score."""
    tail_penalty = np.maximum(0.0, -q10_return - tail_tolerance)
    return p_fill * expected_return - lambda_tail * tail_penalty


class MultiHeadLimitUpExpert:
    """Four-head GBDT expert for overnight executable limit-up selection.

    Heads:
    1. ``fill_head``: calibrated P(executable fill), trained under true prior (no
       ``class_weight='balanced'`` distortion when calibration falls back).
    2. ``return_head``: Huber/MAE E[net_return | filled], trained on full purged
       ``train + calibration`` window so the most recent high-weight regime is used.
    3. ``downside_head``: Quantile(0.10) left-tail return | filled, likewise trained
       on full purged ``train + calibration``.
    4. ``seal_head``: two-stage calibrated P(touch) * P(close | touch).
    """

    def __init__(
        self,
        *,
        feature_columns: Sequence[str] = FEATURE_COLUMNS,
        half_life_days: int | None = 120,
        seed: int = 260,
        threads: int = 2,
        n_estimators: int = 240,
        min_child_samples: int = 40,
        backend: Literal["lightgbm", "sklearn"] = "lightgbm",
    ) -> None:
        if backend not in {"lightgbm", "sklearn"}:
            raise ValueError(f"unsupported model backend: {backend!r}")
        self.feature_columns = tuple(feature_columns)
        self.half_life_days = half_life_days
        self.seed = seed
        self.threads = max(threads, 1)
        self.n_estimators = n_estimators
        self.min_child_samples = min_child_samples
        self.backend = backend

        self.fill_model: Any | None = None
        self.return_model: Any | None = None
        self.downside_model: Any | None = None
        self.touch_model: Any | None = None
        self.seal_model: Any | None = None

        self.fill_calibrator = _ProbabilityCalibrator()
        self.touch_calibrator = _ProbabilityCalibrator()
        self.seal_calibrator = _ProbabilityCalibrator()

    def _classifier(self, sample_count: int) -> Any:
        min_leaf = min(self.min_child_samples, max(5, sample_count // 10))
        if self.backend == "sklearn":
            from sklearn.ensemble import HistGradientBoostingClassifier

            return HistGradientBoostingClassifier(
                max_iter=self.n_estimators,
                learning_rate=0.05,
                max_leaf_nodes=31,
                min_samples_leaf=min_leaf,
                l2_regularization=2.0,
                random_state=self.seed,
            )
        from lightgbm import LGBMClassifier

        return LGBMClassifier(
            objective="binary",
            n_estimators=self.n_estimators,
            learning_rate=0.05,
            num_leaves=31,
            min_child_samples=min_leaf,
            subsample=0.8,
            subsample_freq=1,
            colsample_bytree=0.8,
            reg_lambda=2.0,
            random_state=self.seed,
            n_jobs=self.threads,
            verbosity=-1,
        )

    def _regressor(self, objective: str, sample_count: int, alpha: float | None = None) -> Any:
        min_leaf = min(self.min_child_samples, max(5, sample_count // 10))
        if self.backend == "sklearn":
            from sklearn.ensemble import HistGradientBoostingRegressor

            if objective == "quantile" and alpha is not None:
                return HistGradientBoostingRegressor(
                    loss="quantile",
                    quantile=alpha,
                    max_iter=self.n_estimators,
                    learning_rate=0.05,
                    max_leaf_nodes=31,
                    min_samples_leaf=min_leaf,
                    l2_regularization=2.0,
                    random_state=self.seed,
                )
            return HistGradientBoostingRegressor(
                loss="absolute_error" if objective == "huber" else "squared_error",
                max_iter=self.n_estimators,
                learning_rate=0.05,
                max_leaf_nodes=31,
                min_samples_leaf=min_leaf,
                l2_regularization=2.0,
                random_state=self.seed,
            )
        from lightgbm import LGBMRegressor

        kwargs: dict[str, Any] = {
            "objective": objective,
            "n_estimators": self.n_estimators,
            "learning_rate": 0.05,
            "num_leaves": 31,
            "min_child_samples": min_leaf,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.8,
            "reg_lambda": 2.0,
            "random_state": self.seed,
            "n_jobs": self.threads,
            "verbosity": -1,
        }
        if alpha is not None:
            kwargs["alpha"] = alpha
        return LGBMRegressor(**kwargs)

    def _fit_binary(
        self, x: np.ndarray, y: np.ndarray, weights: np.ndarray,
    ) -> Any:
        if len(y) == 0:
            return _ConstantBinaryModel(0.0)
        if len(np.unique(y)) < 2:
            return _ConstantBinaryModel(float(y[0]))
        model = self._classifier(len(y))
        model.fit(x, y, sample_weight=weights)
        return model

    def fit(
        self, train: pl.DataFrame, calibration: pl.DataFrame | None = None,
    ) -> "MultiHeadLimitUpExpert":
        x_train = _feature_matrix(train, self.feature_columns)
        weights = compute_time_decay_weights(
            train["prediction_date"].to_list(), self.half_life_days,
        )

        # 1. Executable fill head (true prior, no balanced-class distortion)
        y_fill = np.asarray(train["outcome_filled"].fill_null(False).to_list(), dtype=np.int8)
        self.fill_model = self._fit_binary(x_train, y_fill, weights)

        # 2 & 3. Conditional return and Q10 downside heads use full purged train + calibration
        # so the freshest high-weight market regime is not discarded (P0-4).
        reg_source = (
            pl.concat([train, calibration], how="vertical_relaxed")
            if (calibration is not None and calibration.height > 0)
            else train
        )
        filled_mask = (
            pl.col("outcome_filled").fill_null(False)
            & pl.col("outcome_net_return").is_not_null()
            & pl.col("outcome_net_return").is_finite()
        )
        filled_train = reg_source.filter(filled_mask)
        if filled_train.height >= 10:
            x_ret = _feature_matrix(filled_train, self.feature_columns)
            y_ret = np.asarray(filled_train["outcome_net_return"].to_list(), dtype=np.float64)
            w_ret = compute_time_decay_weights(
                filled_train["prediction_date"].to_list(), self.half_life_days,
            )
            self.return_model = self._regressor("huber", len(y_ret))
            self.return_model.fit(x_ret, y_ret, sample_weight=w_ret)
            self.downside_model = self._regressor("quantile", len(y_ret), alpha=0.10)
            self.downside_model.fit(x_ret, y_ret, sample_weight=w_ret)
        else:
            fallback = (
                float(filled_train["outcome_net_return"].mean())
                if filled_train.height else 0.0
            )
            self.return_model = _ConstantRegressor(fallback)
            self.downside_model = _ConstantRegressor(min(fallback, -0.05))

        # 4. Two-stage seal head: P(touch) * P(close | touch)
        y_touch = np.asarray(train["actual_touch"].fill_null(False).to_list(), dtype=np.int8)
        self.touch_model = self._fit_binary(x_train, y_touch, weights)
        touched = train.filter(pl.col("actual_touch").fill_null(False))
        if touched.height:
            x_seal = _feature_matrix(touched, self.feature_columns)
            y_seal = np.asarray(touched["actual_close"].fill_null(False).to_list(), dtype=np.int8)
            w_seal = compute_time_decay_weights(
                touched["prediction_date"].to_list(), self.half_life_days,
            )
            self.seal_model = self._fit_binary(x_seal, y_seal, w_seal)
        else:
            self.seal_model = _ConstantBinaryModel(0.0)

        # Calibration pass (Platt scaling on strictly out-of-sample purged calibration slice)
        if calibration is not None and calibration.height > 0:
            x_cal = _feature_matrix(calibration, self.feature_columns)
            raw_fill = self.fill_model.predict_proba(x_cal)[:, 1]
            self.fill_calibrator.fit(
                raw_fill,
                np.asarray(calibration["outcome_filled"].fill_null(False).to_list(), dtype=np.int8),
            )
            raw_touch = self.touch_model.predict_proba(x_cal)[:, 1]
            self.touch_calibrator.fit(
                raw_touch,
                np.asarray(calibration["actual_touch"].fill_null(False).to_list(), dtype=np.int8),
            )
            touched_cal = calibration.filter(pl.col("actual_touch").fill_null(False))
            if touched_cal.height:
                raw_seal = self.seal_model.predict_proba(
                    _feature_matrix(touched_cal, self.feature_columns)
                )[:, 1]
                self.seal_calibrator.fit(
                    raw_seal,
                    np.asarray(
                        touched_cal["actual_close"].fill_null(False).to_list(), dtype=np.int8
                    ),
                )
        return self

    def predict(
        self, frame: pl.DataFrame, *, policy: GatePolicy = GatePolicy(),
    ) -> dict[str, np.ndarray]:
        if (
            self.fill_model is None
            or self.return_model is None
            or self.downside_model is None
            or self.touch_model is None
            or self.seal_model is None
        ):
            raise RuntimeError("expert model has not been fitted")
        x = _feature_matrix(frame, self.feature_columns)
        p_fill = np.clip(self.fill_calibrator.predict(self.fill_model.predict_proba(x)[:, 1]), 0.0, 1.0)
        exp_ret = np.asarray(self.return_model.predict(x), dtype=np.float64)
        q10 = np.asarray(self.downside_model.predict(x), dtype=np.float64)
        p_touch = np.clip(
            self.touch_calibrator.predict(self.touch_model.predict_proba(x)[:, 1]), 0.0, 1.0
        )
        p_seal = np.clip(
            self.seal_calibrator.predict(self.seal_model.predict_proba(x)[:, 1]), 0.0, 1.0
        )
        p_close = p_touch * p_seal
        utility = compute_utility(
            p_fill, exp_ret, q10,
            lambda_tail=policy.lambda_tail, tail_tolerance=policy.tail_tolerance,
        )
        return {
            "p_fill": p_fill,
            "expected_net_return": exp_ret,
            "q10_return": q10,
            "p_touch": p_touch,
            "p_seal_given_touch": p_seal,
            "p_close": p_close,
            "utility": utility,
        }

    def explain_rows(
        self, frame: pl.DataFrame, *, top_pos: int = 3, top_neg: int = 2,
    ) -> list[dict[str, Any]]:
        """Return native TreeSHAP (LightGBM) or leave-one-out feature attributions."""
        if frame.is_empty():
            return []
        if self.return_model is None or isinstance(self.return_model, _ConstantRegressor):
            return [{"positive": [], "negative": [], "bias": 0.0} for _ in range(frame.height)]
        x = _feature_matrix(frame, self.feature_columns)
        if hasattr(self.return_model, "booster_"):
            contribs = np.asarray(
                self.return_model.booster_.predict(x, pred_contrib=True), dtype=np.float64,
            )
            values_mat = contribs[:, :-1]
            biases = contribs[:, -1]
        else:
            base_pred = np.asarray(self.return_model.predict(x), dtype=np.float64)
            values_mat = np.zeros((x.shape[0], x.shape[1]), dtype=np.float64)
            for j in range(x.shape[1]):
                perturbed = x.copy()
                perturbed[:, j] = np.nan
                values_mat[:, j] = base_pred - np.asarray(
                    self.return_model.predict(perturbed), dtype=np.float64
                )
            biases = base_pred - values_mat.sum(axis=1)
        explanations: list[dict[str, Any]] = []
        for idx in range(x.shape[0]):
            pairs = list(zip(self.feature_columns, values_mat[idx].tolist(), strict=True))
            positives = sorted((p for p in pairs if p[1] > 0), key=lambda item: -item[1])[:top_pos]
            negatives = sorted((p for p in pairs if p[1] < 0), key=lambda item: item[1])[:top_neg]
            explanations.append({
                "bias": round(float(biases[idx]), 6),
                "positive": [{"feature": k, "contribution": round(v, 6)} for k, v in positives],
                "negative": [{"feature": k, "contribution": round(v, 6)} for k, v in negatives],
            })
        return explanations


def apply_regime_gate(
    scored: pl.DataFrame,
    policy: GatePolicy,
    *,
    deterministic_tie_break: bool = False,
) -> pl.DataFrame:
    """Apply frozen decision-time gate; days failing criteria emit NO_TRADE."""
    regime_col = (
        pl.col("sentiment_regime")
        if "sentiment_regime" in scored.columns
        else classify_regime_series(scored)
    )
    frame = scored.with_columns(regime_col) if "sentiment_regime" not in scored.columns else scored
    if deterministic_tie_break and "symbol" in frame.columns:
        frame = (
            frame.with_row_index("_gate_orig_idx")
            .sort(["prediction_date", "symbol"])
        )
    allowed_regime = (
        pl.lit(True) if policy.allow_freezing else (pl.col("sentiment_regime") != "freezing")
    )
    passed = (
        allowed_regime
        & pl.col("p_fill").is_not_null()
        & pl.col("p_fill").is_finite()
        & (pl.col("p_fill") >= policy.min_fill_prob)
        & pl.col("utility").is_not_null()
        & pl.col("utility").is_finite()
        & (pl.col("utility") >= policy.min_utility)
        & pl.col("q10_return").is_not_null()
        & pl.col("q10_return").is_finite()
        & (pl.col("q10_return") >= -policy.max_tail_loss)
    )
    ranked = frame.with_columns(
        passed.alias("gate_passed"),
    ).with_columns(
        pl.when(pl.col("gate_passed"))
        .then(
            pl.col("utility")
            .rank("ordinal", descending=True)
            .over("prediction_date", "gate_passed")
        )
        .otherwise(None)
        .cast(pl.Int64)
        .alias("gate_rank"),
    )
    out = ranked.with_columns(
        (pl.col("gate_passed") & (pl.col("gate_rank") <= policy.max_picks_per_day))
        .alias("selected_for_trade"),
    )
    if deterministic_tie_break and "_gate_orig_idx" in out.columns:
        out = out.sort("_gate_orig_idx").drop("_gate_orig_idx")
    return out


VALID_GATE_SELECTION_MODES: tuple[str, ...] = ("legacy_sharpe", "robust_subperiod")
ROBUST_MIN_UTILITY_GRID: tuple[float, ...] = (0.0, 0.002, 0.005, 0.010, 0.015)


def validate_gate_selection_params(
    gate_selection_mode: str,
    min_utility_floor: float,
) -> None:
    """Fail-closed validation for gate selection mode and utility floor."""
    if gate_selection_mode not in VALID_GATE_SELECTION_MODES:
        raise ValueError(
            f"unknown gate_selection_mode {gate_selection_mode!r}; "
            f"expected one of {VALID_GATE_SELECTION_MODES}"
        )
    if not isinstance(min_utility_floor, (int, float)) or isinstance(min_utility_floor, bool):
        raise ValueError(f"min_utility_floor must be numeric (got {min_utility_floor!r})")
    try:
        floor_f = float(min_utility_floor)
    except OverflowError as exc:
        raise ValueError(f"min_utility_floor overflows float range (got {min_utility_floor!r})") from exc
    if not math.isfinite(floor_f) or floor_f < 0.0:
        raise ValueError(f"min_utility_floor must be finite and >= 0.0 (got {min_utility_floor!r})")
    if gate_selection_mode == "robust_subperiod" and floor_f > max(ROBUST_MIN_UTILITY_GRID):
        raise ValueError(
            f"min_utility_floor={floor_f} exceeds robust grid max {max(ROBUST_MIN_UTILITY_GRID)}; "
            "refusing empty gate grid"
        )


def validate_robust_valid_frame(
    frame: pl.DataFrame,
    *,
    allow_null_unsettled_exit: bool = False,
) -> None:
    """Shared fail-closed schema & key contract for ``robust_subperiod`` inputs."""
    for req_col, req_dtype in (
        ("prediction_date", pl.Date),
        ("outcome_exit_date", pl.Date),
        ("symbol", pl.String),
        ("outcome_filled", pl.Boolean),
    ):
        if req_col not in frame.columns:
            raise ValueError(
                f"gate_selection_mode='robust_subperiod' requires {req_col!r} column"
            )
        if frame[req_col].dtype != req_dtype:
            raise ValueError(
                f"robust_subperiod column {req_col!r} must have dtype {req_dtype} "
                f"(got {frame[req_col].dtype})"
            )
    if frame.is_empty():
        return
    if frame["prediction_date"].null_count() > 0 or frame["symbol"].null_count() > 0:
        raise ValueError("robust_subperiod valid_scored contains null prediction_date or symbol")
    if frame.filter(pl.col("symbol").str.strip_chars() == "").height > 0:
        raise ValueError("robust_subperiod valid_scored contains blank symbol")
    n_unique = frame.select("prediction_date", "symbol").unique().height
    if n_unique != frame.height:
        raise ValueError("valid_scored contains duplicate (prediction_date, symbol) keys")
    bad_pre = frame.filter(
        pl.col("outcome_filled").fill_null(False)
        & pl.col("outcome_exit_date").is_not_null()
        & (pl.col("outcome_exit_date") < pl.col("prediction_date"))
    ).height
    if bad_pre > 0:
        raise ValueError(
            f"robust_subperiod refuses {bad_pre} filled trade(s) with pre-entry outcome_exit_date"
        )
    if "outcome_net_return" in frame.columns:
        bad_ret = frame.filter(
            pl.col("outcome_filled").fill_null(False)
            & pl.col("outcome_exit_date").is_not_null()
            & (pl.col("outcome_net_return").is_null() | ~pl.col("outcome_net_return").is_finite())
        ).height
        if bad_ret > 0:
            raise ValueError(
                f"robust_subperiod refuses {bad_ret} settled filled trade(s) with null/non-finite outcome_net_return"
            )
    if not allow_null_unsettled_exit:
        bad_null = frame.filter(
            pl.col("outcome_filled").fill_null(False) & pl.col("outcome_exit_date").is_null()
        ).height
        if bad_null > 0:
            raise ValueError(
                f"robust_subperiod refuses {bad_null} filled trade(s) with null outcome_exit_date"
            )


def _safe_finite_float(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric (got {value!r})")
    try:
        out = float(value)
    except OverflowError as exc:
        raise ValueError(f"{name} overflows float range (got {value!r})") from exc
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite (got {value!r})")
    return out


def validate_robust_runtime_params(
    *,
    max_picks_per_day: int,
    position_weight: float,
    min_fills: int,
    max_drawdown_cap: float,
) -> None:
    """Shared fail-closed runtime parameter validation for ``robust_subperiod`` (M1)."""
    if isinstance(max_picks_per_day, bool) or not isinstance(max_picks_per_day, int) or max_picks_per_day < 1:
        raise ValueError(f"max_picks_per_day must be int >= 1 (got {max_picks_per_day!r})")
    if isinstance(min_fills, bool) or not isinstance(min_fills, int) or min_fills < 1:
        raise ValueError(f"min_fills must be int >= 1 in robust_subperiod mode (got {min_fills!r})")
    pw = _safe_finite_float(position_weight, "position_weight")
    if pw < 1e-6 or pw > 1.0:
        raise ValueError(f"position_weight must be in [1e-6, 1.0] (got {position_weight!r})")
    dd = _safe_finite_float(max_drawdown_cap, "max_drawdown_cap")
    if dd < 0.0 or dd > 1.0:
        raise ValueError(f"max_drawdown_cap must be in [0.0, 1.0] (got {max_drawdown_cap!r})")


def fallback_gate_policy(
    *,
    max_picks_per_day: int = 3,
    gate_selection_mode: str = "legacy_sharpe",
    min_utility_floor: float = 0.005,
) -> GatePolicy:
    """Single shared fallback GatePolicy constructor for empty VALID / infeasible grids."""
    validate_gate_selection_params(gate_selection_mode, min_utility_floor)
    if gate_selection_mode == "robust_subperiod":
        return GatePolicy(
            min_utility=max(0.005, float(min_utility_floor)),
            max_picks_per_day=max_picks_per_day,
            fallback_used=True,
        )
    return GatePolicy(max_picks_per_day=max_picks_per_day, fallback_used=True)


def simulate_slot_constrained_daily_returns(
    selected: pl.DataFrame,
    all_days: list[date],
    *,
    position_weight: float,
    prefer_gate_rank: bool = False,
    strict_booking: bool = False,
    settlement_cutoff: date | None = None,
) -> tuple[list[float], int]:
    """Enforce total concurrent exposure <= 100% across multi-day holdings (P1-8).

    Shared between ``select_gate_policy_on_valid`` (robust mode), ``summarise_ablation``,
    and ``arena.py`` so slot limits and P&L booking dates never diverge.
    """
    daily, accepted_trades, _entry_dates = _simulate_slot_constrained_with_entries(
        selected,
        all_days,
        position_weight=position_weight,
        prefer_gate_rank=prefer_gate_rank,
        strict_booking=strict_booking,
        settlement_cutoff=settlement_cutoff,
    )
    return daily, accepted_trades


def _simulate_slot_constrained_with_entries(
    selected: pl.DataFrame,
    all_days: list[date],
    *,
    position_weight: float,
    prefer_gate_rank: bool = False,
    strict_booking: bool = False,
    settlement_cutoff: date | None = None,
) -> tuple[list[float], int, list[date]]:
    max_slots = max(1, int(math.floor(1.0 / position_weight + 1e-12)))
    active_exits: list[date] = []
    day_contrib_map: dict[date, float] = {d: 0.0 for d in all_days}
    accepted_trades = 0
    accepted_entry_dates: list[date] = []

    if selected.is_empty():
        return [0.0 for _ in all_days], 0, []

    if prefer_gate_rank and "gate_rank" in selected.columns:
        order_cols = ["gate_rank", "symbol"] if "symbol" in selected.columns else ["gate_rank"]
        descending = [False] * len(order_cols)
    elif "rank" in selected.columns:
        order_cols = ["rank", "symbol"] if "symbol" in selected.columns else ["rank"]
        descending = [False] * len(order_cols)
    elif "gate_rank" in selected.columns:
        order_cols = ["gate_rank", "symbol"] if "symbol" in selected.columns else ["gate_rank"]
        descending = [False] * len(order_cols)
    elif "utility" in selected.columns:
        order_cols = ["utility", "symbol"] if "symbol" in selected.columns else ["utility"]
        descending = [True, False] if "symbol" in selected.columns else [True]
    else:
        order_cols = ["symbol"] if "symbol" in selected.columns else []
        descending = [False] * len(order_cols)

    by_day = {
        key[0]: (group.sort(order_cols, descending=descending) if order_cols else group)
        for key, group in selected.partition_by(
            "prediction_date", as_dict=True, maintain_order=True
        ).items()
    }
    for day in all_days:
        # Release positions whose exit date has arrived on or before current day.
        active_exits = [ex for ex in active_exits if ex > day]
        day_rows = by_day.get(day)
        if day_rows is None:
            continue
        for row in day_rows.iter_rows(named=True):
            if len(active_exits) >= max_slots:
                break
            if not bool(row.get("outcome_filled")):
                continue
            raw_exit = row.get("outcome_exit_date")
            # H2 (#830): check settlement_cutoff BEFORE net_ret so unsettled window_end_unclosed
            # fills (outcome_filled=True, outcome_exit_date=None, outcome_net_return=None) still
            # occupy their slot while never booking post-cutoff P&L into VALID returns.
            if settlement_cutoff is not None:
                if raw_exit is None or raw_exit >= settlement_cutoff:
                    active_exits.append(settlement_cutoff)
                    continue
            net_ret = row.get("outcome_net_return")
            if net_ret is None or not math.isfinite(float(net_ret)):
                continue
            exit_date = raw_exit or row.get("target_session") or day
            active_exits.append(exit_date)
            if exit_date in day_contrib_map:
                book_day = exit_date
            elif strict_booking:
                raise ValueError(
                    f"settled trade exit_date {exit_date} is missing from calibration day axis"
                )
            else:
                book_day = day
            day_contrib_map[book_day] += float(net_ret) * position_weight
            accepted_trades += 1
            accepted_entry_dates.append(day)
    return [day_contrib_map[d] for d in all_days], accepted_trades, accepted_entry_dates


def _annualised_sharpe(daily: list[float]) -> float:
    if len(daily) <= 1:
        return 0.0
    mean_d = float(np.mean(daily))
    std_d = float(np.std(daily, ddof=1))
    return (mean_d / std_d * math.sqrt(244)) if std_d > 1e-12 else 0.0


def _portfolio_max_drawdown(daily: list[float]) -> float:
    equity = 1.0
    peak = 1.0
    max_dd = 0.0
    for r in daily:
        if not math.isfinite(r):
            return float("nan")
        equity *= 1.0 + r
        if not math.isfinite(equity):
            return float("nan")
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak if peak > 0 else 0.0
        if not math.isfinite(dd):
            return float("nan")
        if dd > max_dd:
            max_dd = dd
    return max_dd


def select_gate_policy_on_valid(
    valid_scored: pl.DataFrame,
    *,
    max_picks_per_day: int = 3,
    position_weight: float = 0.10,
    min_fills: int = 15,
    max_drawdown_cap: float = 0.15,
    gate_selection_mode: Literal["legacy_sharpe", "robust_subperiod"] = "legacy_sharpe",
    min_utility_floor: float = 0.005,
    all_days: list[date] | None = None,
    settlement_cutoff: date | None = None,
) -> GatePolicy:
    """Select one frozen GatePolicy on VALID OOS.

    Modes:
    - ``"legacy_sharpe"`` (default): original P1-7 single-period Sharpe grid search.
    - ``"robust_subperiod"`` (#830): enforces positive ``min_utility_floor``,
      uses shared slot-constrained daily returns with deterministic ``gate_rank`` ordering,
      requires >= 20 calibration days and balanced evidence across both chronological
      VALID halves, maximizes ``0.5 * sharpe_full + 0.5 * min(sharpe_h1, sharpe_h2)``,
      and breaks global ties deterministically in favor of more conservative thresholds.
    """
    validate_gate_selection_params(gate_selection_mode, min_utility_floor)
    if gate_selection_mode == "robust_subperiod":
        validate_robust_runtime_params(
            max_picks_per_day=max_picks_per_day,
            position_weight=position_weight,
            min_fills=min_fills,
            max_drawdown_cap=max_drawdown_cap,
        )
        validate_robust_valid_frame(
            valid_scored, allow_null_unsettled_exit=(settlement_cutoff is not None)
        )

    if valid_scored.is_empty():
        return fallback_gate_policy(
            max_picks_per_day=max_picks_per_day,
            gate_selection_mode=gate_selection_mode,
            min_utility_floor=min_utility_floor,
        )

    ordered_days = (
        sorted(set(all_days))
        if all_days is not None
        else sorted(valid_scored["prediction_date"].unique().to_list())
    )
    if not ordered_days:
        if gate_selection_mode == "robust_subperiod":
            raise ValueError("robust_subperiod refuses empty all_days for non-empty valid_scored")
        return fallback_gate_policy(
            max_picks_per_day=max_picks_per_day,
            gate_selection_mode=gate_selection_mode,
            min_utility_floor=min_utility_floor,
        )

    if gate_selection_mode == "legacy_sharpe":
        best_policy: GatePolicy | None = None
        best_sharpe = float("-inf")

        for min_fill, min_util, max_tail, allow_freeze in product(
            (0.20, 0.35, 0.50),
            (0.0, 0.002, 0.005, 0.010),
            (0.06, 0.08, 0.12),
            (False, True),
        ):
            candidate = GatePolicy(
                min_fill_prob=min_fill,
                min_utility=min_util,
                max_tail_loss=max_tail,
                allow_freezing=allow_freeze,
                max_picks_per_day=max_picks_per_day,
                fallback_used=False,
            )
            gated = apply_regime_gate(valid_scored, candidate)
            trades = gated.filter(
                pl.col("selected_for_trade")
                & pl.col("outcome_filled").fill_null(False)
                & pl.col("outcome_net_return").is_not_null()
                & pl.col("outcome_net_return").is_finite()
            )
            if trades.height < min_fills:
                continue
            day_map: dict[date, float] = {d: 0.0 for d in ordered_days}
            for row in trades.select("prediction_date", "outcome_net_return").iter_rows(named=True):
                if row["prediction_date"] in day_map:
                    day_map[row["prediction_date"]] += float(row["outcome_net_return"]) * position_weight
            daily = [day_map[d] for d in ordered_days]
            max_dd = _portfolio_max_drawdown(daily)
            if max_dd > max_drawdown_cap:
                continue
            sharpe = _annualised_sharpe(daily)
            if sharpe > best_sharpe:
                best_sharpe = sharpe
                best_policy = candidate

        if best_policy is None:
            return fallback_gate_policy(
                max_picks_per_day=max_picks_per_day,
                gate_selection_mode=gate_selection_mode,
                min_utility_floor=min_utility_floor,
            )
        return best_policy

    # --- robust_subperiod mode (#830) ---
    filled_settled = valid_scored.filter(pl.col("outcome_filled").fill_null(False))
    if settlement_cutoff is not None:
        filled_settled = filled_settled.filter(
            pl.col("outcome_exit_date").is_not_null()
            & (pl.col("outcome_exit_date") < settlement_cutoff)
        )

    if all_days is None:
        # H3: include within-window exit dates ONLY from filled settled trades.
        pred_days = valid_scored["prediction_date"].unique().to_list()
        min_pd, max_pd = min(pred_days), max(pred_days)
        upper_bound = settlement_cutoff if settlement_cutoff is not None else max_pd
        exit_days = [
            d
            for d in filled_settled["outcome_exit_date"].drop_nulls().unique().to_list()
            if (min_pd <= d < upper_bound if settlement_cutoff is not None else min_pd <= d <= max_pd)
        ]
        ordered_days = sorted(set(pred_days) | set(exit_days))

    # H3/H4: validate prediction_date coverage on ordered_days and strict settlement_cutoff upper bound.
    ordered_day_set = set(ordered_days)
    pred_dates_all = valid_scored["prediction_date"].unique().to_list()
    missing_pred_days = [d for d in pred_dates_all if d not in ordered_day_set]
    if missing_pred_days:
        raise ValueError(
            f"robust_subperiod refuses all_days missing prediction_date(s): {missing_pred_days[:5]}"
        )
    if settlement_cutoff is not None:
        if ordered_days[-1] >= settlement_cutoff:
            raise ValueError(
                f"robust_subperiod refuses calibration day {ordered_days[-1]} >= settlement_cutoff {settlement_cutoff}"
            )
        if max(pred_dates_all) >= settlement_cutoff:
            raise ValueError(
                f"robust_subperiod refuses prediction_date {max(pred_dates_all)} >= settlement_cutoff {settlement_cutoff}"
            )

    # Reject settled filled trades exiting beyond ordered_days[-1] or missing from ordered_days (H1/H3).
    if not filled_settled.is_empty():
        out_of_window = filled_settled.filter(
            pl.col("outcome_exit_date") > ordered_days[-1]
        ).height
        if out_of_window > 0:
            raise ValueError(
                f"robust_subperiod refuses {out_of_window} filled trade(s) exiting after calibration end {ordered_days[-1]}"
            )
        missing_exit_days = [
            d
            for d in filled_settled["outcome_exit_date"].drop_nulls().unique().to_list()
            if d not in ordered_day_set
        ]
        if missing_exit_days:
            raise ValueError(
                f"robust_subperiod refuses settled exit dates missing from calibration day axis: {missing_exit_days[:5]}"
            )

    # H4: fail-closed when calibration window is shorter than 20 days (cannot form two valid halves).
    if len(ordered_days) < 20:
        return fallback_gate_policy(
            max_picks_per_day=max_picks_per_day,
            gate_selection_mode=gate_selection_mode,
            min_utility_floor=min_utility_floor,
        )

    util_grid = tuple(u for u in ROBUST_MIN_UTILITY_GRID if u >= float(min_utility_floor))
    mid = len(ordered_days) // 2
    split_day = ordered_days[mid]
    min_half_fills = max(3, min_fills // 4)

    preferred: list[tuple[float, GatePolicy]] = []
    feasible: list[tuple[float, GatePolicy]] = []

    for min_fill, min_util, max_tail, allow_freeze in product(
        (0.20, 0.35, 0.50),
        util_grid,
        (0.06, 0.08, 0.12),
        (False, True),
    ):
        candidate = GatePolicy(
            min_fill_prob=min_fill,
            min_utility=min_util,
            max_tail_loss=max_tail,
            allow_freezing=allow_freeze,
            max_picks_per_day=max_picks_per_day,
            fallback_used=False,
        )
        gated = apply_regime_gate(valid_scored, candidate, deterministic_tie_break=True)
        selected = gated.filter(pl.col("selected_for_trade"))
        daily, accepted_trades, entry_dates = _simulate_slot_constrained_with_entries(
            selected,
            ordered_days,
            position_weight=float(position_weight),
            prefer_gate_rank=True,
            strict_booking=True,
            settlement_cutoff=settlement_cutoff,
        )
        if accepted_trades < min_fills:
            continue
        max_dd = _portfolio_max_drawdown(daily)
        if not math.isfinite(max_dd) or max_dd > float(max_drawdown_cap):
            continue

        sharpe_full = _annualised_sharpe(daily)
        if not math.isfinite(sharpe_full) or sharpe_full <= 0.0:
            continue

        h1 = daily[:mid]
        h2 = daily[mid:]
        entries_h1 = sum(1 for d in entry_dates if d < split_day)
        entries_h2 = sum(1 for d in entry_dates if d >= split_day)
        active_days_h1 = sum(1 for r in h1 if math.isfinite(r) and abs(r) > 1e-12)
        active_days_h2 = sum(1 for r in h2 if math.isfinite(r) and abs(r) > 1e-12)
        if (
            entries_h1 < min_half_fills
            or entries_h2 < min_half_fills
            or active_days_h1 < min_half_fills
            or active_days_h2 < min_half_fills
        ):
            continue
        sharpe_h1 = _annualised_sharpe(h1)
        sharpe_h2 = _annualised_sharpe(h2)
        if not (math.isfinite(sharpe_h1) and math.isfinite(sharpe_h2)):
            continue
        score = 0.5 * sharpe_full + 0.5 * min(sharpe_h1, sharpe_h2)
        if not math.isfinite(score):
            continue
        feasible.append((score, candidate))
        if sharpe_h1 > 0.0 and sharpe_h2 > 0.0:
            preferred.append((score, candidate))

    pool = preferred if preferred else feasible
    if not pool:
        return fallback_gate_policy(
            max_picks_per_day=max_picks_per_day,
            gate_selection_mode=gate_selection_mode,
            min_utility_floor=min_utility_floor,
        )

    global_max = max(sc for sc, _ in pool)
    cutoff = global_max - 1e-9
    tied = [pol for sc, pol in pool if sc >= cutoff]
    tied.sort(
        key=lambda p: (-p.min_utility, -p.min_fill_prob, p.max_tail_loss, int(p.allow_freezing))
    )
    return tied[0]
