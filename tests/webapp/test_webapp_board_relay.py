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
