"""#882 单证券盘后回顾。只读本地来源，不订阅或读取实时行情。"""
from contextlib import closing
from datetime import date, datetime, time, timedelta
from math import isfinite
import json
import os
import re
from pathlib import Path
from threading import Lock
from time import monotonic

import structlog

from qsys.data.board.concept_drilldown import _first_seal
from qsys.data.events.snapshot import read
from qsys.data.pipeline.minute_repairs import expected_minute_times
from qsys.data.query import WarehouseQuery, minute_partition_files
from qsys.data.storage import Warehouse
from qsys.data.suspensions import full_day_suspensions
from qsys.webapp.contracts.base import LOCAL_TZ
from qsys.webapp.contracts.news import NewsView
from qsys.webapp.contracts.sector import SectorHistory, SectorResearch
from qsys.webapp.contracts.stock import (
    StockDay, StockLimit, StockLookup, StockMatch, StockPeer, StockResearch, StockTopic, StockUnavailable,
)
from qsys.webapp.queries.news import _local, read_news
from qsys.webapp.queries.sector import SectorQuery, _binding, _daytime, _write_window
from qsys.webapp.queries.sector_archive import APPROVED, _identity, _names, _runs
from qsys.webapp.queries.sector_sessions import FIRST_SESSION

_BUSY = Lock()
log = structlog.get_logger(__name__)
_YEARLY = ("trading_calendar", "security_status_daily", "suspend_daily",
           "tushare_daily", "moneyflow_daily", "limit_list_daily")


def _versions(root: Path, day: date | None):
    # 与 WarehouseQuery 的年度 glob 和分钟分区优先级一致。拒绝目录和文件链接。
    files = {}
    tables = ("trading_calendar", "instruments", "security_name_history") if day is None else (
        *_YEARLY, "instruments", "security_name_history", "minute_bars")
    for table in tables:
        base = root / table
        if not base.exists() and not base.is_symlink():
            continue
        files[base] = _identity(base, directory=True)
        if table in _YEARLY:
            for year in base.glob("year=*"):
                files[year] = _identity(year, directory=True)
                path = year / "part.parquet"
                if path.exists() or path.is_symlink():
                    files[path] = _identity(path)
        elif table == "minute_bars":
            for raw in minute_partition_files(base, day, day):
                path = Path(raw)
                for parent in path.relative_to(base).parents:
                    files[base / parent] = _identity(base / parent, directory=True)
                files[path] = _identity(path)
        else:
            files[base / "part.parquet"] = _identity(base / "part.parquet")
    return files


def _review(sector, day, symbol, version, collect):
    if day not in APPROVED and day < FIRST_SESSION:
        if version is not None:
            raise ValueError("no reviewed session")
        return collect(None)

    # 在板块读上下文内组合各源。退出时还会复核同步、质检、看板与时限，通过才允许使用返回值。
    combined = []

    def gather(data):
        if (data.day != day or data.review.day != day or not data.version or data.version != data.review.version
                or version is not None and data.version != version):
            raise ValueError("changed session")
        combined.append((data.version, collect(data.review)))

    page = sector.history_for_stock(day, symbol, gather)
    if (not isinstance(page, SectorHistory) or page.requested != day.isoformat()
            or day != page.selected_day or day not in page.days or not isinstance(page.result, SectorResearch)
            or len(combined) != 1 or combined[0][0] != page.result.version):
        raise ValueError("unverified session")
    return combined[0][1]


def _valid_bar(r):
    return (all(v is not None and isfinite(v) for v in
                (r["open"], r["high"], r["low"], r["close"], r["amount"], r["volume"]))
            and 0 < r["low"] <= min(r["open"], r["close"])
            and max(r["open"], r["close"]) <= r["high"] and min(r["volume"], r["amount"]) >= 0)


def _minutes(query, symbol, day, daily, missing):
    grid = expected_minute_times(day)
    rows = query.minute_bars([symbol], grid[0], grid[-1]).to_dicts()
    # QMT 竞价占位可能使用昨收。仅对有成交的分钟核验日线四价。
    traded = [r for r in rows if r["volume"] and r["volume"] > 0]
    if (not traded or [r["dt"] for r in rows] != grid
            or not all(r["symbol"] == symbol and _valid_bar(r) and (r["volume"] > 0) == (r["amount"] > 0)
                       for r in rows)
            or (traded[0]["open"], max(r["high"] for r in traded), min(r["low"] for r in traded), traded[-1]["close"])
            != (daily.open, daily.high, daily.low, daily.close)):
        missing["minutes"] = "仅展示完整 241 根且量额有效、四价与日线一致的 QMT 分时，首笔成交较晚时可能不展示"
        return {}
    return dict(minutes=[(r["dt"].strftime("%H:%M"), r["close"], r["amount"]) for r in rows],
                amount_diff=sum(r["amount"] for r in rows) - daily.amount,
                volume_diff=sum(r["volume"] for r in rows) - daily.volume)


def _change(row):
    # 和板块涨跌方向共用同一对收盘价，避免独立的 pct_change 在版本未变时偏离。
    pre = row["pre_close"]
    if pre is None or not isfinite(pre) or pre <= 0:
        return None
    return round((row["close"] - pre) * 100 / pre, 4)


def _topics(query, review, symbol, daily, missing):
    if review is None:
        missing["topics"] = "该日不在板块复盘的核验范围"
        return {}
    members = {s.symbol: s for s in review.stocks}
    stock = members.get(symbol)
    if stock is None:
        missing["topics"] = "未匹配当日有效概念成员，不能据此断定无题材"
        return {}
    if stock.amount != daily.amount:
        raise ValueError("sector amount mismatch")
    topics = [StockTopic(code=c.code, name=c.name, valid=c.valid, advancing=c.advancing,
                         up=c.metrics.up.value, broken=c.metrics.broken.value, rank=c.metrics.up.rank)
              for c in review.concepts if c.code in stock.concepts]
    # 仅在同一审定榜的涨炸股及代表股中比较，不把它们当作完整成分。
    codes = set(stock.concepts)
    peers = {s.symbol: s for s in review.stocks if codes.intersection(s.concepts) and s.name}
    seen = set()
    matches = []
    for row in query.tushare_daily(list(peers), daily.dt, daily.dt,
                                   columns=["symbol", "dt", "amount", "close", "pre_close"]).to_dicts():
        key = row["symbol"]
        peer = peers[key]
        if key in seen or row["dt"] != daily.dt or row["amount"] != peer.amount:
            raise ValueError("peer mismatch")
        seen.add(key)
        change = _change(row)
        if change is not None:
            matches.append(StockPeer(symbol=key, name=peer.name, change=change,
                                     concepts=sorted(codes.intersection(peer.concepts))))
    return dict(topics=topics, total=len(review.concepts), peers=sorted(matches, key=lambda x: (-x.change, x.symbol)))


def _events(news_root, symbol, day, missing):
    result = {}
    feed = read_news(news_root, day)
    if isinstance(feed, NewsView) and feed.day == day and feed.as_of.astimezone(LOCAL_TZ).date() == day:
        result["news"] = [(item.article.title, item.article.link) for item in feed.items
                          if item.article and not item.article.withdrawn and symbol in item.article.symbols
                          and item.available <= feed.as_of and _local(item.article.published)[:10] == day.isoformat()]
        if feed.truncated:
            missing["news"] = "当日资讯视图有截断，仅展示已核关联"
    else:
        missing["news"] = "当日资讯不可用"
    location = os.environ.get("QSYS_EVENTS_ROOT")
    if not location:
        missing["events"] = "公司事件快照未配置"
    else:
        try:
            events = read(Path(location))
            batches = [b for b in events.batches if b.announced == day]
            if not batches:
                missing["events"] = "所选公告日不在快照覆盖范围"
            elif any(b.error for b in batches):
                missing["events"] = "当日公告采集存在失败，仅展示成功批次"
            result["disclosures"] = [(b.announced, g.kind, g.stage) for b in batches
                                     if not b.error for g in b.items if g.symbol == symbol]
            if events.scan and events.scan.session == day:
                result["watch"] = next((w for w in events.scan.watches if w.symbol == symbol), None)
        except (OSError, RuntimeError, ValueError, OverflowError):
            missing["events"] = "公司事件快照不可用"
    if not result.get("watch"):
        missing["watch"] = "无该交易日可核验的异动快照，不能据此排除异动"
    return result


def _prices(query, symbol, day, review, missing):
    sessions = query.trading_calendar(day, day).to_dicts()
    if len(sessions) != 1 or sessions[0]["dt"] != day or sessions[0]["is_open"] is not True:
        return StockUnavailable(reason="交易日历缺失或所选日未开市")
    master, = (r for r in query.instruments().to_dicts() if r["symbol"] == symbol)
    if master["list_date"] is None or day < master["list_date"]:
        return StockUnavailable(reason="尚未上市或缺少上市日期")
    if master["delist_date"] and day >= master["delist_date"]:
        return dict(status=f"已退市 · {master['delist_date']}", name=None)
    # _review 在同日、同版本的完整归档核验内调用。复用已绑定的显示名，避免二次裁决。
    matched = [s.name for s in review.stocks if s.symbol == symbol] if (
        review is not None and review.day == day and day in APPROVED and review.reviewed_at
    ) else []
    if matched:
        name, = matched
        if not name:
            raise ValueError("missing reviewed name")
    else:
        names, _ = _names(query.security_name_history([symbol]), day, {symbol: None})
        name = names[symbol]
    status, = query.security_status_daily([symbol], day, day).to_dicts()
    if status["dt"] != day or status["symbol"] != symbol or status["is_suspended"] is None:
        raise ValueError("status unavailable")
    start = max(master["list_date"], day - timedelta(days=120))
    rows = query.tushare_daily([symbol], start, day).to_dicts()
    stamps = [r["dt"] for r in rows]
    # 此标志表示当天有停牌事件，临停后复牌仍可能存在有效成交。
    if status["is_suspended"]:
        events = query.suspensions([symbol], day, day)
        if "S" not in events["suspend_type"].to_list():
            raise ValueError("missing suspension evidence")
        if full_day_suspensions(events).height:
            same_day = [r for r in rows if r["dt"] == day]
            if same_day and (len(same_day) != 1 or same_day[0]["volume"] != 0 or same_day[0]["amount"] != 0):
                raise ValueError("full day suspension conflicts with daily")
            return dict(status="当日停牌", name=name)
    if not rows or stamps != sorted(set(stamps)) or stamps[-1] != day:
        return StockUnavailable(reason="所选日期原始日线缺失或重复，未切换至其他交易日")
    candles = []
    for r in rows[-45:]:
        if r["symbol"] != symbol or r["dt"] < start or not _valid_bar(r):
            raise ValueError("invalid daily bar")
        values = {k: r[k] for k in StockDay.model_fields}
        values["pct_change"] = _change(r)
        if values["factor"] is not None and values["factor"] <= 0:
            values["factor"] = None
        candles.append(StockDay(**values))
    daily = candles[-1]
    label = "ST" if status["is_st"] else "盘后"
    if status["is_suspended"]:
        if min(daily.volume, daily.amount) <= 0:
            raise ValueError("inconsistent suspension")
        label += " · 曾停牌"
    result = dict(status=label, name=name, candles=candles, daily=daily)
    result.update(_minutes(query, symbol, day, daily, missing))
    result.update(_topics(query, review, symbol, daily, missing))
    money = query.moneyflow([symbol], day, day).to_dicts()
    if len(money) == 1 and money[0]["symbol"] == symbol and money[0]["dt"] == day:
        r = money[0]
        result["flow"] = r["net_mf_amount"]
        buckets = [(r[f"buy_{k}_amount"], r[f"sell_{k}_amount"]) for k in ("elg", "lg", "md", "sm")]
        result["buckets"] = [buy - sell if buy is not None and sell is not None else None for buy, sell in buckets]
    else:
        missing["flow"] = "同日资金明细缺失或重复"
    limits = query.limit_list([symbol], day, day).to_dicts()
    if len(limits) == 1 and limits[0]["limit_type"] in ("U", "Z"):
        r = limits[0]
        if r["dt"] != day or r["symbol"] != symbol:
            raise ValueError("limit mismatch")
        first = _first_seal(r["first_time"], day)
        result["limit"] = StockLimit(kind=r["limit_type"], first=first.isoformat() if first else None,
                                     height=r["limit_times"] if r["limit_type"] == "U" else None,
                                     opens=r["open_times"])
    else:
        missing["limit"] = "未匹配唯一涨停或炸板记录，不推断是否触板"
    return result


def research(sector: SectorQuery, news_root: Path | None, symbol: str, day: date, version: str | None):
    now = datetime.now(LOCAL_TZ)
    if day > now.date() or (day == now.date() and now.time() < time(15, 5)):
        return StockUnavailable(reason="仅支持已经收盘的历史交易日")
    if (_write_window(now) and not _daytime(now)) or not _BUSY.acquire(blocking=False):
        return StockUnavailable(reason="数据正在更新或核验中，请稍后重试")
    try:
        deadline = monotonic() + 22
        binding = _binding(sector.warehouse.root)
        before = _versions(binding[0], day)

        def collect(review):
            missing = {}
            query = WarehouseQuery(Warehouse(binding[0]))
            with closing(query._con):
                values = _prices(query, symbol, day, review, missing)
            if isinstance(values, StockUnavailable):
                return values
            extra = _events(news_root, symbol, day, missing)
            return dict(version=review.version if review else None, missing=missing, **values, **extra)

        combined = _review(sector, day, symbol, version, collect)
        if isinstance(combined, StockUnavailable):
            return combined
        if before != _versions(binding[0], day) or binding != _binding(sector.warehouse.root):
            raise ValueError("changed inputs")
        end = datetime.now(LOCAL_TZ)
        if (end.date() != now.date() or monotonic() >= deadline or _daytime(now) != _daytime(end)
                or _write_window(end) and not _daytime(end)):
            raise TimeoutError
        return StockResearch(symbol=symbol, day=day, checked=end, **combined)
    except Exception as exc:
        log.warning("stock.unavailable", day=day.isoformat(), error_type=type(exc).__name__)
        return StockUnavailable(reason="证券、日期、板块版本或收盘数据未通过核验，请稍后从来源页重试")
    finally:
        _BUSY.release()


def _closed_day(query, now, session):
    end = session or now.date()
    if end > now.date() or end.year < 1990:
        raise ValueError("invalid session")
    rows = query.trading_calendar(end - timedelta(days=31), end).rows(named=True)
    calendar = {}
    for row in rows:
        day = row["dt"]
        if day in calendar or type(row["is_open"]) is not bool:
            raise ValueError("invalid calendar")
        calendar[day] = row["is_open"]
    if session and not calendar[session]:
        raise ValueError("closed source session")
    for offset in range(32):
        day = end - timedelta(days=offset)
        if calendar[day] and (day < now.date() or now.time() >= time(15, 5)):
            return day
    raise ValueError("no close")


def _sync_snapshot(root, day, now):
    observed = {}
    records = _runs(root, (day,), now.date(), monotonic() + 3, observed=observed)[day]
    attempts = [json.loads(raw) for raw in records.values()]
    latest = max(attempts, key=lambda run: run["started_at"])
    if (latest["session"] != day.isoformat() or latest["status"] != "succeeded"
            or latest["finished_at"] > now.replace(tzinfo=None).isoformat()
            or any(run is not latest and run["finished_at"] >= latest["started_at"] for run in attempts)):
        raise ValueError("unverified sync")
    for table in ("instruments", "name_history", "bar_daily / state / reference"):
        step, = (s for s in latest["steps"] if s["table"] == table)
        if step["status"] != "succeeded" or type(step["rows"]) is not int or step["rows"] <= 0:
            raise ValueError("incomplete reference")
    return observed


def _matches(query, instruments, day, term):
    # 用有效区间逐股隔离歧义。主表的最新名称不参与历史简称匹配。
    master = {}
    for row in instruments.iter_rows(named=True):
        symbol = row["symbol"]
        master[symbol] = None if symbol in master else row
    exact = re.fullmatch(r"[0-9]{6}(?:\.(?:SH|SZ|BJ))?", term)
    if exact and any((not r or not r["list_date"]) for s, r in master.items() if term in (s, s[:6])):
        raise ValueError("ambiguous master")
    candidates = {s for s, r in master.items() if r and re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", s)
                  and (not exact or term in (s, s[:6])) and r["list_date"] and r["list_date"] <= day
                  and (not r["delist_date"] or day < r["delist_date"])}
    names, seen, invalid = {}, set(), set()
    history = query.security_name_history(sorted(candidates) if exact else None)
    if not exact and history.is_empty():
        raise ValueError("empty history")
    for row in history.select("symbol", "name", "start_date", "end_date").iter_rows():
        symbol, name, start, end = row
        if symbol not in candidates:
            continue
        if not start or (end and end < start):
            invalid.add(symbol)
        elif start <= day and (not end or day <= end):
            if row in seen or not name or not name.strip() or names.setdefault(symbol, name) != name:
                invalid.add(symbol)
            seen.add(row)
    # 同日主表只交叉核对，不能填补历史名称。
    invalid.update(s for s, n in names.items() if master[s]["name"] != n)
    if exact and candidates - (names.keys() - invalid):
        raise ValueError("unverified security")
    matches = [StockMatch(symbol=s, name=n) for s, n in names.items()
               if s not in invalid and (exact or term in n.upper())]
    return sorted(matches, key=lambda x: (x.name.upper() != term, x.symbol))[:10]


_LOOKUP_BUSY = Lock()


def lookup(sector, term, session=None):
    if sector is None:
        return StockUnavailable(reason="未配置个股研究数据源")
    now = datetime.now(LOCAL_TZ)
    if (_write_window(now) and not _daytime(now)) or not _LOOKUP_BUSY.acquire(blocking=False):
        return StockUnavailable(reason="股票名录正在更新或核验，请稍后重试")
    try:
        binding = _binding(sector.warehouse.root)
        before = _versions(binding[0], None)
        query = WarehouseQuery(Warehouse(binding[0]))
        with closing(query._con):
            day = _closed_day(query, now, session)
            if session and day != _closed_day(query, now, None):
                return StockUnavailable(reason="来源快照已过期，请刷新")
            instruments = query.instruments()
            if set(instruments["as_of"].to_list()) != {day}:
                raise ValueError("stale instruments")
            sync = _sync_snapshot(sector.runs, day, now)
            items = _matches(query, instruments, day, term)
            if session and not items:
                return StockUnavailable(reason="未核实该证券在研究日的 A 股身份")
        if sync != _sync_snapshot(sector.runs, day, now):
            raise ValueError("sync changed")
        end = datetime.now(LOCAL_TZ)
        expires = min(now + timedelta(seconds=30), now.replace(second=0, microsecond=0) + timedelta(minutes=1))
        if (before != _versions(binding[0], None) or binding != _binding(sector.warehouse.root)
                or not now <= end < expires):
            raise ValueError("lookup changed")
        return StockLookup(day=day, items=items, expires=expires)
    except Exception as exc:
        log.warning("stock.lookup_unavailable", error_type=type(exc).__name__)
        return StockUnavailable(reason="交易日历或证券名录未通过核验，请稍后重试")
    finally:
        _LOOKUP_BUSY.release()
