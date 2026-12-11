"""Tests for robust sub-period VALID gate selection (#830)."""

from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from qsys.research.limit_up_v2.evaluate import (
    EvaluationConfig,
    _simulate_slot_constrained_daily_returns,
    run_walk_forward_ablation,
)
from qsys.research.limit_up_v2.models import (
    GatePolicy,
    apply_regime_gate,
    fallback_gate_policy,
    select_gate_policy_on_valid,
    simulate_slot_constrained_daily_returns,
    validate_gate_selection_params,
)


def _make_valid_row(
    d: date,
    sym: str,
    *,
    p_fill: float = 0.60,
    utility: float = 0.012,
    q10: float = -0.04,
    ret: float = 0.03,
    filled: bool = True,
    exit_offset_days: int = 1,
) -> dict:
    return {
        "prediction_date": d,
        "target_session": d + timedelta(days=1),
        "outcome_exit_date": d + timedelta(days=exit_offset_days),
        "symbol": sym,
        "p_fill": p_fill,
        "utility": utility,
        "q10_return": q10,
        "outcome_filled": filled,
        "outcome_net_return": ret,
        "market_advance_ratio": 0.55,
        "broken_board_rate": 0.20,
        "prior_limitup_nextday_return_mean": 0.02,
    }


def test_arena_alias_and_gate_policy_keys_preserved() -> None:
    # Blocker 2: evaluate._simulate_slot_constrained_daily_returns remains an alias for arena.py
    assert _simulate_slot_constrained_daily_returns is simulate_slot_constrained_daily_returns
    # Medium 1: GatePolicy schema keys must stay identical for arena.py validation
    expected_keys = {
        "min_fill_prob",
        "min_utility",
        "max_tail_loss",
        "lambda_tail",
        "tail_tolerance",
        "allow_freezing",
        "max_picks_per_day",
        "fallback_used",
    }
    assert set(GatePolicy().as_dict().keys()) == expected_keys


def test_apply_regime_gate_rejects_nan_and_inf_scores() -> None:
    d = date(2025, 3, 3)
    df = pl.DataFrame(
        [
            _make_valid_row(d, "GOOD", p_fill=0.5, utility=0.02, q10=-0.03),
            _make_valid_row(d, "NAN_U", p_fill=0.5, utility=float("nan"), q10=-0.03),
            _make_valid_row(d, "NAN_Q", p_fill=0.5, utility=0.02, q10=float("nan")),
            _make_valid_row(d, "NAN_F", p_fill=float("nan"), utility=0.02, q10=-0.03),
            _make_valid_row(d, "INF_U", p_fill=0.5, utility=float("inf"), q10=-0.03),
        ]
    )
    gated = apply_regime_gate(df, GatePolicy(min_fill_prob=0.2, min_utility=0.005, max_tail_loss=0.08))
    passed_syms = gated.filter(pl.col("gate_passed"))["symbol"].to_list()
    assert passed_syms == ["GOOD"]


def test_validate_gate_selection_params_fail_closed() -> None:
    validate_gate_selection_params("legacy_sharpe", 0.005)
    validate_gate_selection_params("robust_subperiod", 0.005)
    validate_gate_selection_params("robust_subperiod", 0.015)

    with pytest.raises(ValueError, match="unknown gate_selection_mode"):
        validate_gate_selection_params("bad_mode", 0.005)
    with pytest.raises(ValueError, match="finite and >= 0.0"):
        validate_gate_selection_params("robust_subperiod", float("nan"))
    with pytest.raises(ValueError, match="finite and >= 0.0"):
        validate_gate_selection_params("robust_subperiod", -0.001)
    with pytest.raises(ValueError, match="exceeds robust grid max"):
        validate_gate_selection_params("robust_subperiod", 0.020)


def test_robust_subperiod_enforces_floor_and_avoids_one_half_overfit() -> None:
    # Build 24 trading days (h1 = first 12 days, h2 = last 12 days).
    # - Low-utility stock (u=0.001): huge wins in h1 (+8%), losses in h2 (-4%) -> legacy might pick u=0.0!
    # - High-utility stock (u=0.012): steady wins in BOTH h1 (+3%) and h2 (+3%)!
    start = date(2025, 2, 3)
    days = [start + timedelta(days=i) for i in range(24)]
    rows: list[dict] = []
    for idx, d in enumerate(days):
        in_h1 = idx < 12
        rows.append(
            _make_valid_row(
                d,
                "LOW_U",
                p_fill=0.60,
                utility=0.001,
                q10=-0.04,
                ret=0.08 if in_h1 else -0.04,
            )
        )
        rows.append(
            _make_valid_row(
                d,
                "HIGH_U",
                p_fill=0.60,
                utility=0.012,
                q10=-0.04,
                ret=0.03 if idx % 2 == 0 else 0.01,
            )
        )
    df = pl.DataFrame(rows)
    cal_days = days + [days[-1] + timedelta(days=1)]

    pol = select_gate_policy_on_valid(
        df,
        min_fills=12,
        gate_selection_mode="robust_subperiod",
        min_utility_floor=0.005,
        all_days=cal_days,
    )
    assert not pol.fallback_used
    assert pol.min_utility >= 0.010

    # Shuffling input rows must yield the exact same policy (order-invariant tie-breaking).
    pol_rev = select_gate_policy_on_valid(
        df.reverse(),
        min_fills=12,
        gate_selection_mode="robust_subperiod",
        min_utility_floor=0.005,
        all_days=cal_days,
    )
    assert pol_rev == pol


def test_robust_subperiod_rejects_single_trade_half_pathology() -> None:
    # 24 days:
    # - ONLY_H1 (u=0.012): 12 trades in h1 (+4%), ONLY 1 trade in h2 (+1%) -> u=0.010 has only 1 entry in h2 (<3)!
    # - STEADY (u=0.006): 6 trades in h1 (+2%) and 6 trades in h2 (+2%) -> u=0.005 has >= 6 entries in BOTH halves!
    start = date(2025, 3, 3)
    days = [start + timedelta(days=i) for i in range(24)]
    rows: list[dict] = []
    for idx, d in enumerate(days):
        if idx < 12:
            rows.append(_make_valid_row(d, "ONLY_H1", utility=0.012, ret=0.04 if idx % 2 == 0 else 0.03))
        elif idx == 12:
            rows.append(_make_valid_row(d, "ONLY_H1", utility=0.012, ret=0.01))
        if idx % 2 == 0:
            rows.append(_make_valid_row(d, "STEADY", utility=0.006, ret=0.025 if idx % 4 == 0 else 0.015))
    df = pl.DataFrame(rows)

    pol = select_gate_policy_on_valid(
        df,
        min_fills=12,
        gate_selection_mode="robust_subperiod",
        min_utility_floor=0.005,
        all_days=days,
    )
    assert not pol.fallback_used
    # u=0.010 only admits ONLY_H1 (1 trade in h2 -> fails evidence threshold);
    # selector must choose u=0.005 which admits STEADY across both halves.
    assert pol.min_utility == pytest.approx(0.005)


def test_robust_subperiod_duplicate_keys_and_consistent_fallback() -> None:
    d = date(2025, 4, 1)
    dup_df = pl.DataFrame([_make_valid_row(d, "A"), _make_valid_row(d, "A")])
    with pytest.raises(ValueError, match="duplicate"):
        select_gate_policy_on_valid(dup_df, gate_selection_mode="robust_subperiod")

    # Fallback in robust mode respects min_utility_floor
    fb = fallback_gate_policy(gate_selection_mode="robust_subperiod", min_utility_floor=0.010)
    assert fb.fallback_used is True
    assert fb.min_utility == pytest.approx(0.010)

    # Empty valid_scored returns consistent fallback
    empty_pol = select_gate_policy_on_valid(
        dup_df.head(0),
        gate_selection_mode="robust_subperiod",
        min_utility_floor=0.010,
    )
    assert empty_pol == fb


def test_run_walk_forward_robust_mode_requires_outcome_exit_date() -> None:
    ds = pl.DataFrame({"prediction_date": [date(2025, 1, 2)], "split": ["VALID"]})
    with pytest.raises(ValueError, match="outcome_exit_date"):
        run_walk_forward_ablation(
            ds,
            EvaluationConfig(gate_selection_mode="robust_subperiod", min_utility_floor=0.005),
        )


def test_r2_audit_invariants_blocker1_and_high1_to_high5() -> None:
    from qsys.research.limit_up_v2.evaluate import resolve_v2_feature_columns

    # Blocker 1: resolve_v2_feature_columns must work cleanly with robust_subperiod config
    cols = resolve_v2_feature_columns(EvaluationConfig(gate_selection_mode="robust_subperiod"))
    assert len(cols) > 0

    # High 1: direct selector in robust_subperiod rejects missing outcome_exit_date & null filled exit
    d0 = date(2025, 5, 6)
    row = _make_valid_row(d0, "A")
    df_no_exit = pl.DataFrame([row]).drop("outcome_exit_date")
    with pytest.raises(ValueError, match="outcome_exit_date"):
        select_gate_policy_on_valid(df_no_exit, gate_selection_mode="robust_subperiod")

    row_null_exit = dict(row, outcome_exit_date=None)
    df_null_exit = pl.DataFrame([row_null_exit], schema={**pl.DataFrame([row]).schema, "outcome_exit_date": pl.Date})
    with pytest.raises(ValueError, match="null outcome_exit_date"):
        select_gate_policy_on_valid(df_null_exit, gate_selection_mode="robust_subperiod")

    # Filled trade exiting AFTER calibration window end must fail closed
    df_future_exit = pl.DataFrame([_make_valid_row(d0, "A", exit_offset_days=5)])
    with pytest.raises(ValueError, match="exiting after calibration end"):
        select_gate_policy_on_valid(
            df_future_exit, gate_selection_mode="robust_subperiod", all_days=[d0]
        )

    # H3: sparse all_days missing a settled trade's exit date must fail closed (no silent fallback booking)
    d1 = d0 + timedelta(days=1)
    d2 = d0 + timedelta(days=2)
    df_sparse = pl.DataFrame([_make_valid_row(d0, "A", exit_offset_days=1)])
    with pytest.raises(ValueError, match="missing from calibration day axis"):
        select_gate_policy_on_valid(
            df_sparse, gate_selection_mode="robust_subperiod", all_days=[d0, d2]
        )

    # H4: short window (< 20 days) MUST fail closed to fallback_used=True (cannot bypass dual-half gate)
    short_days = [date(2025, 3, 3) + timedelta(days=i) for i in range(18)]
    short_df = pl.DataFrame(
        [_make_valid_row(d, "S", utility=0.012, ret=0.03 if i % 2 == 0 else 0.01) for i, d in enumerate(short_days)]
    )
    pol_short = select_gate_policy_on_valid(
        short_df,
        min_fills=10,
        gate_selection_mode="robust_subperiod",
        all_days=short_days + [short_days[-1] + timedelta(days=1)],  # 19 days total < 20
    )
    assert pol_short.fallback_used is True

    # H5: slot-constrained simulation must prefer deterministic gate_rank over legacy input-order rank
    # 24 days, 1 slot (position_weight=1.0): on each day, B has legacy rank=1 (loss -3%) and A has legacy rank=2 (win +3%),
    # both equal utility=0.012. Deterministic gate_rank ranks A=1, B=2 regardless of input order.
    days24 = [date(2025, 4, 1) + timedelta(days=i) for i in range(24)]
    tie_slot_rows: list[dict] = []
    for idx, d in enumerate(days24):
        tie_slot_rows.append({**_make_valid_row(d, "B", utility=0.012, ret=-0.03), "rank": 1})
        tie_slot_rows.append({**_make_valid_row(d, "A", utility=0.012, ret=0.03 if idx % 2 == 0 else 0.01), "rank": 2})
    df_slot_ba = pl.DataFrame(tie_slot_rows)
    cal25 = days24 + [days24[-1] + timedelta(days=1)]
    pol_slot_ba = select_gate_policy_on_valid(
        df_slot_ba,
        max_picks_per_day=2,
        position_weight=1.0,
        min_fills=12,
        gate_selection_mode="robust_subperiod",
        all_days=cal25,
    )
    pol_slot_ab = select_gate_policy_on_valid(
        df_slot_ba.reverse(),
        max_picks_per_day=2,
        position_weight=1.0,
        min_fills=12,
        gate_selection_mode="robust_subperiod",
        all_days=cal25,
    )
    assert pol_slot_ba.fallback_used is False
    assert pol_slot_ba == pol_slot_ab

    # M2: tiny subnormal position_weight, bool min_fills, max_drawdown_cap > 1 fail closed
    with pytest.raises(ValueError, match="position_weight"):
        select_gate_policy_on_valid(df_sparse, position_weight=5e-324, gate_selection_mode="robust_subperiod")
    with pytest.raises(ValueError, match="min_fills"):
        select_gate_policy_on_valid(df_sparse, min_fills=True, gate_selection_mode="robust_subperiod")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="max_drawdown_cap"):
        select_gate_policy_on_valid(df_sparse, max_drawdown_cap=1.5, gate_selection_mode="robust_subperiod")

    # R3 H1: early TEST date before VALID cutoff on raw dataset fails closed BEFORE walk-forward
    overlap_ds = pl.DataFrame(
        {
            "prediction_date": [date(2025, 4, 1), date(2025, 9, 1)],
            "outcome_exit_date": [date(2025, 4, 2), date(2025, 9, 2)],
            "split": ["TEST", "VALID"],
        }
    )
    with pytest.raises(ValueError, match="overlapping VALID cutoff"):
        run_walk_forward_ablation(
            overlap_ds,
            EvaluationConfig(gate_selection_mode="robust_subperiod"),
        )

    # R3 H2: unsettled window_end_unclosed fill (exit=None, ret=None) MUST still occupy its slot!
    d_a, d_b, d_c = date(2025, 6, 2), date(2025, 6, 3), date(2025, 6, 4)
    unclosed_sel = pl.DataFrame(
        [
            {**_make_valid_row(d_a, "UNCLOSED", ret=0.0, exit_offset_days=1), "outcome_exit_date": None, "outcome_net_return": None, "gate_rank": 1},
            {**_make_valid_row(d_b, "NEXT_DAY", ret=0.10, exit_offset_days=1), "gate_rank": 1},
        ],
        schema={
            **_make_valid_row_schema(),
            "gate_rank": pl.Int64,
        },
    )
    daily_u, acc_u = simulate_slot_constrained_daily_returns(
        unclosed_sel,
        [d_a, d_b, d_c],
        position_weight=1.0,  # single slot
        prefer_gate_rank=True,
        strict_booking=True,
        settlement_cutoff=date(2025, 7, 1),
    )
    assert acc_u == 0
    assert daily_u == [0.0, 0.0, 0.0]

    # R3 H3/H4: explicit all_days missing prediction_date or >= settlement_cutoff must fail closed
    df_two_days = pl.DataFrame([_make_valid_row(d0, "A"), _make_valid_row(d1, "B")])
    with pytest.raises(ValueError, match="missing prediction_date"):
        select_gate_policy_on_valid(df_two_days, gate_selection_mode="robust_subperiod", all_days=[d0])
    with pytest.raises(ValueError, match=">= settlement_cutoff"):
        select_gate_policy_on_valid(
            df_two_days,
            gate_selection_mode="robust_subperiod",
            all_days=[d0, d1, d2],
            settlement_cutoff=d2,
        )

    # R3 M3: equity overflow returns NaN max drawdown (never silently 0.0)
    from qsys.research.limit_up_v2.models import _portfolio_max_drawdown
    import math
    assert math.isnan(_portfolio_max_drawdown([1e200, 1e200, -0.95]))


def _make_valid_row_schema() -> dict[str, pl.DataType]:
    return dict(pl.DataFrame([_make_valid_row(date(2025, 1, 2), "X")]).schema)


def test_r2_fallback_tie_break_and_param_bounds() -> None:
    d0 = date(2025, 5, 6)
    # High 4: when NO candidate has balanced dual-half evidence, robust_subperiod MUST fall back
    start = date(2025, 3, 3)
    days = [start + timedelta(days=i) for i in range(24)]
    h1_only = pl.DataFrame(
        [_make_valid_row(days[i], "H1", utility=0.012, ret=0.03 if i % 2 == 0 else 0.01) for i in range(12)]
    )
    pol_h1_only = select_gate_policy_on_valid(
        h1_only,
        min_fills=10,
        gate_selection_mode="robust_subperiod",
        min_utility_floor=0.005,
        all_days=days,
    )
    assert pol_h1_only.fallback_used is True

    # High 5: equal-utility tie-breaking in apply_regime_gate(deterministic_tie_break=True)
    # is invariant to input row order (always picks symbol "A" over "B" when max_picks=1).
    tied_ab = pl.DataFrame([_make_valid_row(d0, "A", utility=0.012), _make_valid_row(d0, "B", utility=0.012)])
    tied_ba = tied_ab.reverse()
    p = GatePolicy(min_fill_prob=0.2, min_utility=0.005, max_tail_loss=0.08, max_picks_per_day=1)
    sel_ab = apply_regime_gate(tied_ab, p, deterministic_tie_break=True).filter(pl.col("selected_for_trade"))["symbol"].to_list()
    sel_ba = apply_regime_gate(tied_ba, p, deterministic_tie_break=True).filter(pl.col("selected_for_trade"))["symbol"].to_list()
    assert sel_ab == ["A"]
    assert sel_ba == ["A"]

    # Medium 3: overflow floor, zero position_weight, NaN max_drawdown_cap, min_fills=0 all fail closed
    with pytest.raises(ValueError, match="overflows"):
        validate_gate_selection_params("robust_subperiod", 10**400)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="position_weight"):
        select_gate_policy_on_valid(tied_ab, position_weight=0.0, gate_selection_mode="robust_subperiod")
    with pytest.raises(ValueError, match="max_drawdown_cap"):
        select_gate_policy_on_valid(tied_ab, max_drawdown_cap=float("nan"), gate_selection_mode="robust_subperiod")
    with pytest.raises(ValueError, match="min_fills"):
        select_gate_policy_on_valid(tied_ab, min_fills=0, gate_selection_mode="robust_subperiod")

    # R4 High: shared _build_robust_valid_day_axis includes settled exits from full VALID pool
    from qsys.research.limit_up_v2.evaluate import _build_robust_valid_day_axis

    pool_df = pl.DataFrame(
        [
            _make_valid_row(date(2025, 6, 2), "SEL", exit_offset_days=1),
            _make_valid_row(date(2025, 6, 2), "UNSEL", exit_offset_days=3),
        ]
    )
    axis = _build_robust_valid_day_axis(pool_df, date(2025, 7, 1))
    assert axis == [date(2025, 6, 2), date(2025, 6, 3), date(2025, 6, 5)]
