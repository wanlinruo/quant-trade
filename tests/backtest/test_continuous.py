"""工作台 09:31 独立价量。测试用小分区，生产校验路径不变。"""

import hashlib
import json
import zipfile
from datetime import date, datetime, time, timedelta

import polars as pl
import pytest

from qsys.backtest import continuous
from qsys.backtest.artifacts import write_run
from qsys.backtest.engine import BacktestEngine
from qsys.backtest.entry_fill import MinuteBar
from qsys.backtest.fees import ZeroFeeModel
from qsys.backtest.runner import _visible_loader, entry_fill_rule
from qsys.backtest.slippage import NoSlippage
from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.markets.ashare import ashare_pipeline
from qsys.strategy.base import Strategy

DAY = date(2025, 10, 22)
AT = datetime.combine(DAY, time(9, 31))
OPEN = AT - timedelta(minutes=1)
SYM = Symbol.parse("600001.SH")
PAID = dict(symbol=str(SYM), ts=OPEN, visible_at=AT, open=10., high=10., low=10.,
            close=10., amount=100000., volume=100., source="paid")
AUCTION = dict(symbol=str(SYM), dt=OPEN, open=10., high=10., low=10., close=10.,
               amount=100000., volume=100)
BAR = dict(AUCTION, dt=AT, open=10.3, low=10.1, high=10.5, close=10.4, amount=103000.)


def publish(root, monkeypatch, *rows):
    part = root / "minute_bars/year=2025/part.parquet"
    part.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(rows).write_parquet(part)
    monkeypatch.setattr(continuous, "_QMT", hashlib.sha256(part.read_bytes()).hexdigest())
    monkeypatch.setattr(continuous, "_COVERAGE", {"joinquant_minute_bars": hashlib.sha256(b"").hexdigest()})
    return part


def loader(evidence, *rows):
    def read(symbols, start, end, *, columns):
        assert start == OPEN and end == AT
        return pl.DataFrame(rows).select(columns)
    return _visible_loader(read, evidence=evidence)


def load(evidence, *rows):
    return loader(evidence, *rows)(DAY, AT.time(), [SYM])


def test_independent_price_and_lots_pinned_to_same_bytes(tmp_path, monkeypatch):
    part = publish(tmp_path, monkeypatch, AUCTION, BAR)
    evidence = continuous.ContinuousEvidence(tmp_path)
    future = dict(PAID, ts=AT, visible_at=AT + timedelta(minutes=1), open=99.)
    assert load(evidence, PAID, future)[SYM] == MinuteBar(10.3, 10.1, 100, "qmt")
    assert load(None, PAID, future)[SYM] == MinuteBar(10., 10., 100., "paid")
    part.write_bytes(b"changed")
    assert load(evidence, PAID)[SYM].volume == 100
    with pytest.raises(ValueError, match="分区指纹"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


@pytest.mark.parametrize("rows,reason", [
    ([BAR], "缺失"), ([AUCTION], "缺失"), ([AUCTION, BAR, BAR], "重复"),
    ([AUCTION, dict(BAR, dt=AT+timedelta(minutes=1))], "缺失"),
    ([AUCTION, dict(BAR, symbol="600002.SH")], "缺失"),
    ([dict(AUCTION, low=9.), BAR], "竞价证据"),
    ([dict(AUCTION, volume=0, amount=0.), BAR], "竞价证据"),
    ([AUCTION, dict(BAR, high=10.)], "OHLC"),
    ([AUCTION, dict(BAR, amount=float("inf"))], "非有限"),
    ([AUCTION, dict(BAR, volume=None)], "缺失"),
    ([AUCTION, dict(BAR, volume=-1)], "量额"),
    ([AUCTION, dict(BAR, amount=1000.)], "不符"),
    ([AUCTION, dict(BAR, volume=0)], "量额"),
])
def test_invalid_evidence_stops_before_order_matching(tmp_path, monkeypatch, rows, reason):
    publish(tmp_path, monkeypatch, *rows)
    with pytest.raises(ValueError, match=f"600001.SH.*{reason}"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


@pytest.mark.parametrize("rows", [
    [dict(PAID, open=float("nan"))], [dict(PAID, low=0.)],
    [dict(PAID, visible_at=OPEN)], [dict(PAID, ts=AT)], [PAID, PAID],
    [dict(PAID, source=None)], [PAID, dict(PAID, source="qmt", visible_at=OPEN)],
])
def test_bad_primary_is_not_silently_filtered(tmp_path, monkeypatch, rows):
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    with pytest.raises(ValueError, match="OHLC|非有限|时间不符|重复|来源"):
        load(continuous.ContinuousEvidence(tmp_path), *rows)


def test_conflict_drift_and_unverified_days(tmp_path, monkeypatch):
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    override = tmp_path / "joinquant_minute_bars/year=2025/date=20251022/part.parquet"
    override.parent.mkdir(parents=True)
    pl.DataFrame([BAR]).write_parquet(override)
    with pytest.raises(ValueError, match="覆盖或隔离"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)
    sha = hashlib.sha256(override.read_bytes()).hexdigest()
    digest = hashlib.sha256(f"{override.relative_to(tmp_path)}:{sha}\n".encode()).hexdigest()
    monkeypatch.setitem(continuous._COVERAGE, "joinquant_minute_bars", digest)
    with pytest.raises(ValueError, match="未核准"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)
    monkeypatch.setattr(continuous, "_UNVERIFIED", {(DAY, str(SYM))})
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    monkeypatch.setattr(continuous, "_COVERAGE", {})
    with pytest.raises(ValueError, match="未核准"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


@pytest.mark.parametrize("source", ["qmt", "joinquant"])
def test_other_sources_do_not_require_paid_evidence(tmp_path, source):
    minute = load(continuous.ContinuousEvidence(tmp_path), dict(PAID, source=source, ts=AT))[SYM]
    assert minute == MinuteBar(10., 10., 100., source)


class Orders(Strategy):
    def on_auction(self, ctx):
        for _ in range(2):
            ctx.order.submit(SYM, Side.BUY, 300)


class Feed:
    def get(self, symbols, start, end, *, as_of, adjustment=None):
        return pl.DataFrame([dict(AUCTION, dt=DAY, volume=1_000_000)])


def execute(evidence):
    return BacktestEngine(
        Orders(), feed=Feed(), calendar=AShareCalendar([DAY]), universe=[SYM],
        initial_cash=100000, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=lambda start, end: {DAY: {SYM: (11., 9.)}},
        auction_at=time(9, 25, 10), entry_fill=entry_fill_rule("continuous"),
        entry_minutes=loader(evidence, PAID), entry_evidence=evidence,
        opening_volume=lambda d, syms: {SYM: 100},
    ).run(DAY, DAY)


def test_shared_cap_identity_and_archive(tmp_path, monkeypatch):
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    evidence = continuous.ContinuousEvidence(tmp_path)
    result = execute(evidence)
    assert [(f.price, f.qty, f.filled_at) for f in result.fills] == [(10.3, 300, AT), (10.3, 200, AT)]
    assert sum(r.qty for r in result.rejects) == 100
    assert result.run_id != execute(None).run_id
    dest = tmp_path / "report"
    write_run(result, dest, strategy="demo", start=DAY, end=DAY, initial_cash=100000,
              config={}, entry_evidence=evidence)
    trace = json.loads((dest / "continuous_orders.json").read_text())
    assert [r["cap_remaining"] for r in trace] == [500, 200]
    assert trace[1]["rejects"][0]["qty"] == 100
    assert trace[0]["qmt_0931"]["open"] == 10.3
    assert json.loads((dest / "config.json").read_text())["continuous_execution"] == evidence.identity()
    with zipfile.ZipFile(dest / "report.zip") as z:
        assert json.loads(z.read("continuous_orders.json")) == trace
    publish(tmp_path, monkeypatch, AUCTION, dict(BAR, amount=103001.))
    assert execute(continuous.ContinuousEvidence(tmp_path)).run_id != result.run_id


def test_zero_volume_rejects_without_stopping(tmp_path, monkeypatch):
    publish(tmp_path, monkeypatch, AUCTION, dict(BAR, volume=0, amount=0.))
    result = execute(continuous.ContinuousEvidence(tmp_path))
    assert not result.fills and sum(r.qty for r in result.rejects) == 600
    assert all("no executable" in r.reason for r in result.rejects)


def test_opening_fills_are_consumed_by_later_checkpoint(tmp_path, monkeypatch):
    class Rebuy(Orders):
        def on_checkpoint(self, ctx, at):
            ctx.order.submit(SYM, Side.BUY, 300)

    publish(tmp_path, monkeypatch, AUCTION, BAR)
    evidence = continuous.ContinuousEvidence(tmp_path)
    result = BacktestEngine(
        Rebuy(), feed=Feed(), calendar=AShareCalendar([DAY]), universe=[SYM],
        initial_cash=100000, pipeline=ashare_pipeline(), fees=ZeroFeeModel(),
        slippage=NoSlippage(), price_limits=lambda start, end: {DAY: {SYM: (11., 9.)}},
        auction_at=time(9, 25, 10), entry_fill=entry_fill_rule("continuous"),
        entry_minutes=loader(evidence, PAID), entry_evidence=evidence,
        checkpoints=[time(9, 32)], intraday=lambda d, t, syms: {SYM: (10., 120)},
    ).run(DAY, DAY)
    # 120 手的 5% 为 600 股，前两笔已用 500 股。
    assert [(f.filled_at.time(), f.qty) for f in result.fills] == [
        (time(9, 31), 300), (time(9, 31), 200), (time(9, 32), 100),
    ]
    assert sum(r.qty for r in result.rejects) == 300
    assert len(evidence.orders) == 2


def test_suspended_order_never_requires_the_qmt_file(tmp_path, monkeypatch):
    monkeypatch.setattr(Feed, "get", lambda *a, **kw: pl.DataFrame())
    result = execute(continuous.ContinuousEvidence(tmp_path))
    assert not result.fills
    assert len(result.rejects) == 2 and all("suspended" in r.reason for r in result.rejects)


def test_missing_january_evidence_is_not_estimated(tmp_path, monkeypatch):
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    at = datetime(2025, 1, 8, 9, 31)
    row = dict(PAID, symbol="002484.SZ", ts=at.replace(minute=30), visible_at=at)
    with pytest.raises(ValueError, match=r"2025-01-08 09:31:00 002484.SZ.*缺失"):
        continuous.ContinuousEvidence(tmp_path).resolve(at, row)


def test_daily_partition_cannot_bypass_annual_binding(tmp_path, monkeypatch):
    part = publish(tmp_path, monkeypatch, AUCTION, BAR)
    other = part.parent / "date=20251022" / "part.parquet"
    other.parent.mkdir()
    other.write_bytes(part.read_bytes())
    with pytest.raises(ValueError, match="有效分区"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


@pytest.mark.parametrize("source", ["paid", "unknown", "joinquant", None])
def test_invisible_second_bar_cannot_change_execution(tmp_path, monkeypatch, source):
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    future = dict(PAID, ts=AT, visible_at=AT + timedelta(minutes=2), source=source, volume=-1.)
    evidence = continuous.ContinuousEvidence(tmp_path)
    assert load(evidence, PAID, future) == load(continuous.ContinuousEvidence(tmp_path), PAID)
    assert evidence.inputs[AT, str(SYM)]["canonical"] == PAID


@pytest.mark.parametrize("nested", [True, False])
def test_unreadable_empty_coverage_fails_closed(tmp_path, monkeypatch, nested):
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    monkeypatch.setitem(continuous._COVERAGE, "tushare_minute_bars", hashlib.sha256(b"").hexdigest())
    directory = tmp_path / "tushare_minute_bars/year=2025"
    denied = directory / "date=20251022" if nested else directory
    denied.mkdir(parents=True)
    original = type(tmp_path).iterdir

    def denied_list(path):
        if path == denied:
            raise PermissionError("unreadable")
        return original(path)

    monkeypatch.setattr(type(tmp_path), "iterdir", denied_list)
    with pytest.raises(ValueError, match="600001.SH.*unreadable"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


def test_native_unused_nan_is_serializable(tmp_path):
    evidence = continuous.ContinuousEvidence(tmp_path)
    row = dict(PAID, ts=AT, source="qmt", high=float("nan"))
    assert load(evidence, row)[SYM].open == 10.
    assert evidence.inputs[AT, str(SYM)]["canonical"]["high"] == "nan"
    assert evidence.identity()["inputs_sha256"]


@pytest.mark.parametrize("shares", [9900, 10100])
def test_full_lot_discrepancy_rejected(tmp_path, monkeypatch, shares):
    publish(tmp_path, monkeypatch, dict(AUCTION, amount=10. * shares), BAR)
    with pytest.raises(ValueError, match="手数与成交额"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


@pytest.mark.parametrize("symbol", ["510300.SH", "159915.SZ", "204001.SH", "900901.SH", "920001.BJ"])
def test_other_instruments_keep_original_filter(tmp_path, symbol):
    for price in (10., 0., float("nan")):
        row = dict(PAID, symbol=symbol, open=price)
        assert load(continuous.ContinuousEvidence(tmp_path), row) == load(None, row)


@pytest.mark.parametrize("shares", [9901, 10099])
def test_auction_rounding_is_not_applied_to_continuous_bar(tmp_path, monkeypatch, shares):
    publish(tmp_path, monkeypatch, dict(AUCTION, amount=10. * shares), BAR)
    assert load(continuous.ContinuousEvidence(tmp_path), PAID)[SYM].volume == 100
    publish(tmp_path, monkeypatch, AUCTION, dict(AUCTION, dt=AT, amount=10. * shares))
    with pytest.raises(ValueError, match="手数与成交额"):
        load(continuous.ContinuousEvidence(tmp_path), PAID)


def test_archive_records_limit_and_rejected_pricing(tmp_path, monkeypatch):
    from qsys.core.trading import OrderType

    def submit(self, ctx):
        ctx.order.submit(SYM, Side.BUY, 300, OrderType.LIMIT, 10.2)
        ctx.order.submit(SYM, Side.BUY, 300, OrderType.LIMIT, 10.0)

    monkeypatch.setattr(Orders, "on_auction", submit)
    publish(tmp_path, monkeypatch, AUCTION, BAR)
    evidence = continuous.ContinuousEvidence(tmp_path)
    result = execute(evidence)
    assert [(f.price, f.qty) for f in result.fills] == [(10.2, 300)]
    first, second = evidence.orders
    assert first["before_limit"] == 10.3 and first["decision_price"] == 10.2
    assert second["pricing"] == "missed" and second["decision_price"] is None
    assert second["rejects"][0]["qty"] == 300


def test_native_unused_nan_survives_directory_and_zip(tmp_path, monkeypatch):
    tmp_path = tmp_path / "report"
    for key, value in dict(source="qmt", ts=AT, high=float("nan")).items():
        monkeypatch.setitem(PAID, key, value)
    evidence = continuous.ContinuousEvidence(tmp_path)
    result = execute(evidence)
    write_run(result, tmp_path, strategy="demo", start=DAY, end=DAY,
              initial_cash=100000, config={}, entry_evidence=evidence)
    trace = (tmp_path / "continuous_orders.json").read_bytes()
    assert json.loads(trace)[0]["canonical"]["high"] == "nan"
    with zipfile.ZipFile(tmp_path / "report.zip") as archive:
        assert archive.read("continuous_orders.json") == trace
