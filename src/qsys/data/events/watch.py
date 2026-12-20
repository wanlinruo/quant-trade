"""仅给出盘后价格条件及交易公开信息线索，不做监管认定。"""
from collections import Counter, defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import re

from .moves import EventWatch, MoveScan, Window
from .sources import Unavailable, day

# 2026-07-06 三所交易规则。窗口止于当前交易日，包含等号。
EFFECTIVE = "20260706"
RULES = {
    "000002.SH": (20, 4),
    "399107.SZ": (20, 4),
    "000688.SH": (30, 3),
    "399102.SZ": (30, 3),
    "899050.BJ": (40, 3),
}


def benchmark(symbol):
    if not isinstance(symbol, str) or not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", symbol, re.ASCII):
        return None
    if symbol.endswith(".SH"):
        if symbol.startswith("60"):
            return "000002.SH"
        if symbol.startswith(("688", "689")):
            return "000688.SH"
    if symbol.endswith(".SZ"):
        if symbol.startswith("00"):
            return "399107.SZ"
        if symbol.startswith("30"):
            return "399102.SZ"
    if symbol.endswith(".BJ") and symbol.startswith(("92", "4", "8")):
        return "899050.BJ"
    return None


def fixed(value):
    try:
        n = Decimal(str(value))
        if n.is_finite() and 0 < n <= 1000000 and n.as_tuple().exponent >= -8:
            return int(n * 100000000)
    except InvalidOperation:
        pass
    return 0


def clue(reason, index):
    """只认三日类的价格偏离。北交所双向合写不猜方向。"""
    if not isinstance(reason, str) or "转债" in reason or "偏离" not in reason:
        return None
    if not re.search(r"(?:涨跌|涨|跌)幅偏离值", reason) or "换手" in reason:
        return None
    if any(word in reason for word in ("未", "不达", "低于", "不足", "以下")):
        return None
    if "连续" not in reason and "严重异常" not in reason:
        return None
    if "严重异常" in reason or re.search(r"连续(?:10|30|十|三十)个交易日", reason):
        return "严重线索"
    reason = reason.replace("涨跌幅限制", "")
    if re.search(r"连续[三3]个交易日", reason) and re.search(
            rf"(?<![0-9.]){RULES[index][0]}%", reason):
        if "涨跌幅" in reason:
            return "方向未知"
        if "涨幅" in reason:
            return "向上"
        if "跌幅" in reason:
            return "向下"
    return None


def window(span, offsets, up, down):
    # 相对偏离 = 个股区间收益减同期指数区间收益，整数交叉乘判定，展示值才舍入。
    for start, num, den in offsets[:span]:
        bound = up if num >= 0 else down
        if abs(num) >= (bound - 2) * den:
            yield Window(span=span, start=day(start), points=round(num / den, 4),
                         threshold=bound if num >= 0 else -bound, hit=abs(num) >= bound * den)


def observe(symbol, days, quotes, indices, disclosures):
    """quotes[日期] = 收盘、前收、复权因子、上限、下限。所有值已转同精度整数。"""
    index = benchmark(symbol)
    ordinary, times = RULES[index]
    end = days[-1]
    offsets = []
    recent = Counter()
    # 披露是独立的公开事实，行情中断只限制价格测算。
    for stamp in reversed(days[-10:]):
        clues = set(disclosures.get(stamp, ()))
        if stamp < EFFECTIVE or (stamp != end and "严重线索" in clues):
            break
        recent.update(clues)
    available = True
    for i in range(len(days) - 1, 0, -1):
        stamp, prev = days[i], days[i - 1]
        if stamp < EFFECTIVE:
            break
        if stamp != end and "严重线索" in disclosures.get(stamp, ()):
            break
        if stamp != end and disclosures.get(stamp):
            available = False
        if stamp not in quotes or prev not in quotes:
            break
        price, ref, factor, high, low = quotes[stamp]
        before, _, last_factor, *_ = quotes[prev]
        if not (0 < low <= price <= high < 999999 * 10**8 and low < ref < high
                and ref == before and factor and factor == last_factor):
            break
        num = (quotes[end][0] * indices[prev] - indices[end] * before) * 100
        offsets.append((stamp, num, before * indices[prev], available))
    bounds = [(3, ordinary, ordinary), (10, 100, 50), (30, 200, 70)]
    if index == "899050.BJ":
        bounds[1:] = [(10, 150, 60), (30, 300, 75)]
    windows = []
    for span, up, down in bounds:
        valid = [(s, n, d) for s, n, d, ok in offsets if span != 3 or ok]
        candidates = list(window(span, valid, up, down))
        for sign in (1, -1):
            side = [w for w in candidates if w.threshold * sign > 0]
            if side:
                windows.append(max(side, key=lambda w: (w.hit, w.points * sign)))
    return EventWatch(symbol=symbol, benchmark=index, windows=windows, usable=len(offsets),
                      clues=sorted(disclosures.get(end, ())), up=recent["向上"],
                      down=recent["向下"], required=times)


def keyed(rows, stamp):
    result = {}
    if not rows:
        raise Unavailable("行情批次缺失")
    for row in rows:
        code = row["ts_code"]
        if row["trade_date"] != stamp or not isinstance(code, str) or code in result:
            raise Unavailable("行情错日或重复")
        result[code] = row
    return result


def scan(query, anchor):
    start = anchor - timedelta(days=65)
    params = dict(start_date=start.strftime("%Y%m%d"), end_date=anchor.strftime("%Y%m%d"))
    cal = query("trade_cal", dict(params, exchange="SSE"), "cal_date,is_open", 1000)
    expected = {(start + timedelta(days=i)).strftime("%Y%m%d") for i in range(66)}
    if (len(cal) != len(expected) or {r["cal_date"] for r in cal} != expected
            or any(str(r["is_open"]) not in ("0", "1") for r in cal)):
        raise Unavailable("交易日历不完整")
    days = sorted(r["cal_date"] for r in cal if str(r["is_open"]) == "1")[-31:]
    if len(days) < 31 or days[-1] < EFFECTIVE:
        raise Unavailable("交易日或规则不足")
    indices = {}
    for index in RULES:
        rows = query("index_daily", dict(params, ts_code=index, start_date=days[0]),
                     "ts_code,trade_date,close,pre_close", 8000)
        prices = {r["trade_date"]: fixed(r["close"]) for r in rows if r["ts_code"] == index}
        if (len(rows) != len(days) or set(prices) != set(days) or not all(prices.values())
                or any(fixed(r["pre_close"]) != prices[p] for p, s in zip(days, days[1:])
                       for r in rows if r["trade_date"] == s)):
            raise Unavailable("基准缺失或不连续")
        indices[index] = prices

    history = defaultdict(dict)
    signals = defaultdict(lambda: defaultdict(set))
    for stamp in days:
        def request(source, fields, cap=6000):
            return query(source, {"trade_date": stamp}, "ts_code,trade_date," + fields, cap)

        daily = keyed(request("daily", "close,pre_close"), stamp)
        limits = keyed(request("stk_limit", "up_limit,down_limit", 5800), stamp)
        factors = keyed(request("adj_factor", "adj_factor"), stamp)
        # 三所 A 股市场的保守下限，源截短时不以幸存证券冒充完整市场。
        codes = {s for s in daily if benchmark(s)}
        if len(codes) < 5000 or len(codes & limits.keys() & factors.keys()) < len(codes) * 0.98:
            raise Unavailable("行情批次缺失")
        valid = 0
        for code, r in daily.items():
            if benchmark(code):
                limit = limits.get(code, {})
                history[code][stamp] = (
                    fixed(r["close"]), fixed(r["pre_close"]), fixed(factors.get(code, {}).get("adj_factor")),
                    fixed(limit.get("up_limit")), fixed(limit.get("down_limit")))
                price, ref, factor, high, low = history[code][stamp]
                if 0 < low <= price <= high < 999999 * 10**8 and low < ref < high and factor:
                    valid += 1
        if valid < len(codes) * 0.98:
            raise Unavailable("行情批次缺失")
        public = request("top_list", "reason", 10000)
        if not public:
            raise Unavailable("披露线索无效")
        for row in public:
            if row["trade_date"] != stamp or not isinstance(row["reason"], str):
                raise Unavailable("披露线索无效")
            code = row["ts_code"]
            idx = benchmark(code)
            if idx and (direction := clue(row["reason"], idx)):
                signals[code][stamp].add(direction)
    watched = []
    short = usable = 0
    for code in sorted(history.keys() | signals.keys()):
        entry = observe(code, days, history[code], indices[benchmark(code)], signals[code])
        if entry.usable:
            usable += 1
        if entry.usable < 30:
            short += 1
        if entry.windows or entry.clues or max(entry.up, entry.down) >= entry.required - 1:
            watched.append(entry)
    if not usable:
        raise Unavailable("无完整行情窗口")
    return MoveScan(session=day(days[-1]), covered=len(history.keys() | signals.keys()),
                    incomplete=short, watches=watched)
