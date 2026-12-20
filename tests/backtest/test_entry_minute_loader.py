from datetime import date, datetime, time

import polars as pl

from qsys.backtest.entry_fill import MinuteBar
from qsys.backtest.runner import entry_minute_loader
from qsys.core.types import Symbol

DAY = date(2024, 1, 2)


class FakeMarketData:
    def __init__(self, frame):
        self.frame, self.calls = frame, []

    def minute_bars(self, symbols, start, end):
        self.calls.append((symbols, start, end))
        return self.frame.filter(pl.col("symbol").is_in(symbols))


def _bar(symbol, hhmm, open_, low):
    return {"symbol": symbol, "dt": datetime.combine(DAY, hhmm), "open": open_,
            "high": open_, "low": low, "close": open_, "volume": 10.0, "amount": 1.0}


def test_loader_returns_only_the_bar_labelled_at_the_moment():
    frame = pl.DataFrame([
        _bar("600001.SH", time(9, 31), 10.03, 9.99),
        _bar("600001.SH", time(9, 32), 10.50, 10.40),   # 不拿后一分钟冒充
        _bar("000001.SZ", time(9, 32), 5.0, 5.0),
        _bar("600002.SH", time(9, 31), float("nan"), 1.0),
    ])
    data = FakeMarketData(frame)
    load = entry_minute_loader(data)

    got = load(DAY, time(9, 31), [Symbol.parse("600001.SH"), Symbol.parse("000001.SZ"),
                                  Symbol.parse("600002.SH")])

    assert got == {Symbol.parse("600001.SH"): MinuteBar(open=10.03, low=9.99)}
    moment = datetime.combine(DAY, time(9, 31))
    assert data.calls == [(["600001.SH", "000001.SZ", "600002.SH"], moment, moment)]


def test_loader_skips_the_query_without_symbols():
    data = FakeMarketData(pl.DataFrame())
    assert entry_minute_loader(data)(DAY, time(9, 31), []) == {}
    assert data.calls == []


def test_web_entry_fill_modes():
    from qsys.backtest.entry_fill import EntryFillMode
    from qsys.backtest.runner import entry_fill_rule

    assert entry_fill_rule("open") is None          # 原口径：不配规则，run_id 不变
    rule = entry_fill_rule("continuous")
    assert rule.mode is EntryFillMode.CONTINUOUS and rule.slippage == 0.005
    import pytest
    with pytest.raises(ValueError):
        entry_fill_rule("slippage")


def test_visible_loader_uses_visible_at_instead_of_provider_timestamp():
    from qsys.backtest.runner import visible_entry_minute_loader

    class Query:
        def bar_minute_1m(self, symbols, start, end, *, columns):
            return pl.DataFrame([
                {"symbol": "600001.SH", "ts": datetime.combine(DAY, time(9, 31)),
                 "open": 10.1, "low": 10.0,
                 "visible_at": datetime.combine(DAY, time(9, 32))},
                {"symbol": "000001.SZ", "ts": datetime.combine(DAY, time(9, 32)),
                 "open": 5.1, "low": 5.0,
                 "visible_at": datetime.combine(DAY, time(9, 32))},
            ])

    got = visible_entry_minute_loader(Query())(
        DAY, time(9, 32),
        [Symbol.parse("600001.SH"), Symbol.parse("000001.SZ")],
    )
    assert got[Symbol.parse("600001.SH")] == MinuteBar(10.1, 10.0)
    assert got[Symbol.parse("000001.SZ")] == MinuteBar(5.1, 5.0)


def test_canonical_entry_observes_publication_time_and_rejects_ambiguity():
    import pytest
    from qsys.backtest.runner import standard_entry_minute_loader
    from qsys.data.cutover import CutoverConfig, CutoverMarketData, FacadeMode

    moment = datetime.combine(DAY, time(9, 31))
    rows = [
        ("600001.SH", time(9, 30), 10.03, time(9, 31)),
        ("600001.SH", time(9, 31), 11.00, time(9, 32)),
        ("000001.SZ", time(9, 31), 5.00, time(9, 31)),
        ("600002.SH", time(9, 31), 8.00, time(9, 32)),
    ]

    class Query:
        def historical_minute_bars(self, symbols, start, end, *, columns):
            assert start == datetime.combine(DAY, time(9, 30)) and end == moment
            return pl.DataFrame([
                dict(symbol=s, ts=datetime.combine(DAY, ts), open=p, low=p,
                     visible_at=datetime.combine(DAY, visible))
                for s, ts, p, visible in rows
            ]).select(columns)

    query = Query()
    data = CutoverMarketData(query, CutoverConfig(FacadeMode.CANONICAL))
    load = standard_entry_minute_loader(query, data)
    symbols = [Symbol.parse(s) for s in ("600001.SH", "000001.SZ", "600002.SH")]
    assert load(DAY, moment.time(), symbols) == {
        symbols[0]: MinuteBar(10.03, 10.03), symbols[1]: MinuteBar(5.0, 5.0),
    }
    rows.append(("600001.SH", time(9, 31), float("nan"), time(9, 31)))
    with pytest.raises(ValueError, match="重复"):
        load(DAY, moment.time(), symbols)


def test_visible_volume_is_from_the_price_row_and_missing_minute_is_rejected():
    from qsys.backtest.runner import entry_fill_rule, standard_entry_minute_loader
    from qsys.data.cutover import CutoverConfig, CutoverMarketData, FacadeMode

    sym = Symbol.parse("600001.SH")
    moment = datetime.combine(DAY, time(9, 31))

    class Query:
        def historical_minute_bars(self, symbols, start, end, *, columns):
            return pl.DataFrame([
                dict(symbol=str(sym), ts=start, open=10., low=9., source="paid", volume=20., visible_at=moment),
                dict(symbol=str(sym), ts=end, open=11., low=10., source="paid", volume=900.,
                     visible_at=datetime.combine(DAY, time(9, 32))),
            ]).select(columns)

    query = Query()
    data = CutoverMarketData(query, CutoverConfig(FacadeMode.CANONICAL))
    load = standard_entry_minute_loader(query, data, with_volume=True)
    assert load(DAY, moment.time(), [sym]) == {sym: MinuteBar(10., 9., 20., "paid")}
    assert entry_fill_rule("continuous").fallback_on_missing is False


def test_legacy_duplicate_is_rejected_before_price_filter():
    import pytest

    moment = time(9, 31)
    data = FakeMarketData(pl.DataFrame([
        _bar("600001.SH", moment, 10., 9.),
        _bar("600001.SH", moment, float("nan"), 9.),
    ]))
    with pytest.raises(ValueError, match="重复"):
        entry_minute_loader(data, with_volume=True)(DAY, moment, [Symbol.parse("600001.SH")])


def test_invalid_price_does_not_hide_corrupt_volume():
    import pytest

    at = time(9, 31)
    row = _bar("600001.SH", at, float("nan"), 9.)
    row["volume"] = -1.
    data = FakeMarketData(pl.DataFrame([row]))
    with pytest.raises(ValueError, match="分钟成交量"):
        entry_minute_loader(data, with_volume=True)(DAY, at, [Symbol.parse("600001.SH")])
