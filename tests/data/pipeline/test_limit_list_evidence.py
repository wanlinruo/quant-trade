"""#881 使用真实 HTTP 响应解析、同步步骤、临时仓库和 ServiceRun。"""

import hashlib
import json
from datetime import date

import polars as pl
import pytest

from qsys.data.pipeline import limit_list_evidence as evidence
from qsys.data.pipeline import tushare_sync
from qsys.data.providers.tushare import TushareProvider
from qsys.data.providers.tushare_client import TushareClient, TushareError
from qsys.data.query import WarehouseQuery
from qsys.ops.services import ServiceRun

DAY = date(2026, 1, 5)
OLD = date(2025, 12, 31)


def response(day, kind):
    symbol = "600001.SH" if kind == "U" else "000002.SZ"
    return {
        "fields": ["ts_code", "trade_date", "limit", "limit_times", "open_times",
                   "first_time", "fd_amount", "limit_amount", "float_mv", "name"],
        "items": [[symbol, day, kind, 2 if kind == "U" else None, 0, "92500",
                   1.0, 2.0, 3.0, "private-name"]],
        "has_more": False,
    }


@pytest.fixture
def execute(warehouse, tmp_path, monkeypatch):
    monkeypatch.setattr(tushare_sync, "_REFERENCE_STEPS",
                        [("limit_list_daily", tushare_sync._sync_limit_list)])

    def run_sync(change=None):
        calls = []

        def transport(body, timeout):
            request = json.loads(body)
            params = request["params"]
            day = params["trade_date"]
            if request["api_name"] == "daily":
                data = {"fields": ["ts_code", "trade_date", "open", "high", "low", "close",
                                   "pre_close", "change", "pct_chg", "vol", "amount"],
                        "items": [["600001.SH", day, 10., 11., 9., 11., 10., 1., 10., 1., 50.]]}
            elif request["api_name"] == "limit_list_d":
                kind = params["limit_type"]
                calls.append((day, kind))
                data = response(day, kind)
                if change:
                    change(day, kind, data)
            else:
                assert request["api_name"] in ("adj_factor", "daily_basic")
                data = {}
            return {"code": 0, "data": data}

        provider = TushareProvider(TushareClient("private-token", transport=transport,
                                                  max_retries=1))
        with ServiceRun.open(tmp_path / "runs", "tushare-sync") as run:
            run.session = DAY
            counts = tushare_sync.sync(provider, warehouse, DAY, run=run)
        record = json.loads(run.path.read_text())
        assert record["status"] == "succeeded"
        step = record["steps"][-1]
        assert counts["limit_list_daily"] == step["rows"]
        assert step["status"] == "succeeded"
        result = step["progress"]["limit_list_evidence"]
        if "days" in result:
            for key in ("run_id", "started_at", "session"):
                assert record[key] == result[key]
        assert "private-" not in json.dumps(result)
        assert calls == [(d, k) for d in sorted({d for d, _ in calls}) for k in ("U", "Z")]
        assert calls[-2:] == [("20260105", "U"), ("20260105", "Z")]
        return result

    return run_sync


def test_order_independent_projection_and_nulls(execute):
    def add(day, kind, data):
        if kind == "U":
            data["items"].append(["600000.SH", day, kind, None, None, "100000",
                                  0., 2., 1., "private-extra"])

    day = execute(add)["days"][DAY.isoformat()]
    assert day["error"] is None
    expected = b'[["2026-01-05","600000.SH","U",null,null,"100000"],["2026-01-05","600001.SH","U",2,0,"92500"]]'
    assert day["requests"]["U"] == {
        "rows": 2, "error": None, "sha256": hashlib.sha256(expected).hexdigest()}
    assert day["requests"]["Z"]["rows"] == 1


@pytest.mark.parametrize("both", [False, True])
def test_empty_never_borrows_old_rows(execute, warehouse, both):
    execute()

    def empty(day, kind, data):
        if both or kind == "Z":
            data["items"] = []

    result = execute(empty)["days"][DAY.isoformat()]
    assert result["error"] == "request_rejected"
    assert result["requests"]["Z"]["error"] == "empty"
    assert WarehouseQuery(warehouse).limit_list(None, DAY, DAY).height == (2 if both else 1)


@pytest.mark.parametrize("change,reason", [
    (lambda d: d.pop("has_more"), "pagination"),
    (lambda d: d.update(has_more=0), "pagination"),
    (lambda d: d.update(has_more=True), "pagination"),
    (lambda d: d.update(items=d["items"] * 2500), "pagination"),
    (lambda d: d["fields"].__setitem__(-1, "limit"), "invalid_shape"),
    (lambda d: d["fields"].__setitem__(2, "other"), "invalid_shape"),
    (lambda d: d["items"][0].pop(), "invalid_shape"),
    (lambda d: d["items"][0].__setitem__(2, "Z"), "wrong_type"),
    (lambda d: d["items"][0].__setitem__(3, 1.5), "invalid_value"),
    (lambda d: d["items"][0].__setitem__(5, "246000"), "invalid_value"),
    (lambda d: d["items"].append(d["items"][0]), "duplicate"),
])
def test_invalid_response(execute, change, reason):
    result = execute(lambda day, kind, data: change(data) if kind == "U" else None)
    day = result["days"][DAY.isoformat()]
    assert day["error"]
    assert day["requests"]["U"]["error"] == reason


def test_overlapping_symbols(execute):
    def overlap(day, kind, data):
        data["items"][0][0] = "600001.SH"
    assert execute(overlap)["days"][DAY.isoformat()]["error"] == "unexpected_or_duplicate_key"


@pytest.mark.parametrize("wrong_day", [False, True])
def test_cross_year_refetch(execute, warehouse, write_daily_bars, wrong_day):
    write_daily_bars(warehouse, pl.DataFrame({"symbol": ["600001.SH"], "dt": [OLD]}))

    def alter(day, kind, data):
        if day == "20251231" and kind == "U":
            if wrong_day:
                data["items"][0][1] = "2026-01-05"
            else:
                data["items"] = []

    days = execute(alter)["days"]
    assert set(days) == {DAY.isoformat(), OLD.isoformat()}
    assert days[OLD.isoformat()]["error"] == ("cross_day" if wrong_day else "request_rejected")
    assert days[DAY.isoformat()]["error"] == ("cross_day" if wrong_day else None)


def test_same_count_different_security(execute, monkeypatch):
    read = WarehouseQuery.limit_list

    def swapped(self, *args):
        frame = read(self, *args)
        return frame.with_columns(pl.col("symbol").replace("600001.SH", "600003.SH"))
    monkeypatch.setattr(WarehouseQuery, "limit_list", swapped)
    assert execute()["days"][DAY.isoformat()]["error"] == "readback_mismatch"


@pytest.mark.parametrize("fault", ["observe", "digest", "readback", "serialize"])
def test_fault_does_not_fail_sync(execute, monkeypatch, fault):
    def fail(*args, **kwargs):
        raise RuntimeError("private-error")
    if fault == "digest":
        monkeypatch.setattr(evidence, "_digest", fail)
    elif fault == "serialize":
        monkeypatch.setattr(evidence, "_digest", lambda rows: object())
        monkeypatch.setattr(evidence.LimitListEvidence, "_readback", lambda *args: None)
    else:
        monkeypatch.setattr(evidence.LimitListEvidence,
                            "observe" if fault == "observe" else "_readback", fail)
    result = execute()
    if fault in ("observe", "digest"):
        assert result["days"][DAY.isoformat()]["error"] == "incomplete_observation"
    else:
        assert result["error"] == "observation_failed"


def test_observer_failure_never_hides_original_error(execute, monkeypatch, tmp_path):
    calls = []

    def fail(*args):
        raise ValueError("private-error")

    def transport_failure(day, kind, data):
        calls.append(kind)
        if kind == "Z":
            raise OSError("original")
    monkeypatch.setattr(evidence.LimitListEvidence, "observe", fail)
    with pytest.raises(TushareError, match="original"):
        execute(transport_failure)
    assert calls == ["U", "Z"]
    record = json.loads(next((tmp_path / "runs").rglob("*.json")).read_text())
    assert record["status"] == record["steps"][-1]["status"] == "failed"
    assert "private-error" not in str(record)


def test_legacy_provider_without_observer_never_certifies_rows(warehouse):
    class LegacyProvider:
        def limit_list_d(self, trade_date, limit_type):
            raw = response(trade_date.strftime("%Y%m%d"), limit_type)
            return pl.DataFrame(raw["items"], schema=raw["fields"], orient="row")

    with ServiceRun.open(None, "tushare-sync") as run:
        run.session = DAY
        with run.step("涨停列表") as step:
            written = tushare_sync._sync_limit_list(
                LegacyProvider(), warehouse, [DAY], run=run, step=step)
    assert written == 2
    result = step.progress["limit_list_evidence"]["days"][DAY.isoformat()]
    assert result["error"] == "incomplete_observation"
    assert result["requests"]["Z"]["error"] == "missing"


def test_observation_scope_ends_even_on_exception():
    from qsys.data.providers.tushare_client import observe_limit_list

    data = response("20260105", "U")
    client = TushareClient("unused", transport=lambda *_: {"code": 0, "data": data})
    provider = TushareProvider(client)
    seen = []
    with pytest.raises(RuntimeError, match="abort"):
        with observe_limit_list(lambda p, _: seen.append(p["limit_type"])):
            provider.limit_list_d(DAY, "U")
            raise RuntimeError("abort")
    assert provider.limit_list_d(DAY, "Z").height == 1
    assert seen == ["U"]


def test_bad_date_and_page_with_unknown_contamination_fail_closed(execute):
    def invalid(day, kind, data):
        if kind == "Z":
            data["items"][0][1] = "00000000"
            data["has_more"] = True

    assert execute(invalid)["days"][DAY.isoformat()]["error"] == "incomplete_observation"


@pytest.mark.parametrize("extra", [{"offset": 100}, {"ts_code": "600001.SH"}, {"limit": 1}])
def test_filtered_last_page_is_not_full_day(execute, monkeypatch, extra):
    call = TushareClient.call

    def filtered(self, api_name, params, fields=""):
        if api_name == "limit_list_d" and params["limit_type"] == "U":
            params = {**params, **extra}
        return call(self, api_name, params, fields)

    monkeypatch.setattr(TushareClient, "call", filtered)
    result = execute()["days"][DAY.isoformat()]
    assert result["error"] == "incomplete_observation"
    assert result["requests"]["U"]["sha256"] is None
