"""按上海归档时刻回看 KPL。只核对当日名单、筛选及原影子日结，不推定实收或成交。"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from contextlib import contextmanager
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ, GENESIS_HASH, PREMARKET_CUTOFF, ShadowPathError, compute_payload_sha256, validate_managed_path,
)
from qsys.research.kpl_auction_shadow.workbench_review import CLOCKS
from qsys.webapp.queries.kpl_minutes import minutes
from qsys.webapp.contracts.ailu import (
    KplReview,
    AiluBook, AiluSentimentSummary, AiluThemeItem, KplCandidate, KplShadowBalance, KplShadowPosition, KplTail, KplWorkbench,
)

_INVALID = (OSError, ValueError, KeyError, TypeError, OverflowError, RecursionError, ShadowPathError)
_SYMBOL = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)")


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError("归档字段不一致")


def _day(text: str) -> date:
    day = date.fromisoformat(text)
    _require(day.isoformat() == text)
    return day


def _stamp(text: str, day: date) -> datetime:
    at = datetime.fromisoformat(text)
    _require(at.date() == day and text == at.astimezone(BJ_TZ).isoformat(timespec="seconds"))
    return at


def _latest(root: Path | None, today: date) -> date:
    if root is None:
        return today
    days = []
    try:
        folder = validate_managed_path(root, "snapshots")
        for path in folder.glob("premarket_????????.json"):
            try:
                day = date.fromisoformat(path.stem.removeprefix("premarket_"))
            except ValueError:
                continue
            if day <= today and path.name == f"premarket_{day:%Y%m%d}.json":
                days.append(day)
    except (OSError, ShadowPathError):
        return today
    return max(days, default=today)


def _unique(pairs: list[tuple[str, Any]]) -> dict:
    obj = dict(pairs)
    _require(len(obj) == len(pairs))
    return obj


@contextmanager
def _open_archive(root: Path, path: str):
    source = validate_managed_path(root, path)
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size > 0)
        _require(os.path.samestat(info, validate_managed_path(root, path).lstat()))
        yield stream


def _record(root: Path, path: str, day: date) -> tuple[dict, bytes]:
    with _open_archive(root, path) as stream:
        # 单日三类 JSON 当前最大约 1 MiB。异常文件不做无界加载。
        limit = 16 * 1024 * 1024
        raw = stream.read(limit + 1)
        _require(len(raw) <= limit)
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    _require(isinstance(obj, dict) and obj["session"] == day.isoformat())
    _require(type(obj["schema_version"]) is int and obj["schema_version"] == 1)
    return obj, raw


def _prefix(root: Path, day: date, snapshot: dict) -> str:
    # 全链读取会把日后的追加或坏行带回旧日。按二进制行解码，到目标即停。
    previous, digest = date.min, GENESIS_HASH
    with _open_archive(root, "premarket_chain.jsonl") as stream:
        while raw := stream.readline(4097):
            _require(len(raw) <= 4096)
            entry = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            _require(isinstance(entry, dict) and entry["prev_hash"] == digest)
            current = _day(entry["session"])
            _require(previous < current <= day and _stamp(entry["frozen_at"], current).time() < PREMARKET_CUTOFF)
            _require(re.fullmatch("[a-f0-9]{64}", entry["snapshot_sha256"]) is not None)
            digest = entry.pop("chain_hash")
            _require(set(entry) == {"session", "frozen_at", "snapshot_sha256", "prev_hash"})
            _require(compute_payload_sha256(entry) == digest)
            if current == day:
                _require(entry["frozen_at"] == snapshot["frozen_at"])
                _require(entry["snapshot_sha256"] == compute_payload_sha256(snapshot))
                return digest
            previous = current
    raise ValueError("缺少目标日链记录")


def _sentiment(raw: dict) -> AiluSentimentSummary:
    _require(isinstance(raw, dict) and set(raw) == set(AiluSentimentSummary.model_fields))
    s = AiluSentimentSummary.model_validate(raw, strict=True)
    _require(s.regime != "unknown" and min(s.n_zt, s.n_dt, s.n_zb, s.max_slots) >= 0)
    _require(0 <= s.max_exposure <= 1 and 0 <= s.per_slot_budget <= 1 and 0 <= s.zb_rate <= 1)
    _require((s.regime == "frozen") == (s.max_slots == 0))
    return s


def _candidate(row: dict) -> KplCandidate:
    data = {key: row[key] for key in KplCandidate.model_fields}
    item = KplCandidate.model_validate(data, strict=True)
    stage = item.stage_reached
    _require(1 <= stage <= 5 and row["passed_final"] is (stage == 5))
    _require(item.status == ("buy" if stage == 5 else "wait" if stage == 4 else "drop"))
    _require(bool(item.reason.strip()))
    for v in (item.open_pct, item.bid_amt_ratio_pct, item.rel_slope, item.rel_tail):
        _require(v is None or math.isfinite(v))
    if stage >= 2:
        _require(item.open_pct is not None and item.bid_amt_ratio_pct is not None and item.bid_amt_ratio_pct > 0)
    if stage >= 3:
        _require(item.rel_slope is not None and item.rel_tail is not None)
    if stage >= 4:
        _require(row["hit_top5_theme"] is True)
    # 缺行情和冰点分支会写入占位 0。没有分母与原报价时不能把这些零展示为实测值。
    if stage == 1:
        if item.open_pct == 0 and row.get("rel_bid_pct") is None:
            data["open_pct"] = None
        if item.bid_amt_ratio_pct == 0 and row.get("bid_amt_rmb") is None:
            data["bid_amt_ratio_pct"] = None
    if item.status != "drop":
        data["reason"] = "入选" if item.status == "buy" else "名额已满，候补"
    return KplCandidate.model_validate(data, strict=True)


def _selection(
    data: dict, pool: list[str], slots: int, themes: list[AiluThemeItem],
) -> tuple[list[KplCandidate], list[int]]:
    evaluated = data["evaluated"]
    _require(isinstance(evaluated, list) and len(evaluated) == len(pool))
    raw = {row["symbol"]: row for row in evaluated}
    _require(set(raw) == set(pool))
    rows = {symbol: _candidate(raw[symbol]) for symbol in pool}
    top = {theme.code for theme in themes}
    finalists = [row for row in rows.values() if row.stage_reached >= 4]
    _require(all(row.theme_code in top for row in finalists))
    finalists.sort(key=lambda row: (-row.rel_slope, row.symbol))
    for key, status, expected in (("selected", "buy", finalists[:slots]), ("waitlist", "wait", finalists[slots:])):
        group = data[key]
        _require(isinstance(group, list) and len(group) == len(expected))
        # 只核筛选投影，交易附加字段不参与排名或回看。
        for member, row in zip(group, expected, strict=True):
            _require(row.status == status and _candidate(member) == row)
    ordered = finalists + [row for row in rows.values() if row.status == "drop"]
    counts = [sum(r.stage_reached >= i for r in ordered) for i in range(1, 6)]
    _require(counts[4] == min(slots, counts[3]) and (slots > 0 or counts[1] == 0))
    steps = data["funnel_steps"]
    _require(isinstance(steps, list) and len(steps) == 5)
    for i, step in enumerate(steps):
        passed = counts[min(i + 1, 4)]
        expected = (i + 1, counts[i], passed, counts[i] - passed)
        actual = tuple(step[k] for k in ("id", "count", "pass_count", "drop_count"))
        _require(all(type(n) is int for n in actual) and actual == expected)
    return ordered, counts


def _themes(raw: list) -> list[AiluThemeItem]:
    _require(isinstance(raw, list) and len(raw) <= 5)
    themes = []
    for row in raw:
        _require(isinstance(row, dict) and set(row) == set(AiluThemeItem.model_fields))
        theme = AiluThemeItem.model_validate(row, strict=True)
        _require(bool(theme.code.strip() and theme.name.strip()))
        _require(min(theme.score, theme.strong_count, theme.yiziban_count) >= 0)
        themes.append(theme)
    _require(len({t.code for t in themes}) == len(themes))
    return themes


def _review(raw, book, pool, tail):
    allowed = set(pool) | {r.symbol for r in tail.rows}
    points = []
    for item in raw["points"]:
        signal = item["signals"][book]
        points.append({**{k: v for k, v in item.items() if k != "signals"}, **signal})
    review = KplReview.model_validate(dict(total=raw["total"], points=points,
        metrics={s: raw["metrics"][s] for s in sorted(allowed)}), strict=True)
    _require(review.total > 0 and tuple(p.clock for p in review.points) == CLOCKS)
    for metric in review.metrics.values():
        if metric.name is not None:
            _require(metric.name.strip() and re.fullmatch("[0-9a-f]{64}", raw["names_sha256"]))
        _require(all(x is None or math.isfinite(x)
                 for x in (metric.amount, metric.recent, metric.day_change)))
    for i, point in enumerate(review.points):
        prefix = tail.fade[:i+1]
        _require(point.locked is (True if "Y" in prefix else None if "?" in prefix else False))
        _require(point.cap is None or (i < 4 and len(point.cap) == 2 and
                 0 <= point.cap[0] <= point.cap[1] <= 90 and (not point.locked or point.cap == [0, 0])))
        _require(point.seen is None or 0 < point.seen <= review.total)
        if not point.seen or point.seen * 10 <= review.total * 9:
            _require(point.rise is point.fall is point.leaders is None and not point.sectors)
            continue
        _require(0 <= point.rise <= 1 and 0 <= point.fall <= 1 and point.rise + point.fall <= 1)
        _require(len({x.code for x in point.sectors}) == len(point.sectors))
        for x in point.sectors:
            _require(x.name and x.code and 20 <= x.size <= review.total and x.seen <= x.size
                     and x.seen * 10 > x.size * 9 and 0 <= x.rise <= 1)
        strong = {x.code for x in point.sectors[:5] if x.strong}
        for leader in point.leaders or []:
            _require(leader.symbol in pool and leader.code in strong and math.isfinite(leader.change)
                     and leader.change > 0 and math.isfinite(leader.edge) and leader.edge >= 1)
    return review


def _tail(root: Path, until: datetime, chain: str, prev: str, book, pool, context, warehouse, trace) -> KplTail | None:
    if until.time() <= time(18, 30):
        return None
    day = until.date()
    path = f"tail/tail_{day:%Y%m%d}.json"
    try:
        directory = validate_managed_path(root, "tail")
        parent = directory.lstat()
        _require(directory.resolve(strict=True) == directory and stat.S_IMODE(parent.st_mode) == 0o2750)
        with _open_archive(root, path) as stream:
            info = os.fstat(stream.fileno())
            _require(stat.S_IMODE(info.st_mode) == 0o640 and info.st_uid == parent.st_uid
                     and info.st_gid == parent.st_gid and info.st_size <= 4 * 1024**2)
            # 同秒、晚到或事后替换的结果不能回填到过去。
            _require(max(info.st_ctime_ns, info.st_mtime_ns) < int(until.timestamp()) * 10**9)
            raw = stream.read(info.st_size + 1)
            after = validate_managed_path(root, path).lstat()
            _require(len(raw) == info.st_size and os.path.samestat(info, after)
                     and info.st_ctime_ns == after.st_ctime_ns and info.st_mtime_ns == after.st_mtime_ns)
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        _require(type(obj) is dict and "sha256" in obj)
        digest = obj.pop("sha256")
        _require(digest == compute_payload_sha256(obj) and obj["chain_hash"] == chain
                 and type(obj["schema_version"]) is int and obj["schema_version"] == 1
                 and obj["session"] == day.isoformat() and obj["official"] is False
                 and obj["received_at"] is None and obj["available_at"] is None)
        previous = _day(prev)
        keys = {"chain", "snapshot", "receipt", "frames", "price_limits_daily", "stock_st_daily",
                "suspend_daily", "tushare_daily", f"bar_minute_1m_{day:%Y%m%d}",
                f"bar_minute_1m_{previous:%Y%m%d}", f"calendar_{day.year}", f"calendar_{previous.year}"}
        hashes = obj["inputs"]
        _require(type(hashes) is dict and set(hashes) == keys
                 and all(re.fullmatch("[0-9a-f]{64}", v) for v in hashes.values()))
        tail = KplTail.model_validate(obj["summary"], strict=True)
        at = datetime.fromisoformat(tail.generated_at)
        _require(at.tzinfo is not None and at.astimezone(BJ_TZ).isoformat() == tail.generated_at
                 and datetime.combine(day, time(18, 30), BJ_TZ) <= at < until)
        _check_tail(tail)
        if "review" in obj:
            try:
                review = _review(obj["review"], book, pool, tail)
            except _INVALID:
                return tail
            if warehouse is not None and trace is not None and trace["symbol"] in review.metrics:
                trace["minutes"] = minutes(warehouse, day, hashes[f"bar_minute_1m_{day:%Y%m%d}"], trace["symbol"])
            context["review"] = review
        return tail
    except _INVALID:
        return None


def _check_tail(tail: KplTail):
    _require(len(tail.fade) == 5 and tail.freeze_gaps >= 0)
    symbols = [r.symbol for r in tail.rows]
    _require(symbols == sorted(set(symbols)))
    blocked = tail.state == "门禁拦截"
    _require("Y" not in tail.fade or blocked or tail.state == "冻结缺证")
    for row in tail.rows:
        _require(re.fullmatch(r"[0-9]{6}\.(SH|SZ)", row.symbol) and len(row.tags) == 3
                 and any(row.tags) and not all(row.tags[:2]) and row.sector.strip()
                 and (row.status == "门禁拦截") == blocked
                 and (row.status == "微观缺证") == (row.gap is not None)
                 and (row.gap is None or re.fullmatch("14:(3[1-9]|4[0-5])", row.gap))
                 and (row.status in ("入选", "终筛淘汰", "终筛缺证")) == bool(row.main))
    hits = [r.symbol for r in tail.rows if r.status == "入选"]
    gaps = bool(tail.freeze_gaps or any(r.status == "微观缺证" for r in tail.rows))
    if tail.state in ("终筛未决", "冻结缺证"):
        _require(tail.selected is None and (tail.state != "冻结缺证" or not tail.rows))
    elif blocked:
        _require(tail.selected == [])
    else:
        _require(not any(r.status in ("终筛缺证", "主线缺证") for r in tail.rows))
        _require((tail.state == "部分缺证") == gaps and tail.selected == (hits if hits or not gaps else None))


def _number(value: Any, places: int) -> Decimal:
    # 仅接受原始 JSON 数字。限制精度和量级，保证逐笔乘法及按分比较不丢精度。
    _require(type(value) in (int, Decimal))
    number = Decimal(value)
    _require(number.is_finite() and abs(number) < 10**12 and number.as_tuple().exponent >= -places)
    return number


def _position(row: dict, day: date) -> KplShadowPosition:
    symbol, qty = row["symbol"], row["qty"]
    _require(_SYMBOL.fullmatch(symbol) is not None and _day(row["buy_date"]) <= day)
    _require(type(qty) is int and 0 < qty < 10**12)
    cost, price = _number(row["avg_cost"], 4), _number(row["last_price"], 4)
    _require(0 < min(cost, price) and max(cost, price) < 10**10)
    value = price * qty
    _require(value < 10**12 and value == value.quantize(Decimal("0.01")))
    return KplShadowPosition(symbol=symbol, buy_date=row["buy_date"], qty=qty,
                             avg_cost=float(cost), last_price=float(price), market_value=float(value))


def _balance(radar: dict, state: dict, day: date, chain: str) -> KplShadowBalance:
    holdings, rows = state["positions"], radar["open_positions"]
    _require(type(holdings) is dict and type(rows) is list and len(holdings) == len(rows))
    positions = []
    seen = set()
    market = Decimal(0)
    selected = {r["symbol"] for r in radar["selected"]}
    for row in rows:
        item = _position(row, day)
        _require(item.symbol not in seen and _position(holdings[item.symbol], day) == item)
        source = row["snapshot_hash"]
        _require(re.fullmatch("[0-9a-f]{12}", source) and source == holdings[item.symbol]["snapshot_hash"])
        # 隔夜持仓不要求仍在当日池内，也不借当日名单推断买入依据。
        if item.buy_date == day.isoformat():
            _require(source == chain[:12] and item.symbol in selected)
        seen.add(item.symbol)
        positions.append(item)
        market += Decimal(row["last_price"]) * item.qty
    for key, minimum in (("settled_days", 1), ("closed_trades", 0)):
        _require(type(state[key]) is int and type(radar[key]) is int
                 and minimum <= state[key] == radar[key] < 10**12)
    cash = _number(state["cash"], 2)
    equity = _number(state["total_equity"], 2)
    _require(cash >= 0 and cash + market == equity == _number(radar["total_equity"], 2))
    # 沿用原影子 settle 的百万起点与六位舍入，不能套用新版十万元模拟本金。
    result = round(float(equity) / 1_000_000 - 1, 6)
    _require(_number(radar["cum_return"], 6) == Decimal(str(result)))
    return KplShadowBalance(cash=float(cash), market_value=float(market), total_equity=float(equity),
                            cum_return=result, settled_days=state["settled_days"],
                            closed_trades=state["closed_trades"], positions=positions)


def _version(info: os.stat_result, until: datetime) -> tuple[int, ...]:
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and 0 < info.st_size <= 16 * 1024**2)
    _require(max(info.st_mtime_ns, info.st_ctime_ns) < int(until.timestamp()) * 10**9)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _shadow_balance(root: Path, until: datetime, book: AiluBook, verified: bytes) -> KplShadowBalance | None:
    # state 无链摘要或业务时刻。仅附于已过冻结链、筛选和结算时间校验的同一份雷达。
    day = until.date()
    radar = f"radar/radar_{day:%Y%m%d}.json"
    state = f"state/book_state_{day:%Y%m%d}.json"
    try:
        with _open_archive(root, radar) as first, _open_archive(root, state) as second:
            files = [(radar, first), (state, second)]
            versions = [_version(os.fstat(f.fileno()), until) for _, f in files]
            _require(first.read(versions[0][2] + 1) == verified and len(verified) == versions[0][2])
            raw = second.read(versions[1][2] + 1)
            _require(len(raw) == versions[1][2])
            report, closing = (json.loads(blob.decode("utf-8"), object_pairs_hook=_unique, parse_float=Decimal)
                               for blob in (verified, raw))
            _require(closing["session"] == day.isoformat() and type(closing["books"][book]) is dict
                     and closing["books"][book].get("book", book) == book)
            balance = _balance(report["books"][book], closing["books"][book], day, report["chain_hash"])
            for (path, stream), before in zip(files, versions, strict=True):
                _require(_version(os.fstat(stream.fileno()), until) == before
                         and _version(validate_managed_path(root, path).lstat(), until) == before)
            return balance
    except (*_INVALID, ArithmeticError):
        return None


def kpl_workbench(
    root: Path | None, *, day: str | None, cutoff: str | None, book: AiluBook,
    warehouse: Path | None = None, trace: dict | None = None,
) -> KplWorkbench:
    now = datetime.now(BJ_TZ)
    session = _day(day) if day is not None else _latest(root, now.date())
    if cutoff is None:
        clock = now.time().replace(microsecond=0) if session == now.date() else time(23, 59, 59)
    else:
        clock = time.fromisoformat(cutoff)
        _require(day is not None and clock.tzinfo is None and clock.isoformat(timespec="seconds") == cutoff)
    until = datetime.combine(session, clock, BJ_TZ)
    _require(until <= now)
    context = dict(session=session.isoformat(), cutoff=until.isoformat(), book=book)
    missing = KplWorkbench(**context, stage="missing", message="截止前无可核验的当日盘前名单")
    if root is None:
        return missing
    try:
        snap, _ = _record(root, f"snapshots/premarket_{session:%Y%m%d}.json", session)
        frozen = _stamp(snap["frozen_at"], session)
        _require(frozen < until and _day(snap["prev_day"]) < session)
        digest = _prefix(root, session, snap)
        pool = snap["pools"][book]
        _require(isinstance(pool, list) and all(_SYMBOL.fullmatch(s) for s in pool))
        _require(len(set(pool)) == len(pool))
        sentiment = _sentiment(snap["sentiment"])
    except _INVALID:
        return missing
    context.update(frozen_at=frozen.isoformat(), prev_day=snap["prev_day"], pool=pool, sentiment=sentiment)
    context["tail"] = _tail(root, until, digest, snap["prev_day"], book, pool, context, warehouse, trace)
    # 只在盘后雷达核验成功后附加同日影子日结。后续或不可校验的记录不影响此前的视图。
    for radar in (True, False):
        earliest = time(15) if radar else time(9, 25, 15)
        if clock <= earliest:
            continue
        try:
            prefix = "radar/radar" if radar else "live/intraday"
            record, raw = _record(root, f"{prefix}_{session:%Y%m%d}.json", session)
            at = _stamp(record["settled_at" if radar else "updated_at"], session)
            _require(earliest <= at.time() and frozen < at < until)
            _require(_sentiment(record["sentiment"]) == sentiment)
            if radar:
                _require(record["chain_hash"] == digest and record["frozen_at"] == snap["frozen_at"])
                data = record["books"][book]
            else:
                _require(record["stage"] == "intraday_live" and record["degraded"] is False)
                _require(record["theme_source"] == "full_market_quote_latest")
                data = record
            _require(data["book"] == book)
            themes = _themes(record["top_themes"])
            candidates, counts = _selection(data, pool, sentiment.max_slots, themes)
            result = KplWorkbench(
                **context, stage="radar" if radar else "intraday", recorded_at=at.isoformat(),
                message=("盘后雷达重算，仅为筛选记录，未核验账户结算" if radar else
                         "仅展示留存的盘中记录，无冻结链标识，无法还原已覆盖版本或确认策略实收时间"),
                candidates=candidates, funnel=counts, themes=themes,
            )
        except _INVALID:
            continue
        if radar:
            balance = _shadow_balance(root, until, book, raw)
            if balance is not None:
                return result.model_copy(update={
                    "shadow_balance": balance,
                    "message": "盘后雷达重算，原影子日结账面相符，未独立核验成交",
                })
        return result
    return KplWorkbench(**context, stage="premarket", message="仅有盘前名单，截止前缺少该账本可核验的筛选记录")
