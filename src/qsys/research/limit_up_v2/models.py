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


def apply_regime_gate(scored: pl.DataFrame, policy: GatePolicy) -> pl.DataFrame:
    """Apply frozen decision-time gate; days failing criteria emit NO_TRADE."""
    regime_col = (
        pl.col("sentiment_regime")
        if "sentiment_regime" in scored.columns
        else classify_regime_series(scored)
    )
    frame = scored.with_columns(regime_col) if "sentiment_regime" not in scored.columns else scored
    allowed_regime = (
        pl.lit(True) if policy.allow_freezing else (pl.col("sentiment_regime") != "freezing")
    )
    passed = (
        allowed_regime
        & (pl.col("p_fill") >= policy.min_fill_prob)
        & (pl.col("utility") >= policy.min_utility)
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
    return ranked.with_columns(
        (pl.col("gate_passed") & (pl.col("gate_rank") <= policy.max_picks_per_day))
        .alias("selected_for_trade"),
    )


def select_gate_policy_on_valid(
    valid_scored: pl.DataFrame,
    *,
    max_picks_per_day: int = 3,
    position_weight: float = 0.10,
    min_fills: int = 15,
    max_drawdown_cap: float = 0.15,
) -> GatePolicy:
    """Select one frozen GatePolicy on VALID OOS using daily portfolio Sharpe + DD cap (P1-7)."""
    all_days = sorted(valid_scored["prediction_date"].unique().to_list())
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
        day_map: dict[date, float] = {d: 0.0 for d in all_days}
        for row in trades.select("prediction_date", "outcome_net_return").iter_rows(named=True):
            day_map[row["prediction_date"]] += float(row["outcome_net_return"]) * position_weight
        daily = [day_map[d] for d in all_days]
        equity = 1.0
        peak = 1.0
        max_dd = 0.0
        for r in daily:
            equity *= 1.0 + r
            peak = max(peak, equity)
            max_dd = max(max_dd, (peak - equity) / peak if peak > 0 else 0.0)
        if max_dd > max_drawdown_cap:
            continue
        mean_d = float(np.mean(daily))
        std_d = float(np.std(daily, ddof=1)) if len(daily) > 1 else 0.0
        sharpe = (mean_d / std_d * math.sqrt(244)) if std_d > 1e-12 else 0.0
        if sharpe > best_sharpe:
            best_sharpe = sharpe
            best_policy = candidate

    if best_policy is None:
        return GatePolicy(max_picks_per_day=max_picks_per_day, fallback_used=True)
    return best_policy
