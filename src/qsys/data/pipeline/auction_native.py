"""#250 独立日归档。原始全推与候选池 auction_ticks 不混用，仅认最后发布的 receipt.json。"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq

from qsys.data.suspensions import full_day_suspensions

CST = timezone(timedelta(hours=8))
MARKETS = ("SH", "SZ", "BJ")
SYMBOL = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
B_SHARE = re.compile(r"(?:900[0-9]{3}\.SH|20[01][0-9]{3}\.SZ)")
META = {"universe.json", "manifest.json", "coverage.json", "started.json"}
MIB = 1024**2
PRICES = ("lastPrice", "open", "high", "low", "lastClose", "amount")
COUNTS = ("volume", "pvolume", "stockStatus")
BOOK = ("bidPrice", "askPrice", "bidVol", "askVol")
SCHEMA = pa.schema([
    ("symbol", pa.string()), ("source_ms", pa.int64()), ("received_ns", pa.int64()),
    ("part", pa.int32()), ("line", pa.int32()),
    *((key, pa.float64()) for key in PRICES),
    *((key, pa.int64()) for key in COUNTS),
    *((key, pa.list_(pa.int64() if key.endswith("Vol") else pa.float64(), 5)) for key in BOOK),
])


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _pairs(items):
    result = dict(items)
    require(len(result) == len(items), "JSON 重复字段")
    return result


def _json(raw):
    return json.loads(raw, object_pairs_hook=_pairs)


def _number(x, integer=False):
    types = (int,) if integer else (int, float)
    require(type(x) in types and 0 <= x < 2**63 and math.isfinite(x), "数值类型或范围错误")
    return x if integer else float(x)


def _directory(path):
    require(path.is_absolute() and path.resolve(strict=True) == path and path.is_dir(), "目录不规范或含链接")


def _raw(root, name, limit):
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root), "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and 0 < st.st_size <= limit, "原包文件无效")
        b = f.read(limit + 1)
        require(len(b) == st.st_size, "原包长度变化")
        return b


def _sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write(path, payload):
    with path.open("xb") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())


def _digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _copy_bundle(src, dst, digest):
    fd = os.open(src, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return _copy_files(fd, dst, digest)
    finally:
        os.close(fd)


def _copy_files(src, dst, digest):
    # 摘要由发送端通过独立可信交接提供，包含未被原 manifest 绑定的 started 和 coverage。
    names = sorted(os.listdir(src))
    count = len(names) - len(META)
    require(1 <= count <= 200 and set(names) == META | {
        f"part-{i:04d}.jsonl.gz" for i in range(count)
    }, "缺段或意外文件")
    dst.mkdir(mode=0o700)
    lines = []
    size = 0
    for name in names:
        raw = _raw(src, name, MIB if name in META else 16 * MIB)
        size += len(raw)
        require(size <= 128 * MIB, "原包过大")
        _write(dst / name, raw)
        lines.append(f"{_digest(dst / name)}  {name}\n")
    require(hashlib.sha256("".join(lines).encode()).hexdigest() == digest, "交接摘要不符")
    require(sorted(os.listdir(src)) == names, "来源目录变化")
    _sync(dst)
    return count


def _reference(warehouse, day):
    def table(name, columns):
        path = warehouse / name / f"year={day.year}" / "part.parquet"
        require(path.resolve(strict=True) == path and path.is_file(), "基准表路径错误")
        return pl.read_parquet(path, columns=["dt", *columns]).filter(pl.col("dt") == day)

    require(table("trading_calendar", ["is_open"])["is_open"].to_list() == [True], "非交易日或缺日历")
    symbols = table("price_limits_daily", ["symbol"])["symbol"].to_list()
    require(len(set(symbols)) == len(symbols) and all(SYMBOL.fullmatch(x) for x in symbols), "限价清单异常")
    expected = {x for x in symbols if not B_SHARE.fullmatch(x)}
    require(all(any(x.endswith(m) for x in expected) for m in MARKETS), "应采市场缺失")
    events = table("suspend_daily", ["symbol", "suspend_type", "suspend_timing"])
    return expected, set(full_day_suspensions(events)["symbol"])


def _verified(raw, item, name):
    require(item["file"] == name, "分段顺序错误")
    b = (raw / name).read_bytes()
    require(len(b) == _number(item["bytes"], True) and
            hashlib.sha256(b).hexdigest() == item["sha256"], "采集清单不匹配")
    return b


def _rows(raw, parts, base, started, finished):
    total = 0
    for i, part in enumerate(parts):
        data = _verified(raw, part, f"part-{i:04d}.jsonl.gz")
        count = 0
        with gzip.GzipFile(fileobj=io.BytesIO(data), mode="rb") as f:
            while line := f.readline(8193):
                count += 1
                total += len(line)
                require(count <= 20000 and len(line) <= 8192 and line.endswith(b"\n")
                        and total <= 512 * MIB, "分段解压越界或断行")
                received, code, t = _json(line)
                require(SYMBOL.fullmatch(code) and started <= _number(received, True) <= finished,
                        "证券或接收时间错误")
                ts = _number(t["time"], True)
                require(base <= ts < base + 660000, "跨日或非集合竞价行情")
                row = dict(symbol=code, source_ms=ts, received_ns=received, part=i, line=count)
                for key in (*PRICES, *COUNTS):
                    row[key] = _number(t[key], key in COUNTS)
                for key in BOOK:
                    require(type(t[key]) is list and len(t[key]) == 5, "盘口不足五档")
                    row[key] = [_number(x, key.endswith("Vol")) for x in t[key]]
                yield row
        require(count > 0 and count == _number(part["rows"], True), "分段行数不符")


def _write_parquet(path, rows):
    batches = []
    with pq.ParquetWriter(path, SCHEMA, compression="zstd") as writer:
        for row in rows:
            batches.append(row)
            if len(batches) == 8192:
                writer.write_table(pa.Table.from_pylist(batches, schema=SCHEMA))
                batches.clear()
        if batches:
            writer.write_table(pa.Table.from_pylist(batches, schema=SCHEMA))
    _sync(path)


def _quality(path, base, expected, halted, universe, manifest):
    latest = {}
    previous_source = {}
    minutes = Counter()
    duplicate = disorder = future = previous = 0
    future_symbols = set()
    seconds = {market: set() for market in MARKETS}
    by_point = {t: {} for t in ("09:20:15", "09:24:00", "09:25:15")}
    end = set()
    for batch in pq.ParquetFile(path).iter_batches(batch_size=8192, use_threads=False):
        for row in batch.to_pylist():
            x, ts, ns = row["symbol"], row["source_ms"], row["received_ns"]
            seconds[x[-2:]].add((ts - base) // 1000)
            minutes[(ts - base) // 60000] += 1
            prior = latest.get(x)
            if prior is not None:
                duplicate += ts == previous_source[x]
                disorder += ts < prior
            previous_source[x] = ts
            is_future = ts > ns // 1000000 + 1000
            future += is_future
            require(ns >= previous, "回调接收时间倒退")
            previous = ns
            latest[x] = ts if prior is None else max(ts, prior)
            if is_future:
                future_symbols.add(x)
                continue
            if ts >= base + 600000:
                end.add(x)
            # 决策时只能看见已经接收的最新行情。同源时间以原始行序为准。
            for point, offset in (("09:20:15", 315000), ("09:24:00", 540000), ("09:25:15", 615000)):
                cutoff = base + offset
                start = base + (600000 if offset == 615000 else 300000)
                if start <= ts <= cutoff and ns <= cutoff * 1000000 and ts >= by_point[point].get(x, (0,))[0]:
                    valid = (min(row["lastPrice"], row["volume"], row["amount"]) > 0
                             if offset == 615000 else row["bidPrice"][0] > 0)
                    by_point[point][x] = (ts, valid)
    visible = {k: {x for x, (_, ok) in v.items() if ok} & expected for k, v in by_point.items()}
    gaps = {}
    for market, values in seconds.items():
        ordered = [-1, *sorted(values), 660]
        gaps[market] = max(b - a - 1 for a, b in zip(ordered, ordered[1:]))
    seen = set(latest)
    markets = {}
    for market in MARKETS:
        target = {x for x in universe if x.endswith(market)}
        got = {x for x in seen if x.endswith(market)}
        markets[market] = dict(expected=len(target), received=len(got), matched=len(target & got),
                               missing=sorted(target - got), extra=sorted(got - target))
    require(json.dumps(markets, sort_keys=True) == json.dumps(manifest["markets"], sort_keys=True), "证券覆盖报告不符")
    stats = manifest["stats"]
    for key in ("stale", "incomplete", "rows", "disorder", "future"):
        _number(stats[key], True)
    require((sum(minutes.values()), disorder, future) == (stats["rows"], stats["disorder"], stats["future"]),
            "采集统计不符")
    return dict(rows=sum(minutes.values()), symbols=len(seen), expected=len(expected),
                missing=sorted(expected - seen), extra=sorted(seen - expected),
                expected_sha256=hashlib.sha256(json.dumps(sorted(expected)).encode()).hexdigest(),
                longest_empty_source_seconds=gaps,
                missing_minutes=sorted(set(range(11)) - minutes.keys()),
                source_minutes=[minutes[i] for i in range(11)], adjacent_same_timestamp=duplicate,
                future_symbols=sorted(future_symbols), producer_stats=stats, markets=markets, full_day_halts=sorted(halted & expected),
                absent_final_nonhalt=sorted(expected - end - halted),
                observed_without_positive_fill_by_cutoff=sorted((end & expected) - visible["09:25:15"]),
                visible={k: len(v) for k, v in visible.items()},
                received_by_cutoff={k: len(v.keys() & expected) for k, v in by_point.items()})


class PublishedUnconfirmedError(RuntimeError):
    """正式收据已可见，必须先核对现场，禁止重放。"""


def archive(src: Path, root: Path, warehouse: Path, day: date, digest: str, *, before_publish=None):
    """root 为受信独占可写归档根。失败日保留现场，任何重跑均不得覆盖。"""
    for folder in (src, root, warehouse):
        _directory(folder)
    require(not any(root.is_relative_to(p) or p.is_relative_to(root) for p in (src, warehouse)),
            "输出目录与输入重叠")
    require(root.stat().st_uid == os.geteuid() and not root.stat().st_mode & 0o077, "需要私有归档根")
    require(re.fullmatch(r"[0-9a-f]{64}", digest), "交接摘要格式错误")
    require(shutil.disk_usage(root).free >= 21 * 1024**3, "磁盘余量不足")
    expected, halted = _reference(warehouse, day)
    dest = root / day.isoformat()
    dest.mkdir(mode=0o700)
    raw = dest / "raw"
    count = _copy_bundle(src, raw, digest)
    m = _json((raw / "manifest.json").read_bytes())
    start = _json((raw / "started.json").read_bytes())
    require(_number(m["schema"], True) == 1 and m["status"] == "pending_review" and start["probe"] is False
            and m["session"] == day.isoformat() and m["source"] == "xtdata.subscribe_whole_quote"
            and len(m["parts"]) == count, "采集身份或分段数量错误")
    coverage = _json((raw / "coverage.json").read_bytes())
    require(json.dumps(coverage, sort_keys=True) == json.dumps(m["markets"], sort_keys=True), "覆盖副本不符")
    universe = _json(_verified(raw, m["universe"], "universe.json"))
    require(universe == sorted(set(universe)) and all(SYMBOL.fullmatch(x) for x in universe), "证券清单异常")
    base = int(datetime(day.year, day.month, day.day, 9, 15, tzinfo=CST).timestamp()) * 1000
    started, finished = _number(start["started_ns"], True), _number(m["finished_ns"], True)
    require((base - 120000) * 1000000 <= started < finished < (base + 780000) * 1000000, "运行窗口错误")
    path = dest / "quotes.parquet"
    _write_parquet(path, _rows(raw, m["parts"], base, started, finished))
    report = _quality(path, base, expected, halted, set(universe), m)
    report.update(session=day.isoformat(), schema=1, status="pending_review", raw_sha256=digest,
                  parquet_sha256=_digest(path), late_start=started > base * 1000000,
                  early_finish=finished < (base + 660000) * 1000000)
    tmp = dest / "receipt.tmp"
    _write(tmp, json.dumps(report, sort_keys=True, allow_nan=False).encode())
    _sync(dest)
    _sync(root)
    if before_publish is not None:
        before_publish()
    # 发布硬链接是提交点。此后错误绝不能当作未归档重试，也不撤销已有收据。
    os.link(tmp, dest / "receipt.json")
    try:
        _sync(dest)
        tmp.unlink()
        _sync(dest)
    except OSError as exc:
        raise PublishedUnconfirmedError(f"{dest} 已发布，持久性或临时文件清理待核，禁止重放") from exc
    return report
