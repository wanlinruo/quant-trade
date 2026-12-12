"""Independent as-of model freezing and per-artifact PSI drift reference builder (P0-3/P1).

Unlike the fixed TRAIN/VALID/TEST/OBS walk-forward research split (ending 2026-09-30),
this module freezes a production-candidate Shadow Arena artifact as of any arbitrary
trading date ``as_of`` while strictly purging all cross-boundary outcomes and holding
out a clean post-training reference window to build an artifact-specific PSI baseline.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date, datetime
import hashlib
import json
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import joblib
import polars as pl

from qsys.research.limit_up_v2.auction_features import (
    AUCTION_0925_FEATURES,
    attach_auction_0925_features,
)
from qsys.research.limit_up_v2.common import (
    DRIFT_BINS,
    _probability_histogram,
    file_sha256,
    write_json,
)
from qsys.research.limit_up_v2 import SCHEMA_VERSION
from qsys.research.limit_up_v2.evaluate import (
    _month_floor,
    _shift_month,
    purge_before_cutoff,
)
from qsys.research.limit_up_v2.features import (
    FEATURE_COLUMNS,
    PoolKind,
    V2DatasetConfig,
    materialise_dataset,
)
from qsys.research.limit_up_v2.models import (
    GatePolicy,
    MultiHeadLimitUpExpert,
    classify_regime_series,
    select_gate_policy_on_valid,
    validate_gate_selection_params,
)
from qsys.research.limit_up_v2.outcomes import (
    ARENA_ENTRY_MODES,
    ARENA_EXIT_POLICIES,
    ArenaEntryMode,
    ArenaExitPolicy,
    EntryMode,
    OutcomeConfig,
    label_counterfactual_outcomes,
)
from qsys.research.limit_up_v2.theme_features import (
    THEME_ECHELON_FEATURES,
    attach_theme_echelon_features,
)


def feature_columns_fingerprint(columns: tuple[str, ...] | list[str]) -> str:
    """Canonical SHA-256 fingerprint for an ordered feature column list (#835 H-2)."""
    payload = json.dumps(list(columns), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def resolve_freeze_feature_columns(config: "FreezeConfig") -> tuple[str, ...]:
    """Return ordered feature columns matching FreezeConfig switches (#835 H-2)."""
    cols: list[str] = list(FEATURE_COLUMNS)
    if config.include_auction_0925:
        cols.extend(AUCTION_0925_FEATURES)
    if config.include_theme_echelon:
        cols.extend(THEME_ECHELON_FEATURES)
    return tuple(cols)


SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class FreezeConfig:
    as_of: date
    pool: PoolKind = "continuation"
    entry_mode: ArenaEntryMode = "overnight_limit_queue"
    exit_policy: ArenaExitPolicy = "two_stage_limit_hold"
    half_life_days: int = 120
    feature_start: date = date(2023, 4, 1)
    calibration_sessions: int = 60
    drift_holdout_sessions: int = 30
    gate_valid_sessions: int = 120
    cost_stress: float = 0.005
    threads: int = 2
    random_seed: int = 260
    n_estimators: int = 240
    min_child_samples: int = 40
    backend: Literal["lightgbm", "sklearn"] = "lightgbm"
    include_intraday_micro: bool = True
    include_auction_0925: bool = False
    include_theme_echelon: bool = False
    top_k_selection: int | None = None
    ranking_label_mode: Literal["same_as_entry", "auction_limit_gate_proxy"] = "same_as_entry"
    gate_selection_mode: Literal["legacy_sharpe", "robust_subperiod"] = "legacy_sharpe"
    min_utility_floor: float = 0.005
    require_minute_entry: bool = False
    gap_min: float = -0.02
    gap_max: float = 0.195
    max_gap_to_limit_ratio: float | None = 0.95
    gate_policy: GatePolicy | None = None

    def __post_init__(self) -> None:
        if self.entry_mode not in ARENA_ENTRY_MODES:
            raise ValueError(
                f"unsupported Arena freeze entry_mode: {self.entry_mode!r} "
                f"(allowed: {ARENA_ENTRY_MODES})"
            )
        if self.exit_policy not in ARENA_EXIT_POLICIES:
            raise ValueError(
                f"unsupported Arena freeze exit_policy: {self.exit_policy!r} "
                f"(allowed: {ARENA_EXIT_POLICIES})"
            )
        validate_gate_selection_params(self.gate_selection_mode, self.min_utility_floor)
        if self.include_auction_0925 and self.entry_mode not in ("auction_limit_gate", "intraday_broken_reseal_0925"):
            raise ValueError(
                "include_auction_0925 requires entry_mode in ('auction_limit_gate', 'intraday_broken_reseal_0925')"
            )
        if self.top_k_selection is not None:
            if isinstance(self.top_k_selection, bool) or not isinstance(self.top_k_selection, int) or self.top_k_selection < 1:
                raise ValueError(f"top_k_selection must be a positive integer (got {self.top_k_selection!r})")
        if self.entry_mode == "intraday_broken_reseal_0925":
            if not (self.include_auction_0925 and self.include_theme_echelon):
                raise ValueError(
                    "intraday_broken_reseal_0925 requires both include_auction_0925=True and include_theme_echelon=True (#835)"
                )
            if self.exit_policy != "two_stage_limit_hold_next_min":
                raise ValueError(
                    "intraday_broken_reseal_0925 requires exit_policy='two_stage_limit_hold_next_min' (#835)"
                )
            if self.top_k_selection is None:
                raise ValueError("intraday_broken_reseal_0925 requires explicit top_k_selection (e.g. 3 or 5)")
            if self.ranking_label_mode != "auction_limit_gate_proxy":
                raise ValueError(
                    "intraday_broken_reseal_0925 decouples 09:25 ranking labels from intraday "
                    "broken-reseal execution and requires explicit "
                    "ranking_label_mode='auction_limit_gate_proxy' (#835)"
                )
        elif self.ranking_label_mode != "same_as_entry":
            raise ValueError(
                f"ranking_label_mode={self.ranking_label_mode!r} is only valid for "
                f"entry_mode='intraday_broken_reseal_0925' (got {self.entry_mode!r})"
            )


def _select_oos_gate_policy(
    labelled: pl.DataFrame,
    all_days: list[date],
    fit_cutoff: date,
    config: FreezeConfig,
) -> tuple[GatePolicy, dict[str, Any]]:
    """Select a frozen GatePolicy using strictly purged rolling OOS folds before ``fit_cutoff``."""
    pre_cutoff_days = [d for d in all_days if d < fit_cutoff]
    min_prior = config.calibration_sessions + 10
    available_valid = max(len(pre_cutoff_days) - min_prior, 0)
    valid_len = min(max(config.gate_valid_sessions, 0), available_valid)
    if valid_len <= 0:
        policy = GatePolicy(fallback_used=True)
        return policy, {
            "gate_valid_start": None,
            "gate_valid_end": None,
            "gate_valid_oos_rows": 0,
            "gate_policy_source": "oos_fallback",
        }

    gate_valid_days = pre_cutoff_days[-valid_len:]
    gate_valid_start = gate_valid_days[0]
    gate_valid_end = gate_valid_days[-1]
    pre_cutoff_df = purge_before_cutoff(labelled, fit_cutoff)
    months = sorted({_month_floor(d) for d in gate_valid_days})
    oos_parts: list[pl.DataFrame] = []

    for month_start in months:
        fold_start = max(month_start, gate_valid_start)
        fold_end = min(_shift_month(month_start, 1), fit_cutoff)
        fold_target = pre_cutoff_df.filter(
            (pl.col("prediction_date") >= fold_start) & (pl.col("prediction_date") < fold_end)
        )
        if fold_target.is_empty():
            continue
        prior_days = [d for d in pre_cutoff_days if d < fold_start]
        if len(prior_days) < min_prior:
            continue
        fold_cal_start = prior_days[-config.calibration_sessions]
        fold_train = purge_before_cutoff(pre_cutoff_df, fold_cal_start)
        fold_cal = purge_before_cutoff(
            pre_cutoff_df.filter(pl.col("prediction_date") >= fold_cal_start), fold_start,
        )
        if fold_train.is_empty() or fold_cal.is_empty():
            continue
        fold_expert = MultiHeadLimitUpExpert(
            feature_columns=resolve_freeze_feature_columns(config),
            half_life_days=config.half_life_days,
            seed=config.random_seed,
            threads=config.threads,
            n_estimators=config.n_estimators,
            min_child_samples=config.min_child_samples,
            backend=config.backend,
        )
        fold_expert.fit(fold_train, fold_cal)
        scores = fold_expert.predict(fold_target)
        scored = fold_target.with_columns(
            pl.Series("p_fill", scores["p_fill"], dtype=pl.Float64),
            pl.Series("expected_net_return", scores["expected_net_return"], dtype=pl.Float64),
            pl.Series("q10_return", scores["q10_return"], dtype=pl.Float64),
            pl.Series("utility", scores["utility"], dtype=pl.Float64),
        )
        if "sentiment_regime" not in scored.columns:
            scored = scored.with_columns(classify_regime_series(scored))
        oos_parts.append(scored)

    if not oos_parts:
        policy = GatePolicy(fallback_used=True)
        return policy, {
            "gate_valid_start": gate_valid_start.isoformat(),
            "gate_valid_end": gate_valid_end.isoformat(),
            "gate_valid_oos_rows": 0,
            "gate_policy_source": "oos_fallback",
        }

    oos_scored = pl.concat(oos_parts, how="vertical_relaxed")
    resolved = select_gate_policy_on_valid(
        oos_scored,
        gate_selection_mode=config.gate_selection_mode,
        min_utility_floor=config.min_utility_floor,
    )
    actual_start = oos_scored["prediction_date"].min()
    actual_end = oos_scored["prediction_date"].max()
    return resolved, {
        "gate_valid_start": actual_start.isoformat() if isinstance(actual_start, date) else gate_valid_start.isoformat(),
        "gate_valid_end": actual_end.isoformat() if isinstance(actual_end, date) else gate_valid_end.isoformat(),
        "gate_valid_oos_rows": oos_scored.height,
        "gate_policy_source": "oos_fallback" if resolved.fallback_used else "oos_selected",
    }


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

    feature_columns = resolve_freeze_feature_columns(config)
    feature_fp = feature_columns_fingerprint(feature_columns)
    # Route B (#835) intentionally decouples 09:25 cross-sectional ranking labels
    # (auction_limit_gate proxy validated in #820 Phase 0) from intraday execution
    # (continuation_broken_reseal + two_stage_limit_hold_next_min); FreezeConfig enforces
    # explicit opt-in via ranking_label_mode="auction_limit_gate_proxy".
    label_entry_mode: EntryMode = (
        "auction_limit_gate"
        if config.ranking_label_mode == "auction_limit_gate_proxy"
        else config.entry_mode
    )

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
        if config.include_auction_0925:
            raw_df = attach_auction_0925_features(
                warehouse, raw_df, threads=max(config.threads, 1),
            )
        if config.include_theme_echelon:
            raw_df = attach_theme_echelon_features(
                warehouse, raw_df, threads=max(config.threads, 1),
            )
        labelled = label_counterfactual_outcomes(
            warehouse,
            raw_df,
            OutcomeConfig(
                entry_mode=label_entry_mode,
                exit_policy=config.exit_policy,
                cost_stress=config.cost_stress,
                gap_min=config.gap_min,
                gap_max=config.gap_max,
                max_gap_to_limit_ratio=config.max_gap_to_limit_ratio,
                require_minute_entry=config.require_minute_entry or (config.entry_mode == "intraday_broken_reseal_0925"),
            ),
        )
        labelled_path = out_dir / "labelled_dataset.parquet"
        labelled.write_parquet(labelled_path, compression="zstd")
        dataset_sha = file_sha256(labelled_path)
    else:
        labelled = dataset_override.filter(pl.col("prediction_date") <= config.as_of)
        missing_feat = [c for c in feature_columns if c not in labelled.columns]
        if missing_feat:
            raise ValueError(
                f"dataset_override missing required freeze features: {missing_feat[:5]}"
            )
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

    if config.gate_policy is None:
        resolved_policy, gate_valid_meta = _select_oos_gate_policy(
            labelled, all_days, fit_cutoff, config,
        )
    else:
        resolved_policy = config.gate_policy
        gate_valid_meta = {
            "gate_valid_start": None,
            "gate_valid_end": None,
            "gate_valid_oos_rows": 0,
            "gate_policy_source": "explicit",
        }

    expert = MultiHeadLimitUpExpert(
        feature_columns=feature_columns,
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
    artifact_sha = file_sha256(model_path)

    drift_ref: dict[str, Any] | None = None
    if drift_start is not None:
        holdout = labelled.filter(pl.col("prediction_date") >= drift_start)
        if not holdout.is_empty():
            scores = expert.predict(holdout, policy=resolved_policy)
            drift_ref = build_drift_reference_dict(
                [float(v) for v in scores["p_close"]],
                model_sha=artifact_sha,
                window_start=drift_start,
                window_end=all_days[-1],
                pool=config.pool,
            )
            write_json(out_dir / "drift_reference.json", drift_ref)

    config_dict = {k: str(v) if isinstance(v, date) else v for k, v in asdict(config).items()}
    config_dict["gate_policy"] = resolved_policy.as_dict()

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "created_at": datetime.now(SHANGHAI).isoformat(),
        "source_sha": source_sha,
        "as_of": config.as_of.isoformat(),
        "pool": config.pool,
        "entry_mode": config.entry_mode,
        "ranking_label_mode": config.ranking_label_mode,
        "training_label_entry_mode": label_entry_mode,
        "execution_signal_mode": (
            "continuation_broken_reseal"
            if config.entry_mode == "intraday_broken_reseal_0925"
            else config.entry_mode
        ),
        "exit_policy": config.exit_policy,
        "half_life_days": config.half_life_days,
        "backend": config.backend,
        "include_auction_0925": config.include_auction_0925,
        "include_theme_echelon": config.include_theme_echelon,
        "top_k_selection": config.top_k_selection,
        "feature_columns": list(feature_columns),
        "feature_columns_sha256": feature_fp,
        "boundaries": {
            "train_cutoff_exclusive": cal_start.isoformat(),
            "calibration_start": cal_start.isoformat(),
            "calibration_cutoff_exclusive": fit_cutoff.isoformat(),
            "drift_holdout_start": drift_start.isoformat() if drift_start else None,
            "drift_holdout_end": all_days[-1].isoformat() if drift_start else None,
            "train_rows": train.height,
            "calibration_rows": calibration.height,
            **gate_valid_meta,
        },
        "gate_policy": resolved_policy.as_dict(),
        "artifact_path": str(model_path),
        "artifact_sha": artifact_sha,
        "dataset_sha": dataset_sha,
        "dataset": ds_manifest,
        "drift_reference": drift_ref,
        "drift_status": "ready" if drift_ref is not None else "prospective_pending",
        "config": config_dict,
    }
    write_json(out_dir / "manifest.json", manifest)
    return manifest
