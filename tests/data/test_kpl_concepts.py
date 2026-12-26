"""Tests for KPL concept constituents bounded pagination, atomic write, and CLI."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import date
from pathlib import Path

import polars as pl
import pytest

from qsys.data import kpl_concepts_cli
from qsys.data.pipeline.kpl_concepts import (
    KplConceptTruncationError,
    fetch_kpl_concept_cons_day,
    partition_path,
    read_kpl_concept_day,
    sync_kpl_concepts_days,
    write_kpl_concept_day,
)
from qsys.data.providers.tushare_client import TushareClient


class _FakeTransport:
    def __init__(self, pages_by_offset: dict[int, list[list]]) -> None:
        self.pages_by_offset = pages_by_offset
        self.calls: list[dict] = []

    def __call__(self, body: bytes, timeout: float) -> dict:
        import json

        req = json.loads(body.decode("utf-8"))
        self.calls.append(req["params"])
        offset = int(req["params"]["offset"])
        items = self.pages_by_offset.get(offset, [])
        return {
            "code": 0,
            "data": {
                "fields": ["trade_date", "ts_code", "name", "con_code", "hot_num"],
                "items": items,
            },
        }


def test_fetch_kpl_concept_cons_paginates_and_dedups_max_hot():
    transport = _FakeTransport(
        {
            0: [
                ["20261224", "000001.KP", "AI算力", "000823.SZ", 100],
                ["20261224", "000001.KP", "AI算力", "000823.SZ", 350],
            ],
            2: [
                ["20261224", "000002.KP", "机器人", "002396.SZ", 500],
            ],
        }
    )
    client = TushareClient("dummy-token", transport=transport)
    frame, pages = fetch_kpl_concept_cons_day(client, date(2026, 12, 24), page_limit=2, max_offset=10)

    assert pages == 2
    assert [c["offset"] for c in transport.calls] == [0, 2]
    assert frame.height == 2
    rows = {r["symbol"]: (r["theme_code"], r["hot_num"]) for r in frame.to_dicts()}
    assert rows == {
        "000823.SZ": ("000001.KP", 350),
        "002396.SZ": ("000002.KP", 500),
    }


def test_fetch_kpl_concept_cons_rejects_truncation_fail_closed():
    # Every offset returns a full page (len == page_limit) -> must raise truncation error
    full_page = [
        ["20261224", "000001.KP", "AI算力", "000823.SZ", 100],
        ["20261224", "000002.KP", "机器人", "002396.SZ", 200],
    ]
    transport = _FakeTransport({0: full_page, 2: full_page, 4: full_page})
    client = TushareClient("dummy-token", transport=transport)

    with pytest.raises(KplConceptTruncationError):
        fetch_kpl_concept_cons_day(client, date(2026, 12, 24), page_limit=2, max_offset=4)


def test_write_and_read_kpl_concept_day_merges_and_replaces_same_day(tmp_path: Path):
    d1 = date(2026, 12, 23)
    d2 = date(2026, 12, 24)
    f1 = pl.DataFrame(
        {"dt": [d1], "theme_code": ["000001.KP"], "theme_name": ["算力"], "symbol": ["000823.SZ"], "hot_num": [100]}
    )
    f2 = pl.DataFrame(
        {"dt": [d2], "theme_code": ["000002.KP"], "theme_name": ["通信"], "symbol": ["002396.SZ"], "hot_num": [200]}
    )
    f2_updated = pl.DataFrame(
        {"dt": [d2], "theme_code": ["000002.KP"], "theme_name": ["通信"], "symbol": ["002396.SZ"], "hot_num": [450]}
    )

    write_kpl_concept_day(tmp_path, d1, f1)
    write_kpl_concept_day(tmp_path, d2, f2)
    out_file = write_kpl_concept_day(tmp_path, d2, f2_updated)
    assert (out_file.stat().st_mode & 0o777) == 0o644

    r1 = read_kpl_concept_day(tmp_path, d1)
    r2 = read_kpl_concept_day(tmp_path, d2)
    r_missing = read_kpl_concept_day(tmp_path, date(2025, 1, 2))
    assert r1.height == 1 and r1["hot_num"][0] == 100
    assert r2.height == 1 and r2["hot_num"][0] == 450
    assert r_missing.height == 0


def test_write_kpl_concept_day_rejects_symlink_target(tmp_path: Path):
    real_file = tmp_path / "outside.parquet"
    real_file.write_bytes(b"secret")
    part = partition_path(tmp_path / "root", 2026)
    part.parent.mkdir(parents=True, exist_ok=True)
    part.symlink_to(real_file)

    frame = pl.DataFrame(
        {"dt": [date(2026, 12, 24)], "theme_code": ["000001.KP"], "theme_name": ["算力"], "symbol": ["000823.SZ"], "hot_num": [10]}
    )
    with pytest.raises(OSError, match="symlink"):
        write_kpl_concept_day(tmp_path / "root", date(2026, 12, 24), frame)
    assert real_file.read_bytes() == b"secret"


def test_sync_kpl_concepts_days_fails_closed_on_empty_trading_day(tmp_path: Path):
    client = TushareClient("dummy-token", transport=_FakeTransport({0: []}))
    with pytest.raises(RuntimeError, match="returned 0 rows"):
        sync_kpl_concepts_days(client, tmp_path, [date(2026, 12, 24)], page_limit=10, sleep_seconds=0.0)


def test_cli_skips_non_trading_day_cleanly(tmp_path: Path, monkeypatch):
    class _ClosedCal:
        def is_trading_day(self, day: date) -> bool:
            return False

    monkeypatch.setattr(kpl_concepts_cli, "load_trading_calendar", lambda cfg: _ClosedCal())
    rc = kpl_concepts_cli.main(
        [
            "--date", "2026-12-26",
            "--out-root", str(tmp_path / "kpl"),
        ]
    )
    assert rc == 0
    assert not (tmp_path / "kpl").exists()


def test_direct_script_exec_from_external_cwd(tmp_path: Path):
    repo_root = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    env["PYTHONPATH"] = str(repo_root / "src")
    proc = subprocess.run(
        [sys.executable, str(repo_root / "scripts" / "sync_kpl_concepts.py"), "--help"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "--out-root" in proc.stdout
