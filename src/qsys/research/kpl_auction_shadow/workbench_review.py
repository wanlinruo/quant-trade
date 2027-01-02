"""盘后分钟重建。仅消费已冻结样本，不向终筛或交易回传数据。"""
from fractions import Fraction
from statistics import median

import polars as pl

from . import tail_screen as screen

CLOCKS = ("09:32", "09:35", "09:40", "09:45", "10:00", "14:30", "14:55", "14:57", "15:00")
MINUTES = tuple(f"{m // 60:02}:{m % 60:02}" for m in (*range(570, 691), *range(781, 901)))


def valid_bars(frame, day):
    """右端时标精确匹配；重复分钟整日拒绝，不按先后挑一条。"""
    if frame.schema["ts"].time_zone or frame.schema["visible_at"].time_zone:
        raise ValueError("分钟时区异常")
    bars = frame.with_columns(pl.col("ts").dt.strftime("%H:%M").alias("clock"))
    stamp = pl.col("ts")
    if bars.filter(((stamp.dt.date() == day) & (stamp == stamp.dt.truncate("1m"))
                    & (stamp == pl.col("visible_at")) & (pl.col("source") == "qmt")
                    & pl.col("clock").is_in(MINUTES)).fill_null(False)).height != bars.height:
        raise ValueError("分钟来源或时间异常")
    if bars.select("symbol", "clock").is_duplicated().any():
        raise ValueError("分钟重复")
    return bars


def _bounds(hit, seen, n):
    return Fraction(hit, n), Fraction(hit + n - seen, n)


def _ge(bounds, threshold):
    return True if bounds[0] >= threshold else False if bounds[1] < threshold else None


def _leaders(pool, stocks, groups, market, prices, early, joint, higher, green, known):
    # 最强归属须在剔除个股后仍达标。先比较全部归属，再判断是否在原榜前五。
    top = {x.code for x in market.ranking[:5] if x.strong}
    uncertain = len(market.ranking) < 5 or any(x.strong is None for x in market.ranking[:5])
    returns = {s: Fraction(prices[s] - stocks[s].auction, stocks[s].auction) for s in joint}
    leaders = []
    for s in pool:
        if s not in joint or not early.get(s):
            uncertain = True
            continue
        n = len(stocks) - 1
        seen = len(joint) - 1
        if not n or seen * 10 <= n * 9:
            uncertain = True
            continue
        low, high = _bounds(len(higher) - int(s in higher), seen, n)
        matches = []
        unknown = False
        for code in stocks[s].themes:
            members = groups[code] - {s}
            size = len(members)
            if size < 20:
                continue
            peers = members & joint
            if len(peers) * 10 <= size * 9:
                unknown = True
                continue
            rise, ceiling = _bounds(len(peers & higher), len(peers), size)
            up, best = _bounds(len(members & green), len(members & known), size)
            if rise >= Fraction(3, 5) and rise - high >= Fraction(3, 20) and up >= Fraction(1, 2):
                matches.append((-rise, code))
            elif ceiling >= Fraction(3, 5) and ceiling - low >= Fraction(3, 20) and best >= Fraction(1, 2):
                unknown = True
        if not matches:
            uncertain |= unknown
            continue
        code = min(matches)[1]
        if code in top and s in higher and s in green and early[s] > stocks[s].auction:
            edge = returns[s] - median(returns[x] for x in groups[code] & joint if x != s)
            if edge >= Fraction(1, 100):
                leaders.append(dict(symbol=s, code=code, change=float(returns[s]), edge=float(edge * 100)))
    if len(market.ranking) < 5 or (not leaders and uncertain):
        return None
    return sorted(leaders, key=lambda x: (-x["edge"], x["symbol"]))


def _budget(regime, auction, up, rise, leaders, previous, lock):
    # 上下界跨门槛时保持未知；过热分歧取两档压力上限，均不得抬高基础额度。
    hot = _ge(auction, Fraction(3, 4))
    diff = up[0] - auction[1], up[1] - auction[0]
    support = _ge(diff, 0)
    repairs = (_ge(diff, Fraction(1, 5)), _ge(rise, Fraction(1, 2)))
    repair = False if False in repairs else None if None in repairs else True
    if lock:
        return [0, 0], False
    if lock is None or hot is None or (hot and support is None):
        return None, False
    cap = None
    if regime == "strong":
        if support or leaders:
            cap = 90
        elif support is False and leaders == []:
            cap = 50
    elif regime == "neutral" and repair is not None:
        if not (previous and repair and leaders is None):
            cap = 50
    elif regime == "frozen" and repair is not None:
        if previous and repair:
            cap = 30
        elif leaders:
            cap = 10
        elif leaders == []:
            if repair:
                # 首次明确修复但无局部支持，仅等待下一采样点，保留连续性。
                return None, True
            cap = 0
    if cap is None:
        return None, False
    return ([min(cap, 30), min(cap, 50)] if hot and not support else [cap, cap]), repair


def aggregate(frame, sample, calendar, snap, names, fade, result, cents):
    stocks, groups = screen._index(sample, calendar)
    bars = valid_bars(frame.filter(pl.col("symbol").is_in(list(stocks))), sample.session)
    valid = pl.all_horizontal([pl.col(k).is_finite() & (pl.col(k) > 0) for k in ("close", "volume", "amount")])
    quotes = {k: {} for k in (*CLOCKS, "09:31", "14:45")}
    for clock, s, close in bars.filter(valid & pl.col("clock").is_in(list(quotes))).select(
            "clock", "symbol", "close").iter_rows():
        price = cents(close)
        if price and (not stocks[s].upper or price <= stocks[s].upper):
            quotes[clock][s] = price
    books = snap["pools"]
    symbols = set().union(*books.values(), (r.symbol for r in result.rows))
    # 收盘竞价内可有明确的量额双零。金额分母要求全日完整，不把缺行当零。
    amount, volume = pl.col("amount"), pl.col("volume")
    reported = (amount.is_finite() & volume.is_finite()
                & (((amount > 0) & (volume > 0)) | ((amount == 0) & (volume == 0))))
    amounts = dict(bars.filter(reported & pl.col("symbol").is_in(list(symbols))).group_by("symbol").agg(
        pl.col("amount").sum().alias("total"), pl.len().alias("count")
    ).filter(pl.col("count") == len(MINUTES)).select("symbol", "total").iter_rows())
    metrics = {}
    ranks = {x.code: i for i, x in enumerate(result.freeze.ranking, 1)} if result.freeze else {}
    frozen = {r.symbol: ranks.get(r.sector) for r in result.rows}
    for s in sorted(symbols):
        close, prior = quotes["15:00"].get(s), quotes["14:45"].get(s)
        pc = stocks[s].previous_close if s in stocks else None
        metrics[s] = dict(day_change=close / pc - 1 if close and pc else None,
                          recent=close / prior - 1 if close and prior else None,
                          amount=amounts.get(s), rank=frozen.get(s))
    n = len(stocks)
    opened = {s for s, x in stocks.items() if x.auction and x.previous_close}
    auction = _bounds(sum(stocks[s].auction > stocks[s].previous_close for s in opened), len(opened), n)
    history = dict.fromkeys(books, False)
    points = []
    for i, clock in enumerate(CLOCKS):
        prices = {s: quotes[clock].get(s) for s in stocks}
        market = screen._market(stocks, groups, prices)
        known = {s for s in stocks if prices[s] and stocks[s].previous_close}
        joint = known & opened
        higher = {s for s in joint if prices[s] > stocks[s].auction}
        lower = {s for s in joint if prices[s] < stocks[s].auction}
        green = {s for s in known if prices[s] > stocks[s].previous_close}
        valid_point = len(joint) * 10 > n * 9
        sectors = [dict(code=x.code, name=names[x.code], size=x.members, seen=len(groups[x.code] & joint),
                        rise=float(x.rise), strong=x.strong) for x in market.ranking]
        prefix = fade[:i + 1]
        lock = True if "Y" in prefix else None if "?" in prefix else False
        signals = {}
        for book, pool in books.items():
            leaders = _leaders(pool, stocks, groups, market, prices, quotes["09:31"], joint,
                               higher, green, known) if valid_point else None
            cap = None
            if i < 4 and valid_point:
                cap, history[book] = _budget(snap["sentiment"]["regime"], auction,
                    _bounds(len(green), len(known), n), _bounds(len(higher), len(joint), n),
                    leaders, history[book], lock)
            else:
                history[book] = False
            signals[book] = dict(leaders=leaders, cap=cap)
        points.append(dict(clock=clock, seen=len(joint) if joint else None,
                           rise=len(higher) / n if valid_point else None,
                           fall=len(lower) / n if valid_point else None, locked=lock,
                           sectors=sectors, signals=signals))
    return dict(total=n, points=points, metrics=metrics)
