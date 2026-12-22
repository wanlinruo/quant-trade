"""#881 独立审定日只展示研究结果，保留原始冲突及正式门禁。"""

import hashlib
import json
from contextlib import closing, nullcontext
from datetime import timedelta
from time import monotonic

import polars as pl
import pytest

from qsys.data.pipeline import limit_list_evidence as limits
from qsys.data.query import WarehouseQuery
from qsys.webapp.queries import sector, sector_official, sector_research as research
from qsys.webapp.queries.sector_archive import _board_rows, _digest
from tests.board.test_close_readback import read, write
from tests.board.test_reconcile_evidence import DAY, LIST, RECORDED, U, Z, change, write as write_limits
from tests.webapp.test_sector_close import NOW, batch, material, setup  # noqa: F401
from tests.webapp.test_sector_official import fetch, published, session  # noqa: F401


@pytest.fixture
def sample(material, monkeypatch):
    wh = material["warehouse"]
    monkeypatch.setattr(research, "DAY", DAY)
    monkeypatch.setattr(research, "PREVIOUS", DAY - timedelta(days=1))
    write_limits(wh, [*LIST, (research.EXCLUDED, "U", 2, 0, "0")])
    write(wh, "suspend_daily", [dict(symbol=research.EXCLUDED, dt=DAY, suspend_type="S")])
    write(wh, "daily_flags", [dict(row, is_limit_up=row["symbol"] == U)
                              for row in read(wh, "daily_flags")])
    query = WarehouseQuery(wh)
    with closing(query._con):
        groups = limits.read_limit_rows(DAY, query)
    run = json.loads(next(iter(material["records"].values())))
    receipt = run["steps"][8]["progress"]["limit_list_evidence"]["days"][str(DAY)]
    receipt["requests"]["U"].update(rows=2, sha256=limits._digest(groups["U"]))
    monkeypatch.setattr(research, "_quality", lambda q: {})
    return wh, run, material


def review(sample):
    wh, run, args = sample
    board = _board_rows(args["board_path"], (DAY,), monotonic()+10)[DAY]
    query = WarehouseQuery(wh)
    with closing(query._con):
        return research._review(query, board, run, NOW)


def test_projection_keeps_original_and_requires_exact_material(sample, monkeypatch):
    wh, _, _ = sample
    originals = read(wh, "limit_list_daily")
    with pytest.raises(ValueError, match="unverified research material"):
        review(sample)
    proof = []
    monkeypatch.setattr(research, "_digest", lambda data: proof.append(_digest(data)) or proof[-1])
    monkeypatch.setattr(research, "_MATERIAL", "")
    with pytest.raises(ValueError):
        review(sample)
    monkeypatch.setattr(research, "_MATERIAL", proof[0])
    row = review(sample)
    result = sector._present([row.archive], research.REVIEWED, versions={DAY: row.version})
    assert (result.review.summary.up, result.review.summary.broken) == (1, 1)
    assert {s.symbol for s in result.review.stocks} == {U, Z}
    assert len(originals) == 3 and originals == read(wh, "limit_list_daily")
    original_names = research._names

    def changed_period(*args):
        names, intervals = original_names(*args)
        intervals[0] = (*intervals[0][:3], DAY + timedelta(days=1))
        return names, intervals

    with monkeypatch.context() as patch:
        patch.setattr(research, "_names", changed_period)
        with pytest.raises(ValueError):
            review(sample)
    write(wh, "daily_flags", [dict(x, is_limit_up=True) for x in read(wh, "daily_flags")])
    with pytest.raises(ValueError):
        review(sample)


@pytest.mark.parametrize("fault", ["same_second", "extra_missing", "seen", "error", "stale", "resume",
                                   "timing", "bar", "digest", "different_up"])
def test_reject_before_digest(sample, fault, monkeypatch):
    wh, run, args = sample
    monkeypatch.setattr(research, "_digest", lambda _: pytest.fail("未拦截冲突"))
    if fault == "same_second":
        run["finished_at"] = RECORDED.isoformat(timespec="seconds")
    elif fault == "extra_missing":
        change(args, "DELETE FROM board WHERE symbol=?", (Z,))
    elif fault == "seen":
        change(args, "UPDATE board SET symbol=? WHERE symbol=?", (research.EXCLUDED, "600003.SH"))
    elif fault == "error":
        change(args, "UPDATE day_meta SET compact_error='failed'")
    elif fault == "stale":
        change(args, "DELETE FROM mismatches")
    elif fault in ("resume", "timing"):
        write(wh, "suspend_daily", [dict(symbol=research.EXCLUDED, dt=DAY, suspend_type="S"),
                                    dict(symbol=research.EXCLUDED, dt=DAY,
                                         suspend_type="R" if fault == "resume" else "S", suspend_timing="09:30")])
    elif fault == "bar":
        write(wh, "bar_daily", read(wh, "bar_daily") + [dict(symbol=research.EXCLUDED, dt=DAY)])
    elif fault == "digest":
        run["steps"][8]["progress"]["limit_list_evidence"]["days"][str(DAY)]["requests"]["Z"]["sha256"] = ""
    else:
        write(wh, "daily_flags", [dict(x, is_limit_up=False) for x in read(wh, "daily_flags")])
    with pytest.raises(ValueError):
        review(sample)


def test_sources_require_originals_and_complete_inventory(batch, monkeypatch):
    early, late, args = batch
    root = research.epoch._RUNS
    folder = root / "catalog-verify" / DAY.strftime("%Y/%m/%d")
    monkeypatch.setattr(research, "DAY", DAY)
    monkeypatch.setattr(research, "_SYNCS", {p.relative_to(root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                             for p in (early, late)})
    monkeypatch.setattr(research, "_CATALOG", {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                                               for p in folder.iterdir()})
    partition = research.epoch._WAREHOUSE / "suspend_daily" / "year=2024"
    partition.mkdir(parents=True, exist_ok=True)
    shared = partition / "part.parquet"
    shared.write_bytes(b"historical")
    (partition / "archive").hardlink_to(shared)
    deadline = monotonic()+10
    assert research._sources(root, NOW, deadline)[1]["run_id"] == late.stem
    shared.unlink()
    shared.symlink_to(partition / "archive")
    with pytest.raises(ValueError, match="invalid archive path"):
        research._sources(root, NOW, deadline)
    shared.unlink()
    shared.hardlink_to(partition / "archive")
    extra = folder / "extra.json"
    extra.write_text("{}")
    with pytest.raises(ValueError):
        research._sources(root, NOW, deadline)
    extra.unlink()
    change(args, "DELETE FROM reconcile_seen")
    with pytest.raises(ValueError, match="board inventory"):
        research._sources(root, NOW, deadline)


def test_http_research_cannot_replace_official_or_stock_or_tolerate_changes(published, monkeypatch):
    query, rows, _ = published
    monkeypatch.setattr(research, "DAY", DAY)
    monkeypatch.setattr(research, "PREVIOUS", DAY - timedelta(days=1))
    monkeypatch.setattr(research, "REVIEWED", NOW.replace(tzinfo=research.LOCAL_TZ))
    monkeypatch.setattr(research, "_PREVIOUS_VERSION", rows[0].version)
    monkeypatch.setattr(research, "read_candidates", lambda *a, **kw: nullcontext(rows[:1]))
    monkeypatch.setattr(research, "_review", lambda *a: rows[-1])
    monkeypatch.setattr(research, "_sources", lambda *a: ({}, {}))
    assert fetch(query)["scope"] == "official"
    monkeypatch.setattr(sector_official, "_inventory", lambda *a: None)
    assert fetch(query)["scope"] == "unavailable"
    monkeypatch.delitem(sector_official.PUBLISHED, DAY)
    result = fetch(query)
    assert (result["scope"], result["schema_version"], result["basis"]) == ("research", 2, "suspension_review")
    assert result["excluded_symbol"] == "603360.SH" and result["review"]["reviewed_at"]
    assert query.history_for_stock(DAY, U, lambda _: None).result.schema_version == 1
    changed = iter([({}, {}), ({"moved": True}, {})])
    monkeypatch.setattr(research, "_sources", lambda *a: next(changed))
    assert fetch(query)["scope"] == "unavailable"
    monkeypatch.setattr(research, "_sources", lambda *a: ({}, {}))
    monkeypatch.setattr(research, "_PREVIOUS_VERSION", "0"*64)
    assert fetch(query)["scope"] == "unavailable"


def test_original_and_recheck_are_both_required():
    class Checks:
        changed = False

        def metric_checks(self, run_id):
            first = run_id == research._ORIGINAL
            ids = ["daily_flags.is_limit_up", "daily_flags.is_first_board", "other"]
            rows = [("A3.limit_list_vs_selfcalc", key, not first, int(first), "blocking" if i < 2 else "warning")
                    for i, key in enumerate(ids)]
            rows.extend(("other", str(i), True, 0, "warning") for i in range(586 if first else 682))
            if self.changed and not first:
                rows[-1] = ("other", "last", False, 1, "blocking")
            return pl.DataFrame(rows, schema=["check_id", "metric_id", "passed", "violations", "severity"],
                                orient="row")

    query = Checks()
    checks = research._quality(query)
    assert len(checks[research._ORIGINAL]) == 589 and len(checks[research._RECHECK]) == 685
    query.changed = True
    with pytest.raises(ValueError):
        research._quality(query)
