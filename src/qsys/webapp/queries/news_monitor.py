"""只从资讯账本投影运行与告警，采集身份不接触共享运维目录。"""
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sqlite3
from statistics import median

from qsys.data.news.models import FEEDS, SHANGHAI
from qsys.ops.alert_events import AlertEvent, Severity
from qsys.ops.services import ServiceSpec
from qsys.webapp.contracts.news import NewsStats
from .news import _open, _stamp, _STALE

NEWS = ServiceSpec("news", "官方资讯采集", "timer", "Linux", "qsys-news",
                   "每日每小时 09、39 分", tuple(FEEDS), ("news.sqlite3",),
                   "巡检官方订阅并保存元数据版本", cadence="everyday")
_TIMEOUT = timedelta(minutes=20)


def rows(db, start, end):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='polls'").fetchone():
        return []
    def iso(t):
        return t.astimezone(UTC).isoformat(timespec="microseconds")
    result = []
    for row in db.execute("""SELECT started,channel,finished,seen,added,retries,elapsed_ms,error
                             FROM polls WHERE started BETWEEN ? AND ? ORDER BY started,channel
                             LIMIT 20001""", (iso(start), iso(end))):
        if len(result) >= 20000:
            raise ValueError("巡检记录超限")
        raw, channel, finish, seen, added, retries, elapsed, error = row
        at = _stamp(raw)
        done = _stamp(finish) if finish else None
        if channel not in FEEDS or done and done < at:
            raise ValueError("巡检记录异常")
        if done and done > end:
            done = None
        status = ("failed" if error else "succeeded") if done else (
            "interrupted" if end >= at + _TIMEOUT else "running")
        detail = ""
        if done:
            detail = f"{elapsed} ms · 重试 {retries} · " + (
                "失败 " + error if error else f"收到 {seen} · 新增 {added} · 重复 {seen-added}")
        result.append(dict(start=at, channel=channel, done=done, status=status, detail=detail,
                           seen=seen if done else None, added=added if done else None,
                           elapsed=elapsed if done else None, retries=retries if done else None))
    # 每轮在同一把采集锁内预登记，下一轮已启动足以证明旧轮中断。
    next_start = {}
    for row in reversed(result):
        channel = row["channel"]
        if not row["done"] and (channel in next_start or row["status"] == "interrupted"):
            limit = row["start"] + _TIMEOUT
            if channel in next_start:
                # 同一微秒内新轮也可能已完成，按账本精度保持投影事件严格有序。
                limit = min(limit, next_start[channel] - timedelta(microseconds=1))
            row.update(status="interrupted", interrupted_at=limit)
        next_start[channel] = row["start"]
    return result


def statistics(db, end):
    return {k: NewsStats(**{key: v[key] for key in NewsStats.model_fields})
            for k, v in summary(db, end).items() if v["cycles"]}


def report(root: Path):
    end = datetime.now(UTC)
    with _open(root) as db:
        return dict(start=(end - timedelta(days=7)).isoformat(), end=end.isoformat(),
                    sources=summary(db, end))


def summary(db, end):
    start = end - timedelta(days=7)
    records = rows(db, start, end)
    result = {}
    for source in FEEDS:
        group = [r for r in records if r["channel"] == source]
        ok = [r for r in group if r["status"] == "succeeded"]
        total = sum(r["status"] != "running" for r in group)
        elapsed = [r["elapsed"] for r in ok]
        result[source] = dict(
            cycles=len(group), expected_slots=336, completed=total, succeeded=len(ok),
            success_ratio=len(ok)/total if total else None,
            retries=sum(r["retries"] or 0 for r in group),
            added=sum(r["added"] for r in ok), duplicates=sum(r["seen"]-r["added"] for r in ok),
            median_cycle_ms=median(elapsed) if elapsed else None,
            last_success=ok[-1]["done"].isoformat() if ok else None,
            stale=not ok or end - ok[-1]["done"] >= _STALE,
        )
    return result


def local(t):
    return t.astimezone(SHANGHAI).replace(tzinfo=None).isoformat() if t else None


class NewsMonitor:
    def __init__(self, root, since):
        self.root = root
        self.since = since

    def snapshot(self, start, end):
        if not self.since or not self.root:
            return [], []
        try:
            since = datetime.fromisoformat(self.since)
            if since.tzinfo is None:
                raise ValueError("须提供启用时区")
            if since > end:
                return [], []
            with _open(self.root) as db:
                records = rows(db, max(since, start - _STALE), end)
            return self._project(records, start, end, since)
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError, RuntimeError):
            return [], [event("news", end, "巡检记录不可读")]

    def _project(self, records, start, end, since):
        groups = defaultdict(list)
        events = []
        last = {channel: since for channel in FEEDS}
        firing = set()
        for r in records:
            channel, at, done = r["channel"], r["start"], r["done"]
            if at >= start:
                groups[at].append(r)
            observed = done or r.get("interrupted_at") or end
            if start <= last[channel] + _STALE <= observed and channel not in firing:
                events.append(event(channel, last[channel] + _STALE, "超过两小时无成功采集"))
                firing.add(channel)
            if r["status"] == "running":
                continue
            if r["status"] == "succeeded":
                if channel in firing:
                    events.append(event(channel, done, "采集已恢复", resolved=True))
                    firing.remove(channel)
                last[channel] = done
            else:
                events.append(event(channel, observed, r["detail"] or "采集中断"))
                firing.add(channel)
        for channel, at in last.items():
            if end >= at + _STALE and channel not in firing:
                events.append(event(channel, max(start, at + _STALE), "超过两小时无成功采集"))
        for channel in firing:
            if not any(e.subject == channel and e.occurred_at >= start for e in events):
                events.append(event(channel, start, "窗口开始时尚未恢复"))
        runs = []
        for at, group in groups.items():
            statuses = {r["status"] for r in group}
            status = next(s for s in ("failed", "interrupted", "running", "succeeded") if s in statuses)
            finish = max(r["done"] for r in group) if all(r["done"] for r in group) else None
            runs.append(dict(service=NEWS.id, run_id="news-" + at.isoformat(), started_at=local(at),
                             finished_at=local(finish), status=status,
                             note="；".join(r["channel"] + " " + (r["detail"] or r["status"]) for r in group),
                             steps=[dict(name=r["channel"], status=r["status"], detail=r["detail"],
                                         finished_at=local(r["done"])) for r in group]))
        return runs, [e for e in events if start <= e.occurred_at <= end]


def event(channel, at, detail, resolved=False):
    return AlertEvent(event_id=f"news-{channel}-{at.isoformat()}", key="news.poll.failed", source="news",
                      subject=channel, severity=Severity.INFO if resolved else Severity.WARNING,
                      state="resolved" if resolved else "firing", occurred_at=at,
                      title=("官方资讯恢复" if resolved else "官方资讯采集异常") + " · " + channel,
                      detail=detail)
