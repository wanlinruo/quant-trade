"""Shared provenance and probability-drift helpers owned by ``limit_up_v2``."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Any

DRIFT_SCHEMA_VERSION = 1
DRIFT_BINS = (0.0, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1.0)


@dataclass(frozen=True, slots=True)
class DriftReference:
    """Compact prediction distribution reference; never contains per-symbol scores."""

    source_sha: str
    rows: int
    bin_edges: tuple[float, ...]
    proportions: tuple[float, ...]
    schema_version: int = DRIFT_SCHEMA_VERSION

    def as_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "source": "issue-210 OBS lightgbm p_close",
            "source_sha": self.source_sha,
            "rows": self.rows,
            "bin_edges": list(self.bin_edges),
            "proportions": list(self.proportions),
        }


def _probability_histogram(
    probabilities: list[float], edges: tuple[float, ...],
) -> tuple[float, ...]:
    if len(edges) < 2 or edges[0] != 0 or edges[-1] != 1:
        raise ValueError("drift bin edges must span 0 through 1")
    if any(left >= right for left, right in zip(edges, edges[1:])):
        raise ValueError("drift bin edges must be strictly increasing")
    if not probabilities:
        raise ValueError("drift distribution is empty")
    counts = [0] * (len(edges) - 1)
    for raw in probabilities:
        value = float(raw)
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError("drift distribution contains an invalid probability")
        index = len(counts) - 1
        for candidate, upper in enumerate(edges[1:]):
            if value < upper:
                index = candidate
                break
        counts[index] += 1
    return tuple(count / len(probabilities) for count in counts)


def prediction_psi(probabilities: list[float], reference: DriftReference) -> float:
    """Population Stability Index for the full eligible-universe p_close."""
    current = _probability_histogram(probabilities, reference.bin_edges)
    epsilon = 1e-6
    return float(sum(
        (actual - expected) * math.log(actual / expected)
        for raw_actual, raw_expected in zip(current, reference.proportions, strict=True)
        for actual, expected in ((max(raw_actual, epsilon), max(raw_expected, epsilon)),)
    ))


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")
