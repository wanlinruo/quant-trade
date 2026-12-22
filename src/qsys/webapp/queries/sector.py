"""#881 按请求重验盘后研究数据。"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable
from contextlib import closing, nullcontext
from datetime import date, datetime, time, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic

import structlog

from qsys.data.board.concept_breadth import Metric, _sample, offline_breadth, rotation
from qsys.data.board.concept_drilldown import offline_drilldown
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.contracts.sector import (
    SectorConcept, SectorHistory, SectorMetrics, SectorMissing, SectorPoint, SectorResearch,
    SectorReviewData, SectorReviewed, SectorStock, SectorSummary, SectorUnavailable, SectorValue,
)
from qsys.webapp.queries import sector_official, sector_research
from qsys.webapp.queries.sector_archive import (
    APPROVED, REVIEWED_AT, ArchiveDay, HistoryRead, HistoryReadError, _digest, _identity, read_archive,
)
from qsys.webapp.queries.sector_sessions import FIRST_SESSION, _versions_at, read_candidates

log = structlog.get_logger(__name__)


def _metric(m: Metric):
    if m.value is None:
        return SectorMissing(missing=m.missing or "无可比数据")
    return SectorValue(value=m.value if isinstance(m.value, int) else float(m.value), rank=m.rank)


def _present(days: list[ArchiveDay], checked: datetime, *, versions: dict[date, str] | None = None,
             symbol: str | None = None) -> SectorResearch:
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

    sample = _sample(inputs)
    prior_sample = _sample(previous) if previous else None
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
        movement = rotation(sample, prior_sample, r.code)
        concepts.append(SectorConcept(
            rotation=vars(movement) if movement else None,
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
    ) for s in detail.stocks if s.limit_type or s.symbol in leaders or s.symbol == symbol]
    # 全市场统计使用同口径有效股全集，包括没有概念归属的证券。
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
    bindings = APPROVED if versions is None else versions
    version = _digest({d.isoformat(): bindings[d] for d in sessions})
    return SectorResearch(day=day, version=version, review=SectorReviewData(
        day=day, version=version, headline=headline, concepts=concepts, stocks=stocks,
        summary=summary, reconciled_at=current.reconciled_at, reviewed_at=current.reviewed_at if versions is None else None,
        checked_at=checked,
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


def _daytime(now: datetime) -> bool:
    return now.weekday() < 5 and time(8, 20) <= now.time() < time(15, 5)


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


# 生产 Web 使用的受管仓库入口。只对这一对绝对路径接受链接，查询只用实际目标。
_ENTRY = Path("/home/ubuntu/qsys/warehouse")
_TARGET = Path("/data/qsys/warehouse")


def _binding(root: Path):
    if root != _ENTRY:
        return root, _identity(root, directory=True)
    parents = tuple((_identity(p, directory=True)[:2]) for p in (*_ENTRY.parents, *_TARGET.parents))
    info = root.lstat()
    if not stat.S_ISLNK(info.st_mode) or os.readlink(root) != str(_TARGET):
        raise ValueError("unexpected warehouse entry")
    return _TARGET, (parents, info.st_dev, info.st_ino, info.st_ctime_ns,
                     _identity(_TARGET, directory=True))


class SectorQuery:
    def __init__(self, warehouse: Warehouse, board: Path, runs: Path):
        self.warehouse = warehouse
        self.board = board
        self.runs = runs
        self._busy = Lock()

    def _days(self, warehouse: Warehouse, now: datetime) -> list[date]:
        # 直接依据 SSE 日历列出收盘日。采集或对账失败不能使最近一日消失。
        end = now.date() if now.time() >= time(15) and not _daytime(now) else now.date() - timedelta(days=1)
        days = sorted(APPROVED, reverse=True)
        if end < FIRST_SESSION:
            return days
        query = WarehouseQuery(warehouse)
        with closing(query._con):
            calendar = query.trading_calendar(FIRST_SESSION, end)
        rows = calendar.select("dt", "is_open").rows()
        if len(rows) != (end - FIRST_SESSION).days + 1 or any(
                d != FIRST_SESSION + timedelta(days=i) or type(opened) is not bool
                for i, (d, opened) in enumerate(rows)):
            raise ValueError("incomplete trading calendar")
        return [d for d, opened in reversed(rows) if opened] + days

    def review(self, day: date) -> SectorResearch | SectorUnavailable:
        if day not in APPROVED:
            return SectorUnavailable(reason="所选交易日没有经过核验的历史研究快照")
        return self._query(day, history=False)

    def history(self, day: date | None) -> SectorHistory | SectorUnavailable:
        return self._query(day, history=True)

    def history_for_stock(self, day: date, symbol: str, collect: Callable[[SectorResearch], None]) -> SectorHistory | SectorUnavailable:
        # 仅增加本次研究的有效成员，公共榜单及排名、审定版本不变。
        return self._query(day, history=True, symbol=symbol, collect=collect)

    def _query(self, day: date | None, *, history: bool, symbol: str | None = None,
               collect: Callable[[SectorResearch], None] | None = None):
        now = datetime.now(LOCAL_TZ)
        if now.replace(tzinfo=None) < REVIEWED_AT or (day in APPROVED and day >= now.date()):
            return SectorUnavailable(reason="所选交易日没有经过核验的历史研究快照")
        daytime = history and _daytime(now)
        if (_write_window(now) and not daytime) or not self._busy.acquire(blocking=False):
            return SectorUnavailable(reason="数据更新或核验中，请稍后刷新")
        try:
            deadline = monotonic() + 15
            if _collector_busy(self.board, now):
                return SectorUnavailable(reason="看板对账或状态待确认，请稍后刷新")
            binding = _binding(self.warehouse.root)
            warehouse = Warehouse(binding[0])
            live_board = HistoryRead(self.board, now.date(), deadline) if daytime else None
            before = _versions_at(warehouse, self.board, live_board) if history else None
            days = self._days(warehouse, now) if history else [day]
            selected = day or days[0]
            if selected not in days:
                return SectorUnavailable(reason="该日期不在盘后复盘范围内")
            try:
                if selected in APPROVED:
                    with read_archive(warehouse, self.board, self.runs, selected, deadline, live_board=live_board) as records:
                        result = (_present(records, datetime.now(LOCAL_TZ), symbol=symbol) if symbol
                                  else _present(records, datetime.now(LOCAL_TZ)))
                        if collect is not None:
                            collect(result)
                else:
                    # 个股研究的可选股票会改变输出集合，不能作为公共榜单发布。
                    official = symbol is None and selected in sector_official.PUBLISHED
                    guard = sector_official.verified_inputs(
                        warehouse, self.board, self.runs, selected, sector_official.PUBLISHED[selected], deadline,
                    ) if official else nullcontext()
                    independent = not official and symbol is None and selected == sector_research.DAY
                    reader = sector_research.read_reviewed if independent else read_candidates
                    with guard as inputs, reader(
                        warehouse, self.board, self.runs, selected, deadline, live_board=live_board,
                    ) as rows:
                        versions = {row.archive.inputs.snapshot.day: row.version for row in rows}
                        result = _present([row.archive for row in rows], datetime.now(LOCAL_TZ),
                                          versions=versions, symbol=symbol)
                        if official:
                            result = sector_official.publish(inputs, rows, result)
                        elif independent:
                            review = result.review.model_copy(update={"reviewed_at": sector_research.REVIEWED})
                            result = SectorReviewed(day=selected, version=result.version, review=review,
                                                    excluded_symbol=sector_research.EXCLUDED)
                        if collect is not None:
                            collect(result)
            except (TimeoutError, HistoryReadError):
                raise
            except Exception as exc:
                if not history:
                    raise
                log.warning("sector.session_unavailable", day=selected.isoformat(), error_type=type(exc).__name__)
                result = SectorUnavailable(reason=f"{selected} 盘前成分、收盘同步或对账未通过复核，暂无榜单")
                if live_board:
                    live_board.verify()
            if (binding != _binding(self.warehouse.root)
                    or (history and before != _versions_at(warehouse, self.board, live_board))):
                raise ValueError("history changed")
            end = datetime.now(LOCAL_TZ)
            if (end.date() != now.date() or daytime != (history and _daytime(end))
                    or (_write_window(end) and not daytime) or _collector_busy(self.board, end)
                    or monotonic() >= deadline):
                raise TimeoutError
            if history:
                return SectorHistory(requested=day.isoformat() if day else "latest", days=days,
                                     selected_day=selected, result=result)
            return result
        except TimeoutError:
            return SectorUnavailable(reason="复核超时或进入数据更新时段，请稍后刷新")
        except Exception as exc:
            log.warning("sector.unavailable", error_type=type(exc).__name__)
            return SectorUnavailable(reason="历史材料缺失、已变更或暂时无法核验，已停止展示")
        finally:
            self._busy.release()
