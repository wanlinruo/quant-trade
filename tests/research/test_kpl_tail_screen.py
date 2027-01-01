"""#971 只读尾盘重建。合成全市场 100 只，默认 55 只高于竞价。"""
from dataclasses import replace
from datetime import date, datetime, time, timedelta

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.research.kpl_auction_shadow import tail_screen as screen
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ

PREV, DAY = date(2026, 12, 31), date(2027, 1, 4)
CAL = AShareCalendar([PREV, DAY])
THEMES = tuple(f"{i:06d}.KP" for i in range(1, 7))
STOCKS = tuple(screen.Stock(f"{600000+i}.SH", THEMES[::-1] if i < 20 else (), 1000, 1000, 1100)
               for i in range(100))
SAMPLE = screen.Sample(DAY, PREV, STOCKS, False)


def at(clock):
    return datetime.combine(DAY, time.fromisoformat(clock), BJ_TZ)


def _minutes():
    for i, stock in enumerate(STOCKS):
        for j in range(226):
            stamp = at("09:30") + timedelta(minutes=j if j <= 120 else j + 90)
            price = 1000
            if j == 120:
                price = 1010
            if j >= 210 and i < 55:
                price = 1030 if j == 210 else 1040
            yield screen.Minute(stock.symbol, stamp, price, price, 100, price)


BARS = tuple(_minutes())


def run(cut="14:45", bars=BARS, sample=SAMPLE):
    return screen.reconstruct(sample, bars, CAL, at(cut))


def change(edits):
    bars = list(BARS)
    for (i, j), fields in edits.items():
        bars[226*i+j] = replace(bars[226*i+j], **fields)
    return bars


def price(n):
    return dict(close=n, high=n)


def test_independent_freeze_and_final():
    before = run("14:29:59")
    assert before.state == "未到冻结" and before.selected is None and not before.rows
    frozen = run("14:30")
    assert frozen.state == "待终筛" and frozen.selected is None
    assert len(frozen.rows) == 20 and frozen.rows[0].tags == (False, True, False)
    assert frozen.rows[0].sector == THEMES[0] and frozen.rows[0].main is None
    assert run("14:44:59", (b for b in BARS if b.at <= at("14:30"))) == frozen
    assert run("14:44:59", change({(0, 224): price(999)})) == frozen
    result = run()
    assert result.selected == tuple(s.symbol for s in STOCKS[:20])
    assert result.rows[0].main == THEMES[0]
    assert result.session == DAY and result.mode == "盘后重建"
    assert result.received_at is None and result.available_at is None
    assert run("14:55", [*reversed(BARS), replace(BARS[0], at=at("14:55"), high=1100)]) == result


def test_overlap_core_trend_and_launch_thresholds():
    result = run(bars=change({(0, 0): dict(high=1100), (0, 120): price(1000),
                              (1, 120): price(1001), (1, 195): price(1019),
                              (2, 120): price(1000), (2, 195): price(1020),
                              (3, 120): price(1000), (3, 210): price(1020),
                              (4, 210): price(1029)}))
    rows = {r.symbol: r.tags for r in result.rows}
    assert rows[STOCKS[0].symbol] == (True, False, True)
    assert rows[STOCKS[1].symbol] == (False, True, True)
    assert STOCKS[2].symbol not in rows
    assert rows[STOCKS[3].symbol] == (False, False, True)
    assert STOCKS[4].symbol not in rows


def test_separate_breadth_and_strict_pool():
    stocks = tuple(replace(s, upper=None) if i >= 10 else s for i, s in enumerate(STOCKS))
    result = run(sample=replace(SAMPLE, stocks=stocks), bars=change({(0, 1): dict(amount=0)}))
    assert result.selected == tuple(s.symbol for s in STOCKS[1:10])
    assert result.freeze.coverage == 100
    assert result.freeze.ranking[0].members == 20


@pytest.mark.parametrize("missing", [10, 11])
def test_market_coverage_must_exceed_ninety_percent(missing):
    bars = change({(i, 210): dict(volume=0) for i in range(100-missing, 100)})
    outcome = run(bars=bars)
    assert outcome.state == "冻结缺证" and outcome.selected is None


def test_theme_coverage_and_minimum_size():
    assert run(bars=change({(0, 210): dict(volume=0)})).selected == tuple(s.symbol for s in STOCKS[1:20])
    assert run(bars=change({(i, 210): dict(volume=0) for i in range(2)})).selected is None
    stocks = (replace(STOCKS[0], themes=()), *STOCKS[1:])
    assert run(sample=replace(SAMPLE, stocks=stocks)).state == "冻结缺证"


def test_sixth_strong_theme_admitted_at_freeze_only():
    # 六个板块均 20 人，同分时先按代码排序。第六个板块独有首股。
    stocks = list(STOCKS)
    stocks[0] = replace(stocks[0], themes=THEMES[5:])
    stocks[20] = replace(stocks[20], themes=THEMES[:5])
    outcome = run(sample=replace(SAMPLE, stocks=tuple(stocks)))
    assert outcome.rows[0].sector == THEMES[-1]
    assert outcome.rows[0].status == "主线淘汰" and outcome.rows[0].main is None
    assert outcome.selected == tuple(s.symbol for s in STOCKS[1:21])


@pytest.mark.parametrize("lock, expected", [(True, "门禁拦截"), (None, "门禁缺证")])
def test_gate_without_later_quotes(lock, expected):
    result = run(sample=replace(SAMPLE, stop_day=lock), bars=(b for b in BARS if b.at <= at("14:30")))
    assert result.state == expected and result.final is None
    assert result.selected == (() if lock else None)


def test_market_gate_boundary():
    edits = {(i, 210): price(1000) for i in range(50, 55)}
    assert len(run(bars=change(edits)).selected) == 20
    edits[49, 210] = price(1000)
    assert run(bars=change(edits)).state == "门禁拦截"


@pytest.mark.parametrize("field", [dict(amount=0), dict(volume=float("nan")), dict(close=None),
                                   dict(high=999), dict(amount=float("inf"))])
def test_micro_gap_keeps_other_results(field):
    out = run(bars=change({(0, 222): field}))
    assert out.rows[0].status == "微观缺证" and out.rows[0].gap == time(14, 42)
    assert out.selected == tuple(s.symbol for s in STOCKS[1:20])
    assert out.state == "部分缺证"


def test_empty_versus_unknown_and_late_price_validation():
    edits = {(i, 225): price(1030) for i in range(20)}
    out = run(bars=change(edits))
    assert out.selected == () and all(r.status == "微观淘汰" for r in out.rows)
    edits[0, 224] = dict(volume=0)
    assert run(bars=change(edits)).selected is None
    capped = run(bars=change({(1, 225): price(1100)}))
    assert capped.rows[1].status == "终筛淘汰" and len(capped.selected) == 19
    invalid = run(bars=change({(1, 225): price(1101)}))
    assert invalid.rows[1].status == "终筛缺证" and invalid.selected is None


def test_lost_final_ranking_no_backfill_from_freeze():
    result = run(bars=change({(i, 225): dict(amount=0) for i in range(90, 100)}))
    assert result.selected is None and result.rows[0].status == "主线缺证"
    assert run(bars=(b for b in BARS if b.at < at("14:45"))).selected is None


@pytest.mark.parametrize("bar", [BARS[0], replace(BARS[0], at=at("12:30")),
                                 replace(BARS[0], at=at("09:31:01")),
                                 replace(BARS[0], at=at("09:31").replace(tzinfo=None)),
                                 replace(BARS[0], at=at("09:31")-timedelta(days=1))])
def test_bad_minute_identity_rejected(bar):
    with pytest.raises(ValueError):
        run(bars=[*BARS, bar])


@pytest.mark.parametrize("sample", [replace(SAMPLE, previous=DAY), replace(SAMPLE, stop_day=0),
                                    replace(SAMPLE, stocks=STOCKS + STOCKS[:1]),
                                    replace(SAMPLE, stocks=(replace(STOCKS[0], symbol="430001.BJ"),)),
                                    replace(SAMPLE, stocks=(replace(STOCKS[0], themes=THEMES*2),))])
def test_invalid_sample_rejected(sample):
    with pytest.raises(ValueError):
        run(sample=sample)


def test_final_reranks_and_uncertain_strength_stops_list():
    # 14:45 单独重算。板块 14/20 高于竞价，市场 55/100，恰好领先 15 个百分点。
    edits = {(i, 225): price(1000) for i in range(14, 20)}
    edits.update({(i, 225): price(1010) for i in range(55, 61)})
    threshold = run(bars=change(edits))
    assert threshold.final.ranking[0].strong is True and len(threshold.selected) == 14
    edits[99, 225] = dict(amount=0)
    uncertain = run(bars=change(edits))
    assert uncertain.final.ranking[0].strong is None
    assert uncertain.rows[0].status == "主线缺证" and uncertain.selected is None
    edits[99, 225] = price(1010)
    weak = run(bars=change(edits))
    assert weak.freeze.ranking[0].strong is True and weak.final.ranking[0].strong is False
    assert weak.selected == () and weak.rows[0].status == "主线淘汰"


def test_missing_physical_minute_and_missing_auction_baseline():
    assert run(bars=BARS[1:]).state == "冻结缺证"
    stocks = tuple(replace(s, upper=None) for s in STOCKS)
    assert run(sample=replace(SAMPLE, stocks=stocks)).selected is None
    stocks = tuple(replace(s, auction=None) if i >= 90 else s for i, s in enumerate(STOCKS))
    assert run(sample=replace(SAMPLE, stocks=stocks)).state == "冻结缺证"


def test_gap_and_bad_final_do_not_produce_partial_selection():
    result = run(bars=change({(0, 220): dict(volume=0), (1, 225): price(1101)}))
    assert result.state == "终筛未决" and result.selected is None
    assert [r.status for r in result.rows[:3]] == ["微观缺证", "终筛缺证", "入选"]


def test_auction_can_establish_peak_without_later_touch():
    stock = replace(STOCKS[0], auction=1100)
    result = run(sample=replace(SAMPLE, stocks=(stock, *STOCKS[1:])))
    assert result.rows[0].tags == (True, False, False)
    assert result.rows[0].status == "入选"


def test_time_and_universe_binding():
    with pytest.raises(ValueError):
        screen.reconstruct(SAMPLE, BARS, CAL, at("14:45") + timedelta(days=1))
    with pytest.raises(ValueError):
        run(bars=[replace(BARS[0], symbol="000001.SZ"), *BARS[1:]])
    with pytest.raises(ValueError):
        run(sample=replace(SAMPLE, stocks=()))


def test_missing_previous_close_cannot_supply_rise_numerator():
    # 原始广度规则的竞价集和当前集均要求前收，联合有效从 100 变 99。
    stocks = tuple(replace(s, previous_close=None) if i == 49 else s for i, s in enumerate(STOCKS))
    bars = change({(i, 210): price(1000) for i in range(50, 55)})
    result = run(sample=replace(SAMPLE, stocks=stocks), bars=bars)
    assert result.freeze.coverage == 99 and result.freeze.rise * 100 == 49
    assert result.state == "门禁拦截"


def test_only_uncertain_sector_at_freeze_is_not_confirmed_empty():
    edits = {(i, 210): price(1000) for i in range(14, 20)}
    edits.update({(i, 210): price(1010) for i in range(55, 61)})
    edits[99, 210] = dict(amount=0)
    result = run(bars=change(edits))
    assert result.selected is None and result.state == "冻结缺证"
    assert result.freeze_gaps == tuple(s.symbol for s in STOCKS[:14])
    assert run(bars=change(edits), sample=replace(SAMPLE, stop_day=True)).state == "门禁拦截"


@pytest.mark.parametrize("j", [211, 224, 225])
def test_micro_high_over_upper_is_not_a_valid_minute(j):
    result = run(bars=change({(0, j): dict(high=1101)}))
    assert result.rows[0].status == "微观缺证"
    assert result.rows[0].gap == BARS[j].at.time()
    assert result.selected == tuple(s.symbol for s in STOCKS[1:20])


def test_only_non_members_have_upper_limit():
    stocks = tuple(replace(s, upper=None) if i < 20 else s for i, s in enumerate(STOCKS))
    result = run(sample=replace(SAMPLE, stocks=stocks))
    assert result.selected is None and result.state == "冻结缺证"
    assert result.freeze_gaps == tuple(s.symbol for s in STOCKS[:20])


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_incomplete_overview_ranking_cannot_freeze(count):
    stocks = tuple(replace(s, themes=s.themes[:count]) for s in STOCKS)
    result = run("14:30", sample=replace(SAMPLE, stocks=stocks))
    assert len(result.freeze.ranking) == count
    assert all(r.strong is True for r in result.freeze.ranking)
    assert result.state == "冻结缺证" and result.selected is None


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_missing_final_ranking_blocks_even_if_every_stock_failed_micro(count):
    stocks = list(STOCKS)
    edits = {(i, 225): price(1030) for i in range(20)}
    for i in range(20, 23):
        stocks[i] = replace(stocks[i], themes=THEMES[count:])
        edits[i, 210] = price(1010)
        edits[i, 225] = dict(volume=0)
    result = run(bars=change(edits), sample=replace(SAMPLE, stocks=tuple(stocks)))
    assert result.final.coverage == 97 and len(result.final.ranking) == count
    assert len(result.rows) == 20 and all(r.status == "微观淘汰" for r in result.rows)
    assert result.selected is None and result.state == "终筛未决"
