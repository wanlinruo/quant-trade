"""#881 仅为人工复盘提供受限的历史研究快照。"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from threading import Lock
from time import monotonic

import structlog

from qsys.data.board.concept_breadth import Metric, _sample, offline_breadth
from qsys.data.board.concept_drilldown import offline_drilldown
from qsys.data.storage import Warehouse
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.contracts.sector import (
    SectorConcept, SectorMetrics, SectorMissing, SectorPoint, SectorResearch,
    SectorReviewData, SectorStock, SectorSummary, SectorUnavailable, SectorValue,
)
from qsys.webapp.queries.sector_archive import APPROVED, REVIEWED_AT, ArchiveDay, _digest, read_archive

log = structlog.get_logger(__name__)


def _metric(m: Metric):
    if m.value is None:
        return SectorMissing(missing=m.missing or "无可比数据")
    return SectorValue(value=m.value if isinstance(m.value, int) else float(m.value), rank=m.rank)


def _present(days: list[ArchiveDay], checked: datetime) -> SectorResearch:
    current = days[-1]
    inputs = current.inputs
    sessions = [d.inputs.snapshot.day for d in days]
    day = sessions[-1]
    previous = days[-2].inputs if len(days) == 2 else None
    rows = offline_breadth(day, inputs, sessions=sessions, previous=previous).rows
    detail = offline_drilldown(day, inputs, sessions=sessions, codes=[r.code for r in rows])
    prior = {}
    if previous:
        for row in offline_breadth(sessions[0], previous, sessions=sessions).rows:
            prior[row.code] = row.advance_ratio

    concepts = []
    leaders = set()
    for r, group in zip(rows, detail.concepts, strict=True):
        if (r.code, r.valid) != (group.code, group.valid):
            raise ValueError("inconsistent membership")
        leaders.update(group.largest_amount.symbols)
        history = []
        for d, metric in ((sessions[0], prior.get(r.code)), (day, r.advance_ratio)):
            if metric is not None:
                ratio = float(metric.value) if metric.value is not None else None
                history.append(SectorPoint(day=d, ratio=ratio))
        concepts.append(SectorConcept(
            code=r.code, name=current.concepts[r.code], members=r.members, valid=r.valid,
            excluded=r.excluded, missing=r.missing, advancing=r.advancing, comparable=r.comparable,
            metrics=SectorMetrics(up=_metric(r.up), broken=_metric(r.broken), highest=_metric(r.highest),
                                  advance=_metric(r.advance_ratio), change=_metric(r.amount_change)),
            earliest=vars(group.earliest), highest=vars(group.highest),
            largest=vars(group.largest_amount), history=history,
        ))
    opens = dict(inputs.limits.select("symbol", "open_times").iter_rows())
    stocks = [SectorStock(
        symbol=s.symbol, name=current.names.get(s.symbol), concepts=list(s.concepts), kind=s.limit_type,
        firstSeal=s.first_seal.isoformat() if s.first_seal else None, height=s.height,
        opens=opens.get(s.symbol), amount=float(s.amount) if s.amount is not None else None,
    ) for s in detail.stocks if s.limit_type or s.symbol in leaders]
    # 全市场统计使用同口径有效股全集，包括没有概念归属的证券。
    sample = _sample(inputs)
    valid = sample.valid.keys()
    summary = SectorSummary(
        withUp=sum(bool(r.up_symbols) for r in rows) if all(r.valid for r in rows) else None,
        majority=sum(2 * r.advancing > r.valid for r in rows),
        advancing=len(sample.advancing), valid=len(valid),
        ratio=len(sample.advancing) / len(valid) if valid else None,
        up=len(valid & sample.up.keys()), broken=len(valid & sample.broken),
    )
    top = [c for c in concepts if c.metrics.up.rank == 1]
    if not top:
        raise ValueError("no rankable concepts")
    headline = (f"{top[0].name}以 {top[0].metrics.up.value} 家涨停居首" if len(top) == 1 else
                f"{top[0].name}等 {len(top)} 个概念并列第一，各 {top[0].metrics.up.value} 家涨停")
    version = _digest({d.isoformat(): APPROVED[d] for d in sessions})
    return SectorResearch(day=day, version=version, review=SectorReviewData(
        day=day, version=version, headline=headline, concepts=concepts, stocks=stocks,
        summary=summary, reconciled_at=current.reconciled_at, reviewed_at=REVIEWED_AT, checked_at=checked,
        differences=current.differences,
    ))


def _write_window(now: datetime) -> bool:
    # 避开定时写入及随机延迟。Web 不申请 warehouse-write.lock。
    minute = now.hour * 60 + now.minute
    if now.weekday() >= 5:
        return False
    # 08:30 准备，09:15–15:05 持续采集，15:10 压缩。未对账时从 17:30 每十分钟重试。
    if 8 * 60 + 20 <= minute <= 15 * 60 + 20:
        return True
    if 17 * 60 + 29 <= minute <= 23 * 60 + 30 and minute % 10 in (9, 0):
        return True
    return any(abs(minute - (h * 60 + m)) <= 10 for h, m in (
        (15, 40), (17, 0), (19, 0), (19, 40),
    ))


def _collector_busy(board: Path, now: datetime) -> bool:
    # 对账重试按进程相对时间推进。只在当日晚间且循环状态新鲜、已空闲时放行。
    if now.weekday() >= 5 or not 17 * 60 + 30 <= now.hour * 60 + now.minute <= 23 * 60 + 30:
        return False
    path = board.with_name("status.json")
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
        return True
    status = json.loads(path.read_bytes())
    loop = datetime.fromisoformat(status["loop_at"])
    age = (now.replace(tzinfo=None) - loop).total_seconds()
    return (status["day"] != now.date().isoformat() or loop.date() != now.date()
            or not 0 <= age <= 30 or status["error"] is not None or status["phase"] not in ("idle", "closed"))


class SectorQuery:
    def __init__(self, warehouse: Warehouse, board: Path, runs: Path):
        self.warehouse = warehouse
        self.board = board
        self.runs = runs
        self._busy = Lock()

    def review(self, day: date) -> SectorResearch | SectorUnavailable:
        now = datetime.now(LOCAL_TZ)
        if day not in APPROVED or day >= now.date() or now.replace(tzinfo=None) < REVIEWED_AT:
            return SectorUnavailable(reason="所选交易日没有经过核验的历史研究快照")
        if _write_window(now) or not self._busy.acquire(blocking=False):
            return SectorUnavailable(reason="数据更新或核验中，请稍后刷新")
        try:
            deadline = monotonic() + 15
            if _collector_busy(self.board, now):
                return SectorUnavailable(reason="看板对账或状态待确认，请稍后刷新")
            with read_archive(self.warehouse, self.board, self.runs, day, deadline) as days:
                result = _present(days, datetime.now(LOCAL_TZ))
            end = datetime.now(LOCAL_TZ)
            if _write_window(end) or _collector_busy(self.board, end) or monotonic() >= deadline:
                raise TimeoutError
            return result
        except TimeoutError:
            return SectorUnavailable(reason="复核超时或进入数据更新时段，请稍后刷新")
        except Exception as exc:
            log.warning("sector.unavailable", day=day.isoformat(), error_type=type(exc).__name__)
            return SectorUnavailable(reason="历史材料缺失、已变更或暂时无法核验，已停止展示")
        finally:
            self._busy.release()
