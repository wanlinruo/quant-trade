#!/usr/bin/env python3
"""Run the limit-up v2 dual-pool microstructure and multi-head ablation study."""

from __future__ import annotations

import argparse
import re
import subprocess
from datetime import datetime
from pathlib import Path

import polars as pl

from qsys.research.limit_up_v2.auction_features import (
    attach_auction_0925_features,
)
from qsys.research.limit_up_v2.common import file_sha256, write_json
from qsys.research.limit_up_v2 import SCHEMA_VERSION
from qsys.research.limit_up_v2.evaluate import (
    EvaluationConfig,
    VARIANT_V2_UTILITY,
    build_verdict,
    config_dict,
    resolve_v2_feature_columns,
    run_walk_forward_ablation,
    summarise_ablation,
    tier_breakdown,
)
from qsys.research.limit_up_v2.features import (
    VALID_POOLS,
    V2DatasetConfig,
    dataset_manifest,
    materialise_dataset,
)
from qsys.research.limit_up_v2.models import (
    VALID_GATE_SELECTION_MODES,
    validate_gate_selection_params,
)
from qsys.research.limit_up_v2.outcomes import (
    OutcomeConfig,
    VALID_ENTRY_MODES,
    VALID_EXIT_POLICIES,
    label_counterfactual_outcomes,
)
from qsys.research.limit_up_v2.theme_features import (
    THEME_ECHELON_FEATURES,
    THEME_ECHELON_PIT_SEMANTICS,
    attach_theme_echelon_features,
)


def _git_sha() -> str:
    result = subprocess.run(
        ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False,
    )
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def _source_sha(value: str | None, execution_sha: str) -> str:
    sha = value or execution_sha
    if sha != "unknown" and not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("--source-sha must be a full lowercase Git SHA")
    return sha


def _empty_directory(path: Path) -> None:
    if path.exists() and any(path.iterdir()):
        raise ValueError(f"output directory must be empty: {path}")
    path.mkdir(parents=True, exist_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warehouse", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--pool", choices=VALID_POOLS, default="continuation")
    parser.add_argument("--entry-mode", choices=VALID_ENTRY_MODES, default="overnight_limit_queue")
    parser.add_argument("--exit-policy", choices=VALID_EXIT_POLICIES, default="two_stage_limit_hold")
    parser.add_argument("--half-life", type=int, default=120)
    parser.add_argument("--max-picks", type=int, default=3)
    parser.add_argument("--cost-stress", type=float, default=0.005)
    parser.add_argument("--backend", choices=("lightgbm", "sklearn"), default="lightgbm")
    parser.add_argument("--threads", type=int, default=2)
    parser.add_argument("--bootstrap-samples", type=int, default=2_000)
    parser.add_argument("--no-intraday-micro", action="store_true")
    parser.add_argument("--include-auction-0925", action="store_true")
    parser.add_argument("--include-theme-echelon", action="store_true")
    parser.add_argument(
        "--gate-selection-mode",
        choices=VALID_GATE_SELECTION_MODES,
        default="legacy_sharpe",
    )
    parser.add_argument("--min-utility-floor", type=float, default=0.005)
    parser.add_argument("--require-minute-entry", action="store_true")
    parser.add_argument("--gap-min", type=float, default=-0.02)
    parser.add_argument("--gap-max", type=float, default=0.07)
    parser.add_argument("--max-gap-to-limit-ratio", type=float, default=None)
    parser.add_argument("--reuse-dataset", action="store_true")
    parser.add_argument("--source-sha")
    args = parser.parse_args(argv)

    if args.include_auction_0925 and args.entry_mode != "auction_limit_gate":
        raise ValueError("--include-auction-0925 requires --entry-mode auction_limit_gate")
    validate_gate_selection_params(args.gate_selection_mode, args.min_utility_floor)

    ds_config = V2DatasetConfig(
        pool=args.pool,
        threads=max(args.threads, 1),
        include_intraday_micro=not args.no_intraday_micro,
    )
    outcome_config = OutcomeConfig(
        entry_mode=args.entry_mode,
        exit_policy=args.exit_policy,
        cost_stress=max(args.cost_stress, 0.0),
        gap_min=args.gap_min,
        gap_max=args.gap_max,
        max_gap_to_limit_ratio=args.max_gap_to_limit_ratio,
        require_minute_entry=args.require_minute_entry,
    )
    eval_config = EvaluationConfig(
        half_life_days=max(args.half_life, 1),
        max_picks_per_day=max(args.max_picks, 1),
        backend=args.backend,
        threads=max(args.threads, 1),
        bootstrap_samples=max(args.bootstrap_samples, 100),
        include_auction_0925=args.include_auction_0925,
        include_theme_echelon=args.include_theme_echelon,
        gate_selection_mode=args.gate_selection_mode,
        min_utility_floor=args.min_utility_floor,
    )

    dataset_path = args.out / "dataset.parquet"
    if args.reuse_dataset:
        existing = set(args.out.iterdir()) if args.out.exists() else set()
        if existing != {dataset_path} or not dataset_path.is_file():
            raise ValueError("--reuse-dataset requires dataset.parquet as the only artifact")
        dataset_record = dataset_manifest(dataset_path, pool=ds_config.pool)
        dataset = pl.read_parquet(dataset_path)
    else:
        _empty_directory(args.out)
        dataset_record = materialise_dataset(args.warehouse, dataset_path, ds_config)
        dataset = pl.read_parquet(dataset_path)

    work_dataset = dataset
    if eval_config.include_auction_0925:
        work_dataset = attach_auction_0925_features(
            args.warehouse, work_dataset, threads=max(args.threads, 1)
        )
    if eval_config.include_theme_echelon:
        work_dataset = attach_theme_echelon_features(
            args.warehouse, work_dataset, threads=max(args.threads, 1)
        )
    labelled = label_counterfactual_outcomes(args.warehouse, work_dataset, outcome_config)
    labelled_path = args.out / "labelled_dataset.parquet"
    labelled.write_parquet(labelled_path, compression="zstd")
    labelled_sha256 = file_sha256(labelled_path)

    predictions, frozen_policy, models, last_month = run_walk_forward_ablation(
        labelled, eval_config, entry_mode=outcome_config.entry_mode,
    )
    predictions.write_parquet(args.out / "predictions.parquet", compression="zstd")

    summary = summarise_ablation(predictions, eval_config)
    summary.write_csv(args.out / "ablation_summary.csv")

    tiers = tier_breakdown(predictions)
    if not tiers.is_empty():
        tiers.write_csv(args.out / "tier_breakdown.csv")

    # P1-10: only explain strictly out-of-sample signals from the final walk-forward month
    # so `last_models` matches the exact model that produced those predictions.
    recent_selected = (
        predictions.filter(
            (pl.col("variant") == VARIANT_V2_UTILITY)
            & pl.col("selected_for_trade")
            & (pl.col("prediction_date") >= last_month)
        )
        .sort(["prediction_date", "gate_rank"], descending=[True, False])
        .head(30)
    )
    active_v2_features: tuple[str, ...] = (
        tuple(models[VARIANT_V2_UTILITY].feature_columns)
        if VARIANT_V2_UTILITY in models
        else resolve_v2_feature_columns(eval_config)
    )
    shap_examples: list[dict[str, object]] = []
    if not recent_selected.is_empty() and VARIANT_V2_UTILITY in models:
        feature_rows = recent_selected.select(
            "prediction_date", "target_session", "symbol", "p_fill",
            "expected_net_return", "q10_return", "utility", "outcome_net_return",
        ).join(
            labelled.select("prediction_date", "target_session", "symbol", *active_v2_features),
            on=["prediction_date", "target_session", "symbol"],
            how="inner",
        )
        explanations = models[VARIANT_V2_UTILITY].explain_rows(feature_rows)
        for row, exp in zip(feature_rows.iter_rows(named=True), explanations, strict=True):
            shap_examples.append({
                "prediction_date": str(row["prediction_date"]),
                "target_session": str(row["target_session"]),
                "symbol": row["symbol"],
                "p_fill": round(float(row["p_fill"]), 4),
                "expected_net_return": round(float(row["expected_net_return"]), 5),
                "q10_return": round(float(row["q10_return"]), 5),
                "utility": round(float(row["utility"]), 5),
                "outcome_net_return": (
                    round(float(row["outcome_net_return"]), 5)
                    if row["outcome_net_return"] is not None else None
                ),
                "attribution": exp,
            })
    write_json(args.out / "shap_examples.json", shap_examples)

    model_dir = args.out / "models"
    model_dir.mkdir(exist_ok=True)
    import joblib

    model_hashes: dict[str, str] = {}
    for name, expert in models.items():
        path = model_dir / f"last_walk_forward_{name}.joblib"
        joblib.dump(expert, path)
        model_hashes[name] = file_sha256(path)

    verdict = build_verdict(summary, frozen_policy, eval_config)
    write_json(args.out / "verdict.json", verdict)

    feature_groups = ["base_80"]
    pit_semantics_by_group: dict[str, str] = {"base_80": "t_close_standard_v2"}
    if eval_config.include_auction_0925:
        feature_groups.append("auction_0925_7")
        pit_semantics_by_group["auction_0925_7"] = "t1_0925_opening_auction"
    if eval_config.include_theme_echelon:
        feature_groups.append("theme_echelon_8")
        pit_semantics_by_group["theme_echelon_8"] = THEME_ECHELON_PIT_SEMANTICS
    theme_null_rates: dict[str, dict[str, float]] = {}
    if eval_config.include_theme_echelon and "split" in labelled.columns:
        for sp in ("TRAIN", "VALID", "TEST", "OBS"):
            sub = labelled.filter(pl.col("split") == sp)
            if sub.height > 0:
                theme_null_rates[sp] = {
                    c: round(
                        (int(sub[c].null_count()) + (int(sub[c].is_nan().sum()) if sub[c].dtype.is_float() else 0))
                        / float(sub.height),
                        4,
                    )
                    for c in THEME_ECHELON_FEATURES
                }

    execution_sha = _git_sha()
    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now().astimezone().isoformat(),
        "git_sha": _source_sha(args.source_sha, execution_sha),
        "execution_sha": execution_sha,
        "pool": ds_config.pool,
        "entry_mode": outcome_config.entry_mode,
        "exit_policy": outcome_config.exit_policy,
        "feature_groups": feature_groups,
        "feature_columns": list(active_v2_features),
        "offline_research_only": bool(verdict.get("offline_research_only", False)),
        "pit_semantics": verdict.get("pit_semantics", "standard_v2"),
        "pit_semantics_by_group": pit_semantics_by_group,
        "labelled_dataset_sha256": labelled_sha256,
        "theme_echelon_null_rates": theme_null_rates,
        "outcome_config": {
            "gap_min": outcome_config.gap_min,
            "gap_max": outcome_config.gap_max,
            "max_gap_to_limit_ratio": outcome_config.max_gap_to_limit_ratio,
            "require_minute_entry": outcome_config.require_minute_entry,
            "cost_stress": outcome_config.cost_stress,
        },
        "dataset": dataset_record,
        "evaluation_config": config_dict(eval_config),
        "frozen_policy": frozen_policy.as_dict(),
        "model_hashes": model_hashes,
        "ready_for_phase3_arena": verdict["ready_for_phase3_arena"],
    }
    write_json(args.out / "manifest.json", manifest)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
