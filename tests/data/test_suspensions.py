"""全天停牌且无日线共享判定（suspended_no_bar_keys）正反例测试。"""

from __future__ import annotations

from datetime import date

import polars as pl
import pytest

from qsys.data.suspensions import suspended_no_bar_keys

D1, D2 = date(2026, 12, 22), date(2026, 12, 23)


def _events(rows: list[dict], *, timing_dtype=pl.Utf8) -> pl.DataFrame:
    return pl.DataFrame(
        rows,
        schema={
            "symbol": pl.Utf8,
            "dt": pl.Date,
            "suspend_type": pl.Utf8,
            "suspend_timing": timing_dtype,
        },
    )


def _daily(rows: list[tuple[str, date]]) -> pl.DataFrame:
    return pl.DataFrame(rows, schema={"symbol": pl.Utf8, "dt": pl.Date}, orient="row")


def test_suspended_no_bar_matches_full_day_and_blank_timing():
    events = _events([
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "603272.SH", "dt": D1, "suspend_type": "S", "suspend_timing": "   "},
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},  # 重复行
    ])
    daily = _daily([("600036.SH", D1)])
    out = suspended_no_bar_keys(events, daily).sort("symbol")
    assert out.schema == {"symbol": pl.Utf8, "dt": pl.Date}
    assert out.rows() == [("603272.SH", D1), ("603360.SH", D1)]


def test_suspended_no_bar_excludes_resumed_intraday_conflict_and_present_bar():
    events = _events([
        # 同日有 R 复牌：不判定为全天停牌
        {"symbol": "000001.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "000001.SZ", "dt": D1, "suspend_type": "R", "suspend_timing": None},
        # 盘中临停：有明确时段
        {"symbol": "000002.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": "09:30-10:00"},
        # 同日既有 S/null 又有 S/明确时段：证据冲突，fail-closed 排除
        {"symbol": "000003.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "000003.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": "09:30-10:00"},
        # 全天停牌标记但实际存在日线：排除
        {"symbol": "000004.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        # 合法全天停牌无日线
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
    ])
    daily = _daily([("600036.SH", D1), ("000004.SZ", D1)])
    out = suspended_no_bar_keys(events, daily)
    assert out.rows() == [("603360.SH", D1)]


def test_suspended_no_bar_fail_closed_when_daily_missing_for_date():
    events = _events([
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "603360.SH", "dt": D2, "suspend_type": "S", "suspend_timing": None},
    ])
    # D1 有日线覆盖，D2 整天缺日线：仅 D1 生效，D2 fail-closed 不豁免
    daily_only_d1 = _daily([("600036.SH", D1)])
    assert suspended_no_bar_keys(events, daily_only_d1).rows() == [("603360.SH", D1)]

    # daily 为空：返回空集与固定 schema
    empty = suspended_no_bar_keys(events, _daily([]))
    assert empty.height == 0 and empty.schema == {"symbol": pl.Utf8, "dt": pl.Date}


def test_suspended_no_bar_accepts_null_timing_dtype_and_rejects_bad_schema():
    events_null = _events(
        [{"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None}],
        timing_dtype=pl.Null,
    )
    assert suspended_no_bar_keys(events_null, _daily([("600036.SH", D1)])).rows() == [
        ("603360.SH", D1)
    ]

    bad_dtype = pl.DataFrame({
        "symbol": ["603360.SH"], "dt": [D1], "suspend_type": ["S"], "suspend_timing": [123],
    })
    with pytest.raises(ValueError, match="suspend_timing"):
        suspended_no_bar_keys(bad_dtype, _daily([("600036.SH", D1)]))

    with pytest.raises(ValueError, match="suspend_daily"):
        suspended_no_bar_keys(pl.DataFrame({"symbol": ["603360.SH"], "dt": [D1]}), _daily([]))

    with pytest.raises(ValueError, match="tushare_daily"):
        suspended_no_bar_keys(events_null, pl.DataFrame({"symbol": ["600036.SH"]}))


def test_suspended_no_bar_fail_closed_on_dirty_daily_conflicts_and_bad_key_dtypes():
    from datetime import datetime

    # H1: 当日仅有 symbol=None / "" / "   " 的脏日线，不能视作当日日线已覆盖
    events = _events([
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
    ])
    dirty_daily = pl.DataFrame(
        {"symbol": [None, "", "   "], "dt": [D1, D1, D1]},
        schema={"symbol": pl.Utf8, "dt": pl.Date},
    )
    assert suspended_no_bar_keys(events, dirty_daily).height == 0

    # M1: 同日存在带空白的 "R " / None / 未知类型冲突事件，全部保守排除
    conflict_events = _events([
        {"symbol": "000001.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "000001.SZ", "dt": D1, "suspend_type": "R ", "suspend_timing": None},
        {"symbol": "000002.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "000002.SZ", "dt": D1, "suspend_type": None, "suspend_timing": None},
        {"symbol": "000003.SZ", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "000003.SZ", "dt": D1, "suspend_type": "X", "suspend_timing": None},
        # M2: events 中 symbol=None 不得穿透 anti-join
        {"symbol": None, "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
    ])
    assert suspended_no_bar_keys(conflict_events, _daily([("600036.SH", D1)])).rows() == [
        ("603360.SH", D1)
    ]

    # M2: 非法 dt (Datetime) / symbol (Int64) dtype 显式报错（即使空表也应校验）
    dt_as_datetime = pl.DataFrame(
        {"symbol": ["600036.SH"], "dt": [datetime(2026, 12, 22, 9, 30)]}
    )
    with pytest.raises(ValueError, match="tushare_daily.dt"):
        suspended_no_bar_keys(events, dt_as_datetime)

    sym_as_int = pl.DataFrame(
        {"symbol": [603360], "dt": [D1], "suspend_type": ["S"], "suspend_timing": [None]}
    )
    with pytest.raises(ValueError, match="suspend_daily.symbol"):
        suspended_no_bar_keys(sym_as_int, _daily([("600036.SH", D1)]))

    # H2: 带前后空格的 symbol 不得绕过日线 anti-join 或同日复牌冲突
    padded_daily = _daily([("600036.SH", D1), ("603360.SH ", D1)])
    assert suspended_no_bar_keys(events, padded_daily).height == 0

    padded_resumed = _events([
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "603360.SH ", "dt": D1, "suspend_type": "R", "suspend_timing": None},
    ])
    assert suspended_no_bar_keys(padded_resumed, _daily([("600036.SH", D1)])).height == 0

    # M4: "S" 与 " S " 共存视为冲突保守排除
    padded_type = _events([
        {"symbol": "603360.SH", "dt": D1, "suspend_type": "S", "suspend_timing": None},
        {"symbol": "603360.SH", "dt": D1, "suspend_type": " S ", "suspend_timing": None},
    ])
    assert suspended_no_bar_keys(padded_type, _daily([("600036.SH", D1)])).height == 0

    # L3: 空表带非法 dtype、suspend_type 整列为 pl.Null 均显式报错
    empty_bad_dt = pl.DataFrame(schema={"symbol": pl.Utf8, "dt": pl.Utf8})
    with pytest.raises(ValueError, match="tushare_daily.dt"):
        suspended_no_bar_keys(events, empty_bad_dt)

    null_type_events = pl.DataFrame(
        {"symbol": ["603360.SH"], "dt": [D1], "suspend_type": [None], "suspend_timing": [None]},
        schema={"symbol": pl.Utf8, "dt": pl.Date, "suspend_type": pl.Null, "suspend_timing": pl.Null},
    )
    with pytest.raises(ValueError, match="suspend_daily.suspend_type"):
        suspended_no_bar_keys(null_type_events, _daily([("600036.SH", D1)]))
