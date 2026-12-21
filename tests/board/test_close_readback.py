"""#881 临时 Parquet 和看板数据库，验证收盘投影与原同步批次的绑定。"""

import fcntl
import json
from contextlib import closing
from datetime import timedelta

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from qsys.data import schema
from qsys.data.board.reconcile_evidence import check_close_inputs, check_reconciliation
from qsys.data.catalog import checks
from qsys.data.pipeline import sync_evidence
from qsys.data.query import WarehouseQuery
from tests.board.test_reconcile_evidence import DAY, EXTRA, START, U, Z, arguments, change, record
from tests.data.pipeline.test_sync_attempts import encode, path


def write(warehouse, table, rows):
    shape = schema.ALL[table]
    if table == "delisting_pool":
        stamp = DAY.isoformat().encode()
        shape = shape.with_metadata({b"built_from": stamp, b"built_through": stamp})
    warehouse.write(table, pa.Table.from_pylist(rows, schema=shape), year=DAY.year)


def replace_record(args, run):
    args["records"] = {path(run): encode(run)}
    args["inventory"] = tuple(args["records"])


def populate(args, *, start=START, st=(EXTRA,), removed=(), symbols=(Z, U, EXTRA)):
    wh = args["warehouse"]
    run = record(start)
    summary = run["steps"][-1]["progress"]["sync_consistency"]
    write(wh, "trading_calendar", [dict(market="SSE", dt=DAY, is_open=True)])
    daily = {s: (11. if s == U else 10., 10., None if s == EXTRA else 0.) for s in symbols}
    for table in ("bar_daily", "tushare_daily"):
        write(wh, table, [dict(symbol=s, dt=DAY, close=c, pre_close=p, amount=a)
                          for s, (c, p, a) in daily.items()])
    write(wh, "stock_st_daily", [dict(symbol=s, dt=DAY, is_st=s in st) for s in symbols])
    write(wh, "delisting_pool", [dict(symbol=s, dt=DAY, ann_date=DAY) for s in removed])
    states = {s: (False, "delisting_pool_override") if s in removed else (s in st, "stock_st")
              for s in symbols}
    for table in ("daily_flags", "market_flags_daily", "security_status_daily"):
        write(wh, table, [dict(symbol=s, dt=DAY, is_st=value, st_source=source)
                          for s, (value, source) in states.items()])

    rows = [dict(run_id=summary["verification_run_id"], checked_at=start, check_id=c.id,
                 metric_id=m, category=c.category.value, scope_start=DAY, scope_end=DAY,
                 passed=True, violations=0, severity="warning", detail="ok",
                 checked_rows=3 if c.id in {"B3.null_rate", "A3.limit_list_vs_selfcalc"} else 1)
            for c in checks.CHECKS.values() if c.scope is checks.Scope.INCREMENTAL for m in c.metrics]
    write(wh, "metric_checks", rows)
    summary.update(valid_prices=3, valid_amounts=sum(a is not None for _, _, a in daily.values()),
                   daily_sha256=sync_evidence._hash(daily), st_sha256=sync_evidence._hash(states))
    query = WarehouseQuery(wh)
    with closing(query._con):
        verified = sync_evidence._verification(query.metric_checks(), query, DAY,
                                                summary["verification_run_id"], 3)
    assert verified
    summary["verification"] = verified
    replace_record(args, run)
    return args


@pytest.fixture
def inputs(tmp_path, warehouse):
    return populate(arguments(tmp_path, warehouse))


def read(wh, table):
    return pq.ParquetFile(wh.path_for(table, DAY.year)).read().to_pylist()


def test_read_once_under_shared_lock_without_writes(inputs, monkeypatch, tmp_path):
    class Once(dict):
        reads = 0

        def __getitem__(self, key):
            self.reads += 1
            assert self.reads == 1
            return super().__getitem__(key)

    def files():
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = files()
    assert not check_reconciliation(**inputs).close_checked
    inputs["records"] = Once(inputs["records"])
    calls = []

    def guard(method):
        def wrapped(query, *args, **kwargs):
            with inputs["lock"].open("rb") as fd, pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            calls.append((method.__name__, id(query)))
            return method(query, *args, **kwargs)
        return wrapped

    for name in ("limit_list", "bar_daily", "stock_st", "metric_checks"):
        monkeypatch.setattr(WarehouseQuery, name, guard(getattr(WarehouseQuery, name)))
    result = check_close_inputs(**inputs)
    assert result.status == "consistent" and result.close_checked
    assert result.differences == 1 and result.attempt.close.daily_rows == 3
    assert inputs["records"].reads == 1
    assert sorted(name for name, _ in calls) == ["bar_daily", "limit_list", "metric_checks", "stock_st"]
    assert len({conn for _, conn in calls}) == 1
    assert files() == before


@pytest.mark.parametrize("table,field,value,reason", [
    ("trading_calendar", "is_open", False, "calendar_mismatch"),
    ("bar_daily", "amount", None, "daily_mismatch"),
    ("tushare_daily", "close", 15., "daily_mismatch"),
    ("daily_flags", "is_st", True, "effective_st_mismatch"),
    ("stock_st_daily", "is_st", None, "effective_st_mismatch"),
    ("stock_st_daily", "is_st", True, "effective_st_mismatch"),
    ("security_status_daily", "st_source", "other", "effective_st_mismatch"),
    ("market_flags_daily", "symbol", "600004.SH", "effective_st_mismatch"),
    ("metric_checks", "passed", False, "invalid_stored_verification"),
    ("metric_checks", "detail", "modified", "verification_digest_mismatch"),
    ("metric_checks", "run_id", "changed", "invalid_stored_verification"),
])
def test_same_count_change(inputs, warehouse, table, field, value, reason):
    rows = read(warehouse, table)
    assert rows[0][field] != value
    rows[0][field] = value
    write(warehouse, table, rows)
    assert check_reconciliation(**inputs).status == "consistent"
    result = check_close_inputs(**inputs)
    assert result.status == "rejected" and result.reason == reason and not result.close_checked


@pytest.mark.parametrize("table", [
    "bar_daily", "tushare_daily", "stock_st_daily", "daily_flags", "market_flags_daily",
    "security_status_daily", "metric_checks", "trading_calendar",
])
def test_identical_duplicate_rejected(inputs, warehouse, table):
    rows = read(warehouse, table)
    write(warehouse, table, [*rows, rows[0]])
    assert check_close_inputs(**inputs).status == "rejected"


@pytest.mark.parametrize("kind,symbol", [("U", U), ("Z", Z)])
def test_individually_matching_receipts_must_also_agree(inputs, kind, symbol):
    populate(inputs, st=(symbol,))
    assert check_close_inputs(**inputs).reason == "limit_state_mismatch_" + kind
    populate(inputs, symbols=tuple("600004.SH" if s == symbol else s for s in (Z, U, EXTRA)))
    assert check_close_inputs(**inputs).reason == "limit_state_mismatch_" + kind


def test_delisting_uses_effective_day_and_requires_coverage(inputs, warehouse):
    populate(inputs, st=(U,), removed=(U,))
    assert check_close_inputs(**inputs).close_checked
    write(warehouse, "delisting_pool", [dict(symbol=U, dt=DAY, ann_date=DAY + timedelta(days=1))])
    assert check_close_inputs(**inputs).reason == "effective_st_mismatch"
    populate(inputs)
    warehouse.write("delisting_pool", schema.DELISTING_POOL.empty_table(), year=DAY.year)
    assert check_close_inputs(**inputs).reason == "effective_st_mismatch"


def test_later_catalog_and_non_daily_security_do_not_replace_original(inputs, warehouse):
    table = "security_status_daily"
    write(warehouse, table, read(warehouse, table) + [dict(symbol="600004.SH", dt=DAY)])
    rows = read(warehouse, "metric_checks")
    later = START + timedelta(minutes=40)
    extra = [dict(row, checked_at=later, run_id=later.strftime("%Y%m%dT%H%M%S%f")) for row in rows]
    write(warehouse, "metric_checks", extra + rows[::-1])
    assert check_close_inputs(**inputs).close_checked
    write(warehouse, "metric_checks", extra)
    assert check_close_inputs(**inputs).reason == "invalid_stored_verification"


@pytest.mark.parametrize("field", ["valid_prices", "valid_amounts"])
def test_recount_and_late_retry(inputs, field):
    run = json.loads(next(iter(inputs["records"].values())))
    run["steps"][-1]["progress"]["sync_consistency"][field] -= 1
    replace_record(inputs, run)
    assert check_close_inputs(**inputs).reason == "daily_counts_mismatch"
    late = record(START + timedelta(minutes=13))
    inputs["records"][path(late)] = encode(late)
    inputs["inventory"] = tuple(inputs["records"])
    inputs["cutoff"] = START + timedelta(minutes=30)
    assert check_close_inputs(**inputs).reason == "stale_reconciliation"


def test_reject_read_failure_and_release_both_locks(inputs, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private path")

    with inputs["lock"].open("rb") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert check_close_inputs(**inputs).reason == "warehouse_busy"
    monkeypatch.setattr(WarehouseQuery, "metric_checks", fail)
    result = check_close_inputs(**inputs)
    assert result.reason == "evidence_unavailable" and "private" not in repr(result)
    assert not result.close_checked and result.attempt is None
    with inputs["lock"].open("rb") as fd:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    change(inputs, "DELETE FROM mismatches")


@pytest.mark.parametrize("missing,other,reason", [
    ("rows", {"rules_sha256": "f" * 64}, "malformed_evidence"),
    ("rules_sha256", {"rows": 0}, "invalid_verification"),
])
def test_original_rejection_order_on_multiple_errors(inputs, missing, other, reason):
    run = json.loads(next(iter(inputs["records"].values())))
    verified = run["steps"][-1]["progress"]["sync_consistency"]["verification"]
    del verified[missing]
    verified.update(other)
    replace_record(inputs, run)
    assert check_reconciliation(**inputs).reason == reason
    assert check_close_inputs(**inputs).status == "rejected"


def test_incompatible_rules_and_late_failure_are_not_ignored(inputs):
    run = json.loads(next(iter(inputs["records"].values())))
    run["steps"][-1]["progress"]["sync_consistency"]["verification"]["rules_sha256"] = "f" * 64
    replace_record(inputs, run)
    assert check_reconciliation(**inputs).reason == "invalid_verification"
    assert check_close_inputs(**inputs).reason == "incompatible_verification_rules"
    populate(inputs)
    late = record(START + timedelta(minutes=13))
    late["status"] = "failed"
    inputs["records"][path(late)] = encode(late)
    inputs["inventory"] = tuple(inputs["records"])
    inputs["cutoff"] = START + timedelta(minutes=30)
    assert check_close_inputs(**inputs).reason == "unsuccessful_attempt"
