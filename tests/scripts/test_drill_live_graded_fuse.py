"""受管分级熔断演练入口（#747）。"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts/drill_live_graded_fuse.py"


def _run(out):
    return subprocess.run([sys.executable, "-B", str(SCRIPT), "--out", str(out)],
                          cwd=out.parent.parent, capture_output=True, text=True, timeout=120)


def test_drill_passes_and_writes_a_receipt(tmp_path):
    out = tmp_path / "run-1/receipt.json"
    result = _run(out)
    assert result.returncode == 0, result.stderr[-2000:]
    receipt = json.loads(out.read_text())
    assert receipt["all_pass"] is True
    graded = {r["scenario"]: r for r in receipt["results"] if r["graded_fuse"]}
    assert graded["1127_sequence"]["kill"] is None
    assert "fuse[quote]" in graded["quote_stale_60s"]["kill"]
    control = {r["scenario"]: r for r in receipt["results"] if not r["graded_fuse"]}
    assert "three consecutive" in control["1127_sequence"]["kill"]
    assert all(r["production_kill_key_untouched"] for r in receipt["results"])


def test_drill_refuses_an_existing_receipt_directory(tmp_path):
    out = tmp_path / "run-1/receipt.json"
    out.parent.mkdir()
    result = _run(out)
    assert result.returncode != 0 and "已存在" in result.stderr
    assert not out.exists()
