"""#897 历史资金流日期覆盖，日历缺证据时必须阻断。"""

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from qsys.data.catalog import REGISTRY
from qsys.data.catalog import checks as C
from qsys.data.query import WarehouseQuery

START = date(2023, 1, 1)
END = date(2024, 1, 3)
DAYS = [START + timedelta(days=i) for i in range((END - START).days + 1)]
OPEN = [date(2023, 1, 3), date(2023, 1, 4), END]
RULE = "B1.moneyflow_calendar"


def _calendar(warehouse, days=DAYS, flags=None):
    frame = pl.DataFrame({
        "market": ["SSE"] * len(days), "dt": days,
        "is_open": flags if flags is not None else [day in OPEN for day in days],
    })
    for year in (2023, 2024):
        path = warehouse.path_for("trading_calendar", year)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.filter(pl.col("dt").dt.year() == year).write_parquet(path)


def _flows(warehouse, days):
    for year in {d.year for d in days}:
        frame = pl.DataFrame({"dt": [d for d in days if d.year == year]})
        path = warehouse.path_for("moneyflow_daily", year)
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.write_parquet(path)


def _run(warehouse, end=END):
    ctx = C.CheckContext(WarehouseQuery(warehouse), warehouse, date(end.year, 1, 1), end)
    return C.run_checks(ctx, "coverage", datetime(2024, 1, 4), only=[C.CHECKS[RULE]],
                        artifacts=warehouse.root / "samples").row(0, named=True)


def test_previous_year_gap_blocks_even_when_latest_day_arrived(warehouse):
    _calendar(warehouse)
    _flows(warehouse, [END])
    row = _run(warehouse)
    assert not row["passed"] and row["severity"] == "blocking"
    assert row["scope_start"] == START and row["scope_end"] == END
    assert row["violations"] == 2 and row["checked_rows"] == 3
    assert pl.read_parquet(row["sample_path"])["dt"].to_list() == OPEN[:2]
    _flows(warehouse, OPEN + [END, END + timedelta(days=1), date(2022, 12, 31)])
    assert _run(warehouse)["passed"]
    assert {RULE, "C6.storage_contract.moneyflow_daily"} <= set(REGISTRY["moneyflow_daily.dt"].checks)


def test_closed_session_and_missing_session_cannot_cancel(warehouse):
    _calendar(warehouse)
    _flows(warehouse, [START, *OPEN[1:]])
    row = _run(warehouse)
    assert not row["passed"] and row["violations"] == 2
    assert "2023-01-01" in row["detail"] and "2023-01-03" in row["detail"]


@pytest.mark.parametrize("days", [DAYS[:-1], DAYS[1:], DAYS[:7] + DAYS[8:], DAYS + [END]])
def test_calendar_coverage_and_uniqueness_required(warehouse, days):
    _calendar(warehouse, days)
    _flows(warehouse, OPEN)
    row = _run(warehouse)
    assert not row["passed"] and "日历" in row["detail"]


@pytest.mark.parametrize("flags", [[None] + [False] * (len(DAYS) - 1), [1] * len(DAYS)])
def test_calendar_requires_boolean(warehouse, flags):
    _calendar(warehouse, flags=flags)
    assert "日历" in _run(warehouse)["detail"] and not _run(warehouse)["passed"]


def test_empty_calendar_blocks_and_before_contract_is_inapplicable(warehouse):
    assert not _run(warehouse)["passed"]
    assert "不适用" in _run(warehouse, date(2022, 12, 31))["detail"]


def test_entire_year_closed_cannot_hide_missing_partition(warehouse):
    _calendar(warehouse, flags=[day == END for day in DAYS])
    _flows(warehouse, [END])
    row = _run(warehouse)
    assert not row["passed"] and "全年无开市日" in row["detail"]
    assert row["scope_start"] == date(2024, 1, 1)
    assert "2023-01-01 至 2024-01-03 资金流历史未完成" in row["detail"]


@pytest.mark.parametrize("values", [[None, END], ["2024-01-03"], [END, date(2025, 1, 1)]])
def test_invalid_flow_dates_block_before_comparison(warehouse, values):
    _calendar(warehouse)
    _flows(warehouse, OPEN)
    pl.DataFrame({"dt": values}).write_parquet(warehouse.path_for("moneyflow_daily", 2024))
    row = _run(warehouse)
    assert not row["passed"] and row["severity"] == "blocking"
    assert "资金流历史未完成" in row["detail"]


@pytest.mark.parametrize("dataset", ["trading_calendar", "moneyflow_daily"])
def test_unreadable_date_projection_identifies_failed_year(warehouse, dataset):
    _calendar(warehouse)
    _flows(warehouse, OPEN)
    pl.DataFrame({"other": [1]}).write_parquet(warehouse.path_for(dataset, 2023))
    row = _run(warehouse)
    assert not row["passed"] and row["severity"] == "blocking"
    assert dataset in row["detail"] and "2023 年" in row["detail"]
    assert "2023-01-01 至 2024-01-03 资金流历史未完成" in row["detail"]


def test_current_year_needs_its_own_open_session_evidence(warehouse):
    _calendar(warehouse, flags=[day in OPEN[:2] for day in DAYS])
    _flows(warehouse, OPEN[:2])
    row = _run(warehouse)
    assert row["severity"] == "blocking" and not row["passed"]
    assert "截至 2024-01-03 无开市日证据" in row["detail"]
