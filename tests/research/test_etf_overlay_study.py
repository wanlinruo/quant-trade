"""Unit tests for Route A/B ETF overlay study and shared-cash portfolio simulator."""

from __future__ import annotations

from datetime import date, timedelta

import polars as pl

from qsys.research.etf_overlay_study import (
    CostConfig,
    build_route_a_dual_targets,
    build_route_a_targets,
    build_route_b_rotation_targets,
    prepare_etf_features,
    simulate_etf_standalone,
    simulate_portfolio_overlay,
)
from qsys.research import task_worker


def _make_synthetic_etf(n_days: int = 40) -> pl.DataFrame:
    rows = []
    d0 = date(2025, 1, 2)
    price = 4.0
    for i in range(n_days):
        dt = d0 + timedelta(days=i)
        # Trigger a +4% volume surge on day 25
        ret = 0.04 if i == 25 else (0.005 if i > 25 else 0.001)
        prev = price
        price = prev * (1.0 + ret)
        amt = 3e9 if i == 25 else 1e9
        rows.append(
            {
                "symbol": "510300.SH",
                "name": "沪深300ETF",
                "dt": dt,
                "open": prev,
                "high": price,
                "low": prev,
                "close": price,
                "pre_close": prev,
                "volume_shares": amt / price,
                "amount": amt,
                "adj_factor": 1.0,
                "adj_open": prev,
                "adj_high": price,
                "adj_low": prev,
                "adj_close": price,
            }
        )
    return pl.DataFrame(rows)


def test_route_a_is_strictly_causal() -> None:
    full = _make_synthetic_etf(40)
    full_feat = prepare_etf_features(full)
    full_targets = build_route_a_targets(full_feat, symbol="510300.SH", ret_min=0.03, amt_ratio_min=1.2, hold_days=5)

    # Truncate at day 25: signal on day 25 must match full dataset identically
    trunc = full.head(26)
    trunc_feat = prepare_etf_features(trunc)
    trunc_targets = build_route_a_targets(trunc_feat, symbol="510300.SH", ret_min=0.03, amt_ratio_min=1.2, hold_days=5)

    day25 = full["dt"][25]
    assert full_targets[day25] == {"510300.SH": 1.0}
    assert trunc_targets[day25] == full_targets[day25]


def test_t_plus_1_lock_prevents_same_day_sell() -> None:
    df = _make_synthetic_etf(30)
    feat = prepare_etf_features(df)
    d25 = df["dt"][25]
    d26 = df["dt"][26]
    # Buy at d25 close, exit at d26 close -> 1 closed trade
    targets = {d: ({"510300.SH": 1.0} if d == d25 else {}) for d in df["dt"].to_list()}
    summary, rows = simulate_etf_standalone(
        "t1_test", feat, targets, start=df["dt"][0], end=df["dt"][-1], cost=CostConfig(slippage_bps=0.0)
    )
    assert summary.trades == 1
    row_by_dt = {r["dt"]: r for r in rows}
    assert row_by_dt[d25]["util"] > 0.95
    assert row_by_dt[d26]["util"] < 0.01


def test_shared_hard_crowding_vs_v12_priority_liquidation() -> None:
    df = _make_synthetic_etf(32)
    feat = prepare_etf_features(df)
    dates = df["dt"].to_list()
    d25, d26, d27 = dates[25], dates[26], dates[27]

    # ETF buys 80% on d25 close, wants to hold through d28
    etf_targets = {d: ({"510300.SH": 1.0} if d in (d25, d26, d27) else {}) for d in dates}

    # V1.2 baseline: idle until d26 morning, then buys 90,000 worth on d26 morning and sells on d27 for +5%
    eq_rows = []
    for d in dates:
        if d < d26:
            eq_rows.append({"dt": str(d), "cash": 100000.0, "market_value": 0.0, "total_value": 100000.0})
        elif d == d26:
            eq_rows.append({"dt": str(d), "cash": 9990.0, "market_value": 92000.0, "total_value": 101990.0})
        else:
            eq_rows.append({"dt": str(d), "cash": 104480.0, "market_value": 0.0, "total_value": 104480.0})
    v12_eq = pl.DataFrame(eq_rows)
    v12_fills = pl.DataFrame(
        [
            {"filled_at": f"{d26}T09:31:00", "stock": "000001.XSHE", "symbol": "000001.SZ", "side": "buy", "qty": 1000, "price": 90.0, "fee": 10.0, "notional": 90000.0},
            {"filled_at": f"{d27}T11:25:00", "stock": "000001.XSHE", "symbol": "000001.SZ", "side": "sell", "qty": 1000, "price": 94.5, "fee": 10.0, "notional": 94500.0},
        ]
    )

    hard_sum, hard_diag = simulate_portfolio_overlay(
        "hard", v12_eq, v12_fills, feat, etf_targets,
        mode="shared_hard", etf_max_cap=0.80, cost=CostConfig(slippage_bps=5.0),
    )
    prio_sum, prio_diag = simulate_portfolio_overlay(
        "prio", v12_eq, v12_fills, feat, etf_targets,
        mode="shared_v12_priority", etf_max_cap=0.80, cost=CostConfig(slippage_bps=5.0),
    )

    # Hard mode must record crowding-out on d26 morning
    assert hard_diag["crowded_buy_days"] == 1
    assert hard_diag["v12_fill_ratio"] < 0.30
    assert hard_diag["priority_liquidations"] == 0

    # Priority mode liquidates ETF at d26 09:30 open -> zero crowding-out for V1.2
    assert prio_diag["crowded_buy_days"] == 0
    assert prio_diag["v12_fill_ratio"] == 1.0
    assert prio_diag["priority_liquidations"] == 1
    assert prio_sum.total_return > hard_sum.total_return

    # Conservation check: with empty ETF targets, shared_v12_priority reproduces v12_only exactly
    v12_only, _ = simulate_portfolio_overlay("v12", v12_eq, v12_fills, feat, {}, mode="v12_only")
    empty_shared, _ = simulate_portfolio_overlay("empty", v12_eq, v12_fills, feat, {}, mode="shared_v12_priority")
    assert abs(v12_only.total_return - empty_shared.total_return) < 1e-6


def test_route_b_rotation_respects_defensive_fallback() -> None:
    eq = _make_synthetic_etf(30).with_columns(
        # Make equity downtrend so it stays below MA20
        (4.0 - pl.arange(0, 30) * 0.05).alias("adj_close"),
        (4.0 - pl.arange(0, 30) * 0.05).alias("adj_open"),
    )
    bond = _make_synthetic_etf(30).with_columns(
        pl.lit("511010.SH").alias("symbol"),
        (100.0 + pl.arange(0, 30) * 0.05).alias("adj_close"),
        (100.0 + pl.arange(0, 30) * 0.05).alias("adj_open"),
    )
    feat = prepare_etf_features(pl.concat([eq, bond]))
    targets = build_route_b_rotation_targets(
        feat, equity_symbols=["510300.SH"], rebalance_every=5, defensive_bond="511010.SH"
    )
    # After warmup (day 25), equity is below MA20 -> falls back to bond ETF
    assert targets[eq["dt"][25]] == {"511010.SH": 1.0}


def test_dual_route_a_and_layer3_repo_enhancement() -> None:
    s1 = _make_synthetic_etf(32).with_columns(pl.lit("510500.SH").alias("symbol"))
    s2 = _make_synthetic_etf(32).with_columns(pl.lit("510300.SH").alias("symbol"))
    feat = prepare_etf_features(pl.concat([s1, s2]))
    dual = build_route_a_dual_targets(feat, symbols=("510500.SH", "510300.SH"), ret_min=0.03, amt_ratio_min=1.2, hold_days=5)
    d25 = s1["dt"][25]
    # Both surge on day 25 -> split 50/50
    assert dual[d25] == {"510500.SH": 0.5, "510300.SH": 0.5}

    dates = s1["dt"].to_list()
    v12_eq = pl.DataFrame([{"dt": str(d), "cash": 100000.0, "market_value": 0.0, "total_value": 100000.0} for d in dates])
    v12_fills = pl.DataFrame(schema={"filled_at": pl.String, "stock": pl.String, "symbol": pl.String, "side": pl.String, "qty": pl.Int64, "price": pl.Float64, "fee": pl.Float64, "notional": pl.Float64})
    no_repo, d0 = simulate_portfolio_overlay("no_repo", v12_eq, v12_fills, feat, dual, mode="shared_v12_priority", etf_max_cap=0.80, repo_annual_rate=0.0)
    with_repo, d1 = simulate_portfolio_overlay("with_repo", v12_eq, v12_fills, feat, dual, mode="shared_v12_priority", etf_max_cap=0.80, repo_annual_rate=0.0175)
    assert d1["repo_interest"] > 0.0
    assert with_repo.total_return > no_repo.total_return
    assert with_repo.avg_utilization > 0.95
    assert "etf-overlay-study" in task_worker.TASKS


def test_task_worker_does_not_import_scripts_and_enforces_snapshot_sandbox(tmp_path) -> None:
    import inspect
    from pathlib import Path
    import pytest
    from qsys.research.jobs import JobLimits, JobRequest
    from qsys.research.etf_overlay_runner import load_etf_daily_frame

    src = inspect.getsource(task_worker)
    assert "from scripts." not in src
    assert "import scripts" not in src

    snap = tmp_path / "snap"
    (snap / "warehouse" / "etf_daily" / "year=2026").mkdir(parents=True)
    # Write a minimal managed etf_daily parquet (raw close + adj_factor, no adj_close column)
    pl.DataFrame({
        "symbol": ["510500.SH", "510500.SH"],
        "name": ["中证500ETF", "中证500ETF"],
        "dt": [date(2026, 11, 26), date(2026, 11, 27)],
        "open": [5.9, 6.0], "high": [6.0, 6.4], "low": [5.8, 5.9], "close": [5.888, 6.404],
        "pre_close": [5.9, 5.888], "volume": [1000.0, 2000.0], "amount": [5888.0, 12808.0],
        "adj_factor": [0.32, 0.34],
    }).write_parquet(snap / "warehouse" / "etf_daily" / "year=2026" / "part.parquet")

    loaded = load_etf_daily_frame(snap / "warehouse")
    assert "adj_close" in loaded.columns
    assert loaded.height == 2

    # Sandbox escape must be rejected
    outside = tmp_path / "outside_v12"
    outside.mkdir()
    req = JobRequest(
        job_id="job-1", task="etf-overlay-study", created_at="2026-12-01T00:00:00Z",
        snapshot_id="s1", snapshot_content_sha256="1" * 64,
        code_sha="deadbeef", wheel_sha256="0" * 64,
        parameters={"v12_run_dir": str(outside)},
        limits=JobLimits(memory_max_mb=512, cpu_quota_percent=100, io_weight=10, timeout_seconds=60),
        request_sha256="2" * 64,
    )
    with pytest.raises(ValueError, match="snapshot_root"):
        task_worker.etf_overlay_study_task(req, snap, tmp_path / "artifacts")
