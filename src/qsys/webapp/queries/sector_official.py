"""#881 定版时封存双日诊断与完整输出摘要。只信任经审计的发布制品。

原件清单和独立审核身份在 #881 的对应评论留档。每次纳入日期前，须逐项
回读来源比对、补跑/恢复失效与真实时窗验收原件，独立复审后随 Web 发布。
业务记录只用于重验，不能自行授权。这里不申请仓库锁，也不执行维护诊断。
"""

import hashlib
import json
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, time
from pathlib import Path

from qsys.data.pipeline import sector_epoch as epoch
from qsys.data.pipeline.sync_attempts import _unique
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.contracts.sector import SectorOfficial, SectorResearch
from qsys.webapp.queries.sector_archive import _budget, _digest
from qsys.webapp.queries.sector_candidate import Candidate


@dataclass(frozen=True)
class CloseSeal:
    day: date
    cutoff: datetime  # 上海维护诊断原始 cutoff，无时区
    catalog_record_sha256: str
    report_sha256: str  # _digest(原始诊断 JSON)


@dataclass(frozen=True)
class Publication:
    previous: CloseSeal
    current: CloseSeal
    reviewed_at: datetime
    reviewer: str
    issue_comment: int
    source_commit: str
    manifest_sha256: str
    independent_sha256: str
    recovery_sha256: str
    snapshot_sha256: str


# 按交易日逐项审定。缺少真实双日证据时保留原研究路径，绝不迁移 APPROVED。
PUBLISHED: dict[date, Publication] = {}


def _require(ok):
    if not ok:
        raise ValueError("invalid sector publication")


def _hash(raw):
    return hashlib.sha256(raw).hexdigest()


def _bound(day, service, data, upstream):
    run = json.loads(data, object_pairs_hook=_unique)
    progress = run["steps"][0]["progress"]
    marker = json.dumps(progress["sector_epoch"], sort_keys=True).encode()
    _, actual, _ = epoch._bound_record(epoch._RUNS / service, service, day, marker, upstream)
    _require(actual == data and progress["sector_files"])
    return _hash(marker)


def _inventory(seal, deadline):
    # 仅正式路径导入 Linux 维护模块。重读历史原件，不使用会自然轮换的 current 凭证。
    from qsys.webapp.queries import sector_close as close

    _budget(deadline)
    day = seal.day
    _require(seal.cutoff.tzinfo is None and seal.cutoff.date() == day
             and time(19, 45) <= seal.cutoff.time() < time(19, 55))
    records, identities = close.late._inventory(close.files._LOCK, day)
    catalog = close._catalog(day, seal.catalog_record_sha256, identities)
    path = epoch._RUNS / "catalog-verify" / day.strftime("%Y/%m/%d") / (catalog + ".json")
    raw = epoch._read(path)
    _require(_hash(raw) == seal.catalog_record_sha256 and len(records) == 2)
    latest = records[max(records)]
    sync = _bound(day, "tushare-sync", latest, None)
    marker = _bound(day, "catalog-verify", raw, sync)
    run = json.loads(raw, object_pairs_hook=_unique)
    pair = epoch.EpochPair(sync, marker, _hash(latest), _hash(raw), run["status"])
    attempt, batches = close._attempt(seal.cutoff, pair, records)
    _require(epoch._catalog_status(run, attempt.finished_at, seal.cutoff) == pair.catalog_status)
    close._seen(day, records, deadline)
    _budget(deadline)
    return identities, records, catalog, pair, attempt, batches


@contextmanager
def verified_inputs(warehouse, board: Path, runs: Path, day: date, publication: Publication, deadline):
    from qsys.webapp.queries import sector_close as close

    _require((warehouse.root, board, runs) == (epoch._WAREHOUSE, close._BOARD, epoch._RUNS))
    seals = publication.previous, publication.current
    _require(seals[0].day < seals[1].day == day)
    before = [_inventory(seal, deadline) for seal in seals]
    yield before
    for seal, first in zip(seals, before, strict=True):
        _require(first[:4] == _inventory(seal, deadline)[:4])


def preview(publication: Publication, inputs, rows: list[Candidate], result: SectorResearch) -> str:
    """定版预检与请求共用。返回待独立复核的摘要，不授予展示资格。"""
    from qsys.webapp.queries import sector_close as close

    p = publication
    _require(len(rows) == 2 and rows[1].previous == p.previous.day
             and p.previous.day < p.current.day == result.day == result.review.day
             and result.version == result.review.version and result.review.reviewed_at is None)
    versions = {}
    for seal, source, row in zip((p.previous, p.current), inputs, rows, strict=True):
        _, _, catalog, pair, attempt, batches = source
        _require(row.archive.inputs.snapshot.day == seal.day
                 and row.previous < seal.day and row.archive.reconciled_at <= seal.cutoff)
        report = close._report(seal.cutoff, row, attempt, batches, catalog, pair)
        _require(_digest(report) == seal.report_sha256)
        versions[str(seal.day)] = row.version
    _require(result.version == _digest(versions))
    _require(p.reviewed_at.tzinfo == LOCAL_TZ
             and p.current.cutoff.replace(tzinfo=LOCAL_TZ) <= p.reviewed_at <= result.review.checked_at)
    _require(p.reviewer.strip() and type(p.issue_comment) is int and p.issue_comment > 0
             and re.fullmatch("[0-9a-f]{40}", p.source_commit))
    documents = (p.manifest_sha256, p.independent_sha256, p.recovery_sha256)
    _require(len(set(documents)) == 3 and all(re.fullmatch("[0-9a-f]{64}", value) for value in documents))
    evidence = asdict(p)
    del evidence["snapshot_sha256"]
    evidence["reviewed_at"] = p.reviewed_at.isoformat()
    for key in ("previous", "current"):
        evidence[key]["cutoff"] = evidence[key]["cutoff"].isoformat()
    payload = result.review.model_dump(mode="json", exclude={"checked_at"})
    return _digest(dict(evidence=evidence, review=payload))


def publish(inputs, rows: list[Candidate], result: SectorResearch) -> SectorOfficial:
    publication = PUBLISHED[result.day]
    digest = preview(publication, inputs, rows, result)
    _require(digest == publication.snapshot_sha256)
    return SectorOfficial(day=result.day, version=result.version, review=result.review,
                          published_at=publication.reviewed_at, snapshot_sha256=digest)
