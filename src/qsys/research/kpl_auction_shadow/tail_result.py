"""#971 只重建当日盘后尾盘研究结果。无回填、交易或账户入口。"""
import gzip
import hashlib
import json
import math
import os
import stat
import tempfile
from datetime import date, datetime, time
from pathlib import Path

import polars as pl

from qsys.core.calendar import AShareCalendar
from qsys.data.board import kpl_evidence as evidence
from qsys.data.suspensions import full_day_suspensions

from . import tail_screen as screen, workbench_review
from .io_guard import BJ_TZ, compute_payload_sha256, verify_premarket_chain
from .prepare import _is_bse
from .rules import is_valid_limit_price

ROOT = Path("/data/qsys/kpl-shadow")
WAREHOUSE = Path("/data/qsys/warehouse")
MORNING = (time(9, 32), time(9, 35), time(9, 40), time(9, 45), time(10))


def _require(ok, message):
    if not ok:
        raise ValueError(message)


def _cents(value, *, upper=False):
    if value is None or (upper and not is_valid_limit_price(value)):
        return None
    _require(type(value) in (float, int) and math.isfinite(value), "价格类型异常")
    if value <= 0:
        return None
    scaled = value * 100
    # QMT 会给出 4.850000000000001，换算为分后相差两个浮点间距。
    if abs(scaled - round(scaled)) > 2 * math.ulp(scaled):
        if upper:  # 非整分限价无法证明可入池，不能向上取整。
            return None
        raise ValueError("价格精度异常")
    return round(scaled)


class Inputs:
    """只读受管分区可有快照硬链接。使用同一份已散列字节，发布前重核路径版本。"""

    def __init__(self):
        self.versions = {}
        self.hashes = {}

    def pin(self, path):
        info = path.lstat()
        _require(path.resolve(strict=True) == path and stat.S_ISREG(info.st_mode)
                 and info.st_size > 0 and not info.st_mode & 0o002, "输入路径异常")
        version = evidence._version(info)
        _require(self.versions.setdefault(path, version) == version, "输入已变化")
        return info

    def read(self, key, path, *, single=False):
        info = self.pin(path)
        _require(not single or info.st_nlink == 1, "归档存在硬链接")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            _require(evidence._version(os.fstat(f.fileno())) == self.versions[path], "打开时输入变化")
            data = f.read(info.st_size + 1)
        _require(len(data) == info.st_size, "输入长度变化")
        self.pin(path)
        self.hashes[key] = hashlib.sha256(data).hexdigest()
        return data

    def table(self, name, day, *columns):
        path = WAREHOUSE / name / f"year={day.year}"
        if name == "bar_minute_1m":
            path /= f"date={day:%Y%m%d}"
            data = self.read(f"{name}_{day:%Y%m%d}", path / "part.parquet")
            return pl.read_parquet(data, columns=list(columns))
        data = self.read(name, path / "part.parquet")
        frame = pl.read_parquet(data, columns=["dt", *columns])
        _require(frame.schema["dt"] == pl.Date, "日期列异常")
        return frame.filter(pl.col("dt") == day)

    def check(self):
        for path in self.versions:
            self.pin(path)


def _snapshot(inputs, day):
    inputs.read("chain", ROOT / "premarket_chain.jsonl", single=True)
    snap = json.loads(inputs.read("snapshot", ROOT / f"snapshots/premarket_{day:%Y%m%d}.json", single=True))
    ok, _, entry = verify_premarket_chain(ROOT, session=day)
    _require(ok and entry and entry["snapshot_sha256"] == compute_payload_sha256(snap)
             and snap["session"] == day.isoformat() and snap["schema_version"] == 1, "盘前链异常")
    prev = date.fromisoformat(snap["prev_day"])
    _require(prev < day and prev.year >= day.year - 1, "前交易日异常")
    for year in range(prev.year, day.year + 1):
        inputs.pin(evidence.CALENDAR / f"year={year}/part.parquet")
    days, hashes = evidence._calendar(prev, day)
    _require(days == [prev, day], "交易日不连续")
    inputs.hashes.update({f"calendar_{y}": h for y, h in hashes.items()})
    return snap, entry["chain_hash"], prev


def _frames(inputs, day, halted):
    base = evidence.DEST / f"{day:%Y%m%d}"
    receipt, pack = base / "receipt.json", base / "frames.jsonl.gz"
    inputs.pin(receipt)
    inputs.pin(pack)
    # 最新日模式逐帧核验所有 73 个截止、行摘要、覆盖、时间和整包摘要。
    evidence._verify(day, day, day)
    r = json.loads(inputs.read("receipt", receipt, single=True))
    _require(r["calendar_sha256"] == inputs.hashes[f"calendar_{day.year}"]
             and r["script_sha256"] == evidence._sha(Path(evidence.__file__)), "采集器或日历版本不符")
    inputs.hashes["frames"] = r["payload_sha256"]
    frames = {}
    with gzip.open(pack, "rb") as f:
        for clock, item in zip(evidence.TIMES, r["frames"], strict=True):
            line = f.readline(evidence.MAX_LINE + 1)
            needed = clock in MORNING or clock == time(9, 25, 15)
            if not needed and not halted:
                continue
            _require(hashlib.sha256(line).hexdigest() == item["sha256"], "截面变化")
            rows = json.loads(line)[1]
            # 其余截面仅可否决全天停牌，不向筛选补入后续价格。
            if halted:
                for row in rows:
                    if row[1] in halted:
                        _require(row[8] == row[9] == 0, "全天停牌与截面成交冲突")
            if needed:
                frames[clock] = {row[1]: row for row in rows}
    inputs.check()
    return frames


def _index(table, key):
    result = {}
    for symbol, value in table.select("symbol", key).iter_rows():
        _require(isinstance(symbol, str) and symbol and symbol not in result, "代码重复或缺失")
        result[symbol] = value
    return result


def _universe(inputs, prev):
    daily = _index(inputs.table("tushare_daily", prev, "symbol", "volume"), "volume")
    st = _index(inputs.table("stock_st_daily", prev, "symbol", "is_st"), "is_st")
    _require(daily.keys() == st.keys() and len(daily) >= evidence.MIN_ROWS, "日线与 ST 样本缺失")
    for s, vol in daily.items():
        _require(type(st[s]) is bool and type(vol) in (int, float) and math.isfinite(vol) and vol >= 0,
                 "ST 或成交量异常")
    # ST 表按日线展开。用独立 QMT 正成交集合核对沪深分母，防止两表同时漏行。
    minutes = inputs.table("bar_minute_1m", prev, "symbol", "ts", "volume", "source")
    _require(minutes.filter(
        (pl.col("source") == "qmt") & (pl.col("ts").dt.date() == prev)
        & pl.col("volume").is_finite() & (pl.col("volume") >= 0)
    ).height == minutes.height, "前日分钟口径异常")
    traded = {s for s in daily if daily[s] > 0 and not _is_bse(s)}
    observed = minutes.filter(pl.col("volume") > 0)["symbol"].unique()
    _require(traded and traded == {s for s in observed if not _is_bse(s)}, "前日成交股票集合不符")
    return sorted(s for s in traded if not st[s])


def _fade(stocks, prices):
    n = len(stocks)
    previous = {s.symbol: s.previous_close for s in stocks if s.previous_close}
    auction = {s.symbol: s.auction for s in stocks if s.auction and s.symbol in previous}
    current = previous.keys() & prices.keys()
    joint = current & auction.keys()
    _require(n and len(joint) * 10 > n * 9, "早盘联合覆盖不足")
    a = sum(auction[s] > previous[s] for s in auction)
    u = sum(prices[s] > previous[s] for s in current)
    f = sum(prices[s] < auction[s] for s in joint)
    if 5 * (a - (u + n - len(current))) >= n or 5 * f >= 3 * n:
        return "Y"
    if 5 * (a + n - len(auction) - u) < n and 5 * (f + n - len(joint)) < 3 * n:
        return "N"
    return "?"


def _quote(row, cutoff, upper=None):
    published, _, at, price, opening, _, _, _, volume, amount, *_, suspended = row
    stamp = datetime.fromisoformat(at)
    if (suspended or volume <= 0 or amount <= 0 or stamp > datetime.fromisoformat(published)
            or not 0 <= (cutoff - stamp).total_seconds() <= 60):
        return None
    price = _cents(price)
    if price is not None and upper is not None and price > upper:
        return None
    if cutoff.time() == time(9, 25, 15) and (stamp.time() < time(9, 25) or price != _cents(opening)):
        return None
    return price


def _sample(inputs, day, prev, themes):
    symbols = _universe(inputs, prev)
    limits = _index(inputs.table("price_limits_daily", day, "symbol", "limit_up"), "limit_up")
    events = inputs.table("suspend_daily", day, "symbol", "suspend_type", "suspend_timing")
    halted = set(full_day_suspensions(events)["symbol"]).intersection(symbols)
    frames = _frames(inputs, day, halted)
    opening = time(9, 25, 15)
    stocks, names = [], {}
    for s in symbols:
        codes = []
        for code, name in themes.get(s, []):
            _require(isinstance(name, str) and name and names.setdefault(code, name) == name, "题材名称冲突")
            codes.append(code)
        if s in halted:
            stocks.append(screen.Stock(s, tuple(codes), None, None, None, full_day_halt=True))
            continue
        row = frames[opening][s]
        upper = _cents(limits[s], upper=True)
        price = _quote(row, datetime.combine(day, opening), upper)
        stocks.append(screen.Stock(s, tuple(codes), _cents(row[7]), price, upper))
    fade = []
    for clock in MORNING:
        cut = datetime.combine(day, clock)
        prices = {stock.symbol: p for stock in stocks if not stock.full_day_halt
                  and (p := _quote(frames[clock][stock.symbol], cut, stock.upper))}
        fade.append(_fade(stocks, prices))
    return screen.Sample(day, prev, tuple(stocks), "Y" in fade), names, fade


def _minute_frame(inputs, sample):
    return inputs.table("bar_minute_1m", sample.session, "symbol", "ts", "visible_at",
                        "source", "high", "close", "volume", "amount")


def _minutes(inputs, sample, data=None):
    if data is None:
        data = _minute_frame(inputs, sample)
    halted = [x.symbol for x in sample.stocks if x.full_day_halt]
    if halted:
        _require(not data.filter(pl.col("symbol").is_in(halted)).height, "全天停牌与分钟归档冲突")
    end = datetime.combine(sample.session, screen.FINAL)
    for s, stamp, visible, source, high, close, vol, amount in data.filter(
        pl.col("symbol").is_in([x.symbol for x in sample.stocks])
    ).iter_rows():
        _require(stamp.date() == sample.session and stamp.tzinfo is None, "分钟日期异常")
        if stamp <= end:
            _require(stamp == visible and source == "qmt", "分钟口径异常")
            yield screen.Minute(s, stamp.replace(tzinfo=BJ_TZ), _cents(high), _cents(close), vol, amount)


def _summary(result, names, fade):
    rows = [dict(symbol=r.symbol, tags=list(r.tags), sector=names[r.sector], status=r.status,
                 main=names[r.main] if r.main else None, gap=r.gap.strftime("%H:%M") if r.gap else None)
            for r in result.rows]
    return dict(state=result.state, selected=result.selected, rows=rows,
                freeze_gaps=len(result.freeze_gaps), fade=fade)


def _historical_names(path, day, inputs):
    raw = inputs.read("security_name_history", path)
    history = pl.read_parquet(raw, columns=["symbol", "name", "start_date", "end_date", "ann_date"])
    names, invalid = {}, set()
    for symbol, name, start, end, announced in history.iter_rows():
        if not start or (end and end < start):
            invalid.add(symbol)
        elif start <= day and (not end or day <= end):
            if (not announced or announced > day or symbol in names
                    or not isinstance(name, str) or not name.strip()):
                invalid.add(symbol)
            names[symbol] = name
    return {s: name for s, name in names.items() if s not in invalid}


def _freeze_names(review, day):
    # 独立可选读集，不改原终筛输入键集合。Web 不从最新主表补历史名称。
    inputs = Inputs()
    try:
        names = _historical_names(WAREHOUSE / "security_name_history/part.parquet", day, inputs)
        inputs.check()
    except (OSError, RuntimeError, ValueError, TypeError, ArithmeticError, pl.exceptions.PolarsError):
        return review
    metrics = {s: dict(m, name=names.get(s)) for s, m in review["metrics"].items()}
    return dict(review, metrics=metrics, names_sha256=inputs.hashes["security_name_history"])


def _encode(record, review):
    def encode(payload):
        signed = dict(payload, sha256=compute_payload_sha256(payload))
        return json.dumps(signed, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()

    if review is not None:
        try:
            data = encode(dict(record, review=review))
        except (ValueError, TypeError, OverflowError):
            print("工作台扩展编码异常，仅保留原终筛")
            return encode(record)
        if len(data) <= 4 * 1024**2:
            return data
        print("工作台扩展超限，仅保留原终筛")
    return encode(record)


def _publish(inputs, day, chain, summary, group, review=None):
    directory = ROOT / "tail"
    info = evidence._safe(directory)
    _require(info.st_uid == os.getuid() and info.st_gid == group
             and stat.S_IMODE(info.st_mode) == 0o2750, "结果目录权限异常")
    target = directory / f"tail_{day:%Y%m%d}.json"
    fd, tmp = tempfile.mkstemp(dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            generated = evidence._now()
            _require(generated.date() == day and generated.time() >= time(18, 30), "发布窗口异常")
            record = dict(schema_version=1, session=day.isoformat(), chain_hash=chain,
                          inputs=inputs.hashes, official=False, received_at=None, available_at=None,
                          summary=dict(summary, generated_at=generated.isoformat()))
            f.write(_encode(record, _freeze_names(review, day) if review else None))
            f.flush()
            os.fchmod(fd, 0o640)
            os.fsync(fd)
            saved = os.fstat(fd)
            _require(saved.st_gid == group and saved.st_nlink == 1 and saved.st_size <= 4 * 1024**2
                     and stat.S_IMODE(saved.st_mode) == 0o640, "结果文件异常")
        inputs.check()
        current = evidence._safe(directory)
        _require(os.path.samestat(info, current) and info.st_mode == current.st_mode
                 and info.st_gid == current.st_gid and info.st_uid == current.st_uid
                 and os.path.samestat(saved, os.lstat(tmp)) and evidence._now().date() == day,
                 "发布目录、文件或日期变化")
        os.link(tmp, target, follow_symlinks=False)  # 并发或重复发布均不可覆盖。
    finally:
        os.unlink(tmp)
    evidence._sync_dir(directory)


def main():
    import grp

    now = evidence._now()
    day = now.date()
    if day < evidence.FIRST or not evidence._calendar(day, day)[0]:
        print("未到采集起点或休市")
        return
    _require(now.time() >= time(18, 30), "尚未到盘后计算窗口")
    inputs = Inputs()
    snap, chain, prev = _snapshot(inputs, day)
    sample, names, fade = _sample(inputs, day, prev, snap["t1_themes_all"])
    calendar = AShareCalendar([prev, day])
    frame = _minute_frame(inputs, sample)
    result = screen.reconstruct(sample, _minutes(inputs, sample, frame), calendar,
                                datetime.combine(day, screen.FINAL, BJ_TZ))
    try:
        review = workbench_review.aggregate(frame, sample, calendar, snap, names, fade, result, _cents)
    except (ValueError, TypeError, KeyError, ArithmeticError, pl.exceptions.PolarsError) as exc:
        print("工作台扩展缺证", type(exc).__name__)
        review = None
    _publish(inputs, day, chain, _summary(result, names, fade), grp.getgrnam("qsys-web").gr_gid, review)
    print(day, result.state, len(result.rows), len(result.selected) if result.selected is not None else None)


if __name__ == "__main__":
    main()
