"""近 N 日接力率与最新情绪摘要（#709）。"""

from __future__ import annotations

from datetime import date

import polars as pl

from qsys.webapp.queries.board import BoardQuery
from qsys.webapp.queries.relay import relay_days, relay_reader

D1, D2, D3, D4 = date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)


def frame(rows):
    return pl.DataFrame(rows, schema={"symbol": pl.String, "dt": pl.Date, "limit_type": pl.String,
                                      "limit_times": pl.Int64}, orient="row")


def test_relay_rates_use_membership_of_previous_day():
    f = frame([
        ("A", D1, "U", 1), ("B", D1, "U", 1), ("C", D1, "U", 1), ("E", D1, "U", 2),
        ("A", D2, "U", 2), ("E", D2, "U", 3),
        ("X", D2, "U", 2),             # 前一日不在 1 板集合（如停牌后续板）：不计入分子
        ("B", D2, "Z", 1),             # 炸板不算晋级
    ])
    [day] = relay_days(f, [D1, D2], 20)
    r = {x.level: x for x in day.rates}
    assert day.day == D2 and day.prev_day == D1 and day.max_height == 3
    assert (r[1].base, r[1].promoted) == (3, 1) and abs(r[1].rate - 1 / 3) < 1e-12
    assert (r[2].base, r[2].promoted, r[2].rate) == (1, 1, 1.0)


def test_relay_missing_day_is_unknown_not_zero():
    f = frame([("A", D1, "U", 1), ("A", D3, "U", 1)])  # D2 没有任何 limit_list_d 记录
    out = relay_days(f, [D1, D2, D3], 20)
    assert [d.day for d in out] == [D2, D3]
    assert all(x.base is None and x.rate is None for d in out for x in d.rates)
    assert out[0].max_height is None


def test_relay_zero_base_rate_is_none_but_counts_known():
    f = frame([("A", D1, "U", 2), ("B", D2, "U", 1)])
    [day] = relay_days(f, [D1, D2], 20)
    r1 = day.rates[0]
    assert (r1.base, r1.promoted, r1.rate) == (0, 0, None)


def test_relay_reader_stops_at_last_synced_session():
    f = frame([("A", D1, "U", 1), ("A", D2, "U", 2), ("B", D3, "U", 1)])
    read = relay_reader(lambda s, e: f, lambda s, e: {D1: True, D2: True, D3: True, D4: True},
                        days=20, today=lambda: D4)
    # D4 收盘同步前不当作缺口
    assert [d.day for d in read()] == [D2, D3]


def test_board_relay_unconfigured_and_failure():
    assert BoardQuery(None).relay().available is False

    def boom():
        raise OSError("warehouse busy")
    r = BoardQuery(None, relay=boom).relay()
    assert r.available is False and r.message == "读取失败"
    ok = BoardQuery(None, relay=lambda: relay_days(frame([("A", D1, "U", 1), ("A", D2, "U", 2)]),
                                                   [D1, D2], 20)).relay()
    assert ok.available and ok.days[0].rates[0].rate == 1.0 and "不含 ST" in ok.message


def test_board_sentiment_unconfigured():
    s = BoardQuery(None).sentiment()
    assert s.available is False and s.sentiment is None


def test_relay_excludes_suspended_no_bar_from_height_and_next_day_denominator():
    # D1: 603360.SH 2板，A 2板；D2: 603360.SH 全天停牌却异常挂 U 2板，A 断板，B 1板；D3: B 2板
    f = frame([
        ("603360.SH", D1, "U", 2), ("A", D1, "U", 2),
        ("603360.SH", D2, "U", 2), ("B", D2, "U", 1),
        ("B", D3, "U", 2),
    ])
    excluded = pl.DataFrame(
        [("603360.SH", D2)], schema={"symbol": pl.String, "dt": pl.Date}, orient="row"
    )
    out = relay_days(f, [D1, D2, D3], 20, excluded=excluded)
    assert [d.day for d in out] == [D2, D3]
    # D2 最高板应为 1（不含被排除的停牌 2 板）
    assert out[0].max_height == 1
    # D2 -> D3 的 2->3 分母应为 0（不含停牌的 603360.SH），1->2 为 1/1
    r_d3 = {x.level: x for x in out[1].rates}
    assert (r_d3[1].base, r_d3[1].promoted, r_d3[1].rate) == (1, 1, 1.0)
    assert (r_d3[2].base, r_d3[2].promoted, r_d3[2].rate) == (0, 0, None)


def test_relay_reader_keeps_arrival_day_when_only_row_is_excluded():
    # D2 仅有 1 条被排除的停牌异常 U：D2 仍算已到货（last/present 不退回），但 max_height=None
    f = frame([("A", D1, "U", 1), ("603360.SH", D2, "U", 2)])
    excluded = pl.DataFrame(
        [("603360.SH", D2)], schema={"symbol": pl.String, "dt": pl.Date}, orient="row"
    )
    read = relay_reader(
        lambda s, e: f,
        lambda s, e: {D1: True, D2: True, D3: True},
        excluded=lambda s, e: excluded,
        days=20,
        today=lambda: D3,
    )
    [d2] = read()
    assert d2.day == D2
    assert d2.max_height is None
    r1 = {x.level: x for x in d2.rates}[1]
    assert (r1.base, r1.promoted, r1.rate) == (1, 0, 0.0)


def test_relay_excludes_suspended_no_bar_from_promotion_numerator():
    # M3: 同标的 D1 A 1板 -> D2 A 全天停牌却异常挂 U 2板，不得计入 1->2 晋级分子
    f = frame([("A", D1, "U", 1), ("A", D2, "U", 2)])
    excluded = pl.DataFrame(
        [("A", D2)], schema={"symbol": pl.String, "dt": pl.Date}, orient="row"
    )
    [d2] = relay_days(f, [D1, D2], 20, excluded=excluded)
    assert d2.max_height is None
    r1 = {x.level: x for x in d2.rates}[1]
    assert (r1.base, r1.promoted, r1.rate) == (1, 0, 0.0)


def test_warehouse_relay_filters_full_day_suspended_no_bar(tmp_path):
    from qsys.data import schema
    from qsys.data.storage import Warehouse
    from qsys.webapp.cli import _warehouse_relay

    wh = Warehouse(tmp_path)
    cal = pl.DataFrame([
        {"market": "SSE", "dt": D1, "is_open": True, "pretrade_date": None},
        {"market": "SSE", "dt": D2, "is_open": True, "pretrade_date": D1},
        {"market": "SSE", "dt": D3, "is_open": True, "pretrade_date": D2},
    ]).select(schema.TRADING_CALENDAR.names)
    wh.write("trading_calendar", cal.to_arrow().cast(schema.TRADING_CALENDAR), year=2026)

    daily = pl.DataFrame([
        {
            "dt": d, "symbol": "600036.SH", "name": None, "open": 10.0, "high": 11.0,
            "low": 10.0, "close": 11.0, "pre_close": 10.0, "change": 1.0,
            "pct_change": 10.0, "volume": 100.0, "amount": 1000.0, "factor": 1.0,
            "turnover_ratio": None, "free_turnover_ratio": None, "volume_ratio": None,
            "pe": None, "pe_ttm": None, "pb": None, "ps": None, "ps_ttm": None,
            "dividend_yield": None, "dividend_yield_ttm": None, "total_shares": None,
            "circulating_shares": None, "free_shares": None, "market_cap": None,
            "circulating_market_cap": None,
        }
        for d in (D1, D2, D3)
    ]).select(schema.TUSHARE_DAILY.names)
    wh.write("tushare_daily", daily.to_arrow().cast(schema.TUSHARE_DAILY), year=2026)

    susp = pl.DataFrame([
        {"symbol": "603360.SH", "dt": D2, "suspend_type": "S", "suspend_timing": None},
    ], schema={"symbol": pl.Utf8, "dt": pl.Date, "suspend_type": pl.Utf8,
               "suspend_timing": pl.Utf8}).select(schema.SUSPEND_DAILY.names)
    wh.write("suspend_daily", susp.to_arrow().cast(schema.SUSPEND_DAILY), year=2026)

    ll = pl.DataFrame([
        {"symbol": "603360.SH", "dt": D1, "limit_type": "U", "limit_times": 2,
         "open_times": 0, "first_time": "101650", "fd_amount": 100.0, "limit_amount": None, "float_mv": 1e9},
        {"symbol": "603360.SH", "dt": D2, "limit_type": "U", "limit_times": 2,
         "open_times": 0, "first_time": "0", "fd_amount": 0.0, "limit_amount": None, "float_mv": 1e9},
        {"symbol": "600036.SH", "dt": D2, "limit_type": "U", "limit_times": 1,
         "open_times": 0, "first_time": "093000", "fd_amount": 100.0, "limit_amount": None, "float_mv": 1e9},
        {"symbol": "600036.SH", "dt": D3, "limit_type": "U", "limit_times": 2,
         "open_times": 0, "first_time": "093000", "fd_amount": 100.0, "limit_amount": None, "float_mv": 1e9},
    ]).select(schema.LIMIT_LIST_DAILY.names)
    wh.write("limit_list_daily", ll.to_arrow().cast(schema.LIMIT_LIST_DAILY), year=2026)

    reader = _warehouse_relay(wh, today=lambda: D4)
    days = reader()
    by_day = {d.day: d for d in days}
    assert by_day[D2].max_height == 1
    r_d3 = {x.level: x for x in by_day[D3].rates}
    assert (r_d3[1].base, r_d3[1].promoted, r_d3[1].rate) == (1, 1, 1.0)
    assert (r_d3[2].base, r_d3[2].promoted, r_d3[2].rate) == (0, 0, None)
