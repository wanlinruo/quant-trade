"""A 类真实性规则必须能在构造的坏数据上报警。"""

from datetime import date, datetime

import polars as pl
import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.catalog import checks as C
from qsys.data.catalog import rules_truth  # noqa: F401
from qsys.data.query import WarehouseQuery

D = [date(2026, 9, day) for day in (7, 8, 9)]
NOW = datetime(2026, 9, 15, 19, 30)


@pytest.fixture
def ctx(warehouse):
    return C.CheckContext(WarehouseQuery(warehouse), warehouse, D[0], D[-1])


def _daily(rows, warehouse):
    frame = pl.DataFrame(rows)
    missing = [name for name in schema.TUSHARE_DAILY.names if name not in frame.columns]
    frame = frame.with_columns([
        pl.lit(None, dtype=pl.Utf8 if name == "name" else pl.Float64).alias(name)
        for name in missing
    ]).select(schema.TUSHARE_DAILY.names)
    warehouse.write("tushare_daily", frame.to_arrow().cast(schema.TUSHARE_DAILY), year=2026)


def _run(check_id, ctx, tmp_path):
    return C.run_checks(ctx, "truth-test", NOW, only=[C.CHECKS[check_id]],
                        artifacts=tmp_path).row(0, named=True)


def _flags(rows, warehouse):
    frame = pl.DataFrame(rows)
    missing = [name for name in schema.DAILY_FLAGS.names if name not in frame.columns]
    bools = {"is_limit_up", "is_limit_down", "touched_limit_up",
             "is_broken_board", "is_first_board", "is_st"}
    frame = frame.with_columns([
        pl.lit(None, dtype=(pl.Boolean if name in bools else
                           pl.Utf8 if name == "st_source" else pl.Float64)).alias(name)
        for name in missing
    ]).select(schema.DAILY_FLAGS.names)
    warehouse.write("daily_flags", frame.to_arrow().cast(schema.DAILY_FLAGS), year=2026)


def test_amount_dimension_accepts_correct_units(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 10.0,
             "low": 9.5, "high": 10.5,
             "volume": 1000.0, "amount": 1_000_000.0}], warehouse)
    assert _run("A1.dimension.amount_vs_volume_close", ctx, tmp_path)["passed"] is True


def test_amount_dimension_catches_lost_multiplier(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 10.0,
             "low": 9.5, "high": 10.5,
             "volume": 1000.0, "amount": 1000.0}], warehouse)
    assert _run("A1.dimension.amount_vs_volume_close", ctx, tmp_path)["violations"] == 1


def test_amount_dimension_accepts_vwap_far_from_close(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 10.0,
             "low": 8.0, "high": 10.5,
             "volume": 1000.0, "amount": 850_000.0}], warehouse)
    assert _run("A1.dimension.amount_vs_volume_close", ctx, tmp_path)["passed"] is True


@pytest.mark.parametrize("field,actual,expected", [
    ("pct_change", 0.0599, (16.71 / 16.70 - 1) * 100),
    ("turnover_ratio", 0.2162, 11366.64 * 100 / 525859082 * 100),
])
def test_four_decimal_source_fields_accept_rounding(field, actual, expected):
    frame = pl.DataFrame({"actual": [actual], "expected": [expected]})
    bad, checked = rules_truth._relative_bad(
        frame, rules_truth._REL_TOL, rules_truth._FOUR_DECIMAL_ABS_TOL,
    )
    assert checked == 1 and bad.height == 0


def test_change_identity_catches_bad_pre_close(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 11.0,
             "pre_close": 10.0, "change": 5.0}], warehouse)
    assert _run("A3.change_identity", ctx, tmp_path)["violations"] == 1


def test_market_cap_identity_catches_bad_shares(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 10.0,
             "market_cap": 1e10, "total_shares": 5e8,
             "circulating_market_cap": 4e9, "circulating_shares": 4e8}], warehouse)
    assert _run("A3.market_cap_vs_shares", ctx, tmp_path)["violations"] == 1


def test_market_cap_rule_accepts_cross_listed_share_scope(ctx, warehouse, tmp_path):
    """全球总股本可大于 A 股市值采用的计价股本，不能误报 A+H/ADR。"""
    _daily([{
        "symbol": "688235.SH", "dt": D[0], "close": 253.56,
        "total_shares": 1_542_285_181.0,
        "market_cap": 372_550_332_528.0,
        "circulating_shares": 115_055_260.0,
        "circulating_market_cap": 29_173_421_868.0,
    }], warehouse)
    assert _run("A3.market_cap_vs_shares", ctx, tmp_path)["passed"] is True


def test_market_cap_rule_accepts_previous_session_share_on_change_day(
    ctx, warehouse, tmp_path,
):
    """daily_basic 的市值在股本变化日可能仍按上一交易日股本计算。"""
    _daily([
        {"symbol": "300803.SZ", "dt": D[0], "close": 80.0,
         "total_shares": 616_500_530.0, "market_cap": 49_320_042_400.0,
         "circulating_shares": 612_047_797.0,
         "circulating_market_cap": 48_963_823_760.0},
        {"symbol": "300803.SZ", "dt": D[1], "close": 77.15,
         "total_shares": 616_536_061.0,
         "market_cap": 616_500_530.0 * 77.15,
         "circulating_shares": 611_879_416.0,
         "circulating_market_cap": 612_047_797.0 * 77.15},
    ], warehouse)
    assert _run("A3.market_cap_vs_shares", ctx, tmp_path)["passed"] is True


def _stale_market_cap_rows(stale_sessions):
    """股本在第 1 个交易日切新值，此后 `stale_sessions` 天市值仍按旧股本计价。"""
    days = [date(2026, 8, 24 + i) for i in range(5)] + [date(2026, 8, 31)] + [date(2026, 9, 1 + i) for i in range(4)]
    old, new = (616_500_530.0, 612_047_797.0), (616_536_061.0, 611_879_416.0)
    rows = [{"symbol": "300803.SZ", "dt": days[0], "close": 80.0,
             "total_shares": old[0], "market_cap": old[0] * 80.0,
             "circulating_shares": old[1], "circulating_market_cap": old[1] * 80.0}]
    for day in days[1:1 + stale_sessions]:
        rows.append({"symbol": "300803.SZ", "dt": day, "close": 77.15,
                     "total_shares": new[0], "market_cap": old[0] * 77.15,
                     "circulating_shares": new[1], "circulating_market_cap": old[1] * 77.15})
    return rows


@pytest.mark.parametrize("stale_sessions,passed", [(5, True), (6, False)])
def test_market_cap_rule_tolerates_source_lag_up_to_the_window(
    warehouse, tmp_path, stale_sessions, passed,
):
    """生产 2026：daily_basic 市值滞后股本变化常达 3~5 个交易日；更久的仍要报。"""
    rows = _stale_market_cap_rows(stale_sessions)
    _daily(rows, warehouse)
    last = rows[-1]["dt"]
    ctx = C.CheckContext(WarehouseQuery(warehouse), warehouse, last, last)
    assert _run("A3.market_cap_vs_shares", ctx, tmp_path)["passed"] is passed


def test_missed_exdiv_flags_gap_without_factor_jump(ctx, warehouse, tmp_path):
    _daily([
        {"symbol": "000430.SZ", "dt": D[0], "close": 10.0, "pre_close": 10.0, "factor": 2.0},
        {"symbol": "000430.SZ", "dt": D[1], "close": 8.0, "pre_close": 8.0, "factor": 2.0},
    ], warehouse)
    row = _run("A3.missed_exdiv", ctx, tmp_path)
    assert row["violations"] == 1 and row["sample_path"] is not None


def test_missed_exdiv_accepts_matching_jump(ctx, warehouse, tmp_path):
    _daily([
        {"symbol": "600036.SH", "dt": D[0], "close": 10.0, "pre_close": 10.0, "factor": 2.0},
        {"symbol": "600036.SH", "dt": D[1], "close": 8.0, "pre_close": 8.0, "factor": 2.5},
    ], warehouse)
    assert _run("A3.missed_exdiv", ctx, tmp_path)["violations"] == 0


def test_missed_exdiv_does_not_cross_official_listing_boundary(
    ctx, warehouse, tmp_path,
):
    """920 的挂牌历史与北交所上市历史不能连成同一条因子时间序列。"""
    _daily([
        {"symbol": "920001.BJ", "dt": D[0], "close": 1.0,
         "pre_close": 1.0, "factor": 1.0},
        {"symbol": "920001.BJ", "dt": D[1], "close": 10.0,
         "pre_close": 10.0, "factor": 9.0},
    ], warehouse)
    warehouse.write(
        "security_master",
        pa.table({
            "symbol": ["920001.BJ"], "name": ["x"], "market": ["BJ"],
            "list_date": [D[1]], "delist_date": [None], "board": ["bse"],
            "as_of": [None],
        }, schema=schema.SECURITY_MASTER),
    )

    row = _run("A3.missed_exdiv", ctx, tmp_path)
    assert row["violations"] == 0
    assert row["checked_rows"] == 0


@pytest.mark.parametrize("symbol,rows,violations", [
    # 生产 689009.SH 2026-08-07：因子只有 3 位小数，跳变 1.030010 与价格缺口 1.029483
    # 的差完全落在舍入误差内
    ("689009.SH", [(42.6, 42.26, 1.033), (40.09, 41.38, 1.064)], 0),
    # 生产 300091.SZ 2026-02-12：转增 0.132616，前收隐含 1.1326，因子只跳 1.1111
    ("300091.SZ", [(3.16, 3.05, 12.201), (3.1, 2.79, 13.5567)], 1),
])
def test_missed_exdiv_allows_factor_rounding_but_not_real_mismatch(
    ctx, warehouse, tmp_path, symbol, rows, violations,
):
    _daily([
        {"symbol": symbol, "dt": day, "close": close, "pre_close": pre_close, "factor": factor}
        for day, (close, pre_close, factor) in zip(D, rows)
    ], warehouse)
    assert _run("A3.missed_exdiv", ctx, tmp_path)["violations"] == violations


def test_limit_list_allows_only_st_to_be_missing(ctx, warehouse, tmp_path):
    _flags([
        {"dt": D[0], "symbol": "600036.SH", "is_limit_up": True, "is_st": False},
        {"dt": D[0], "symbol": "600001.SH", "is_limit_up": True, "is_st": True},
    ], warehouse)
    listed = pl.DataFrame([{
        "symbol": "600036.SH", "dt": D[0], "limit_type": "U",
        "limit_times": 1, "open_times": 0, "first_time": "09:30",
        "fd_amount": 0.0, "limit_amount": 0.0, "float_mv": 0.0,
    }]).select(schema.LIMIT_LIST_DAILY.names)
    warehouse.write("limit_list_daily", listed.to_arrow().cast(schema.LIMIT_LIST_DAILY), year=2026)
    assert _run("A3.limit_list_vs_selfcalc", ctx, tmp_path)["passed"] is True


def test_limit_list_reports_non_st_gap(ctx, warehouse, tmp_path):
    _flags([{"dt": D[0], "symbol": "600002.SH",
             "is_limit_up": True, "is_st": False}], warehouse)
    # 另一只股票的记录证明接口当天已经到货；此时缺少 600002 才是真差异。
    listed = pl.DataFrame([{
        "symbol": "600003.SH", "dt": D[0], "limit_type": "D",
        "limit_times": 1, "open_times": 0, "first_time": "09:30",
        "fd_amount": 0.0, "limit_amount": 0.0, "float_mv": 0.0,
    }]).select(schema.LIMIT_LIST_DAILY.names)
    warehouse.write(
        "limit_list_daily",
        listed.to_arrow().cast(schema.LIMIT_LIST_DAILY),
        year=2026,
    )
    assert _run("A3.limit_list_vs_selfcalc", ctx, tmp_path)["violations"] == 1


def test_limit_list_comparison_is_not_applicable_before_source_arrives(
    ctx, warehouse, tmp_path,
):
    _flags([{"dt": D[0], "symbol": "600002.SH",
             "is_limit_up": True, "is_st": False}], warehouse)
    row = _run("A3.limit_list_vs_selfcalc", ctx, tmp_path)
    assert row["passed"] is True
    assert row["checked_rows"] == 0
    assert "不适用" in row["detail"]


def _write_suspensions(warehouse, rows: list[dict]) -> None:
    df = pl.DataFrame(rows, schema={
        "symbol": pl.Utf8, "dt": pl.Date, "suspend_type": pl.Utf8, "suspend_timing": pl.Utf8,
    }).select(schema.SUSPEND_DAILY.names)
    warehouse.write("suspend_daily", df.to_arrow().cast(schema.SUSPEND_DAILY), year=2026)


def test_limit_list_explains_full_day_suspended_no_bar_record(ctx, warehouse, tmp_path):
    # 生产 2026-12-22 603360.SH：全天停牌无日线，但 limit_list_d 仍挂 U
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 11.0, "pre_close": 10.0}], warehouse)
    _flags([{"dt": D[0], "symbol": "600036.SH", "is_limit_up": True, "is_st": False}], warehouse)
    _write_suspensions(warehouse, [
        {"symbol": "603360.SH", "dt": D[0], "suspend_type": "S", "suspend_timing": None},
    ])
    listed = pl.DataFrame([
        {
            "symbol": "600036.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 1, "open_times": 0, "first_time": "093000",
            "fd_amount": 100.0, "limit_amount": 0.0, "float_mv": 1000.0,
        },
        {
            "symbol": "603360.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 2, "open_times": 0, "first_time": "0",
            "fd_amount": 0.0, "limit_amount": None, "float_mv": 9272716577.0,
        },
    ]).select(schema.LIMIT_LIST_DAILY.names)
    warehouse.write("limit_list_daily", listed.to_arrow().cast(schema.LIMIT_LIST_DAILY), year=2026)
    row = _run("A3.limit_list_vs_selfcalc", ctx, tmp_path)
    assert row["passed"] is True
    assert row["violations"] == 0
    assert "全天停牌无日线 1" in row["detail"]


@pytest.mark.parametrize("suspend_rows,write_daily", [
    # 1. 无停牌记录：只在 limit_list 仍须阻断
    ([], True),
    # 2. 盘中临停有明确时段：不豁免
    ([{"symbol": "603360.SH", "dt": D[0], "suspend_type": "S", "suspend_timing": "09:30-10:00"}], True),
    # 3. 同日既有 S/null 又有 R 复牌：不豁免
    ([
        {"symbol": "603360.SH", "dt": D[0], "suspend_type": "S", "suspend_timing": None},
        {"symbol": "603360.SH", "dt": D[0], "suspend_type": "R", "suspend_timing": None},
    ], True),
    # 4. 当日 tushare_daily 整日缺失：fail-closed 不豁免
    ([{"symbol": "603360.SH", "dt": D[0], "suspend_type": "S", "suspend_timing": None}], False),
])
def test_limit_list_keeps_blocking_when_not_proven_full_day_suspended_no_bar(
    ctx, warehouse, tmp_path, suspend_rows, write_daily,
):
    if write_daily:
        _daily([{"symbol": "600036.SH", "dt": D[0], "close": 11.0, "pre_close": 10.0}], warehouse)
    _flags([{"dt": D[0], "symbol": "600036.SH", "is_limit_up": True, "is_st": False}], warehouse)
    if suspend_rows:
        _write_suspensions(warehouse, suspend_rows)
    listed = pl.DataFrame([
        {
            "symbol": "600036.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 1, "open_times": 0, "first_time": "093000",
            "fd_amount": 100.0, "limit_amount": 0.0, "float_mv": 1000.0,
        },
        {
            "symbol": "603360.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 2, "open_times": 0, "first_time": "0",
            "fd_amount": 0.0, "limit_amount": None, "float_mv": 9272716577.0,
        },
    ]).select(schema.LIMIT_LIST_DAILY.names)
    warehouse.write("limit_list_daily", listed.to_arrow().cast(schema.LIMIT_LIST_DAILY), year=2026)
    row = _run("A3.limit_list_vs_selfcalc", ctx, tmp_path)
    assert row["passed"] is False
    assert row["violations"] == 1


def test_limit_list_mixed_diff_exempts_only_st_and_full_day_suspended_no_bar(
    ctx, warehouse, tmp_path,
):
    # 同日混合：
    # - 600036.SH：双边一致
    # - 600001.SH：只在自算且 ST（豁免）
    # - 600002.SH：只在自算且非 ST（阻断 #1）
    # - 603360.SH：只在 limit_list 且全天停牌无日线（豁免）
    # - 600003.SH：只在 limit_list 且无停牌（阻断 #2）
    _daily([
        {"symbol": "600036.SH", "dt": D[0], "close": 11.0, "pre_close": 10.0},
        {"symbol": "600001.SH", "dt": D[0], "close": 5.25, "pre_close": 5.0},
        {"symbol": "600002.SH", "dt": D[0], "close": 11.0, "pre_close": 10.0},
    ], warehouse)
    _flags([
        {"dt": D[0], "symbol": "600036.SH", "is_limit_up": True, "is_st": False},
        {"dt": D[0], "symbol": "600001.SH", "is_limit_up": True, "is_st": True},
        {"dt": D[0], "symbol": "600002.SH", "is_limit_up": True, "is_st": False},
    ], warehouse)
    _write_suspensions(warehouse, [
        {"symbol": "603360.SH", "dt": D[0], "suspend_type": "S", "suspend_timing": None},
    ])
    listed = pl.DataFrame([
        {
            "symbol": "600036.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 1, "open_times": 0, "first_time": "093000",
            "fd_amount": 100.0, "limit_amount": 0.0, "float_mv": 1000.0,
        },
        {
            "symbol": "603360.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 2, "open_times": 0, "first_time": "0",
            "fd_amount": 0.0, "limit_amount": None, "float_mv": 9272716577.0,
        },
        {
            "symbol": "600003.SH", "dt": D[0], "limit_type": "U",
            "limit_times": 1, "open_times": 0, "first_time": "093500",
            "fd_amount": 50.0, "limit_amount": 0.0, "float_mv": 1000.0,
        },
    ]).select(schema.LIMIT_LIST_DAILY.names)
    warehouse.write("limit_list_daily", listed.to_arrow().cast(schema.LIMIT_LIST_DAILY), year=2026)

    row = _run("A3.limit_list_vs_selfcalc", ctx, tmp_path)
    assert row["passed"] is False
    assert row["violations"] == 2
    assert row["checked_rows"] == 3
    assert "全天停牌无日线 1" in row["detail"]
    sample = pl.read_parquet(row["sample_path"]).sort("symbol")
    assert sample.rows() == [
        ("600002.SH", D[0], "只在自算且非ST"),
        ("600003.SH", D[0], "只在limit_list"),
    ]


def test_limit_price_rule_reports_direct_source_disagreement(ctx, warehouse, tmp_path):
    _flags([{"dt": D[0], "symbol": "600036.SH",
             "limit_up": 11.0, "limit_down": 9.0}], warehouse)
    direct = pl.DataFrame([{
        "symbol": "600036.SH", "dt": D[0], "pre_close": 10.0,
        "limit_up": 99.0, "limit_down": 9.0,
    }]).select(schema.PRICE_LIMITS_DAILY.names)
    warehouse.write("price_limits_daily", direct.to_arrow().cast(schema.PRICE_LIMITS_DAILY), year=2026)
    assert _run("A3.limit_price_vs_selfcalc", ctx, tmp_path)["violations"] == 1


def test_minute_rule_reports_daily_high_disagreement(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "open": 10.0, "high": 12.0,
             "low": 9.0, "close": 11.0, "volume": 100.0, "amount": 110000.0}], warehouse)
    minute = pl.DataFrame({
        "symbol": ["600036.SH"], "dt": [datetime(2026, 9, 7, 9, 30)],
        "open": [10.0], "high": [10.0], "low": [10.0], "close": [10.0],
        "volume": [100], "amount": [100000.0],
    })
    warehouse.write("minute_bars", minute.to_arrow().cast(schema.MINUTE_BARS), year=2026)
    assert _run("A3.minute_vs_daily", ctx, tmp_path)["violations"] == 1


def test_exact_d24_minute_difference_is_warning_not_global_bypass(
    warehouse, tmp_path,
):
    day = date(2026, 9, 21)
    _daily([{"symbol": "920055.BJ", "dt": day, "open": 25.82, "high": 26.16,
             "low": 25.76, "close": 26.07, "volume": 1735.0,
             "amount": 4_514_900.0}], warehouse)
    minute = pl.DataFrame({
        "symbol": ["920055.BJ"], "dt": [datetime(2026, 9, 21, 9, 30)],
        "open": [25.82], "high": [26.15], "low": [25.76], "close": [26.07],
        "volume": [1735], "amount": [4_514_827.0],
    })
    warehouse.write("minute_bars", minute.to_arrow().cast(schema.MINUTE_BARS), year=2026)
    exact = C.CheckContext(WarehouseQuery(warehouse), warehouse, day, day)

    assert _run("A3.minute_vs_daily", exact, tmp_path)["violations"] == 0
    known = _run("A3.minute_known_source_difference", exact, tmp_path)
    assert known["violations"] == 1
    assert known["severity"] == "warning"
    assert known["known_issue"] == "D-24"


def test_exact_issue724_minute_difference_is_warning_not_global_bypass(
    warehouse, tmp_path,
):
    day = date(2026, 11, 23)
    _daily([{"symbol": "920289.BJ", "dt": day, "open": 19.58, "high": 19.72,
             "low": 19.58, "close": 19.58, "volume": 2.0,
             "amount": 4_468.0}], warehouse)
    minute = pl.DataFrame({
        "symbol": ["920289.BJ"], "dt": [datetime(2026, 11, 23, 13, 52)],
        "open": [19.58], "high": [19.58], "low": [19.58], "close": [19.58],
        "volume": [2], "amount": [4_468.0],
    })
    warehouse.write("minute_bars", minute.to_arrow().cast(schema.MINUTE_BARS), year=2026)
    exact = C.CheckContext(WarehouseQuery(warehouse), warehouse, day, day)

    assert _run("A3.minute_vs_daily", exact, tmp_path)["violations"] == 0
    known = _run("A3.minute_known_source_difference_issue724", exact, tmp_path)
    assert known["violations"] == 1
    assert known["severity"] == "warning"
    assert known["known_issue"] == "#724"


def test_exact_issue799_minute_difference_is_warning_not_global_bypass(
    warehouse, tmp_path,
):
    day = date(2026, 12, 7)
    _daily([
        {"symbol": "920675.BJ", "dt": day, "open": 6.29, "high": 6.32,
         "low": 6.27, "close": 6.30, "volume": 135.0, "amount": 85_027.0},
        {"symbol": "920674.BJ", "dt": day, "open": 6.29, "high": 6.32,
         "low": 6.27, "close": 6.30, "volume": 135.0, "amount": 85_027.0},
    ], warehouse)
    minute = pl.DataFrame({
        "symbol": ["920675.BJ", "920675.BJ", "920674.BJ", "920674.BJ"],
        "dt": [
            datetime(2026, 12, 7, 9, 40), datetime(2026, 12, 7, 9, 41),
            datetime(2026, 12, 7, 9, 40), datetime(2026, 12, 7, 9, 41),
        ],
        "open": [6.29, 6.29, 6.29, 6.29], "high": [6.29, 6.31, 6.29, 6.31],
        "low": [6.27, 6.29, 6.27, 6.29], "close": [6.27, 6.30, 6.27, 6.30],
        "volume": [75, 60, 75, 60], "amount": [47_106.0, 37_921.0, 47_106.0, 37_921.0],
    })
    warehouse.write("minute_bars", minute.to_arrow().cast(schema.MINUTE_BARS), year=2026)
    exact = C.CheckContext(WarehouseQuery(warehouse), warehouse, day, day)

    # 920675.BJ 被 #799 豁免为 warning，但同批另一只 920674.BJ 仍阻断
    blocking = _run("A3.minute_vs_daily", exact, tmp_path)
    assert blocking["violations"] == 1
    assert blocking["severity"] == "blocking"
    known = _run("A3.minute_known_source_difference_issue799", exact, tmp_path)
    assert known["violations"] == 1
    assert known["severity"] == "warning"
    assert known["known_issue"] == "#799"


def test_truth_rules_are_registered():
    expected = {
        "A1.dimension.amount_vs_volume_close", "A3.change_identity",
        "A3.pct_change_identity", "A3.turnover_identity", "A3.market_cap_vs_shares",
        "A3.missed_exdiv", "A3.limit_list_vs_selfcalc",
        "A3.limit_price_vs_selfcalc", "A3.minute_vs_daily",
        "A3.minute_known_source_difference",
        "A3.minute_known_source_difference_issue724",
        "A3.minute_known_source_difference_issue799",
    }
    assert expected <= set(C.CHECKS)
    assert all(C.CHECKS[item].category is C.Category.TRUTHFULNESS for item in expected)


# --- D-13 的不变式固化成常驻规则 -------------------------------------------


def test_limit_pct_reproduces_the_price_accepts_a_gem_st_row(ctx, warehouse, tmp_path):
    """7.96 × 1.20 按整数分算得 9.55，档位与价格自洽。"""
    _flags([{"dt": D[0], "symbol": "300029.SZ", "adj_prev_close": 7.96,
             "limit_pct": .20, "limit_up": 9.55, "limit_down": 6.37}], warehouse)
    assert _run("A3.limit_pct_reproduces_price", ctx, tmp_path)["passed"] is True


def test_limit_pct_reproduces_the_price_reports_the_d13_contradiction(ctx, warehouse, tmp_path):
    """这正是 D-13：limit_up 是 20% 档的真值，limit_pct 却还写着 5%。

    换源当天全仓有 68,649 行处于这个状态，靠肉眼是发现不了的。
    """
    _flags([{"dt": D[0], "symbol": "300029.SZ", "adj_prev_close": 7.96,
             "limit_pct": .05, "limit_up": 9.55, "limit_down": 6.37}], warehouse)
    assert _run("A3.limit_pct_reproduces_price", ctx, tmp_path)["violations"] == 1


def test_limit_pct_reproduces_the_price_skips_unlimited_rows(ctx, warehouse, tmp_path):
    """新股无涨跌幅限制时 limit_pct 记 null，那是「没有档位」不是「档位错」。"""
    _flags([{"dt": D[0], "symbol": "301105.SZ", "adj_prev_close": 38.19,
             "limit_pct": None, "limit_up": 1000000.0, "limit_down": 0.01}], warehouse)
    row = _run("A3.limit_pct_reproduces_price", ctx, tmp_path)
    assert row["violations"] == 0 and row["checked_rows"] == 0


# --- #608：总成交含大宗交易时，A1 由直取大宗证据解释 ----------------------------

BT_DAY = date(2026, 11, 5)
A1 = "A1.dimension.amount_vs_volume_close"
A1_EXPLAINED = "A1.dimension.amount_vs_volume_block_explained"


def _bj_daily(warehouse, *, amount=5_201_015.59):
    """920553.BJ 2026-11-05 现场：均价 5,201,015.59/(8759.81×100)=5.937 < low 6.02。"""
    _daily([{"symbol": "920553.BJ", "dt": BT_DAY, "close": 6.19, "low": 6.02,
             "high": 6.23, "volume": 8759.81, "amount": amount}], warehouse)


def _blocks(warehouse, rows):
    """rows: (symbol, price, vol 万股, amount 元)。"""
    frame = pl.DataFrame({
        "symbol": [r[0] for r in rows], "dt": [BT_DAY] * len(rows),
        "seq": list(range(len(rows))), "price": [r[1] for r in rows],
        "vol": [r[2] for r in rows], "amount": [r[3] for r in rows],
        "buyer": ["甲"] * len(rows), "seller": ["乙"] * len(rows),
    }).select(schema.BLOCK_TRADE_DAILY.names)
    warehouse.write("block_trade_daily",
                    frame.to_arrow().cast(schema.BLOCK_TRADE_DAILY), year=2026)


@pytest.fixture
def bt_ctx(warehouse):
    return C.CheckContext(WarehouseQuery(warehouse), warehouse, BT_DAY, BT_DAY)


def test_a1_without_block_trade_evidence_stays_blocking(bt_ctx, warehouse, tmp_path):
    _bj_daily(warehouse)
    blocking = _run(A1, bt_ctx, tmp_path)
    assert blocking["violations"] == 1 and blocking["severity"] == "blocking"
    assert _run(A1_EXPLAINED, bt_ctx, tmp_path)["violations"] == 0


def test_a1_explained_by_direct_block_trade_is_warning(bt_ctx, warehouse, tmp_path):
    _bj_daily(warehouse)
    _blocks(warehouse, [("920553.BJ", 4.22, 10.0, 422_000.0)])
    assert _run(A1, bt_ctx, tmp_path)["violations"] == 0
    explained = _run(A1_EXPLAINED, bt_ctx, tmp_path)
    assert explained["violations"] == 1
    assert explained["severity"] == "warning" and explained["known_issue"] == "#608"
    sample = pl.read_parquet(explained["sample_path"])
    row = sample.row(0, named=True)
    assert row["symbol"] == "920553.BJ" and row["block_trades"] == 1
    assert row["block_volume_hands"] == pytest.approx(1000.0)
    assert row["block_amount"] == pytest.approx(422_000.0)
    assert 6.02 <= row["remaining_vwap"] <= 6.23


def test_a1_block_trade_that_does_not_restore_the_range_stays_blocking(
    bt_ctx, warehouse, tmp_path,
):
    _bj_daily(warehouse)
    _blocks(warehouse, [("920553.BJ", 6.10, 1.0, 61_000.0)])  # 扣除后均价仍低于 low
    assert _run(A1, bt_ctx, tmp_path)["violations"] == 1
    assert _run(A1_EXPLAINED, bt_ctx, tmp_path)["violations"] == 0


def test_a1_other_symbol_block_trade_does_not_explain(bt_ctx, warehouse, tmp_path):
    _bj_daily(warehouse)
    _blocks(warehouse, [("600000.SH", 4.22, 10.0, 422_000.0)])
    assert _run(A1, bt_ctx, tmp_path)["violations"] == 1


def test_a1_block_volume_not_below_daily_volume_stays_blocking(bt_ctx, warehouse, tmp_path):
    _bj_daily(warehouse)
    _blocks(warehouse, [("920553.BJ", 5.9, 87.6, 5_168_400.0)])  # 大宗量 ≥ 日线总量
    assert _run(A1, bt_ctx, tmp_path)["violations"] == 1


def test_a1_passing_rows_are_never_adjusted(bt_ctx, warehouse, tmp_path):
    """未违规的行不做任何扣除：即使扣除后会越界也不报。"""
    _daily([{"symbol": "600036.SH", "dt": BT_DAY, "close": 10.0, "low": 9.5,
             "high": 10.5, "volume": 1000.0, "amount": 1_000_000.0}], warehouse)
    _blocks(warehouse, [("600036.SH", 1.0, 0.5, 5_000.0)])
    assert _run(A1, bt_ctx, tmp_path)["passed"] is True
    assert _run(A1_EXPLAINED, bt_ctx, tmp_path)["violations"] == 0


# --- 上游自洽性规则：违规只警告并标注上游（维护者 2026-11-14 裁决，#653） ---

UPSTREAM_SELF_CONSISTENCY = {
    "A3.change_identity", "A3.pct_change_identity",
    "A3.turnover_identity", "A3.market_cap_vs_shares",
}


def test_upstream_self_consistency_rules_are_exactly_the_direct_field_identities():
    """只有比较字段全部是原样保存的上游直取值的规则才能带此标记。

    A1 量纲规则能抓本系统的单位换算错误，涉及自算或跨源对账的规则都不是上游自洽，保持阻断。
    """
    flagged = {cid for cid, check in C.CHECKS.items() if check.upstream_self_consistency}
    assert flagged == UPSTREAM_SELF_CONSISTENCY


def test_market_cap_upstream_contradiction_is_labelled_warning(ctx, warehouse, tmp_path):
    # #653 的 600292.SH：circ_mv/close = 1,965,244,370 股，上游 float_share = 1,623,711,063 股
    _daily([{"symbol": "600292.SH", "dt": D[0], "close": 10.09,
             "market_cap": 4.80706e10, "total_shares": 4.764185064e9,
             "circulating_market_cap": 1.9829316e10,
             "circulating_shares": 1.623711063e9}], warehouse)
    row = _run("A3.market_cap_vs_shares", ctx, tmp_path)
    assert row["passed"] is False and row["violations"] == 1
    assert row["severity"] == "warning"
    assert row["known_issue"] == C.UPSTREAM_INCONSISTENCY


def test_change_identity_upstream_contradiction_is_labelled_warning(ctx, warehouse, tmp_path):
    _daily([{"symbol": "600036.SH", "dt": D[0], "close": 11.0,
             "pre_close": 10.0, "change": 5.0}], warehouse)
    row = _run("A3.change_identity", ctx, tmp_path)
    assert row["severity"] == "warning" and row["known_issue"] == C.UPSTREAM_INCONSISTENCY


# ---- #663：legacy 与 canonical 市场情绪逐日逐列一致 ----

def _regimes(warehouse, legacy_rows, canonical_rows):
    for name, sch, rows in (("market_regime", schema.MARKET_REGIME, legacy_rows),
                            ("market_regime_daily", schema.MARKET_REGIME_DAILY, canonical_rows)):
        frame = pl.DataFrame(rows)
        types = {f.name: f.type for f in sch}
        for col in sch.names:
            if col not in frame.columns:
                frame = frame.with_columns(pl.lit(None, dtype=pl.Int64 if pa.types.is_integer(types[col]) else pl.Float64).alias(col))
        warehouse.write(name, frame.select(sch.names).to_arrow().cast(sch), year=2026)


def _regime_check(ctx):
    return C.CHECKS["A3.regime_legacy_vs_canonical"].run(ctx)


def test_regime_tables_identical_pass(ctx, warehouse):
    rows = [{"dt": d, "market_advance_ratio": 0.5, "prior_limitup_nextday_return_mean": 0.01} for d in D]
    _regimes(warehouse, rows, rows)
    result = _regime_check(ctx)
    assert result.violations == 0 and result.checked_rows > 0


def test_regime_cell_difference_is_reported(ctx, warehouse):
    legacy = [{"dt": d, "prior_limitup_nextday_return_mean": 0.0176} for d in D]
    canonical = [{"dt": d, "prior_limitup_nextday_return_mean": 0.0176 if d != D[1] else 0.0066} for d in D]
    _regimes(warehouse, legacy, canonical)
    result = _regime_check(ctx)
    assert result.violations == 1
    sample = result.sample.row(0, named=True)
    assert sample["dt"] == D[1] and sample["column"] == "prior_limitup_nextday_return_mean"


def test_regime_null_versus_value_and_missing_day_are_reported(ctx, warehouse):
    legacy = [{"dt": d, "market_advance_ratio": 0.5} for d in D]
    canonical = [{"dt": D[0], "market_advance_ratio": None}, {"dt": D[1], "market_advance_ratio": 0.5}]
    _regimes(warehouse, legacy, canonical)
    result = _regime_check(ctx)
    assert result.violations == 2  # D[0] 空值不一致 + D[2] canonical 缺日


def test_regime_check_not_applicable_without_data(ctx):
    result = _regime_check(ctx)
    assert result.violations == 0 and result.applicable is False
