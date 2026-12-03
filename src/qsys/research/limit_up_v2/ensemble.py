"""Online expert weighting (Hedge / EWA) and ensemble uncertainty quantification.

Implements the audit-revised symmetric normalised utility loss (P1-9):
* Strictly consumes only fully settled observation days (no open multi-day lots).
* Balances normalised return reward/penalty symmetrically against calibration
  error so always-idle experts cannot game the weighter.
* Enforces a minimum weight floor (``min_weight``) to prevent single-expert
  monopolisation, and penalises high-disagreement picks via ``disagreement_std``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date
from typing import Mapping, Sequence

import numpy as np


@dataclass(frozen=True, slots=True)
class DailyExpertObservation:
    """One fully-settled observation day for a single expert."""

    prediction_date: date
    daily_return_contrib: float
    brier_fill: float
    brier_close: float
    fully_settled: bool = True


def compute_symmetric_expert_loss(
    obs: DailyExpertObservation,
    *,
    return_scale: float = 0.02,
    baseline_brier: float = 0.25,
) -> float:
    """Symmetric normalised composite loss in ``[-0.5, +1.5]`` (lower is better).

    Positive daily returns yield negative loss (reward); negative returns yield
    positive loss (penalty), preventing an always-NO_TRADE expert from winning
    simply by avoiding losses.
    """
    ret_term = max(-1.0, min(1.0, -obs.daily_return_contrib / max(return_scale, 1e-6)))
    cal_term = max(-0.5, min(1.5, (obs.brier_fill + obs.brier_close) - baseline_brier))
    return 0.5 * ret_term + 0.5 * cal_term


class OnlineExpertWeighter:
    """Exponentially Weighted Average (Hedge) weighter over fully-settled OOS days."""

    def __init__(
        self,
        *,
        eta: float = 2.0,
        min_weight: float = 0.05,
        window_days: int = 40,
        return_scale: float = 0.02,
        baseline_brier: float = 0.25,
    ) -> None:
        if eta <= 0:
            raise ValueError("eta must be positive")
        if not 0.0 <= min_weight < 1.0:
            raise ValueError("min_weight must be in [0, 1)")
        if window_days < 1:
            raise ValueError("window_days must be positive")
        self.eta = eta
        self.min_weight = min_weight
        self.window_days = window_days
        self.return_scale = return_scale
        self.baseline_brier = baseline_brier

    def compute_weights(
        self,
        expert_ids: Sequence[str],
        observations: Mapping[str, Sequence[DailyExpertObservation]],
    ) -> dict[str, float]:
        ids = list(dict.fromkeys(expert_ids))
        if not ids:
            raise ValueError("expert_ids must not be empty")
        n = len(ids)
        if n == 1:
            return {ids[0]: 1.0}
        effective_floor = min(self.min_weight, 0.5 / n)

        # Keep only dates where ALL experts are fully settled, then take the latest window_days.
        settled_by_expert: dict[str, dict[date, DailyExpertObservation]] = {}
        common_dates: set[date] | None = None
        for eid in ids:
            by_date = {
                obs.prediction_date: obs
                for obs in observations.get(eid, ())
                if obs.fully_settled
            }
            settled_by_expert[eid] = by_date
            dates_set = set(by_date.keys())
            common_dates = dates_set if common_dates is None else (common_dates & dates_set)

        ordered_dates = sorted(common_dates or ())[-self.window_days :]
        if not ordered_dates:
            uniform = 1.0 / n
            return {eid: uniform for eid in ids}

        # Average loss over the rolling window so eta stays scale-invariant with window length.
        mean_losses: dict[str, float] = {}
        for eid in ids:
            losses = [
                compute_symmetric_expert_loss(
                    settled_by_expert[eid][d],
                    return_scale=self.return_scale,
                    baseline_brier=self.baseline_brier,
                )
                for d in ordered_dates
            ]
            mean_losses[eid] = sum(losses) / len(losses)

        min_loss = min(mean_losses.values())
        raw = {
            eid: math.exp(-self.eta * (mean_losses[eid] - min_loss))
            for eid in ids
        }
        total = sum(raw.values())
        norm = {eid: v / total for eid, v in raw.items()}

        # Project onto simplex with lower bound ``effective_floor`` preserving total = 1.0.
        clipped = {eid: max(v, effective_floor) for eid, v in norm.items()}
        excess_floor_mass = sum(clipped.values()) - 1.0
        if excess_floor_mass > 1e-12:
            above = [eid for eid, v in clipped.items() if v > effective_floor + 1e-12]
            spare = sum(clipped[eid] - effective_floor for eid in above)
            if spare > 1e-12:
                for eid in above:
                    share = (clipped[eid] - effective_floor) / spare
                    clipped[eid] -= excess_floor_mass * share
        final_total = sum(clipped.values())
        return {eid: v / final_total for eid, v in clipped.items()}


def uncertainty_level_from_std(std_value: float) -> str:
    if std_value < 0.015:
        return "low"
    if std_value < 0.035:
        return "medium"
    return "high"


def blend_expert_predictions(
    expert_outputs: Mapping[str, Mapping[str, np.ndarray]],
    weights: Mapping[str, float],
    *,
    uncertainty_penalty: float = 0.50,
) -> dict[str, np.ndarray]:
    """Blend multi-expert predictions, enforce probability identity, and quantify disagreement."""
    if not expert_outputs:
        raise ValueError("expert_outputs must not be empty")
    expert_ids = list(expert_outputs.keys())
    w_vec = np.asarray([float(weights[eid]) for eid in expert_ids], dtype=np.float64)
    if np.any(w_vec < 0) or not math.isclose(float(w_vec.sum()), 1.0, abs_tol=1e-6):
        raise ValueError("weights must be non-negative and sum to 1.0")

    def _stack(key: str) -> np.ndarray:
        return np.vstack([
            np.asarray(expert_outputs[eid][key], dtype=np.float64) for eid in expert_ids
        ])

    p_fill = np.clip(np.tensordot(w_vec, _stack("p_fill"), axes=1), 0.0, 1.0)
    ret_mat = _stack("expected_net_return")
    exp_ret = np.tensordot(w_vec, ret_mat, axes=1)
    q10 = np.tensordot(w_vec, _stack("q10_return"), axes=1)
    p_touch = np.clip(np.tensordot(w_vec, _stack("p_touch"), axes=1), 0.0, 1.0)
    p_seal = np.clip(np.tensordot(w_vec, _stack("p_seal_given_touch"), axes=1), 0.0, 1.0)
    # Preserve exact two-stage probability identity after blending.
    p_close = p_touch * p_seal
    raw_utility = np.tensordot(w_vec, _stack("utility"), axes=1)

    diff = ret_mat - exp_ret[np.newaxis, :]
    disagreement_var = np.tensordot(w_vec, diff * diff, axes=1)
    disagreement_std = np.sqrt(np.maximum(disagreement_var, 0.0))
    effective_utility = raw_utility - uncertainty_penalty * disagreement_std
    uncertainty_levels = np.asarray(
        [uncertainty_level_from_std(float(s)) for s in disagreement_std],
        dtype=object,
    )

    return {
        "p_fill": p_fill,
        "expected_net_return": exp_ret,
        "q10_return": q10,
        "p_touch": p_touch,
        "p_seal_given_touch": p_seal,
        "p_close": p_close,
        "raw_utility": raw_utility,
        "disagreement_std": disagreement_std,
        "uncertainty_level": uncertainty_levels,
        "utility": effective_utility,
    }
