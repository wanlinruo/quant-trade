"""#971 原模拟早盘旁录的离线核验。只解释历史，不签发终筛或账户回执。

调用方预先固定独占离线副本的规范路径、四份原件的字节摘要及独立市场基准。
基准只能说明事后覆盖。逐股 received_at 即使存在也只是网关元数据。
当前没有获批的逐点新鲜度规则，任何结果都不能证明当时可用。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path

from qsys.data.pipeline.auction_native import B_SHARE, MARKETS, SYMBOL
from qsys.ops.trading_chain import _KPL_STRATEGY_ID, _KPL_VERSION_ID
from qsys.paper.kpl_decision import ACCOUNT_DIGEST, POINTS

from .decision_replay import replay_record, require
from .io_guard import BJ_TZ, compute_payload_sha256, verify_chain_entries
from .rules import is_valid_limit_price


@dataclass(frozen=True)
class Reference:
    """独立冻结的非 B 股限价清单和全日停牌证券。"""
    session: date
    universe: frozenset[str]
    halted: frozenset[str]


@dataclass(frozen=True)
class Archive:
    root: Path
    session: date
    chain_sha256: str
    snapshot_sha256: str
    decision_sha256: str
    intraday_sha256: str
    reference: Reference | None


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_mode, st.st_uid, st.st_gid,
            st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _read(archive):
    root, day = archive.root, archive.session
    require(type(day) is date and root.is_absolute() and root != Path("/")
            and root.resolve(strict=True) == root, "离线目录或交易日不规范")
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        def directory(parent, name):
            fd = os.open(name, flags, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        base = directory(None, "/")
        for part in root.parts[1:]:
            base = directory(base, part)
        snaps, live = directory(base, "snapshots"), directory(base, "live")

        def state():
            try:
                os.stat(f".decision-{day:%Y%m%d}.pending", dir_fd=live, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise ValueError("决策同步未确认")
            dirs = [os.fstat(fd) for fd in (base, snaps, live)]
            require(all(not st.st_mode & 0o022 for st in dirs), "离线目录可被其他用户修改")
            return list(map(_identity, dirs))

        ids = state()
        blobs = []
        for parent, name, digest in (
            (base, "premarket_chain.jsonl", archive.chain_sha256),
            (snaps, f"premarket_{day:%Y%m%d}.json", archive.snapshot_sha256),
            (live, f"decision_{day:%Y%m%d}.json", archive.decision_sha256),
            (live, f"intraday_{day:%Y%m%d}.json", archive.intraday_sha256),
        ):
            st = os.stat(name, dir_fd=parent, follow_symlinks=False)
            require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= 16 * 1024**2
                    and not st.st_mode & (0o077 if name.startswith("decision_") else 0o022),
                    "原件类型、大小、链接数或权限错误")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                require(_identity(os.fstat(fd)) == _identity(st), "打开时原件变化")
                raw = stream.read(st.st_size + 1)
                require(_identity(os.fstat(fd)) == _identity(st) and len(raw) == st.st_size
                        and hashlib.sha256(raw).hexdigest() == digest, "原件变化或外部摘要不符")
            ids.append(_identity(st))
            blobs.append(raw)
        require(state() == ids[:3], "读取时目录变化")
        return ids, blobs


def _pairs(rows):
    result = dict(rows)
    require(len(result) == len(rows), "JSON 键重复")
    return result


def _object(raw):
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs)
    require(isinstance(obj, dict), "原件应为对象")
    json.dumps(obj, allow_nan=False)
    return obj


def _clock(value):
    stamp = datetime.fromisoformat(value)
    return stamp.astimezone(BJ_TZ) if stamp.tzinfo else stamp.replace(tzinfo=BJ_TZ)


def _coverage(ref, day, pool, symbols):
    if ref is None:
        return {"status": "missing_reference"}
    expected, halted = ref.universe, ref.halted
    require(ref.session == day and type(expected) is type(halted) is frozenset
            and halted <= expected and all(SYMBOL.fullmatch(s) and not B_SHARE.fullmatch(s) for s in expected)
            and all(any(s.endswith("." + m) for s in expected) for m in MARKETS), "独立市场基准不符")
    active = expected - halted
    return dict(status="retrospective", expected=len(expected), halted=sorted(halted),
                missing=sorted(active - symbols), extra=sorted(symbols - expected),
                pool_outside=sorted(pool - expected), pool_halted=sorted(pool & halted))


def _quote_times(rows, start, end, point, published):
    # 记录源时刻和传输时刻，不把无更新的报价直接定性为过时。
    result = {}
    floor = time(9, 25) if point == POINTS[-1] else time(9, 20)
    for symbol, quote in rows:
        source = _clock(quote["at"])
        received = _clock(quote["received_at"]) if quote.get("received_at") is not None else None
        flags = []
        if source.date() != end.date():
            flags.append("other_day")
        if source < datetime.combine(end.date(), floor, BJ_TZ):
            flags.append("before_interval")
        if source > end:
            flags.append("future_source")
        # publish_latest_quotes(now=wall) 取的是拉取前的循环时钟，不是写入完成时间。
        if published and source > published:
            flags.append("source_after_frame_mark")
        if received is None:
            flags.append("missing_gateway_time")
        else:
            if source > received:
                flags.append("source_after_gateway")
            if published and received > published:
                flags.append("gateway_after_frame_mark")
            if received.date() != end.date() or received > end or (not published and received < start):
                flags.append("gateway_outside_window")
        if point != POINTS[-1] and quote["bid1"] <= 0:
            flags.append("missing_bid")
        if point == POINTS[-1] and quote["open"] <= 0:
            flags.append("missing_open")
        if point == POINTS[-1] and min(quote["price"], quote["volume"], quote["amount"]) <= 0:
            flags.append("nonpositive")
        result[symbol] = dict(source=source.isoformat(), gateway=received.isoformat() if received else None,
                              age_seconds=(end - source).total_seconds(), flags=flags)
    return result


def _requests(day, snapshot, data, reference):
    pool = snapshot["pools"]["expanded"]
    want = set(pool)
    require(type(pool) is list and len(pool) == len(want) > 0
            and all(SYMBOL.fullmatch(s) for s in pool), "扩大池为空或证券错误")
    previous = _clock(snapshot["frozen_at"])
    requests = []
    theme_symbols = set()
    previous_close = snapshot["prev_close"]
    pool_close = None
    theme_close = {}
    for point, event in zip(POINTS, data["events"], strict=True):
        moment = datetime.combine(day, point, BJ_TZ)
        for call in event["calls"]:
            start, end = _clock(call["started"]), _clock(call["returned"])
            require(start.date() == end.date() == day and max(previous, moment) <= start <= end,
                    "请求跨日、提前或时序冲突")
            previous = end
            kind, rows = call["kind"], call["data"]
            item = dict(point=str(point), kind=kind, start=start.isoformat(), end=end.isoformat())
            item["past_next_point"] = any(moment < datetime.combine(day, t, BJ_TZ) <= end for t in POINTS)
            requests.append(item)
            if kind == "limits":
                limits = dict(rows)
                requested = set(call["symbols"])
                require(limits.keys() <= requested and all(
                    v is None or (type(v) in (int, float) and math.isfinite(v)) for v in limits.values()
                ), "限价响应异常")
                item["missing"] = sorted(requested - limits.keys())
                # 同一证券的池内和主题前收可能不同。只用终筛首次池响应，不借早盘或回退请求补缺。
                def fallback(symbol):
                    price = limits.get(symbol)
                    closes = []
                    if symbol in want:
                        closes.append(previous_close.get(symbol, pool_close.get(symbol)))
                    if symbol in theme_close and not data["decision"]["degraded"]:
                        closes.append(previous_close.get(symbol) or theme_close[symbol])
                    return not is_valid_limit_price(price) or any(
                        not close or close <= 0 or round(price / close - 1, 2) < .04 for close in closes
                    )

                item["default_limit_risk"] = sorted(s for s in requested if fallback(s))
                continue
            published = None
            if kind == "themes":
                item["failed"] = call["failed"]
                if rows is None:
                    item["missing_frame"] = True
                    continue
                published = _clock(rows["published_at"])
                item.update(frame_mark=published.isoformat(), frame_age_seconds=(end - published).total_seconds(),
                            outside_window=not datetime.combine(day, time(9, 25), BJ_TZ) <= published <= end)
                rows = rows["quotes"]
                theme_symbols = {s for s, _ in rows}
            else:
                require(kind == "pool" and call["symbols"] == pool, "扩大池请求不符")
                symbols = {s for s, _ in rows}
                item.update(missing=sorted(want - symbols), extra=sorted(symbols - want))
            for s, q in rows:
                require(SYMBOL.fullmatch(s) and type(q["volume"]) is int and
                        all(type(q[k]) in (int, float) and math.isfinite(q[k])
                            for k in ("price", "open", "prev_close", "amount", "bid1")), "行情字段类型错误")
            if kind == "themes":
                theme_close = {s: q["prev_close"] for s, q in rows}
            elif point == POINTS[-1] and pool_close is None:
                pool_close = {s: q["prev_close"] for s, q in rows}
            item["quotes"] = _quote_times(rows, start, end, point, published)
    updated = _clock(data["decision"]["updated_at"])
    require(updated.date() == day and updated >= previous.replace(microsecond=0), "决策时间错误")
    return requests, _coverage(reference, day, want, theme_symbols)


def audit_history(archive: Archive) -> dict:
    """固定身份和原件错误时拒绝报告。行情缺口与原策略结果并列，始终不具备新版资格。"""
    try:
        ids, (chain, snap, raw, live) = _read(archive)
        day = archive.session
        entries = [_object(line) for line in chain.splitlines()]
        ok, reason, entry = verify_chain_entries(entries, day)
        require(ok and entry, reason)
        sessions = [e["session"] for e in entries]
        require(sessions == sorted(date.fromisoformat(s).isoformat() for s in sessions), "盘前链日期异常")
        snapshot, doc, reported = map(_object, (snap, raw, live))
        require(snapshot["session"] == str(day) and snapshot["frozen_at"] == entry["frozen_at"]
                and compute_payload_sha256(snapshot) == entry["snapshot_sha256"], "冻结快照不符")
        data = doc["payload"]
        require(type(data["schema"]) is int and data["decision"]["book"] == "expanded"
                and compute_payload_sha256(data["decision"]) == compute_payload_sha256(reported),
                "决策副本或类型不符")
        result = replay_record(day, (ACCOUNT_DIGEST, _KPL_STRATEGY_ID, _KPL_VERSION_ID),
                               entry, snapshot, doc, reported)
        requests, coverage = _requests(day, snapshot, data, archive.reference)
        sentiment = snapshot["sentiment"]
        require(type(sentiment["max_slots"]) is int and sentiment["max_slots"] >= 0, "槽位不符")
        pool = snapshot["pools"]["expanded"]
        missing_previous = sorted(s for s in pool if any(
            snapshot[key].get(s, 0) <= 0 for key in ("prev_close", "prev_amount")
        ))
        gated = sentiment["regime"] == "frozen" or sentiment["max_slots"] <= 0
        outcome = "gated" if gated else ("selected" if result["selected"] else "empty")
        require(_read(archive)[0] == ids, "核验期间原件或目录变化")
        return dict(session=str(day), historical_outcome=outcome, historical_selected=result["selected"],
                    frozen_at=entry["frozen_at"], updated_at=reported["updated_at"], missing_previous=missing_previous,
                    historical_waitlist=[row["symbol"] for row in reported["waitlist"]],
                    degraded=result["degraded"], carried_or_missing_0924=result["carried_or_missing_0924"],
                    coverage=coverage, requests=requests, freshness="unproven", official=False)
    except (OSError, TypeError, AttributeError, KeyError, ArithmeticError, IndexError, RecursionError) as exc:
        raise ValueError("原模拟证据不可读或结构异常") from exc
