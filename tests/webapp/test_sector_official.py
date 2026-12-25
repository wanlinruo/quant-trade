"""正式路径的原始证据和 HTTP 边界。合成审定数据仅在单个测试内有效。"""

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace

import polars as pl
import pytest

from qsys.data.pipeline import sector_epoch as epoch
from qsys.webapp.queries import sector, sector_close as close, sector_official as official
from qsys.webapp.queries.sector_archive import ArchiveDay, _digest
from qsys.webapp.queries.sector_candidate import Candidate
from tests.board.test_concept_breadth import sample
from tests.board.test_reconcile_evidence import DAY, change
from tests.webapp.test_sector import NOW, client
from tests.webapp.test_sector_close import NOW as CUTOFF, batch, material, setup  # noqa: F401
from tests.webapp.test_sector_sessions import session  # noqa: F401


def test_recheck_uses_actual_close_and_board(batch):
    _, _, args = batch
    report = close.diagnose()
    seal = official.CloseSeal(DAY, CUTOFF, report["catalog_record_sha256"], _digest(report))
    _, _, catalog, pair, attempt, batches = official._inventory(seal, monotonic() + 15)
    assert catalog == report["catalog"] and pair.sync_record_sha256 == report["sync_record_sha256"]
    assert attempt.run_id == report["sync"] and len(batches) == 2
    change(args, "DELETE FROM reconcile_seen")
    with pytest.raises(ValueError, match="board inventory"):
        official._inventory(seal, monotonic() + 15)


@pytest.mark.parametrize("fault", ["catalog", "extra", "late", "timeout"])
def test_reject_changed_receipts(batch, fault):
    _, last, _ = batch
    report = close.diagnose()
    seal = official.CloseSeal(DAY, CUTOFF, report["catalog_record_sha256"], _digest(report))
    if fault == "catalog":
        path = epoch._RUNS / "catalog-verify" / DAY.strftime("%Y/%m/%d") / (report["catalog"] + ".json")
        path.write_bytes(path.read_bytes() + b" ")
    if fault == "extra":
        last.with_name("extra.json").write_bytes(last.read_bytes())
    if fault == "late":
        seal = replace(seal, cutoff=CUTOFF.replace(minute=55))
    with pytest.raises(TimeoutError if fault == "timeout" else ValueError):
        official._inventory(seal, monotonic() + (-1 if fault == "timeout" else 15))


@pytest.fixture
def published(session, monkeypatch):
    warehouse, board, runs, _ = session
    previous = DAY - timedelta(days=1)
    seals, rows, sources = [], [], {}
    for day in (previous, DAY):
        cutoff = datetime.combine(day, CUTOFF.time())
        x = sample(day)
        inputs = replace(x, limits=x.limits.with_columns(pl.lit(0).alias("open_times")))
        archive = ArchiveDay(inputs, {}, {k: k for k in x.snapshot.members},
                             cutoff - timedelta(minutes=30), 1)
        row = Candidate(archive, day - timedelta(days=1), _digest({"session": day}))
        rows.append(row)
        pair = epoch.EpochPair("a"*64, "b"*64, "c"*64, "d"*64, "warning")
        counts = SimpleNamespace(rows=1)
        attempt = SimpleNamespace(run_id="late", up=counts, broken=counts)
        sources[day] = ({day: "identity"}, {}, "catalog", pair, attempt, [("early", "succeeded"), ("late", "succeeded")])
        report = close._report(cutoff, row, attempt, sources[day][-1], "catalog", pair)
        seals.append(official.CloseSeal(day, cutoff, pair.catalog_record_sha256, _digest(report)))

    p = official.Publication(*seals, NOW - timedelta(hours=1), "test-review", 1, "f"*40,
                             "1"*64, "2"*64, "3"*64, "")
    result = sector._present([r.archive for r in rows], NOW, versions={r.archive.inputs.snapshot.day: r.version for r in rows})
    digest = official.preview(p, list(sources.values()), rows, result)
    monkeypatch.setitem(official.PUBLISHED, DAY, replace(p, snapshot_sha256=digest))
    monkeypatch.setattr(epoch, "_WAREHOUSE", warehouse.root)
    monkeypatch.setattr(epoch, "_RUNS", runs)
    monkeypatch.setattr(close, "_BOARD", board)
    monkeypatch.setattr(official, "_inventory", lambda seal, deadline: sources[seal.day])
    monkeypatch.setattr(sector, "datetime", type("Clock", (datetime,), {"now": lambda tz: NOW}))
    monkeypatch.setattr(sector.SectorQuery, "_days", lambda *args: [DAY, previous])

    @contextmanager
    def read(*args, **kwargs):
        yield rows

    monkeypatch.setattr(sector, "read_candidates", read)
    return sector.SectorQuery(warehouse, board, runs), rows, sources


def fetch(query):
    response = client(query).get("/api/app/sector?view=review&day=latest")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    return response.json()["result"]


def test_only_public_history_is_official(published):
    query, rows, _ = published
    result = fetch(query)
    assert result["scope"] == "official" and result["day"] == str(DAY)
    assert result["snapshot_sha256"] == official.PUBLISHED[DAY].snapshot_sha256
    assert result["version"] == result["review"]["version"]
    assert result["review"]["concepts"] and len(rows) == 2
    assert query.history_for_stock(DAY, "000001.SZ", lambda row: None).result.scope == "research"


@pytest.mark.parametrize("fault", [
    "one", "reversed", "gap", "prior_version", "changed_rank", "wrong_report", "changed_receipt",
    "future", "missing_audit", "replaced_audit", "missing_recovery", "wrong_root", "wrong_snapshot",
])
def test_published_never_falls_back_to_research(published, fault, monkeypatch):
    query, rows, sources = published
    p = official.PUBLISHED[DAY]
    if fault == "one":
        rows.pop(0)
    elif fault == "reversed":
        rows.reverse()
    elif fault == "gap":
        rows[1] = replace(rows[1], previous=DAY - timedelta(days=4))
    elif fault == "prior_version":
        rows[0] = replace(rows[0], version="0"*64)
    elif fault == "changed_rank":
        rows[1].archive.concepts[next(iter(rows[1].archive.concepts))] = "另一个名称"
    elif fault == "wrong_report":
        p = replace(p, previous=replace(p.previous, report_sha256="0"*64))
    elif fault == "changed_receipt":
        original = sector._present

        def changed(*args, **kwargs):
            sources[DAY] = ({"new": 1}, *sources[DAY][1:])
            return original(*args, **kwargs)

        monkeypatch.setattr(sector, "_present", changed)
    elif fault == "future":
        p = replace(p, reviewed_at=NOW + timedelta(minutes=1))
    elif fault == "missing_audit":
        p = replace(p, reviewer="")
    elif fault == "replaced_audit":
        p = replace(p, independent_sha256="5"*64)
    elif fault == "missing_recovery":
        p = replace(p, recovery_sha256="")
    elif fault == "wrong_root":
        query.runs = query.runs.parent
    else:
        p = replace(p, snapshot_sha256="0"*64)
    monkeypatch.setitem(official.PUBLISHED, DAY, p)
    result = fetch(query)
    assert result["scope"] == "unavailable" and "review" not in result


def test_published_entries_satisfy_static_invariants():
    from datetime import date, time
    import re
    from qsys.webapp.contracts.base import LOCAL_TZ
    from qsys.webapp.queries import sector_research
    from qsys.webapp.queries.sector_archive import APPROVED

    assert set(official.PUBLISHED) == {date(2026, 12, 24), date(2026, 12, 25)}
    assert not (set(official.PUBLISHED) & set(APPROVED))
    assert sector_research.DAY not in official.PUBLISHED
    snapshots = set()
    for day, pub in official.PUBLISHED.items():
        assert pub.previous.day < pub.current.day == day
        for seal in (pub.previous, pub.current):
            assert seal.cutoff.tzinfo is None and seal.cutoff.date() == seal.day
            assert time(19, 45) <= seal.cutoff.time() < time(19, 55)
            assert re.fullmatch("[0-9a-f]{64}", seal.catalog_record_sha256)
            assert re.fullmatch("[0-9a-f]{64}", seal.report_sha256)
        assert pub.reviewed_at.tzinfo == LOCAL_TZ
        assert pub.current.cutoff.replace(tzinfo=LOCAL_TZ) <= pub.reviewed_at
        assert pub.reviewer.strip() and type(pub.issue_comment) is int and pub.issue_comment > 0
        assert re.fullmatch("[0-9a-f]{40}", pub.source_commit)
        docs = (pub.manifest_sha256, pub.independent_sha256, pub.recovery_sha256)
        assert len(set(docs)) == 3 and all(re.fullmatch("[0-9a-f]{64}", d) for d in docs)
        assert re.fullmatch("[0-9a-f]{64}", pub.snapshot_sha256)
        snapshots.add(pub.snapshot_sha256)
    assert len(snapshots) == len(official.PUBLISHED)
    assert official.PUBLISHED[date(2026, 12, 24)].previous.day == date(2026, 12, 23)
    assert official.PUBLISHED[date(2026, 12, 24)].current == official.PUBLISHED[date(2026, 12, 25)].previous
