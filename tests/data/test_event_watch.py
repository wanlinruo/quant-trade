from datetime import date, timedelta

import pytest

from qsys.data.events.watch import RULES, benchmark, clue, fixed, observe, scan, window
from qsys.data.events.sources import Unavailable

DAYS = [(date(2026, 10, 1) + timedelta(days=i)).strftime("%Y%m%d") for i in range(31)]
INDEX = dict.fromkeys(DAYS, 100)
QUOTES = dict.fromkeys(DAYS, (100, 100, 1, 150, 50))


@pytest.mark.parametrize("symbol,idx", [
    ("600001.SH", "000002.SH"), ("000001.SZ", "399107.SZ"), ("688489.SH", "000688.SH"),
    ("301141.SZ", "399102.SZ"), ("920299.BJ", "899050.BJ")])
@pytest.mark.parametrize("span", [3, 10, 30])
@pytest.mark.parametrize("sign", [1, -1])
@pytest.mark.parametrize("margin", [-1, 0, 1])
def test_exact_boundary(symbol, idx, span, sign, margin):
    assert benchmark(symbol) == idx
    ordinary = RULES[idx][0]
    up, down = {3: (ordinary, ordinary), 10: (100, 50), 30: (200, 70)}[span]
    if idx.endswith(".BJ") and span != 3:
        up, down = (150, 60) if span == 10 else (300, 75)
    num = sign * (100 * (up if sign > 0 else down) + margin)
    w, = window(span, [(DAYS[1], num, 100)], up, down)
    assert w.hit == (margin >= 0) and w.points == num / 100


@pytest.mark.parametrize("bad", [None, (100, 100, 1, fixed(1000000), 50),
                                 (100, 100, 1, fixed(999999.999), 50),
                                 (100, 100, 2, 130, 70), (100, 101, 1, 130, 70)])
def test_window_stops_at_gap(bad):
    quotes = QUOTES.copy()
    if bad:
        quotes[DAYS[-2]] = bad
    else:
        del quotes[DAYS[-2]]
    e = observe("688489.SH", DAYS, quotes, INDEX, {})
    assert e.usable <= 1 and not e.windows


def test_index_difference_and_independent_clues():
    quotes = QUOTES | {DAYS[-1]: (130, 100, 1, 130, 70)}
    clues = {DAYS[-11]: ["向上"], DAYS[-5]: ["向上", "向上"], DAYS[-1]: ["向上"]}
    e = observe("688489.SH", DAYS, quotes, INDEX, clues)
    assert e.up == 2 and e.required == 3 and len(e.windows) == 1 and e.windows[0].hit
    assert not observe("688489.SH", DAYS, quotes, INDEX | {DAYS[-1]: 110}, clues).windows
    clues[DAYS[-3]] = ["严重线索"]
    assert observe("688489.SH", DAYS, quotes, INDEX, clues).up == 1
    assert clue("有价格涨跌幅限制的连续3个交易日内收盘价格涨幅偏离值累计达到30%的证券", "000688.SH") == "向上"
    assert clue("连续3个交易日内日收盘价涨跌幅偏离值累计达到+40%(-40%)", "899050.BJ") == "方向未知"
    assert clue("连续三个交易日内，涨幅偏离值累计达到30%的可转债", "399102.SZ") is None


def test_missing_calendar():
    with pytest.raises(Unavailable, match="交易日历"):
        scan(lambda *args: [], date(2026, 12, 21))


def test_no_substring_or_turnover():
    assert clue("连续三个交易日内涨幅偏离值达到120%的证券", "000002.SH") is None
    assert clue("严重异常期间换手率偏离值达到100%的证券", "000002.SH") is None


def test_effective_day_does_not_need_thirty_days():
    days = ["20260703", "20260706", "20260707"]
    prices = {days[0]: (100, 100, 1, 110, 90), days[1]: (110, 100, 1, 110, 90),
              days[2]: (121, 110, 1, 121, 99)}
    result = observe("600001.SH", days, prices, dict.fromkeys(days, 100), {})
    assert result.usable == 2 and result.windows[0].span == 3 and result.windows[0].hit


def test_empty_numeric_inputs_rejected():
    anchor = date(2026, 10, 31)
    cal = [(anchor - timedelta(days=i)).strftime("%Y%m%d") for i in range(66)]

    def query(name, params, fields, cap):
        if name == "trade_cal":
            return [dict(cal_date=d, is_open=1) for d in cal]
        if name == "index_daily":
            return [dict(ts_code=params["ts_code"], trade_date=d, close=1, pre_close=1) for d in DAYS]
        return [dict(ts_code=f"60{i:04}.SH", trade_date=params["trade_date"], close=1, pre_close=1,
                     up_limit=1.1, down_limit=0.9, adj_factor=None) for i in range(5000)]

    with pytest.raises(Unavailable, match="行情批次缺失"):
        scan(query, anchor)
    assert clue("连续3个交易日内收盘价格涨幅偏离值未达到20%的证券", "000002.SH") is None


def test_quoted_price_gap_does_not_erase_disclosures():
    history = QUOTES.copy()
    del history[DAYS[-2]]
    disclosures = {DAYS[i]: ["向上"] for i in (-9, -5, -1)}
    entry = observe("688489.SH", DAYS, history, INDEX, disclosures)
    assert entry.usable == 0 and entry.up == 3 and not entry.windows
    disclosures[DAYS[-3]] = ["严重线索"]
    assert observe("688489.SH", DAYS, history, INDEX, disclosures).up == 1
