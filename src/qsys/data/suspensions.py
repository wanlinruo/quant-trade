"""停复牌事件的共同解释规则。"""

from __future__ import annotations

import polars as pl


def full_day_suspensions(events: pl.DataFrame) -> pl.DataFrame:
    """返回权威确认的全天停牌 ``(symbol, dt)``。

    ``S`` 且无 ``suspend_timing`` 才表示全天停牌；同一标的日若同时出现
    ``R``，说明当天已经复牌，不能再把整日从交易和分钟归档中删除。
    带时间段的 S 是盘中临停，也不属于全天停牌。
    """
    if events.height == 0:
        return pl.DataFrame(schema={"symbol": pl.Utf8, "dt": pl.Date})
    resumed = (
        events.filter(pl.col("suspend_type") == "R")
        .select("symbol", "dt").unique()
    )
    return (
        events.filter(
            (pl.col("suspend_type") == "S")
            & pl.col("suspend_timing").is_null()
        )
        .select("symbol", "dt").unique()
        .join(resumed, on=["symbol", "dt"], how="anti")
    )


_EMPTY_KEYS_SCHEMA = {"symbol": pl.Utf8, "dt": pl.Date}
_REQUIRED_EVENT_COLUMNS = frozenset({"symbol", "dt", "suspend_type", "suspend_timing"})
_REQUIRED_DAILY_COLUMNS = frozenset({"symbol", "dt"})


def suspended_no_bar_keys(events: pl.DataFrame, daily: pl.DataFrame) -> pl.DataFrame:
    """返回“权威全天停牌且当日无日线”的唯一 ``(symbol, dt)``。

    不变量（fail-closed）：
    1. 严格校验必需列与 dtype（``symbol: Utf8``、``dt: Date``、``suspend_type: Utf8``、
       ``suspend_timing: Utf8 | Null``），非法类型或缺失列直接报错。
    2. 复用 :func:`full_day_suspensions` 语义（``S`` 且 ``suspend_timing`` 为空，
       排除同日出现 ``R`` 复牌事件）；本函数额外将空白 ``suspend_timing`` 视为无时段，
       并对同一 ``(symbol, dt)`` 凡存在任意非规范 ``S/空时段`` 事件（如 ``R``/空白/
       null/未知类型或带时段的 ``S``）均视为证据冲突保守排除。
    3. 先从 ``daily`` 构造有效 ``daily_keys``（``dt`` 非空且 ``symbol`` 非空非空白），
       再由同一份 ``daily_keys`` 派生 ``observed_dates``；仅在 ``dt ∈ observed_dates``
       的交易日内排除已有日线的 ``(symbol, dt)``，整日缺有效日线时返回空集。
    """
    missing_events = _REQUIRED_EVENT_COLUMNS - set(events.columns)
    if missing_events:
        raise ValueError(f"suspend_daily 缺少必需列：{sorted(missing_events)}")
    missing_daily = _REQUIRED_DAILY_COLUMNS - set(daily.columns)
    if missing_daily:
        raise ValueError(f"tushare_daily 缺少必需列：{sorted(missing_daily)}")

    for col, expected in (("symbol", pl.Utf8), ("dt", pl.Date), ("suspend_type", pl.Utf8)):
        if events.schema[col] != expected:
            raise ValueError(f"suspend_daily.{col} 列类型非法：{events.schema[col]}")
    timing_dtype = events.schema["suspend_timing"]
    if timing_dtype not in (pl.Utf8, pl.Null):
        raise ValueError(f"suspend_timing 列类型非法：{timing_dtype}")
    for col, expected in (("symbol", pl.Utf8), ("dt", pl.Date)):
        if daily.schema[col] != expected:
            raise ValueError(f"tushare_daily.{col} 列类型非法：{daily.schema[col]}")

    if events.height == 0 or daily.height == 0:
        return pl.DataFrame(schema=_EMPTY_KEYS_SCHEMA)

    valid_events = (
        events.filter(
            pl.col("symbol").is_not_null()
            & (pl.col("symbol").str.strip_chars() != "")
            & pl.col("dt").is_not_null()
        )
        .with_columns(
            (pl.col("symbol") != pl.col("symbol").str.strip_chars()).alias("_dirty_symbol"),
            pl.col("symbol").str.strip_chars().alias("symbol"),
        )
    )
    if valid_events.height == 0:
        return pl.DataFrame(schema=_EMPTY_KEYS_SCHEMA)

    if timing_dtype == pl.Null:
        normalized = valid_events
    else:
        stripped_timing = pl.col("suspend_timing").str.strip_chars()
        normalized = valid_events.with_columns(
            pl.when(stripped_timing == "").then(None).otherwise(pl.col("suspend_timing"))
            .alias("suspend_timing")
        )

    candidates = full_day_suspensions(normalized)
    if candidates.height == 0:
        return pl.DataFrame(schema=_EMPTY_KEYS_SCHEMA)

    # 保守冲突排除：同一规范化 (symbol, dt) 只要存在任意非精确 "S"/空时段 或脏 symbol 的事件即排除。
    conflicts = (
        normalized.filter(
            pl.col("_dirty_symbol")
            | pl.col("suspend_type").is_null()
            | (pl.col("suspend_type") != "S")
            | pl.col("suspend_timing").is_not_null()
        )
        .select("symbol", "dt").unique()
    )
    if conflicts.height:
        candidates = candidates.join(conflicts, on=["symbol", "dt"], how="anti")
    if candidates.height == 0:
        return pl.DataFrame(schema=_EMPTY_KEYS_SCHEMA)

    daily_keys = (
        daily.filter(
            pl.col("symbol").is_not_null()
            & (pl.col("symbol").str.strip_chars() != "")
            & pl.col("dt").is_not_null()
        )
        .select(pl.col("symbol").str.strip_chars().alias("symbol"), "dt")
        .unique()
    )
    if daily_keys.height == 0:
        return pl.DataFrame(schema=_EMPTY_KEYS_SCHEMA)

    observed_dates = daily_keys.select("dt").unique()
    return (
        candidates
        .join(observed_dates, on="dt", how="semi")
        .join(daily_keys, on=["symbol", "dt"], how="anti")
        .cast(_EMPTY_KEYS_SCHEMA)
    )
