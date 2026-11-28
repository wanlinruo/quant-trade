"""#747 稳定性日报。"""

import json
import sqlite3
from datetime import date, datetime, timedelta

from qsys.live.stability import summarize
from qsys.live.store import LiveStore
from scripts import live_stability_report as report


def _row(cls, outcome, held, failures=3, reason=""):
    return {"failure_class": cls, "outcome": outcome, "held_s": held, "failures": failures,
            "reason": reason}


def test_summary_counts_and_percentiles():
    rows = [_row("quote", "recovered", h) for h in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10)]
    rows.append(_row("quote", "fused", 60, reason="live-core fuse[quote]: x"))
    out = summarize(rows)
    assert out["streaks"] == 11 and out["fused"] == 1 and out["by_class"] == {"quote": 11}
    assert out["held_s"]["p50"] == 6 and out["held_s"]["max"] == 60
    assert out["recovery_s"] == {"p50": 5, "p95": 10, "max": 10}
    assert out["fuse_reasons"] == ["live-core fuse[quote]: x"]


def test_empty_day_reports_none_not_zero():
    out = summarize([])
    assert out["streaks"] == 0 and out["held_s"]["p50"] is None and out["recovery_s"]["max"] is None


def test_cli_reads_read_only(tmp_path, capsys):
    path = tmp_path / "live.sqlite3"
    store = LiveStore(path)
    start = datetime(2026, 11, 30, 11, 25, 1)
    store.record_degradation(started_at=start, ended_at=start + timedelta(seconds=6),
                             failure_class="quote", failures=3, outcome="recovered")
    before = path.stat().st_mtime_ns
    assert report.main(["--state", str(path), "--day", "2026-11-30"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["available"] and out["streaks"] == 1 and out["held_s"]["max"] == 6.0
    assert path.stat().st_mtime_ns == before


def test_cli_reports_missing_table_as_unavailable(tmp_path, capsys):
    path = tmp_path / "old.sqlite3"
    sqlite3.connect(path).execute("CREATE TABLE t (x)").connection.commit()
    assert report.main(["--state", str(path), "--day", "2026-11-30"]) == 2
    assert json.loads(capsys.readouterr().out)["available"] is False
