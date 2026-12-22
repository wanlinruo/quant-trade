"""#881 从真实双写者回执、Parquet 和看板 SQLite 读取单日收盘证据。"""

import fcntl
import json
import shutil
from datetime import timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from qsys.data.board import late_reconcile as late
from qsys.data.pipeline import sector_epoch as epoch, sector_files as files
from qsys.webapp.queries import sector_close as close
from tests.board.test_reconcile_evidence import RECORDED, change
from tests.data.pipeline import test_sector_files as physical
from tests.data.pipeline.test_sector_files import setup
from tests.data.pipeline.test_sync_attempts import DAY, START, attempt, path
from tests.webapp.test_sector_candidate import material

NOW = START + timedelta(minutes=48)


def heartbeat(when=NOW, **fields):
    status = dict(day=str(DAY), loop_at=when.isoformat(), phase="idle", error=None, recheck="covered")
    close._BOARD.with_name("status.json").write_text(json.dumps({**status, **fields}))


@pytest.fixture
def batch(material, setup, monkeypatch):
    monkeypatch.setattr(close, "_now", lambda: NOW)
    monkeypatch.setattr(close, "_BOARD", material["board_path"].resolve())
    monkeypatch.setattr(epoch, "_RUNS", epoch._RUNS.rename(setup.root / "service-runs"))
    shutil.copytree(material["warehouse"].root, epoch._WAREHOUSE, dirs_exist_ok=True)
    heartbeat()

    # 复用实际收盘业务投影，目录质检模拟追加时保留增量验证的全部原始行。
    table = physical.table

    def append(name, *ids):
        if name == "metric_checks":
            earlier = pq.ParquetFile(setup.file(name)).read()
            return pa.concat_tables([earlier, table(name, ids[-1])])
        return table(name, *ids)

    monkeypatch.setattr(physical, "table", append)
    early = attempt(START - timedelta(hours=2))
    early["steps"][-1]["progress"].pop("sync_consistency")
    early["steps"][8]["rows"] = 0
    evidence = early["steps"][8]["progress"]["limit_list_evidence"]["days"][str(DAY)]
    evidence["error"] = "request_rejected"
    for request in evidence["requests"].values():
        request.update(rows=0, sha256=None, error="empty")
    first = epoch._RUNS / "tushare-sync" / path(early)
    first.parent.mkdir(parents=True)
    first.write_text(json.dumps(early))
    with files._LOCK.open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        last = setup.sync()
        actual = json.loads(last.read_bytes())
        original, = material["records"].values()
        run = json.loads(original)
        run["steps"][0] = actual["steps"][0]
        run["pid"] = actual["pid"]
        last.write_text(json.dumps(run).replace(run["run_id"], actual["run_id"]))
        setup.catalog()
    records, _ = late._inventory(files._LOCK, DAY)
    late._remember(close._BOARD, DAY, records)
    return first, last, material


def test_verified_after_empty_early(batch, monkeypatch, capsys):
    first, last, _ = batch
    before = {p: p.read_bytes() for p in (close._BOARD, first, last)}
    original = close.candidate

    def moving(*args):
        with files._LOCK.open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        heartbeat(NOW + timedelta(seconds=5))
        monkeypatch.setattr(close, "_now", lambda: NOW + timedelta(seconds=5))
        return original(*args)

    monkeypatch.setattr(close, "candidate", moving)
    assert close.main() == 0
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["status"] == "verified" and result["official"] is False
    assert result["sync"] == last.stem and result["catalog_status"] == "warning"
    assert result["batches"] == [[first.stem, "succeeded"], [last.stem, "succeeded"]]
    assert result["reconciled_at"] == RECORDED.isoformat()
    assert (result["up"], result["broken"], result["differences"]) == (1, 1, 1)
    assert result["previous"] == str(DAY - timedelta(days=1)) and len(result["version"]) == 64
    assert before == {p: p.read_bytes() for p in before}


def test_complete_early_still_requires_late(batch):
    first, last, args = batch
    first.write_text(json.dumps(attempt(START - timedelta(hours=2))))
    change(args, "DELETE FROM reconcile_seen")
    late._remember(close._BOARD, DAY, late._inventory(files._LOCK, DAY)[0])
    assert close.diagnose()["sync"] == last.stem
    last.unlink()
    assert close.diagnose()["status"] == "blocked"


@pytest.mark.parametrize("fault", [
    "truncated", "no_receipt", "partial", "rows", "blocking", "cross_day", "observation_failed", "conflict",
    "short_check", "missing_st",
])
def test_bad_early_even_if_board_saw_it(batch, fault):
    first, _, args = batch
    doc = json.loads(first.read_bytes())
    steps = doc["steps"]
    if fault == "truncated":
        doc["steps"] = steps[:1]
    elif fault == "no_receipt":
        steps[8]["progress"].clear()
    elif fault == "partial":
        del steps[8]["progress"]["limit_list_evidence"]["days"][str(DAY)]["requests"]["Z"]
    elif fault == "rows":
        steps[8]["rows"] = 1
    elif fault == "short_check":
        steps[-1]["progress"]["field_results"] = 1
    elif fault == "missing_st":
        steps[4]["rows"] = 0
    elif fault == "cross_day":
        steps[8]["progress"]["limit_list_evidence"]["days"][str(DAY)]["error"] = "cross_day"
    elif fault == "observation_failed":
        steps[8]["progress"]["limit_list_evidence"] = {"version": 1, "error": fault}
    elif fault == "conflict":
        steps[-1]["progress"] = attempt(START - timedelta(hours=2))["steps"][-1]["progress"]
    else:
        steps[-1]["progress"]["blocking_rule_count"] = 1
    first.write_text(json.dumps(doc))
    change(args, "DELETE FROM reconcile_seen")
    late._remember(close._BOARD, DAY, late._inventory(files._LOCK, DAY)[0])
    assert close.diagnose() == dict(status="blocked", official=False, stage="attempts")


@pytest.mark.parametrize("fault", [
    "missing", "late_failed", "early_failed", "wrong_date", "copy", "extra_catalog",
    "flat_catalog", "unseen", "wrong_identity", "empty_digest", "lost", "stale", "future", "busy", "error",
    "outside", "alias", "pending",
])
def test_reject_incomplete(batch, fault, monkeypatch):
    first, last, args = batch
    legacy = epoch._RUNS / DAY.strftime("%Y/%m/%d")
    legacy.mkdir(parents=True)
    catalog, = (epoch._RUNS / "catalog-verify").rglob("*.json")
    if fault == "missing":
        first.unlink()
    elif fault in ("late_failed", "early_failed", "wrong_date"):
        source = last if fault == "late_failed" else first
        doc = json.loads(source.read_bytes())
        if fault == "wrong_date":
            doc["steps"][8]["progress"]["limit_list_evidence"]["days"] = {"2026-12-17": {}}
        else:
            doc.update(status="failed", error="failed")
        source.write_text(json.dumps(doc))
    elif fault == "copy":
        shutil.copy(last, legacy)
    elif fault == "extra_catalog":
        catalog.with_suffix(".tmp").touch()
    elif fault == "flat_catalog":
        shutil.copy(catalog, legacy)
    elif fault == "unseen":
        change(args, "DELETE FROM reconcile_seen")
    elif fault == "wrong_identity":
        change(args, "UPDATE reconcile_seen SET identity='stale'")
    elif fault == "empty_digest":
        change(args, "UPDATE reconcile_seen SET digest=NULL")
    elif fault == "lost":
        change(args, "INSERT INTO reconcile_seen VALUES(?,?,?,?)", (str(DAY), "lost", "id", "hash"))
    elif fault in ("stale", "future"):
        heartbeat(NOW + timedelta(seconds=-31 if fault == "stale" else 1))
    elif fault == "busy":
        heartbeat(recheck="busy")
    elif fault == "error":
        heartbeat(error="bad")
    elif fault == "outside":
        monkeypatch.setattr(close, "_now", lambda: NOW.replace(minute=55))
    elif fault == "alias":
        first.symlink_to(first.rename(first.with_suffix(".bak")))
    else:
        last.with_suffix(".tmp").touch()
    result = close.diagnose()
    assert result["status"] == "blocked" and result["official"] is False and "version" not in result


@pytest.mark.parametrize("fault", ["board", "file", "receipt", "lock", "clock", "budget", "heartbeat"])
def test_reject_changed_during_query(batch, monkeypatch, fault):
    first, _, args = batch
    original = close.candidate
    with files._LOCK.open("rb") as lock:
        def changed(*params):
            result = original(*params)
            if fault == "board":
                change(args, "UPDATE mismatches SET field='changed'")
            elif fault == "file":
                physical.replace(epoch._WAREHOUSE / "bar_daily/year=2026/part.parquet")
            elif fault == "receipt":
                physical.replace(first)
            elif fault == "lock":
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif fault == "clock":
                monkeypatch.setattr(close, "_now", lambda: NOW - timedelta(seconds=1))
                heartbeat(NOW - timedelta(seconds=1))
            elif fault == "budget":
                monkeypatch.setattr(close, "monotonic", lambda: float("inf"))
            else:
                heartbeat(NOW - timedelta(seconds=1))
            return result

        monkeypatch.setattr(close, "candidate", changed)
        assert close.diagnose() == dict(status="blocked", official=False, stage="recheck")


def test_exit_sanitizes_exception(batch, monkeypatch, capsys):
    def fail(*args):
        raise OSError("sensitive detail")

    monkeypatch.setattr(close, "candidate", fail)
    assert close.main() == 1
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == dict(
        status="blocked", official=False, stage="candidate")
