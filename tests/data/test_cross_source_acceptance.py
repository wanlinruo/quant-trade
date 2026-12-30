"""#962 跨源行情时点、午间边界与复权缺口的回归验收测试。

覆盖三类历史失效模式的合成验收场景（正常场景 + 反例），并联动验证真实消费者：
1. 产物日期与可用时间：`service_checks`、`consumer_inputs`、`cross_source_audit`
2. 午间边界与量额：`minute_rules.check_minute_bars`（保留 1 分钟 09:30 口径）、`audit_five_minute_bars`
3. 复权与缺口：`adjust.build_adj_factors` / `verify_computed_factors`、`compute_adjacent_adjusted_returns`
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import polars as pl
import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.pipeline.adjust import build_adj_factors, verify_computed_factors
from qsys.data.quality.consumer_inputs import (
    ConsumerInputs,
    InputEvidence,
    InputScope,
    assess_consumer_inputs,
)
from qsys.data.quality.cross_source_audit import (
    DailyObservation,
    FiveMinBar,
    VersionedObservation,
    assess_artifact_freshness,
    audit_five_minute_bars,
    compute_adjacent_adjusted_returns,
    select_intraday_replay_versions,
    verify_adjustment_consistency,
)
from qsys.data.quality.minute_rules import check_minute_bars
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.ops import service_checks as sc
from qsys.ops.service_checks import CheckContext

TZ_SH = timezone(timedelta(hours=8))

# 独立在测试中构造 5 分钟基准网格，不共享被测模块内部常量
_EXPECTED_END_GRID: tuple[time, ...] = tuple(
    [time(9, m) for m in range(35, 60, 5)]
    + [time(10, m) for m in range(0, 60, 5)]
    + [time(11, m) for m in range(0, 35, 5)]
    + [time(13, m) for m in range(5, 60, 5)]
    + [time(14, m) for m in range(0, 60, 5)]
    + [time(15, 0)]
)
_EXPECTED_START_GRID: tuple[time, ...] = tuple(
    [time(9, m) for m in range(30, 60, 5)]
    + [time(10, m) for m in range(0, 60, 5)]
    + [time(11, m) for m in range(0, 30, 5)]
    + [time(13, m) for m in range(0, 60, 5)]
    + [time(14, m) for m in range(0, 60, 5)]
)


# ===========================================================================
# 1. 产物日期与可用时间
# ===========================================================================


class _StaleCloseQuery:
    """构造 T 日估值/主表已更新、但日线最后有效收盘停在 T-1 的合成仓库视图。"""

    def __init__(self, day: date, prev: date):
        self._day = day
        self._prev = prev

    def tushare_daily(self, symbols, start, end, *, columns=None):
        if start == self._prev and end == self._prev:
            return pl.DataFrame({
                "symbol": ["600036.SH", "000001.SZ"],
                "dt": [self._prev, self._prev],
                "close": [30.0, 10.0],
                "volume": [1000.0, 2000.0],
            })
        return pl.DataFrame(schema={"symbol": pl.Utf8, "dt": pl.Date, "close": pl.Float64, "volume": pl.Float64})

    def instruments(self):
        return pl.DataFrame({
            "symbol": ["600036.SH", "000001.SZ"],
            "as_of": [self._day, self._day],
        })


def test_task_succeeded_with_stale_close_marks_return_unavailable_but_keeps_independent_fields():
    """任务退出成功、估值日 T、最后有效收盘停在 T-1：
    - 分别核对运行结果、目标交易日、各字段最新有效日和消费者状态；
    - 依赖当日收盘的收益标记不可用并说明原因，独立有效字段仍可展示；
    - 同步核对真实消费者 `service_checks` 与 `consumer_inputs`。
    """
    t_prev = date(2026, 12, 28)
    t_day = date(2026, 12, 29)

    report = assess_artifact_freshness(
        task_status="succeeded",
        target_day=t_day,
        last_valid_close_day=t_prev,
        field_effective_days={
            "daily_return": t_prev,
            "valuation_day": t_day,
            "instruments_master": t_day,
        },
        close_dependent_fields=("daily_return",),
    )
    assert report.task_status == "succeeded"
    assert report.target_day == t_day
    assert report.last_valid_close_day == t_prev
    assert report.consumer_ready is False
    assert report.field("daily_return").effective_day == t_prev
    assert report.field("daily_return").available is False
    assert "stale_close" in (report.field("daily_return").reason or "")
    assert report.field("valuation_day").effective_day == t_day
    assert report.field("valuation_day").available is True
    assert report.field("instruments_master").effective_day == t_day
    assert report.field("instruments_master").available is True

    query = _StaleCloseQuery(t_day, t_prev)
    runs = [{"service": "tushare-sync", "session": str(t_day), "status": "succeeded", "steps": []}]
    ctx = CheckContext(None, query, t_day, t_prev, [t_prev, t_day], runs)
    assert sc._daily_arrived(ctx).status == sc.BAD
    assert sc._instruments_fresh(ctx).status == sc.OK

    now = datetime(2026, 12, 29, 18, 0)
    need_return = InputScope(
        name="daily_return", dataset="tushare_daily", frequency="daily", universe="all_a",
        fields=["close"], symbols=["600036.SH"], start=t_day, end=t_day, input_version="a" * 64,
    )
    need_master = InputScope(
        name="instruments", dataset="instruments", frequency="reference", universe="all_a",
        fields=["symbol"], symbols=["600036.SH"], start=t_day, end=t_day, input_version="b" * 64,
    )
    ev_return_stale = InputEvidence(
        **need_return.model_copy(update={"start": t_prev, "end": t_prev}).model_dump(),
        status="passed", run_id="sync-t", checked_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
    )
    ev_master_ok = InputEvidence(
        **need_master.model_dump(),
        status="passed", run_id="sync-t", checked_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
    )
    ci = assess_consumer_inputs(
        ConsumerInputs(
            consumer="valuation-panel",
            requirements=[need_return, need_master],
            evidence=[ev_return_stale, ev_master_ok],
            now=now,
        )
    )
    assert ci["inputs_ready"] is False
    assert ci["authorizes_trading"] is False
    by_name = {r["name"]: r for r in ci["required_inputs"]}
    assert by_name["daily_return"]["ready"] is False
    assert "scope_mismatch" in by_name["daily_return"]["reasons"]
    assert by_name["instruments"]["ready"] is True


def test_freshness_accepts_matching_day_and_rejects_future_or_empty_contract():
    """正例匹配 T 日；反例拒绝未来日期 T+1 泄漏以及空字段契约。"""
    t_day = date(2026, 12, 29)
    t_next = date(2026, 12, 30)

    ok_report = assess_artifact_freshness(
        task_status="succeeded",
        target_day=t_day,
        last_valid_close_day=t_day,
        field_effective_days={"daily_return": t_day, "valuation_day": t_day},
        close_dependent_fields=("daily_return",),
    )
    assert ok_report.consumer_ready is True
    assert all(f.available and f.reason is None for f in ok_report.fields)

    future_report = assess_artifact_freshness(
        task_status="succeeded",
        target_day=t_day,
        last_valid_close_day=t_next,
        field_effective_days={"daily_return": t_day, "valuation_day": t_next},
        close_dependent_fields=("daily_return",),
    )
    assert future_report.consumer_ready is False
    assert "future_close_after_target" in (future_report.field("daily_return").reason or "")
    assert "future_field_after_target" in (future_report.field("valuation_day").reason or "")

    # 即使 close_dependent_fields 为空，未来 last_valid_close_day > target_day 仍须拦截
    future_close_no_dep = assess_artifact_freshness(
        task_status="succeeded",
        target_day=t_day,
        last_valid_close_day=t_next,
        field_effective_days={"valuation_day": t_day},
        close_dependent_fields=(),
    )
    assert future_close_no_dep.consumer_ready is False

    # 任务失败时即使字段日期齐全，consumer_ready 也必须为 False
    failed_task = assess_artifact_freshness(
        task_status="failed",
        target_day=t_day,
        last_valid_close_day=t_day,
        field_effective_days={"daily_return": t_day},
        close_dependent_fields=("daily_return",),
    )
    assert failed_task.consumer_ready is False

    with pytest.raises(ValueError, match="must not be empty"):
        assess_artifact_freshness(
            task_status="succeeded",
            target_day=t_day,
            last_valid_close_day=None,
            field_effective_days={},
            close_dependent_fields=(),
        )


def test_intraday_replay_blocks_post_close_overwrite_future_as_of_nan_and_conflicts():
    """盘中回放只保留截止时刻前已可证收到的版本；
    拦截盘后覆写、无到达时刻、未来 as_of、NaN 值、同键多版本收敛与同时刻冲突。
    """
    cutoff = datetime(2026, 12, 29, 14, 30, 0)
    intraday_v1 = VersionedObservation(
        symbol="600036.SH", as_of=datetime(2026, 12, 29, 14, 29, 50),
        value=35.00, received_at=datetime(2026, 12, 29, 14, 29, 52),
    )
    intraday_v2 = VersionedObservation(
        symbol="600036.SH", as_of=datetime(2026, 12, 29, 14, 29, 50),
        value=35.10, received_at=datetime(2026, 12, 29, 14, 29, 55),
    )
    overwritten_post_close = VersionedObservation(
        symbol="000001.SZ", as_of=datetime(2026, 12, 29, 14, 30, 0),
        value=12.40, received_at=datetime(2026, 12, 29, 14, 29, 58),
        revised_at=datetime(2026, 12, 29, 19, 56, 0), overwritten_in_place=True,
    )
    unprovable = VersionedObservation(
        symbol="300750.SZ", as_of=datetime(2026, 12, 29, 14, 30, 0),
        value=210.0, received_at=None,
    )
    future_as_of = VersionedObservation(
        symbol="601318.SH", as_of=datetime(2026, 12, 29, 15, 0, 0),
        value=55.0, received_at=datetime(2026, 12, 29, 14, 29, 59),
    )
    nan_value = VersionedObservation(
        symbol="600519.SH", as_of=datetime(2026, 12, 29, 14, 29, 0),
        value=float("nan"), received_at=datetime(2026, 12, 29, 14, 29, 5),
    )
    conflict_a = VersionedObservation(
        symbol="688981.SH", as_of=datetime(2026, 12, 29, 14, 28, 0),
        value=88.0, received_at=datetime(2026, 12, 29, 14, 28, 5),
    )
    conflict_b = VersionedObservation(
        symbol="688981.SH", as_of=datetime(2026, 12, 29, 14, 28, 0),
        value=89.0, received_at=datetime(2026, 12, 29, 14, 28, 5),
    )

    sel = select_intraday_replay_versions(
        [intraday_v2, intraday_v1, overwritten_post_close, unprovable, future_as_of, nan_value, conflict_a, conflict_b],
        cutoff=cutoff,
    )
    assert [(o.symbol, o.value) for o in sel.accepted] == [("600036.SH", 35.10)]
    excluded_reasons = {(o.symbol, o.value if o.value == o.value else "nan"): reason for o, reason in sel.excluded}
    assert excluded_reasons[("600036.SH", 35.00)] == "superseded_before_cutoff"
    assert excluded_reasons[("000001.SZ", 12.40)] == "overwritten_after_cutoff"
    assert excluded_reasons[("300750.SZ", 210.0)] == "unprovable_arrival_time"
    assert excluded_reasons[("601318.SH", 55.0)] == "future_as_of_after_cutoff"
    assert excluded_reasons[("600519.SH", "nan")] == "non_finite_value"
    assert excluded_reasons[("688981.SH", 88.0)] == "ambiguous_same_timestamp_version"
    assert excluded_reasons[("688981.SH", 89.0)] == "ambiguous_same_timestamp_version"

    # 时区混用统一抛 ValueError（含 overwritten_in_place 分支）
    mixed_tz = VersionedObservation(
        symbol="000001.SZ", as_of=datetime(2026, 12, 29, 14, 30, 0),
        value=12.40, received_at=datetime(2026, 12, 29, 14, 29, 58),
        revised_at=datetime(2026, 12, 29, 19, 56, 0, tzinfo=TZ_SH),
        overwritten_in_place=True,
    )
    with pytest.raises(ValueError, match="mixed naive and aware"):
        select_intraday_replay_versions([mixed_tz], cutoff=cutoff)

    # 夏令时回拨（fold=1）实际晚于 cutoff，按 UTC 归一化后必须拦截
    ny = ZoneInfo("America/New_York")
    dst_cutoff = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0)
    dst_future = datetime(2026, 11, 1, 1, 15, tzinfo=ny, fold=1)
    dst_obs = VersionedObservation(
        symbol="600036.SH", as_of=dst_future, value=35.0, received_at=dst_future,
    )
    dst_sel = select_intraday_replay_versions([dst_obs], cutoff=dst_cutoff)
    assert dst_sel.accepted == ()
    assert dst_sel.excluded[0][1] == "future_as_of_after_cutoff"

    # 同时间戳完全幂等重传保留 1 条，其余标 duplicate_identical_version
    idem = select_intraday_replay_versions([intraday_v2, intraday_v2], cutoff=cutoff)
    assert len(idem.accepted) == 1
    assert idem.excluded == ((intraday_v2, "duplicate_identical_version"),)


# ===========================================================================
# 2. 午间边界与量额（5 分钟 + 保留既有 1 分钟开盘竞价口径）
# ===========================================================================


def _make_five_min_bars(
    day: date, grid: tuple[time, ...], *, price: float = 10.0, volume: float = 100.0, tz=None,
):
    return [
        FiveMinBar(
            dt=datetime.combine(day, t, tzinfo=tz),
            open=price, high=price, low=price, close=price,
            volume=volume, amount=price * volume,
        )
        for t in grid
    ]


def test_five_minute_end_and_start_label_grids_have_48_bars():
    """结束时间标签（09:35..11:30, 13:05..15:00）与起始时间标签均精确为 48 根。"""
    day = date(2026, 12, 29)
    assert len(_EXPECTED_END_GRID) == 48
    assert len(_EXPECTED_START_GRID) == 48

    end_ok = audit_five_minute_bars(
        _make_five_min_bars(day, _EXPECTED_END_GRID, tz=TZ_SH),
        label_semantics="end", expected_day=day,
    )
    start_ok = audit_five_minute_bars(
        _make_five_min_bars(day, _EXPECTED_START_GRID, tz=TZ_SH),
        label_semantics="start", expected_day=day,
    )
    assert end_ok.status == "ok" and end_ok.observed_bars == 48 and end_ok.volume_diff == 0.0
    assert start_ok.status == "ok" and start_ok.observed_bars == 48 and start_ok.volume_diff == 0.0


def test_five_minute_end_label_with_1300_bar_flags_boundary_volume_and_vwap_drift():
    """结束时间标记 5 分钟样本加入有成交量的 13:00 记录：
    检出午间边界越界、聚合量额重复计量与加权均价（VWAP）偏移。
    """
    day = date(2026, 12, 29)
    bars = _make_five_min_bars(day, _EXPECTED_END_GRID, price=10.0, volume=100.0)
    extra_1300 = FiveMinBar(
        dt=datetime.combine(day, time(13, 0)),
        open=12.0, high=12.0, low=12.0, close=12.0,
        volume=200.0, amount=2400.0,
    )
    res = audit_five_minute_bars([*bars[:24], extra_1300, *bars[24:]], label_semantics="end")
    assert res.status == "boundary_violation"
    assert res.reason == "unexpected_lunch_boundary_1300"
    assert res.observed_bars == 49
    assert res.unexpected_times == (time(13, 0),)
    assert res.baseline_volume == pytest.approx(4800.0)
    assert res.raw_volume == pytest.approx(5000.0)
    assert res.volume_diff == pytest.approx(200.0)
    assert res.amount_diff == pytest.approx(2400.0)
    assert res.baseline_vwap == pytest.approx(10.0)
    assert res.raw_vwap == pytest.approx(50400.0 / 5000.0)
    assert res.vwap_diff == pytest.approx(50400.0 / 5000.0 - 10.0)


def test_five_minute_unknown_cross_day_wrong_tz_invalid_values_and_order_independent_duplicates():
    """覆盖 B2/H1/H2/M2 负例：
    - 未知语义隔离且基准/差值为 None（不伪造 0 偏差）；
    - 跨日拼接、UTC 时区显式隔离；
    - 负量额 / NaN 显式阻断；
    - 重复时间戳结果与输入顺序无关且不猜测首条为真值。
    """
    d1, d2 = date(2026, 12, 29), date(2026, 12, 30)
    bars = _make_five_min_bars(d1, _EXPECTED_END_GRID, price=10.0, volume=100.0)

    # 未知语义：保留原值与条数，但基准/差值置 None（空输入亦隔离且基准/差值为 None）
    unk = audit_five_minute_bars(bars, label_semantics="unknown")
    assert unk.status == "isolated" and unk.reason == "unknown_timestamp_label_semantics"
    assert unk.observed_bars == 48 and unk.raw_volume == pytest.approx(4800.0)
    assert unk.baseline_volume is None and unk.baseline_amount is None
    assert unk.volume_diff is None and unk.amount_diff is None and unk.vwap_diff is None

    unk_empty = audit_five_minute_bars([], label_semantics="unknown")
    assert unk_empty.status == "isolated" and unk_empty.reason == "unknown_timestamp_label_semantics"
    assert unk_empty.baseline_volume is None and unk_empty.baseline_amount is None and unk_empty.missing_times == ()

    # OHLC 不自洽、有量无额、无量有额与求和溢出均须阻断
    bad_ohlc = FiveMinBar(datetime.combine(d1, time(9, 35)), 10.0, 9.5, 9.0, 10.0, 100.0, 1000.0)
    assert audit_five_minute_bars([bad_ohlc, *bars[1:]], label_semantics="end").reason == "invalid_bar_values"

    vol_no_amt = FiveMinBar(datetime.combine(d1, time(9, 35)), 10.0, 10.0, 10.0, 10.0, 100.0, 0.0)
    assert audit_five_minute_bars([vol_no_amt, *bars[1:]], label_semantics="end").reason == "invalid_bar_values"

    amt_no_vol = FiveMinBar(datetime.combine(d1, time(9, 35)), 10.0, 10.0, 10.0, 10.0, 0.0, 1000.0)
    assert audit_five_minute_bars([amt_no_vol, *bars[1:]], label_semantics="end").reason == "invalid_bar_values"

    inf_sum_bars = _make_five_min_bars(d1, _EXPECTED_END_GRID, price=1e307, volume=10.0)
    inf_res = audit_five_minute_bars(inf_sum_bars, label_semantics="end")
    assert inf_res.status == "boundary_violation" and inf_res.raw_amount is None and inf_res.baseline_amount is None

    # 跨日拼接（d1 上午 + d2 下午 = 48 根）显式隔离
    cross_day = _make_five_min_bars(d1, _EXPECTED_END_GRID[:24]) + _make_five_min_bars(d2, _EXPECTED_END_GRID[24:])
    cross_res = audit_five_minute_bars(cross_day, label_semantics="end")
    assert cross_res.status == "isolated" and cross_res.reason == "multi_day_or_wrong_day_bars"

    # UTC 时区显式隔离
    utc_bars = _make_five_min_bars(d1, _EXPECTED_END_GRID, tz=timezone.utc)
    utc_res = audit_five_minute_bars(utc_bars, label_semantics="end")
    assert utc_res.status == "isolated" and utc_res.reason == "invalid_or_mixed_timezone"

    # 负成交量 / NaN 金额显式阻断
    neg_bar = FiveMinBar(datetime.combine(d1, time(9, 35)), 10.0, 10.0, 10.0, 10.0, -100.0, -1000.0)
    neg_res = audit_five_minute_bars([neg_bar, *bars[1:]], label_semantics="end")
    assert neg_res.status == "boundary_violation" and neg_res.reason == "invalid_bar_values"
    assert neg_res.invalid_bar_count == 1 and neg_res.baseline_volume is None

    nan_bar = FiveMinBar(datetime.combine(d1, time(9, 35)), 10.0, 10.0, 10.0, 10.0, 100.0, float("nan"))
    nan_res = audit_five_minute_bars([nan_bar, *bars[1:]], label_semantics="end")
    assert nan_res.status == "boundary_violation" and nan_res.reason == "invalid_bar_values"

    # 重复时间戳：调换顺序结果完全一致，且不猜测首条作为基线
    dup_a = FiveMinBar(datetime.combine(d1, time(9, 35)), 10.0, 10.0, 10.0, 10.0, 100.0, 1000.0)
    dup_b = FiveMinBar(datetime.combine(d1, time(9, 35)), 12.0, 12.0, 12.0, 12.0, 200.0, 2400.0)
    res_ab = audit_five_minute_bars([dup_a, dup_b, *bars[1:]], label_semantics="end")
    res_ba = audit_five_minute_bars([dup_b, dup_a, *bars[1:]], label_semantics="end")
    assert res_ab == res_ba
    assert res_ab.status == "boundary_violation" and res_ab.reason == "duplicate_bar_timestamps"
    assert res_ab.duplicate_times == (time(9, 35),)
    assert res_ab.baseline_volume is None and res_ab.vwap_diff is None


def test_one_minute_consumer_preserves_0930_auction_and_flags_1300_separately(
    warehouse: Warehouse, write_daily_bars,
):
    """既有 1 分钟消费者 `check_minute_bars` 独立验证：
    - 合法 09:30 开盘集合竞价样本无任何告警（不套用 5 分钟规则）；
    - 加入有成交量的 13:00 记录后，触发 `outside_session` 与 `volume_vs_daily`。
    """
    d_ok, d_bad = date(2026, 12, 28), date(2026, 12, 29)
    sym = "600036.SH"

    def _seed(day: date, rows: list[tuple], daily_vol: float):
        warehouse.write(
            "minute_bars",
            pa.table(
                {
                    "symbol": [sym] * len(rows),
                    "dt": [datetime.combine(day, time(h, m)) for h, m, *_ in rows],
                    "open": [float(r[2]) for r in rows],
                    "high": [float(r[3]) for r in rows],
                    "low": [float(r[4]) for r in rows],
                    "close": [float(r[5]) for r in rows],
                    "volume": [int(r[6]) for r in rows],
                    "amount": [0.0] * len(rows),
                },
                schema=schema.MINUTE_BARS,
            ),
            year=day.year,
        )
        write_daily_bars(warehouse, pl.DataFrame({
            "symbol": [sym], "dt": [day],
            "open": [10.0], "high": [10.2], "low": [9.9], "close": [10.2],
            "volume": [daily_vol], "amount": [0.0],
        }))

    # 独立合法 09:30 样本：0 问题
    _seed(d_ok, [(9, 30, 10.0, 10.0, 10.0, 10.0, 300), (13, 1, 10.0, 10.2, 9.9, 10.1, 400), (15, 0, 10.1, 10.2, 10.0, 10.2, 300)], 1000.0)
    assert check_minute_bars(warehouse, d_ok) == []

    # 加入有成交量的 13:00 记录：检出 outside_session 与 volume_vs_daily
    _seed(d_bad, [(9, 30, 10.0, 10.0, 10.0, 10.0, 300), (13, 0, 10.0, 10.1, 10.0, 10.1, 200), (13, 1, 10.0, 10.2, 9.9, 10.1, 400), (15, 0, 10.1, 10.2, 10.0, 10.2, 300)], 1000.0)
    rules = {i.rule for i in check_minute_bars(warehouse, d_bad)}
    assert {"outside_session", "volume_vs_daily"} <= rules
    assert "first_bar_open" not in rules


# ===========================================================================
# 3. 复权与缺口
# ===========================================================================


def test_split_100_to_50_with_factor_1_to_2_has_zero_adjusted_return_and_detects_misuse(
    warehouse: Warehouse, write_daily_bars,
):
    """合成原价 100→50、累计因子 1→2 拆分样本：
    - 正确后复权收益为 0；
    - 倒用因子（-75%）或混用原始价（-50%）均能被明确识别；
    - 拒绝非法 tolerance（inf / 负数）与非有限 reported_return；
    - 联动真实消费者 `build_adj_factors` 与 `verify_computed_factors`。
    """
    sym = "600036.SH"
    d1, d2 = date(2026, 12, 28), date(2026, 12, 29)

    report = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=100.0, cum_factor=1.0),
            DailyObservation(sym, d2, close=50.0, cum_factor=2.0),
        ],
    )
    assert report.valid_denominator == 1
    assert report.intervals[0].adjusted_return == pytest.approx(0.0)
    assert report.intervals[0].excluded_reason is None

    assert verify_adjustment_consistency(
        prev_close=100.0, curr_close=50.0, prev_factor=1.0, curr_factor=2.0, reported_return=0.0,
    ) == (True, None)
    assert verify_adjustment_consistency(
        prev_close=100.0, curr_close=50.0, prev_factor=1.0, curr_factor=2.0, reported_return=-0.75,
    ) == (False, "inverted_factor_applied")
    assert verify_adjustment_consistency(
        prev_close=100.0, curr_close=50.0, prev_factor=1.0, curr_factor=2.0, reported_return=-0.50,
    ) == (False, "unadjusted_raw_price_mixed")
    assert verify_adjustment_consistency(
        prev_close=100.0, curr_close=50.0, prev_factor=1.0, curr_factor=2.0, reported_return=float("nan"),
    ) == (False, "non_finite_reported_return")

    with pytest.raises(ValueError, match="tolerance"):
        verify_adjustment_consistency(
            prev_close=100.0, curr_close=50.0, prev_factor=1.0, curr_factor=2.0,
            reported_return=-0.50, tolerance=float("inf"),
        )
    with pytest.raises(ValueError, match="tolerance"):
        verify_adjustment_consistency(
            prev_close=100.0, curr_close=50.0, prev_factor=1.0, curr_factor=2.0,
            reported_return=0.0, tolerance=-1e-6,
        )

    write_daily_bars(warehouse, pl.DataFrame({
        "symbol": [sym, sym],
        "dt": [d1, d2],
        "open": [100.0, 50.0],
        "high": [100.0, 50.0],
        "low": [100.0, 50.0],
        "close": [100.0, 50.0],
        "pre_close": [100.0, 50.0],
        "factor": [1.0, 2.0],
        "volume": [1000.0, 2000.0],
        "amount": [100000.0, 100000.0],
    }))
    assert build_adj_factors(warehouse) == 2
    assert verify_computed_factors(WarehouseQuery(warehouse), d1, d2).height == 0

    path = warehouse.root / "tushare_daily" / "year=2026" / "part.parquet"
    pl.read_parquet(path).with_columns(
        pl.when(pl.col("dt") == d2).then(0.5).otherwise(pl.col("factor")).alias("factor")
    ).write_parquet(path)
    diff = verify_computed_factors(WarehouseQuery(warehouse), d1, d2)
    assert diff.height == 1
    assert diff["symbol"].to_list() == [sym]
    assert diff["dt"].to_list() == [d2]
    assert diff["direct"].to_list()[0] == pytest.approx(0.5)
    assert diff["computed"].to_list()[0] == pytest.approx(2.0)


def test_adjacent_calendar_intervals_never_bridge_gaps_suspensions_or_invalid_values():
    """按交易日历先组成相邻区间，逐一排除单边缺行、停牌、无效价格/因子，绝不跨缺口连算。"""
    sym = "600036.SH"
    days = [date(2026, 12, d) for d in (21, 22, 23, 24, 25, 28, 29)]
    observations = [
        DailyObservation(sym, days[0], close=10.0, cum_factor=1.0),
        DailyObservation(sym, days[1], close=11.0, cum_factor=1.0),
        DailyObservation(sym, days[3], close=12.0, cum_factor=1.0),
        DailyObservation(sym, days[4], close=12.0, cum_factor=1.0, suspended=True),
        DailyObservation(sym, days[5], close=0.0, cum_factor=1.0),
        DailyObservation(sym, days[6], close=13.0, cum_factor=0.0),
    ]
    report = compute_adjacent_adjusted_returns(symbol=sym, sessions=days, observations=observations)
    assert report.duplicate_keys == ()
    assert report.out_of_calendar_dates == ()
    assert report.total_intervals == 6
    assert report.valid_denominator == 1

    reasons = [(it.prev_day, it.curr_day, it.excluded_reason, it.adjusted_return) for it in report.intervals]
    assert reasons[0] == (days[0], days[1], None, pytest.approx(0.1))
    assert reasons[1] == (days[1], days[2], "missing_curr", None)
    assert reasons[2] == (days[2], days[3], "missing_prev", None)
    assert reasons[3] == (days[3], days[4], "suspended_curr", None)
    assert reasons[4] == (days[4], days[5], "suspended_prev", None)
    assert reasons[5] == (days[5], days[6], "invalid_price", None)


def test_duplicate_keys_out_of_calendar_and_numeric_extremes_are_handled_safely():
    """覆盖 H4/M3：重复键、日历外日期 fail-closed 拦截；极端量级不产生 NaN 或 ZeroDivisionError。"""
    sym = "600036.SH"
    d1, d2, d3 = date(2026, 12, 25), date(2026, 12, 28), date(2026, 12, 29)
    non_session = date(2026, 12, 27)  # 周日非交易日

    dup = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2, d3],
        observations=[
            DailyObservation(sym, d1, close=10.0, cum_factor=1.0),
            DailyObservation(sym, d2, close=10.5, cum_factor=1.0),
            DailyObservation(sym, d2, close=10.6, cum_factor=1.0),
            DailyObservation(sym, d3, close=11.0, cum_factor=1.0),
        ],
    )
    assert dup.duplicate_keys == (d2,)
    assert dup.valid_denominator == 0 and dup.intervals == ()

    ooc = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=10.0, cum_factor=1.0),
            DailyObservation(sym, non_session, close=10.2, cum_factor=1.0),
            DailyObservation(sym, d2, close=10.5, cum_factor=1.0),
        ],
    )
    assert ooc.out_of_calendar_dates == (non_session,)
    assert ooc.valid_denominator == 0 and ooc.intervals == ()

    # 极端大/小量级：按同量级比值计算稳定返回 0.0，绝不产生 NaN 或 ZeroDivisionError
    huge = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=1e308, cum_factor=2.0),
            DailyObservation(sym, d2, close=1e308, cum_factor=2.0),
        ],
    )
    assert huge.valid_denominator == 1 and huge.intervals[0].adjusted_return == pytest.approx(0.0)

    tiny = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=1e-300, cum_factor=1e-300),
            DailyObservation(sym, d2, close=1e-300, cum_factor=1e-300),
        ],
    )
    assert tiny.valid_denominator == 1 and tiny.intervals[0].adjusted_return == pytest.approx(0.0)

    # 独立 invalid_factor 负例（前一日价格有效，当日因子无效）
    bad_fac = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=10.0, cum_factor=1.0),
            DailyObservation(sym, d2, close=10.5, cum_factor=0.0),
        ],
    )
    assert bad_fac.valid_denominator == 0 and bad_fac.intervals[0].excluded_reason == "invalid_factor"

    # 极端溢出与下溢为 0.0：均须排除且不计入 valid_denominator
    overflow = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=1e-200, cum_factor=1e-200),
            DailyObservation(sym, d2, close=1e200, cum_factor=1e200),
        ],
    )
    assert overflow.valid_denominator == 0
    assert overflow.intervals[0].excluded_reason == "numeric_overflow_or_underflow"

    underflow = compute_adjacent_adjusted_returns(
        symbol=sym,
        sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=1e308, cum_factor=1.0),
            DailyObservation(sym, d2, close=1e-308, cum_factor=1.0),
        ],
    )
    assert underflow.valid_denominator == 0
    assert underflow.intervals[0].excluded_reason == "numeric_overflow_or_underflow"
    # 单比值有限但乘积上溢 / 下溢（1e200 * 1e200 与 1e-200 * 1e-200）
    prod_over = compute_adjacent_adjusted_returns(
        symbol=sym, sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=1.0, cum_factor=1.0),
            DailyObservation(sym, d2, close=1e200, cum_factor=1e200),
        ],
    )
    assert prod_over.valid_denominator == 0 and prod_over.intervals[0].excluded_reason == "numeric_overflow_or_underflow"

    prod_under = compute_adjacent_adjusted_returns(
        symbol=sym, sessions=[d1, d2],
        observations=[
            DailyObservation(sym, d1, close=1.0, cum_factor=1.0),
            DailyObservation(sym, d2, close=1e-200, cum_factor=1e-200),
        ],
    )
    assert prod_under.valid_denominator == 0 and prod_under.intervals[0].excluded_reason == "numeric_overflow_or_underflow"

    assert verify_adjustment_consistency(
        prev_close=1e308, curr_close=1e-308, prev_factor=1.0, curr_factor=1.0, reported_return=-1.0,
    ) == (False, "numeric_overflow_or_underflow")
