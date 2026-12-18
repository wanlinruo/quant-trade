"""盘前涨跌停价：当日 Tushare stk_limit 写入仓库并发布给盘中进程（D-19）。

Tushare 文档（doc_id=183）：stk_limit「每个交易日 9 点左右更新当日股票涨跌停价格」。
QMT `get_full_tick` 不给涨跌停价，所以模拟盘、影子盘、实盘的盘中涨停价与回测
同源——都读 `price_limits_daily`；Windows 行情网关读不到仓库，改读 Redis 上的同一份值。
取不到就是取不到：不按板块档位自算，也不拿 QMT 顶替。
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta

import polars as pl
import structlog

from qsys.data import schema
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.live.config import StreamConfig
from qsys.live.transport import Transport

log = structlog.get_logger(__name__)

# 当日条数低于上一交易日的这个比例，视为尚未发布完整，不写半张表
COMPLETE_RATIO = 0.9


def publish_key(streams: StreamConfig, day: date) -> str:
    return f"{streams.price_limits}:{day:%Y%m%d}"


def sanitize_pre_close_expr(column: str = "pre_close", *, alias: str = "pre_close") -> pl.Expr:
    """将 pre_close 规范化为正有限 Float64；null/NaN/inf/<=0 统一清洗为 null (#867)。"""
    raw_pc = pl.col(column).cast(pl.Float64, strict=False)
    return (
        pl.when(raw_pc.is_not_null() & raw_pc.is_finite() & (raw_pc > 0.0))
        .then(raw_pc)
        .otherwise(pl.lit(None, dtype=pl.Float64))
        .alias(alias)
    )


def _confirmed_bj_listings(provider, invalid: pl.DataFrame, day: date) -> bool:
    """只隔离已实测的首日特殊值，不能将任意零跌停价解释为无限价。"""
    for row in invalid.iter_rows(named=True):
        if (not re.fullmatch(r"[0-9]{6}\.BJ", row["symbol"] or "")
                or (row["limit_up"], row["limit_down"]) != (99999.99, 0.0)):
            return False
    basic = provider.stock_basic("L")
    if basic.is_empty():
        return False
    symbols = invalid["symbol"].to_list()
    matches = basic.filter(pl.col("ts_code").is_in(symbols))
    return (
        matches.height == len(symbols)
        and matches["ts_code"].n_unique() == len(symbols)
        and all(value == day.strftime("%Y%m%d") for value in matches["list_date"])
    )


def sync_premarket_limits(
    provider, warehouse: Warehouse, transport: Transport, streams: StreamConfig, day: date,
    *, progress: dict[str, object] | None = None,
) -> bool:
    """取一次当日 stk_limit；完整则写仓库并发布，返回 True。"""
    raw = provider.stk_limit(day)
    if raw.height == 0:
        log.info("premarket_limits.not_published", day=str(day))
        return False
    if "pre_close" in raw.columns:
        pre_close_expr = sanitize_pre_close_expr("pre_close", alias="pre_close")
    else:
        log.warning("premarket_limits.pre_close_missing", day=str(day), rows=raw.height)
        pre_close_expr = pl.lit(None, dtype=pl.Float64).alias("pre_close")

    frame = raw.select(
        pl.col("ts_code").cast(pl.Utf8).alias("symbol"),
        pl.col("trade_date").cast(pl.Utf8).str.strptime(pl.Date, "%Y%m%d", strict=False).alias("dt"),
        # 优先写入 stk_limit 直取 pre_close；缺失或非法行保留 null，绝不阻断涨跌停价发布 (#867)
        pre_close_expr,
        pl.col("up_limit").cast(pl.Float64).alias("limit_up"),
        pl.col("down_limit").cast(pl.Float64).alias("limit_down"),
    ).filter(pl.col("dt") == day)

    if frame.height == 0:
        log.warning("premarket_limits.empty_for_day", day=str(day), raw_rows=raw.height)
        return False

    if any(not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", symbol or "") for symbol in frame["symbol"]):
        log.warning("premarket_limits.invalid_symbol", day=str(day))
        return False

    if frame["symbol"].n_unique() != frame.height:
        dup_syms = (
            frame.group_by("symbol").len().filter(pl.col("len") > 1)["symbol"].to_list()[:5]
        )
        log.warning(
            "premarket_limits.duplicate_symbols",
            day=str(day),
            rows=frame.height,
            unique_symbols=frame["symbol"].n_unique(),
            sample=dup_syms,
        )
        return False

    query = WarehouseQuery(warehouse)
    previous = query.price_limits(None, day - timedelta(days=30), day - timedelta(days=1))
    expected = (previous.filter(pl.col("dt") == previous["dt"].max()).height
                if previous.height else 0)
    invalid_limits = frame.filter(
        pl.col("limit_up").is_null()
        | ~pl.col("limit_up").is_finite()
        | pl.col("limit_down").is_null()
        | ~pl.col("limit_down").is_finite()
        | (pl.col("limit_down") <= 0.0)
        | (pl.col("limit_down") >= pl.col("limit_up"))
    )
    excluded = invalid_limits["symbol"].to_list()
    if excluded:
        if not _confirmed_bj_listings(provider, invalid_limits, day):
            log.warning("premarket_limits.invalid_limit_bands", day=str(day),
                        invalid_rows=len(excluded), sample=excluded[:5])
            return False
        log.warning("premarket_limits.excluded_bj_listings", day=str(day),
                    source_rows=frame.height, symbols=excluded)
        frame = frame.filter(~pl.col("symbol").is_in(excluded))

    if frame.is_empty() or frame.height < expected * COMPLETE_RATIO:
        log.warning("premarket_limits.incomplete", day=str(day), rows=frame.height,
                    previous_rows=expected)
        return False

    pc_nulls = frame["pre_close"].null_count()
    if "pre_close" in raw.columns and pc_nulls > 0:
        log.warning(
            "premarket_limits.pre_close_incomplete",
            day=str(day),
            null_rows=pc_nulls,
            total_rows=frame.height,
        )
    existing = query.price_limits(None, date(day.year, 1, 1), date(day.year, 12, 31))
    current = existing.filter(pl.col("dt") == day)
    if not set(current["symbol"]).issubset(frame["symbol"]):
        log.warning("premarket_limits.would_drop_symbols", day=str(day))
        return False
    merged = (
        pl.concat([existing.filter(pl.col("dt") != day), frame], how="vertical_relaxed")
        .sort(["symbol", "dt"]).select(schema.PRICE_LIMITS_DAILY.names)
    )
    warehouse.write("price_limits_daily",
                    merged.to_arrow().cast(schema.PRICE_LIMITS_DAILY), year=day.year)
    transport.set_key(publish_key(streams, day), json.dumps({
        row["symbol"]: [row["limit_up"], row["limit_down"]]
        for row in frame.iter_rows(named=True)
    }))
    if progress is not None and excluded:
        progress.update(source_rows=frame.height + len(excluded), excluded_bj_listings=excluded)
    log.info("premarket_limits.synced", day=str(day), rows=frame.height)
    return True


def run_premarket_limits(
    provider, warehouse: Warehouse, transport: Transport, streams: StreamConfig, day: date,
    *, deadline: datetime, interval: timedelta = timedelta(minutes=1),
    progress: dict[str, object] | None = None,
    now: Callable[[], datetime] = datetime.now,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """重试到 `deadline`；成功返回 0，到点仍未取到完整数据返回 1。"""
    while True:
        try:
            if sync_premarket_limits(
                provider, warehouse, transport, streams, day, progress=progress,
            ):
                return 0
        except Exception as exc:  # 单次接口失败继续重试，到点仍失败再报错
            log.warning("premarket_limits.attempt_failed", day=str(day), error=str(exc))
        if now() + interval > deadline:
            log.error("premarket_limits.gave_up", day=str(day), deadline=str(deadline))
            return 1
        sleep(interval.total_seconds())
