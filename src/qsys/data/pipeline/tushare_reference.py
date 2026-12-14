"""Tushare 参考事实落库。

外部值只做列名、日期和明确单位换算；不反推、不填充。分区表按年合并，
无分区表原子覆盖。每日同步的接线适配器位于 ``tushare_sync``。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date

import polars as pl
import structlog

from qsys.data import schema
from qsys.data.pipeline.premarket import sanitize_pre_close_expr
from qsys.data.storage import Warehouse
from qsys.data.pipeline.suspension_audit import (
    SuspensionAudit, apply_observed_suspensions,
)
from qsys.markets.ashare import board_of

log = structlog.get_logger(__name__)


def _merge_write(warehouse: Warehouse, dataset: str, frame: pl.DataFrame,
                 arrow_schema, keys: list[str], reader) -> int:
    if frame.height == 0:
        return 0
    total = 0
    for year in sorted({day.year for day in frame["dt"].to_list()}):
        lo, hi = date(year, 1, 1), date(year, 12, 31)
        chunk = frame.filter(pl.col("dt").is_between(lo, hi))
        merged = (
            pl.concat([reader(lo, hi), chunk], how="vertical_relaxed")
            .unique(subset=keys, keep="last", maintain_order=True)
            .sort(keys)
            .select(arrow_schema.names)
        )
        warehouse.write(dataset, merged.to_arrow().cast(arrow_schema), year=year)
        total += chunk.height
    return total


def _replace_days(warehouse: Warehouse, dataset: str, frame: pl.DataFrame,
                  arrow_schema, days: Sequence[date], reader) -> int:
    """以本次响应完整替换指定日期；上游撤销的行也会从本地消失。"""
    target = set(days)
    for year in sorted({day.year for day in target}):
        year_days = {day for day in target if day.year == year}
        lo, hi = date(year, 1, 1), date(year, 12, 31)
        outside = reader(lo, hi).filter(~pl.col("dt").is_in(list(year_days)))
        chunk = (frame.filter(pl.col("dt").is_in(list(year_days)))
                 if frame.height else pl.from_arrow(arrow_schema.empty_table()))
        merged = pl.concat([outside, chunk], how="vertical_relaxed").select(
            arrow_schema.names
        )
        warehouse.write(dataset, merged.sort(["dt", "symbol"]).to_arrow().cast(
            arrow_schema
        ), year=year)
    return frame.height


def _date_expr(column: str) -> pl.Expr:
    return (
        pl.col(column)
        .cast(pl.Utf8)
        .str.replace_all("-", "")
        .str.strptime(pl.Date, "%Y%m%d", strict=False)
    )


def ingest_price_limits(provider, warehouse: Warehouse, days: Sequence[date]) -> int:
    from qsys.data.query import WarehouseQuery

    frames = []
    for day in days:
        raw = provider.stk_limit(day)
        if raw.height:
            # 优先取 stk_limit 直取 pre_close；若响应缺该列或含部分空/非法行，按规范化
            # (symbol, dt) 逐行回退 tushare.daily.pre_close，且绝不覆盖已有非空源值 (#867)。
            pre_close_expr = (
                sanitize_pre_close_expr("pre_close", alias="pre_close")
                if "pre_close" in raw.columns
                else pl.lit(None, dtype=pl.Float64).alias("pre_close")
            )
            norm = raw.select(
                pl.col("ts_code").cast(pl.Utf8).alias("symbol"),
                _date_expr("trade_date").alias("dt"),
                pre_close_expr,
                pl.col("up_limit").cast(pl.Float64).alias("limit_up"),
                pl.col("down_limit").cast(pl.Float64).alias("limit_down"),
            )
            if norm.unique(subset=["symbol", "dt"]).height != norm.height:
                exact_dedup = norm.unique(maintain_order=True)
                if exact_dedup.unique(subset=["symbol", "dt"]).height != exact_dedup.height:
                    conflict_syms = (
                        exact_dedup.group_by(["symbol", "dt"])
                        .len()
                        .filter(pl.col("len") > 1)["symbol"]
                        .to_list()[:5]
                    )
                    raise ValueError(
                        f"stk_limit has conflicting duplicate (symbol, dt) rows on {day}: "
                        f"{conflict_syms}"
                    )
                log.warning(
                    "price_limits.duplicate_stk_limit_rows",
                    day=str(day),
                    rows=norm.height,
                    unique_rows=exact_dedup.height,
                )
                norm = exact_dedup

            if norm["pre_close"].null_count() > 0:
                daily = provider.daily(day)
                if daily.height and {"ts_code", "trade_date", "pre_close"}.issubset(daily.columns):
                    daily_norm = daily.select(
                        pl.col("ts_code").cast(pl.Utf8).alias("symbol"),
                        _date_expr("trade_date").alias("dt"),
                        sanitize_pre_close_expr("pre_close", alias="_daily_pre_close"),
                    )
                    if daily_norm.unique(subset=["symbol", "dt"]).height != daily_norm.height:
                        log.warning(
                            "price_limits.duplicate_daily_keys",
                            day=str(day),
                            rows=daily_norm.height,
                            unique_keys=daily_norm.unique(subset=["symbol", "dt"]).height,
                        )
                        daily_norm = daily_norm.unique(
                            subset=["symbol", "dt"], keep="last", maintain_order=True
                        )
                    joined = norm.join(daily_norm, on=["symbol", "dt"], how="left")
                    mismatched = joined.filter(
                        pl.col("pre_close").is_not_null()
                        & pl.col("_daily_pre_close").is_not_null()
                        & ((pl.col("pre_close") - pl.col("_daily_pre_close")).abs() > 1e-6)
                    )
                    if mismatched.height > 0:
                        log.warning(
                            "price_limits.pre_close_mismatch",
                            day=str(day),
                            mismatched_rows=mismatched.height,
                            sample=mismatched["symbol"].to_list()[:5],
                        )
                    norm = joined.with_columns(
                        pl.coalesce(pl.col("pre_close"), pl.col("_daily_pre_close")).alias("pre_close")
                    ).drop("_daily_pre_close")
            frames.append(norm)
    if not frames:
        return 0
    query = WarehouseQuery(warehouse)
    written = _merge_write(
        warehouse, "price_limits_daily", pl.concat(frames), schema.PRICE_LIMITS_DAILY,
        ["symbol", "dt"], lambda lo, hi: query.price_limits(None, lo, hi),
    )
    log.info("price_limits.ingested", rows=written, days=len(days))
    return written


def ingest_suspensions(
    provider, warehouse: Warehouse, days: Sequence[date], *,
    on_observation: Callable[[SuspensionAudit], None] | None = None,
) -> int:
    from qsys.data.query import WarehouseQuery

    # 所有请求先成功，才开始该批次的写入；调用失败不当作成功空响应。
    frames = []
    for day in days:
        raw = provider.suspend_d(day)
        if not raw.height:
            frames.append(pl.from_arrow(schema.SUSPEND_DAILY.empty_table()))
            continue
        timing = (pl.col("suspend_timing").cast(pl.Utf8)
                  if "suspend_timing" in raw.columns else pl.lit(None, dtype=pl.Utf8))
        frames.append(raw.select(
            pl.col("ts_code").alias("symbol"),
            _date_expr("trade_date").alias("dt"),
            pl.col("suspend_type").cast(pl.Utf8), timing.alias("suspend_timing"),
        ))
    query = WarehouseQuery(warehouse)
    written = 0
    for day, frame in zip(days, frames, strict=True):
        previous = query.suspensions(None, day, day)
        audit = apply_observed_suspensions(
            warehouse, day, previous, frame, entry="tushare_sync", accepted=True,
            write=lambda day=day, frame=frame: _replace_days(
                warehouse, "suspend_daily", frame, schema.SUSPEND_DAILY, [day],
                lambda lo, hi: query.suspensions(None, lo, hi),
            ),
        )
        written += frame.height
        if on_observation is not None:
            on_observation(audit)
        logger = log.warning if audit.unresolved_ids else log.info
        logger("suspensions.observed", day=str(day), **audit.progress)
    log.info("suspensions.ingested", rows=written, days=len(days))
    return written


def ingest_stock_st(provider, warehouse: Warehouse, days: Sequence[date]) -> int:
    """落库完整股票日布尔真值，而不是只保存 ST 正例。"""
    from qsys.data.query import WarehouseQuery

    query = WarehouseQuery(warehouse)
    frames = []
    for day in days:
        universe = query.tushare_daily(
            None, day, day, columns=["symbol", "dt"]
        ).unique(subset=["symbol", "dt"])
        if universe.height == 0:
            raise RuntimeError(f"{day:%Y%m%d} 没有 tushare_daily，不能判定 ST 完整性")
        raw = provider.stock_st(day)
        if raw.height == 0:
            # 正例名单为空不是「全市场没有 ST」——A 股每天都有上百只风险警示股。
            # 按空名单展开会把全市场静默写成 False（D-11），所以整批拒写。
            raise RuntimeError(
                f"Tushare stock_st 在 {day:%Y%m%d} 返回 0 行；不能据此判定全市场非 ST，"
                "不写入 stock_st_daily"
            )
        positives = raw.select(
            pl.col("ts_code").alias("symbol"),
            pl.col("name").cast(pl.Utf8),
            pl.col("type").cast(pl.Utf8).alias("st_type"),
            pl.col("type_name").cast(pl.Utf8).alias("st_type_name"),
            pl.lit(True).alias("_matched"),
        ).unique(subset=["symbol"], keep="last")
        frames.append(universe.join(positives, on="symbol", how="left").with_columns(
            pl.col("_matched").fill_null(False).alias("is_st")
        ).select(schema.STOCK_ST_DAILY.names))

    incoming = pl.concat(frames, how="vertical_relaxed")
    written = _replace_days(
        warehouse, "stock_st_daily", incoming, schema.STOCK_ST_DAILY, days,
        lambda lo, hi: query.stock_st(None, lo, hi),
    )
    log.info("stock_st.ingested", rows=written, days=len(days),
             st_rows=incoming.filter(pl.col("is_st")).height)
    return written


def ingest_index_daily(provider, warehouse: Warehouse, ts_codes: Sequence[str],
                       start: date, end: date) -> int:
    from qsys.data.query import WarehouseQuery

    frames = []
    for code in ts_codes:
        raw = provider.index_daily(code, start, end)
        if not raw.height:
            continue
        frames.append(raw.select(
            pl.col("ts_code").alias("symbol"),
            _date_expr("trade_date").alias("dt"),
            "open", "high", "low", "close",
            pl.col("vol").cast(pl.Float64).alias("volume"),
            (pl.col("amount") * 1000.0).alias("amount"),
        ))
    if not frames:
        return 0
    query = WarehouseQuery(warehouse)
    written = _merge_write(
        warehouse, "index_bars", pl.concat(frames), schema.INDEX_BARS,
        ["symbol", "dt"], lambda lo, hi: query.index_bars(None, lo, hi),
    )
    log.info("index_bars.ingested", rows=written, codes=list(ts_codes))
    return written


def instrument_snapshot(provider, as_of: date) -> pl.DataFrame:
    """当前主表的直取规范化快照，不写warehouse。

    `as_of` 是**取这份主表的那一天**，不是正在同步的交易日：`stock_basic`
    返回的是当前名称，只对取数当天成立。

    2026-09-17 起不再追加 `name_snapshots`（用户决定）：标的一律按代码认，
    名称用处不大；退市整理期由 `namechange` 派生的退市整理期池承担。
    已有的快照原地保留，不删。
    """
    parts = [frame for status in ("L", "D")
             if (frame := provider.stock_basic(status)).height]
    if not parts:
        return pl.from_arrow(schema.INSTRUMENTS.empty_table())
    frame = pl.concat(parts, how="diagonal_relaxed")
    return frame.select(
        pl.col("ts_code").alias("symbol"), pl.col("name").cast(pl.Utf8),
        pl.col("ts_code").str.split(".").list.last().alias("market"),
        _date_expr("list_date").alias("list_date"),
        _date_expr("delist_date").alias("delist_date"),
        pl.col("ts_code").map_elements(
            lambda symbol: board_of(symbol.split(".")[0]), return_dtype=pl.Utf8
        ).alias("board"),
        pl.lit(as_of, dtype=pl.Date).alias("as_of"),
    ).unique(subset=["symbol"], keep="last").sort("symbol")


def ingest_instruments(provider, warehouse: Warehouse, as_of: date) -> int:
    """落库当前直取主表快照（覆盖写，只留最新一份）。"""
    out = instrument_snapshot(provider, as_of)
    if not out.height:
        return 0
    warehouse.write("instruments", out.to_arrow().cast(schema.INSTRUMENTS))

    log.info("instruments.ingested", rows=out.height, as_of=str(as_of))
    return out.height


def ingest_name_history(provider, warehouse: Warehouse) -> int:
    raw = provider.namechange()
    if not raw.height:
        return 0
    out = raw.select(
        pl.col("ts_code").alias("symbol"), pl.col("name").cast(pl.Utf8),
        _date_expr("start_date").alias("start_date"),
        _date_expr("end_date").alias("end_date"),
        _date_expr("ann_date").alias("ann_date"),
        pl.col("change_reason").cast(pl.Utf8),
    ).unique(subset=["symbol", "start_date"], keep="last").sort(["symbol", "start_date"])
    warehouse.write("name_history", out.to_arrow().cast(schema.NAME_HISTORY))
    log.info("name_history.ingested", rows=out.height)
    return out.height


def ingest_limit_list(provider, warehouse: Warehouse, days: Sequence[date],
                      limit_types: Sequence[str] = ("U", "Z")) -> int:
    """直取涨停与炸板列表；接口自 2020 年起且不含 ST 股票统计。"""
    from qsys.data.query import WarehouseQuery

    frames = []
    for day in days:
        for limit_type in limit_types:
            raw = provider.limit_list_d(day, limit_type)
            if raw.height:
                frames.append(raw.select(
                    pl.col("ts_code").alias("symbol"),
                    _date_expr("trade_date").alias("dt"),
                    pl.lit(limit_type, dtype=pl.Utf8).alias("limit_type"),
                    pl.col("limit_times").cast(pl.Int64),
                    pl.col("open_times").cast(pl.Int64),
                    pl.col("first_time").cast(pl.Utf8),
                    pl.col("fd_amount"), pl.col("limit_amount"), pl.col("float_mv"),
                ))
    query = WarehouseQuery(warehouse)
    incoming = (pl.concat(frames) if frames
                else pl.from_arrow(schema.LIMIT_LIST_DAILY.empty_table()))
    # D-12：整天空响应只说明「这次没取到」（发布前或接口抖动），不说明当天
    # 没有涨停。已入库的名单不得被它抹掉；非空响应照常整天替换。
    answered = set(incoming["dt"].to_list())
    silent = [day for day in days if day not in answered]
    stored = (set(query.limit_list(None, min(silent), max(silent))["dt"].to_list())
              if silent else set())
    kept = sorted(day for day in silent if day in stored)
    if kept:
        log.warning("limit_list.empty_response_kept_stored",
                    days=[str(day) for day in kept])
    written = _replace_days(
        warehouse, "limit_list_daily", incoming, schema.LIMIT_LIST_DAILY,
        [day for day in days if day not in kept],
        lambda lo, hi: query.limit_list(None, lo, hi),
    )
    log.info("limit_list.ingested", rows=written, days=len(days),
             limit_types=list(limit_types))
    return written


def ingest_block_trade(provider, warehouse: Warehouse, days: Sequence[date]) -> int:
    """直取大宗交易明细（#608），只整天替换有响应的交易日。

    当日明细晚于 17:00 发布（2026-11-09 实测 17:20～17:40 首次出现），空响应只说明
    “这次没取到”，不说明当天没有大宗：不写入、不抹掉已入库的日子，交给回看重取。
    """
    from qsys.data.query import WarehouseQuery

    frames = []
    for day in days:
        raw = provider.block_trade(day)
        if raw.height:
            frames.append(raw.select(
                pl.col("ts_code").alias("symbol"),
                _date_expr("trade_date").alias("dt"),
                pl.col("price").cast(pl.Float64),
                pl.col("vol").cast(pl.Float64),
                (pl.col("amount").cast(pl.Float64) * 10_000.0).alias("amount"),
                pl.col("buyer").cast(pl.Utf8),
                pl.col("seller").cast(pl.Utf8),
            ))
    if not frames:
        log.info("block_trade.not_published", days=[str(day) for day in days])
        return 0
    order = ["dt", "symbol", "price", "vol", "amount", "buyer", "seller"]
    incoming = (
        pl.concat(frames).sort(order, nulls_last=True, maintain_order=True)
        .with_columns(pl.int_range(pl.len(), dtype=pl.Int32).over("dt").alias("seq"))
        .select(schema.BLOCK_TRADE_DAILY.names)
    )
    query = WarehouseQuery(warehouse)
    answered = sorted(set(incoming["dt"].to_list()))
    written = _replace_days(
        warehouse, "block_trade_daily", incoming, schema.BLOCK_TRADE_DAILY, answered,
        lambda lo, hi: query.block_trades(None, lo, hi),
    )
    log.info("block_trade.ingested", rows=written, days=[str(day) for day in answered])
    return written
