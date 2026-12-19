"""#881 临时仓库，离线 HTTP，真实 CLI、派生、收盘发布和必要增量规则。"""

import json
import sys
from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pyarrow as pa
import pytest

from qsys.data import schema, tushare_sync_cli as cli
from qsys.data.catalog import checks, rules_complete
from qsys.data.pipeline import sync_evidence as evidence, tushare_sync
from qsys.data.providers.tushare_client import TushareClient
from qsys.data.query import WarehouseQuery

DAY = date(2026, 1, 5)
SYMBOLS = ("600001.SH", "000002.SZ", "600003.SH")


@pytest.fixture
def execute(monkeypatch, tmp_path, warehouse):
    def write(name, rows, year=None):
        warehouse.write(name, pa.Table.from_pylist(rows, schema=schema.ALL[name]), year=year)

    write("instruments", [
        dict(symbol=s, name="股票", market=s[-2:], list_date=date(2001, 1, 1),
             board="main", as_of=DAY) for s in SYMBOLS
    ])
    write("name_history", [
        dict(symbol=s, name="股票", start_date=date(2001, 1, 1)) for s in SYMBOLS
    ])
    write("price_limits_daily", [
        dict(symbol=s, dt=DAY, pre_close=10., limit_up=11., limit_down=9.) for s in SYMBOLS
    ], DAY.year)
    write("suspend_daily", [], DAY.year)
    monkeypatch.setattr(tushare_sync, "_REFERENCE_STEPS", [
        pair for pair in tushare_sync._REFERENCE_STEPS
        if pair[0] in {"stock_st_daily", "limit_list_daily"}
    ])
    monkeypatch.setattr(checks, "CHECKS", {k: checks.CHECKS[k] for k in evidence._REQUIRED})
    monkeypatch.setattr(cli, "load_tushare_config", lambda _: SimpleNamespace(token="private"))
    monkeypatch.setattr(cli, "next_open_day", lambda *_: None)
    monkeypatch.setattr(sys, "argv", [
        "qsys-tushare-sync", "--warehouse", str(warehouse.root), "--day", DAY.isoformat(),
        "--service-runs", str(tmp_path / "runs"), "--artifacts", str(tmp_path / "samples"),
    ])
    stamp = DAY.strftime("%Y%m%d")

    def transport(body, timeout):
        request = json.loads(body)
        api = request["api_name"]
        if api == "daily":
            fields = "ts_code trade_date open high low close pre_close change pct_chg vol amount"
            rows = [[s, stamp, 10., 11., 9., c, 10., c-10, (c-10)*10, 1., a]
                    for s, c, a in zip(SYMBOLS, (11., 10., 10.), (50., 0., None))]
        elif api == "stock_st":
            fields = "ts_code trade_date name type type_name"
            rows = [[SYMBOLS[2], stamp, "private-name", "ST", "ST"]]
        elif api == "adj_factor":
            fields = "ts_code trade_date adj_factor"
            rows = [[s, stamp, 1.] for s in SYMBOLS]
        elif api == "daily_basic":
            fields = "ts_code trade_date total_share"
            rows = [[s, stamp, 2.] for s in SYMBOLS]
        elif api == "trade_cal":
            fields = "exchange cal_date is_open pretrade_date"
            rows = [["SSE", stamp, 1, "20251231"]]
        else:
            assert api == "limit_list_d"
            kind = request["params"]["limit_type"]
            fields = ("ts_code trade_date limit limit_times open_times first_time "
                      "fd_amount limit_amount float_mv")
            rows = [[SYMBOLS[0 if kind == "U" else 1], stamp, kind,
                     1 if kind == "U" else None, 0, "92500", 1., 2., 3.]]
        return {"code": 0, "data": {"fields": fields.split(), "items": rows, "has_more": False}}

    monkeypatch.setattr(cli, "TushareClient", lambda token: TushareClient(
        token, transport=transport, max_retries=1,
    ))

    def run():
        assert cli.main() == 0
        record = json.loads(next((tmp_path / "runs").rglob("*.json")).read_text())
        assert record["session"] == DAY.isoformat()
        assert record["steps"][-1]["table"] == "metric_checks"
        return record

    return run


def test_normal_cli_commits_only_same_run_inputs(execute, warehouse):
    record = execute()
    assert record["status"] == "succeeded"
    progress = record["steps"][-1]["progress"]
    result = progress["sync_consistency"]
    assert result["version"] == 1
    for key in ("run_id", "started_at", "session"):
        assert result[key] == record[key]
    assert result["verification_run_id"] == progress["verification_run_id"]
    assert result["daily_rows"] == result["valid_prices"] == 3
    assert result["valid_amounts"] == 2
    assert result["limits"]["U"]["rows"] == result["limits"]["Z"]["rows"] == 1
    assert result["verification"]["rows"] == progress["field_results"]
    assert "private" not in json.dumps(result)
    assert WarehouseQuery(warehouse).bar_daily(None, DAY, DAY)["amount"].to_list() == [
        0., 50000., None,
    ]


def test_integer_prices_use_stored_representation_after_exact_comparison(execute, warehouse):
    expected = execute()["steps"][-1]["progress"]["sync_consistency"]
    raw = pl.DataFrame({
        "ts_code": SYMBOLS, "trade_date": ["20260105"] * 3, "close": [11, 10, 10],
        "pre_close": [10] * 3, "amount": [50., 0., None],
    })
    query = WarehouseQuery(warehouse, allow_temp=False)
    try:
        inputs = {"daily": raw, "composed": query.bar_daily(None, DAY, DAY)}
        daily = evidence._daily(inputs, query, DAY)
        assert evidence._hash(daily) == expected["daily_sha256"]
        inputs["daily"] = raw.with_columns(pl.lit(12).alias("close"))
        assert evidence._daily(inputs, query, DAY) is None
    finally:
        query._con.close()


def test_rejects_changed_sources_without_changing_sync(execute, monkeypatch, warehouse):
    def check(inputs, run, day):
        original = run.steps[-1].progress
        assert evidence._summary(inputs, run, WarehouseQuery(warehouse), day, run.steps[-1])
        raw, st, daily = inputs["daily"], inputs["stock_st"], inputs["composed"]
        changes = [
            ("daily", raw.with_columns(pl.lit("20260104").alias("trade_date"))),
            ("daily", pl.concat([raw, raw.head(1)])),
            ("daily", raw.head(2)),
            ("composed", daily.with_columns((pl.col("amount") / 1000).alias("amount"))),
            ("composed", daily.with_columns(pl.col("amount").fill_null(0))),
            ("composed", daily.with_columns(pl.col("symbol").replace(SYMBOLS[2], "600004.SH"))),
            ("stock_st", pl.concat([st, st])),
            ("stock_st", st.with_columns(pl.lit(SYMBOLS[0]).alias("ts_code"))),
            ("stock_st", st.with_columns(pl.lit("20260106").alias("trade_date"))),
            ("stock_st", st.with_columns(pl.lit("bad").alias("ts_code"))),
            ("calendar", inputs["calendar"].with_columns(pl.lit(0).alias("is_open"))),
            ("reconciled", inputs["reconciled"][:-1]),
            ("verification_id", "20260105T090000000000"),
            ("delisting", pl.DataFrame({"symbol": [SYMBOLS[2]], "dt": [DAY], "ann_date": [DAY]})),
        ]
        for key, value in changes:
            evidence.record_consistency({**inputs, key: value}, run, day)
            assert run.steps[-1].progress is original, key
        assert evidence._effective(pl.DataFrame({
            "symbol": list(SYMBOLS), "dt": [DAY]*3,
            "ann_date": [None, DAY, date(2026, 1, 6)],
        }), DAY) == set(SYMBOLS[:2])

    monkeypatch.setattr(cli, "record_consistency", check)
    assert execute()["status"] == "succeeded"


def test_target_limits_require_both_original_receipts(execute, monkeypatch, warehouse):
    def check(inputs, run, day):
        step = next(s for s in run.steps if s.table == "limit_list_daily")
        receipt = step.progress["limit_list_evidence"]
        target = receipt["days"][day.isoformat()]
        query = WarehouseQuery(warehouse)
        states = {s: (s == SYMBOLS[2], "stock_st") for s in SYMBOLS}
        identity = {k: receipt[k] for k in ("run_id", "started_at", "session")}

        def limits(r, current=states):
            return evidence._limits(r, identity, query, day, current)

        assert limits(receipt)
        assert not limits({**receipt, "run_id": "tushare-sync-000000-1"})
        assert not limits({**receipt, "error": "incomplete_observation"})
        assert not limits({**receipt, "days": {day.isoformat(): {**target, "error": "cross_day"}}})
        assert not limits(receipt, {**states, SYMBOLS[1]: (True, "stock_st")})
        assert not limits(receipt, {SYMBOLS[0]: states[SYMBOLS[0]]})
        target["requests"]["Z"]["sha256"] = "0" * 64
        assert not limits(receipt)
        del step.progress["limit_list_evidence"]
        evidence.record_consistency(inputs, run, day)

    monkeypatch.setattr(cli, "record_consistency", check)
    record = execute()
    assert record["status"] == "succeeded"
    assert "sync_consistency" not in record["steps"][-1]["progress"]


@pytest.mark.parametrize("fault", ["duplicate", "partial", "altered", "crash", "early"])
def test_bad_verification_never_certifies(execute, monkeypatch, fault):
    write = checks.write_results

    def changed(warehouse, frame):
        if fault == "crash":
            raise OSError("write interrupted")
        if fault == "duplicate":
            return write(warehouse, pl.concat([frame, frame.head(1)]))
        if fault == "partial":
            return write(warehouse, frame.head(1))
        if fault == "altered":
            return write(warehouse, frame.with_columns(pl.lit("wrong").alias("detail")))
        return write(warehouse, frame)

    if fault == "early":
        monkeypatch.setattr(rules_complete, "_now", lambda: datetime(2026, 1, 5, 17))
    monkeypatch.setattr(checks, "write_results", changed)
    record = execute()
    assert record["status"] == ("warning" if fault == "crash" else "succeeded")
    progress = record["steps"][-1]["progress"]
    assert "sync_consistency" not in progress
    if fault != "crash":
        assert progress["blocking_field_results"] == 0


def test_failure_path_verifies_but_never_certifies(execute, monkeypatch, tmp_path):
    def fail(*args, **kwargs):
        raise OSError("late minute failed")

    monkeypatch.setattr(cli, "converge_late_listing_minutes", fail)
    monkeypatch.setattr(sys, "argv", [*sys.argv, "--late-minute-convergence"])
    with pytest.raises(OSError, match="late minute failed"):
        execute()
    record = json.loads(next((tmp_path / "runs").rglob("*.json")).read_text())
    assert record["status"] == "failed"
    progress = record["steps"][-1]["progress"]
    assert progress["verification_run_id"]
    assert "sync_consistency" not in progress


def test_progress_assignment_atomic(monkeypatch, warehouse):
    step = SimpleNamespace(table="metric_checks")
    run = SimpleNamespace(steps=[step])
    monkeypatch.setattr(evidence, "_summary", lambda *_: {"version": 1})
    for value in ("\ud800", "汉" * 3000, float("nan"), object(), (1,)):
        step.progress = original = {"kept": value}
        evidence.record_consistency({"query": WarehouseQuery(warehouse)}, run, DAY)
        assert step.progress is original
    step.progress = {"kept": "正常"}
    evidence.record_consistency({"query": WarehouseQuery(warehouse)}, run, DAY)
    assert step.progress == {"kept": "正常", "sync_consistency": {"version": 1}}


def test_even_identical_readback_needs_complete_applicable_rules(execute, monkeypatch):
    def check(inputs, run, day):
        frame = inputs["checks"]
        vid = inputs["verification_id"]

        def verify(candidate):
            query = SimpleNamespace(metric_checks=lambda run_id: candidate)
            return evidence._verification(candidate, query, day, vid, len(SYMBOLS))

        assert verify(frame)
        assert not verify(frame.slice(1))
        assert not verify(pl.concat([frame.slice(1), frame.tail(1)]))
        assert not verify(pl.concat([frame, frame.head(1)]))
        for name, bad in (
            ("passed", False), ("violations", 1), ("checked_rows", 0),
            ("detail", "本次范围不适用"), ("scope_start", date(2025, 12, 31)),
            ("severity", "blocking"), ("metric_id", "unknown"),
        ):
            assert not verify(frame.with_columns(pl.lit(bad).alias(name))), name

    monkeypatch.setattr(cli, "record_consistency", check)
    assert execute()["status"] == "succeeded"


def test_observation_failure_is_local_to_attempt():
    with evidence.observe_sync() as first:
        evidence.capture("daily", pl.DataFrame())
        assert first["invalid"]
    with evidence.observe_sync() as second:
        assert second == {}
        evidence.capture("reconciled", ("bar_daily",))
        evidence.capture("reconciled", ("bar_daily",))
        assert second["invalid"]
    evidence.capture("calendar", pl.DataFrame())
    assert "calendar" not in second


def test_additional_registered_rule_is_also_required(monkeypatch, warehouse, tmp_path):
    selected = evidence._REQUIRED | {"A3.change_identity"}
    monkeypatch.setattr(checks, "CHECKS", {k: checks.CHECKS[k] for k in selected})
    # 这里单独隔离注册表完整性。业务规则和实际写后回读由 CLI 测试覆盖。
    from dataclasses import replace

    for key, rule in list(checks.CHECKS.items()):
        checks.CHECKS[key] = replace(rule, run=lambda ctx: checks.CheckResult(0, 1))
    now = datetime(2026, 1, 5, 19, 10)
    vid = now.strftime("%Y%m%dT%H%M%S%f")
    query = WarehouseQuery(warehouse)
    context = checks.CheckContext(query, warehouse, DAY, DAY)
    frame = checks.run_checks(context, vid, now, scope=checks.Scope.INCREMENTAL, artifacts=tmp_path)

    def verify(rows):
        stored = SimpleNamespace(metric_checks=lambda run_id: rows)
        return evidence._verification(rows, stored, DAY, vid, 1)

    extra = pl.col("check_id") == "A3.change_identity"
    assert verify(frame)
    assert not verify(frame.filter(~extra))
    assert not verify(frame.with_columns(
        pl.when(extra).then(False).otherwise(pl.col("passed")).alias("passed"),
        pl.when(extra).then(1).otherwise(pl.col("violations")).alias("violations"),
    ))


@pytest.mark.parametrize("api,fault", [
    ("daily", "page"), ("stock_st", "page"), ("daily", "ragged"),
    ("stock_st", "duplicate"), ("stock_st", "unknown"),
    ("trade_cal", "page"), ("trade_cal", "duplicate_open"),
])
def test_nonempty_incomplete_source_is_not_evidence(execute, monkeypatch, api, fault):
    make_client = cli.TushareClient

    def client(token):
        instance = make_client(token)
        original = instance._transport

        def transport(body, timeout):
            payload = original(body, timeout)
            if json.loads(body)["api_name"] == api:
                data = payload["data"]
                if fault == "page":
                    data["has_more"] = True
                elif fault == "unknown":
                    del data["has_more"]
                elif fault == "duplicate_open":
                    data["fields"].insert(0, "is_open")
                    data["items"][0].insert(0, 0)
                elif fault == "duplicate":
                    data["fields"].append("ts_code")
                    data["items"][0].append(data["items"][0][0])
                else:
                    data["items"][0].append("extra")
            return payload

        instance._transport = transport
        return instance

    monkeypatch.setattr(cli, "TushareClient", client)
    record = execute()
    assert record["status"] == "succeeded"
    progress = record["steps"][-1]["progress"]
    assert progress["field_results"] > 0
    assert "sync_consistency" not in progress


def test_offline_check_accepts_serialized_cli_record(execute, monkeypatch, warehouse):
    from qsys.data.board.close_readback import _readback_error
    from qsys.data.pipeline import limit_list_evidence
    from qsys.data.pipeline.sync_attempts import check_attempts

    # 补足精简夹具省略的外围步骤，仍走真实 CLI、ServiceRun 和同轮证据生成。
    ingests = dict(tushare_sync._REFERENCE_STEPS)
    monkeypatch.setattr(tushare_sync, "_REFERENCE_STEPS", [
        (name, ingests.get(name, lambda *_: 0))
        for name in tushare_sync.STEP_SOURCES if name != "tushare_daily"
    ])
    monkeypatch.setattr(tushare_sync, "verify_first_board_asset_health", lambda *_: 0)
    record = execute()
    start = datetime.fromisoformat(record["started_at"])
    path = f"tushare-sync/{start:%Y/%m/%d}/{record['run_id']}.json"
    result = check_attempts(
        DAY, first_day=DAY, cutoff=datetime.now(),
        inventory=(path,), records={path: json.dumps(record).encode()},
    )
    assert result.status == "candidate_consistent"
    assert result.run_id == record["run_id"]
    assert result.verification_run_id == record["steps"][-1]["progress"]["verification_run_id"]
    query = WarehouseQuery(warehouse, allow_temp=False)
    try:
        groups = limit_list_evidence.read_limit_rows(DAY, query)
        assert _readback_error(query, DAY, result, groups) == ""
    finally:
        query._con.close()
