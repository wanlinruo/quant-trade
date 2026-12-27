"""Windows 独立只读竞价采集。保留原生回调及接收时间，产物待核验，不写交易仓库。"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import queue
import uuid
import re
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

CST = timezone(timedelta(hours=8))
MARKETS = ("SH", "SZ", "BJ")
STOCK = re.compile(r"(?:6[08][0-9]{4}\.SH|[03]0[0-9]{4}\.SZ|92[0-9]{4}\.BJ)")
BOOK = ("bidPrice", "askPrice", "bidVol", "askVol")
MIN_FREE = 20 * 1024**3


def space(root):
    if shutil.disk_usage(root).free < MIN_FREE:
        raise OSError("low disk")


def seal(path, payload):
    """同卷独占创建。目录已按日期独占，硬链接发布拒绝覆盖。"""
    space(path.parent)
    tmp = path.with_suffix(path.suffix + ".partial")
    with tmp.open("xb") as stream:
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.link(tmp, path)
    tmp.unlink()
    return {"file": path.name, "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}


def write_json(path, value):
    return seal(path, json.dumps(value, sort_keys=True, allow_nan=False).encode())


def coverage(expected, seen):
    result = {}
    for market in MARKETS:
        target = {s for s in expected if s.endswith("." + market)}
        got = {s for s in seen if s.endswith("." + market)}
        result[market] = dict(expected=len(target), received=len(got), matched=len(got & target),
                              missing=sorted(target - got), extra=sorted(got - target))
    return result


class Archive:
    def __init__(self, folder, day, expected, probe):
        self.folder = folder
        self.start = int(day.replace(hour=9, minute=15, second=0, microsecond=0).timestamp()) * 1000
        self.expected = expected
        self.probe = probe
        self.latest = {}
        self.rows = []
        self.parts = []
        self.stats = dict(stale=0, future=0, disorder=0, incomplete=0, rows=0)
        self.bucket = None

    def add(self, received_ns, data):
        minute = received_ns // 60_000_000_000
        if self.bucket != minute:
            self.flush()
            self.bucket = minute
        for code, tick in data.items():
            if code not in self.expected and not STOCK.fullmatch(code):
                continue
            ts = tick.get("time")
            if type(ts) is not int or ts <= 0:
                self.stats["incomplete"] += 1
                continue
            if not self.probe and not self.start <= ts < self.start + 660_000:
                self.stats["stale"] += 1
                continue
            if ts > received_ns // 1_000_000 + 1000:
                self.stats["future"] += 1
            if ts < self.latest.get(code, 0):
                self.stats["disorder"] += 1
            if (any(not isinstance(tick.get(k), list) or len(tick[k]) != 5 for k in BOOK)
                    or any(tick.get(k) is None for k in ("lastPrice", "lastClose", "amount", "volume"))):
                self.stats["incomplete"] += 1
            self.latest[code] = max(ts, self.latest.get(code, 0))
            self.rows.append(json.dumps([received_ns, code, tick], allow_nan=False,
                                        separators=(",", ":")).encode() + b"\n")
            self.stats["rows"] += 1
            if self.stats["rows"] > 3_000_000:
                raise RuntimeError("row limit")
            if len(self.rows) >= 20000:
                self.flush()

    def flush(self):
        if not self.rows:
            return
        path = self.folder / f"part-{len(self.parts):04d}.jsonl.gz"
        part = seal(path, gzip.compress(b"".join(self.rows), compresslevel=2, mtime=0))
        self.parts.append(dict(part, rows=len(self.rows)))
        self.rows.clear()


class Inbox:
    """按回调包数与证券条数双重限流，退订时封住生产端。"""
    def __init__(self):
        self.items = queue.Queue(maxsize=32)
        self.lock = threading.Lock()
        self.count = 0
        self.active = True
        self.overflow = False

    def receive(self, data):
        received = time.time_ns()
        with self.lock:
            if not self.active or self.overflow:
                return
            try:
                if len(data) + self.count > 48000:
                    raise ValueError("queue limit")
                self.items.put_nowait((received, data))
                self.count += len(data)
            except Exception:
                self.overflow = True

    def consume(self, archive):
        try:
            received, data = self.items.get(timeout=0.5)
        except queue.Empty:
            return
        with self.lock:
            self.count -= len(data)
        if time.time_ns() - received > 5_000_000_000:
            raise RuntimeError("slow consumer")
        archive.add(received, data)


def check_markets(summary):
    if any(not v["matched"] for v in summary.values()):
        raise RuntimeError("missing market")


def capture(xt, folder, day, probe):
    client = xt.connect("127.0.0.1", 58610)
    expected = {s for s in xt.get_stock_list_in_sector("沪深京A股") if STOCK.fullmatch(s)}
    if not expected:
        raise RuntimeError("no universe")
    universe = write_json(folder / "universe.json", sorted(expected))
    archive = Archive(folder, day, expected, probe)
    inbox = Inbox()
    stop = day.replace(hour=9, minute=26, second=5, microsecond=0).timestamp()
    duration = 10 if probe else min(780, stop - time.time())
    until = time.monotonic() + duration

    seq = xt.subscribe_whole_quote(list(MARKETS), callback=inbox.receive)
    if not isinstance(seq, int) or seq <= 0:
        raise RuntimeError("subscription failed")
    try:
        try:
            while time.monotonic() < until:
                if inbox.overflow or not client.is_connected():
                    raise RuntimeError("subscription unhealthy")
                inbox.consume(archive)
        finally:
            with inbox.lock:
                inbox.active = False
            xt.unsubscribe_quote(seq)
        while not inbox.items.empty():
            inbox.consume(archive)
        if inbox.overflow or not client.is_connected():
            raise RuntimeError("subscription unhealthy")
    finally:
        archive.flush()
    summary = coverage(expected, archive.latest)
    write_json(folder / "coverage.json", summary)
    check_markets(summary)
    write_json(folder / "manifest.json", dict(
        schema=1, session=day.date().isoformat(), status="probe" if probe else "pending_review",
        universe=universe, source="xtdata.subscribe_whole_quote", markets=summary,
        parts=archive.parts, stats=archive.stats, finished_ns=time.time_ns(),
    ))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--probe", action="store_true")
    args = parser.parse_args()
    day = datetime.now(CST)
    if not args.probe and not (day.hour == 9 and 13 <= day.minute <= 25):
        return 2
    root = Path(__file__).resolve().parent / "data"
    if root.lstat().st_file_attributes & 0x400:
        return 2
    space(root)
    folder = root / ("probe-" + uuid.uuid4().hex if args.probe else day.date().isoformat())
    folder.mkdir()
    try:
        write_json(folder / "started.json", dict(started_ns=time.time_ns(), probe=args.probe))
        from xtquant import xtdata
        capture(xtdata, folder, day, args.probe)
    except Exception as exc:
        # 即使达到空间警戒线也允许写一条小型错误回执，绝不覆盖已收分段。
        with (folder / "failure.json").open("x") as f:
            json.dump(dict(error=type(exc).__name__, failed_ns=time.time_ns()), f)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
