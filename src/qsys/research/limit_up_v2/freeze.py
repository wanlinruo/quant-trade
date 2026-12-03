"""Independent as-of model freezing and per-artifact PSI drift reference builder (P0-3/P1).

Unlike the fixed TRAIN/VALID/TEST/OBS walk-forward research split (ending 2026-09-30),
this module freezes a production-candidate Shadow Arena artifact as of any arbitrary
trading date ``as_of`` while strictly purging all cross-boundary outcomes and holding
out a clean post-training reference window to build an artifact-specific PSI baseline.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import joblib
import polars as pl

from qsys.research import limit_up_ranking as ranking
from qsys.research.limit_up_shadow import DRIFT_BINS, _probability_histogram
from qsys.research.limit_up_v2 import SCHEMA_VERSION
from qsys.research.limit_up_v2.evaluate import purge_before_cutoff
from qsys.research.limit_up_v2.features import (
    FEATURE_COLUMNS,
    PoolKind,
    V2DatasetConfig,
    materialise_dataset,
)
from qsys.research.limit_up_v2.models import GatePolicy, MultiHeadLimitUpExpert
from qsys.research.limit_up_v2.outcomes import (
    EntryMode,
    ExitPolicy,
    OutcomeConfig,
    label_counterfactual_outcomes,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class FreezeConfig:
    as_of: date
    pool: PoolKind = "continuation"
    entry_mode: EntryMode = "overnight_limit_queue"
    exit_policy: ExitPolicy = "two_stage_limit_hold"
    half_life_days: int = 120
    feature_start: date = date(2023, 4, 1)
    calibration_sessions: int = 60
    drift_holdout_sessions: int = 30
    cost_stress: float = 0.005
    threads: int = 2
    random_seed: int = 260
    n_estimators: int = 240
    min_child_samples: int = 40
    backend: Literal["lightgbm", "sklearn"] = "lightgbm"
    include_intraday_micro: bool = True
    gate_policy: GatePolicy = GatePolicy(
        min_fill_prob=0.20,
        min_utility=0.002,
        max_tail_loss=0.06,
        allow_freezing=True,
        max_picks_per_day=3,
    )


def build_drift_reference_dict(
    probabilities: list[float],
    *,
    model_sha: str,
    window_start: date,
    window_end: date,
    pool: PoolKind,
) -> dict[str, Any]:
    """Build a compact PSI baseline dictionary for a frozen v2 expert."""
    if not probabilities:
        raise ValueError("drift reference probabilities cannot be empty")
    proportions = _probability_histogram(probabilities, DRIFT_BINS)
    return {
        "schema_version": 1,
        "source": f"limit_up_v2 frozen holdout ({pool})",
        "source_sha": model_sha,
        "window_start": window_start.isoformat(),
        "window_end": window_end.isoformat(),
        "rows": len(probabilities),
        "bin_edges": list(DRIFT_BINS),
        "proportions": list(proportions),
    }


def freeze_as_of_model(
    warehouse: Path,
    out_dir: Path,
    config: FreezeConfig,
    *,
    dataset_override: pl.DataFrame | None = None,
    source_sha: str = "unknown",
) -> dict[str, Any]:
    """Train, freeze, fingerprint, and emit a self-contained Arena artifact + PSI baseline."""
    out_dir = Path(out_dir)
    if out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"freeze output directory must be empty: {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)

    if dataset_override is None:
        ds_cfg = V2DatasetConfig(
            pool=config.pool,
            feature_start=config.feature_start,
            feature_end=config.as_of,
            threads=config.threads,
            include_intraday_micro=config.include_intraday_micro,
        )
        ds_path = out_dir / "dataset.parquet"
        ds_manifest = materialise_dataset(warehouse, ds_path, ds_cfg)
        raw_df = pl.read_parquet(ds_path)
        labelled = label_counterfactual_outcomes(
            warehouse,
            raw_df,
            OutcomeConfig(
                entry_mode=config.entry_mode,
                exit_policy=config.exit_policy,
                cost_stress=config.cost_stress,
            ),
        )
        labelled_path = out_dir / "labelled_dataset.parquet"
        labelled.write_parquet(labelled_path, compression="zstd")
        dataset_sha = ranking.file_sha256(labelled_path)
    else:
        labelled = dataset_override.filter(pl.col("prediction_date") <= config.as_of)
        ds_manifest = {"rows": labelled.height, "pool": config.pool}
        dataset_sha = "override"

    all_days = sorted(labelled["prediction_date"].unique().to_list())
    min_required = config.calibration_sessions + config.drift_holdout_sessions + 10
    if len(all_days) < min_required:
        raise ValueError(
            f"insufficient sessions ({len(all_days)}) for freeze split (need >= {min_required})"
        )

    if config.drift_holdout_sessions > 0:
        drift_start = all_days[-config.drift_holdout_sessions]
        cal_start = all_days[-(config.drift_holdout_sessions + config.calibration_sessions)]
    else:
        drift_start = None
        cal_start = all_days[-config.calibration_sessions]

    fit_cutoff = drift_start if drift_start is not None else config.as_of
    train = purge_before_cutoff(labelled, cal_start)
    calibration = purge_before_cutoff(
        labelled.filter(pl.col("prediction_date") >= cal_start), fit_cutoff,
    )
    if train.is_empty() or calibration.is_empty():
        raise ValueError("purged train or calibration slice is empty for freeze_as_of_model")

    expert = MultiHeadLimitUpExpert(
        feature_columns=FEATURE_COLUMNS,
        half_life_days=config.half_life_days,
        seed=config.random_seed,
        threads=config.threads,
        n_estimators=config.n_estimators,
        min_child_samples=config.min_child_samples,
        backend=config.backend,
    )
    expert.fit(train, calibration)

    model_path = out_dir / f"frozen_{config.pool}_h{config.half_life_days}.joblib"
    joblib.dump(expert, model_path)
    artifact_sha = ranking.file_sha256(model_path)

    drift_ref: dict[str, Any] | None = None
    if drift_start is not None:
        holdout = labelled.filter(pl.col("prediction_date") >= drift_start)
        if not holdout.is_empty():
            scores = expert.predict(holdout, policy=config.gate_policy)
            drift_ref = build_drift_reference_dict(
                [float(v) for v in scores["p_close"]],
                model_sha=artifact_sha,
                window_start=drift_start,
                window_end=all_days[-1],
                pool=config.pool,
            )
            ranking.write_json(out_dir / "drift_reference.json", drift_ref)

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now(SHANGHAI).isoformat(),
        "source_sha": source_sha,
        "as_of": config.as_of.isoformat(),
        "pool": config.pool,
        "entry_mode": config.entry_mode,
        "exit_policy": config.exit_policy,
        "half_life_days": config.half_life_days,
        "backend": config.backend,
        "feature_columns": list(FEATURE_COLUMNS),
        "boundaries": {
            "train_cutoff_exclusive": cal_start.isoformat(),
            "calibration_start": cal_start.isoformat(),
            "calibration_cutoff_exclusive": fit_cutoff.isoformat(),
            "drift_holdout_start": drift_start.isoformat() if drift_start else None,
            "drift_holdout_end": all_days[-1].isoformat() if drift_start else None,
            "train_rows": train.height,
            "calibration_rows": calibration.height,
        },
        "gate_policy": config.gate_policy.as_dict(),
        "artifact_path": str(model_path),
        "artifact_sha": artifact_sha,
        "dataset_sha": dataset_sha,
        "dataset": ds_manifest,
        "drift_reference": drift_ref,
        "drift_status": "ready" if drift_ref is not None else "prospective_pending",
        "config": {k: str(v) if isinstance(v, date) else v for k, v in asdict(config).items()},
    }
    ranking.write_json(out_dir / "manifest.json", manifest)
    return manifest
