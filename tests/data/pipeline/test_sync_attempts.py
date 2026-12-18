"""#881 仅以所给证据判断候选，不按 17/19 点或最后一次成功推断定版。"""

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from qsys.data.catalog import checks
from qsys.data.pipeline import sync_evidence
from qsys.data.pipeline.sync_attempts import check_attempts

DAY = date(2026, 12, 16)
START = datetime(2026, 12, 16, 19)
CUTOFF = START + timedelta(hours=5)
TABLES = (
    None, "tushare_daily", "price_limits_daily", "suspend_daily", "stock_st_daily",
    "index_bars", "instruments", "name_history", "limit_list_daily", "moneyflow_daily",
    "block_trade_daily", "moneyflow_daily / industry_membership / auction_open_daily",
    "etf_daily", "corporate_actions", "adj_factors", "daily_flags", "market_regime",
    "valuation_snapshot", "delisting_pool", "bar_daily / state / reference",
    "minute_bars / bar_minute_1m", "metric_checks",
)


def attempt(start=START):
    vid = start.strftime("%Y%m%dT%H%M%S%f")
    identity = dict(run_id=f"tushare-sync-{start:%H%M%S}-123", session=DAY.isoformat(),
                    started_at=start.isoformat())
    steps = [dict(name=t or "确定交易日", table=t, started_at=start.isoformat(),
                  finished_at=start.isoformat(), status="succeeded", error="", progress={},
                  rows=None, affects_run=True) for t in TABLES]
    steps[0]["detail"] = DAY.isoformat()
    steps[1]["rows"] = steps[4]["rows"] = 3
    limits = {"U": dict(rows=1, sha256="a"*64), "Z": dict(rows=1, sha256="b"*64)}
    requests = {kind: dict(group, error=None) for kind, group in limits.items()}
    steps[8]["rows"] = 2
    steps[8]["progress"]["limit_list_evidence"] = dict(
        version=1, **identity, days={DAY.isoformat(): dict(requests=requests, error=None)},
    )
    keys = sorted((c.id, m) for c in checks.CHECKS.values()
                  if c.scope is checks.Scope.INCREMENTAL for m in c.metrics)
    steps[-1]["progress"] = dict(
        verification_run_id=vid, field_results=len(keys), blocking_field_results=0,
        blocking_rule_count=0, blocking_rules=[], sync_consistency=dict(
            version=1, **identity, verification_run_id=vid, daily_rows=3,
            daily_sha256="c"*64, st_sha256="d"*64, valid_amounts=2, valid_prices=0,
            limits=limits, verification=dict(rows=len(keys), rules_sha256=sync_evidence._hash(keys),
                                              results_sha256="e"*64),
        ),
    )
    return dict(**identity, service="tushare-sync", pid=123, host="test", steps=steps,
                status="succeeded", error="", finished_at=(start+timedelta(minutes=6)).isoformat())


def path(run):
    return run["started_at"][:10].replace("-", "/") + "/" + run["run_id"] + ".json"


def encode(run):
    return json.dumps(run).encode()


def check(*runs, cutoff=CUTOFF, first_day=DAY, extra=None, inventory=None):
    records = {path(run): encode(run) for run in runs}
    records.update(extra or {})
    return check_attempts(DAY, first_day=first_day, cutoff=cutoff,
                          inventory=tuple(records) if inventory is None else inventory,
                          records=records)


def test_latest_attempt_can_follow_failure_and_have_identical_migrated_copy():
    early = attempt(START - timedelta(hours=2))
    early.update(status="failed", error="failed")
    early["steps"] = early["steps"][:2]
    early["steps"][-1]["status"] = "failed"
    latest = attempt()
    copied = "tushare-sync/" + path(latest)
    result = check(latest, early, extra={copied: json.dumps(latest, indent=1).encode()})
    assert result.status == "candidate_consistent"
    assert result.run_id == latest["run_id"]
    assert result.session == DAY
    assert result.started_at == latest["started_at"]
    assert result.sources == (path(latest), copied)


def test_cross_midnight_retry_bound_to_start_directory_and_session():
    later = attempt(CUTOFF + timedelta(minutes=1))
    result = check(later, attempt(), cutoff=CUTOFF+timedelta(hours=1))
    assert result.status == "candidate_consistent"
    assert result.session == DAY
    assert result.run_id == later["run_id"]
    assert result.sources == (path(later),)
    assert check(later, attempt()).status == "rejected"


def test_after_reconciliation_latest_retry_wins_or_rejects():
    # 12-16 19:10 已对账，仍有 19:19 补跑。
    first, retry = attempt(), attempt(START + timedelta(minutes=19))
    assert check(first, cutoff=START+timedelta(minutes=10)).run_id == first["run_id"]
    assert check(first, retry).run_id == retry["run_id"]
    retry["status"] = "failed"
    rejected = check(retry, first)
    assert rejected.reason == "unsuccessful_attempt"
    assert rejected.run_id is None
    assert rejected.sources == (path(retry),)


@pytest.mark.parametrize("minutes", [1, 5, 6])
def test_never_break_ties_by_filename_or_pid(minutes):
    assert check(attempt(), attempt(START+timedelta(minutes=minutes))).reason == "ambiguous_order"


def test_invalid_scope_inventory_and_unreadable_sources():
    run = attempt()
    p = path(run)
    for inventory in ((), (p, p), ("other",), (p, "missing")):
        assert check(run, inventory=inventory).reason == "invalid_inventory"
    assert check(run, first_day=DAY+timedelta(days=1)).reason == "invalid_scope"
    assert check(run, cutoff=CUTOFF.replace(tzinfo=timezone.utc)).reason == "invalid_scope"
    assert check(run, cutoff=START).status == "rejected"
    assert check(run, extra={"bad": OSError("private")}).reason == "unreadable"
    assert check(extra={"../"+p: encode(run)}).status == "rejected"
    assert check(extra={p.replace("/16/", "/17/"): encode(run)}).status == "rejected"
    assert check(run, extra={"tushare-sync/"+p: encode(dict(run, pid=True))}).status == "rejected"


def test_conflicting_migrated_identity_even_if_boolean_equals_integer():
    run = attempt()
    copy = "tushare-sync/" + path(run)
    other = attempt()
    other["steps"][-1]["progress"]["blocking_field_results"] = False
    assert check(run, extra={copy: encode(other)}).reason == "conflicting_copies"


def test_malformed_earlier_attempts_cannot_be_filtered_out():
    earlier = attempt(START-timedelta(hours=2))
    raw = encode(earlier)
    for bad in (b"", b"\xff", b"[]", b"null", b"{"*2000, b'{"pid":1,' + raw[1:],
                b'{"value":NaN,' + raw[1:], b'{"value":1e500,' + raw[1:],
                raw.replace(b'"rows": null', b'"rows": null, "rows": null', 1)):
        assert check(attempt(), extra={path(earlier): bad}).status == "rejected"
    for field, value in (("session", None), ("session", "2026-12-15"), ("pid", 124),
                         ("status", "running"), ("finished_at", None), ("steps", [])):
        assert check(dict(earlier, **{field: value}), attempt()).status == "rejected"


def test_other_session_backfill_never_supplies_target_evidence():
    later = attempt(CUTOFF+timedelta(minutes=1))
    later["session"] = later["steps"][0]["detail"] = "2026-12-17"
    for include_receipt in (True, False):
        if not include_receipt:
            later["steps"][8]["progress"].clear()
        assert check(attempt(), later, cutoff=CUTOFF+timedelta(hours=1)).reason == "uncertain_session"


@pytest.mark.parametrize("key,value", [
    ("status", "warning"), ("error", "error"), ("service", "other"), ("pid", True),
    ("finished_at", "2026-12-16T18:59:59"), ("finished_at", "2026-12-16T19:10:00+08:00"),
    ("steps.0.detail", "2026-12-15"), ("steps.0.name", "其他"),
    ("steps.4.rows", None), ("steps.4.rows", 0), ("steps.4.rows", 4),
    ("steps.2.status", "skipped"), ("steps.1.error", "error"), ("steps.0.finished_at", None),
    ("steps.2.affects_run", False), ("steps.2.started_at", "2026-12-16T18:00:00"),
    ("steps.2.table", "metric_checks"), ("steps.1.rows", 4), ("steps.8.rows", True),
    ("steps.8.progress.limit_list_evidence.version", True),
    ("steps.8.progress.limit_list_evidence.session", "2026-12-15"),
    ("steps.8.progress.limit_list_evidence.days.2026-12-16.error", "cross_day"),
    ("steps.8.progress.limit_list_evidence.days.2026-12-16.requests.U.rows", True),
    ("steps.8.progress.limit_list_evidence.days.2026-12-16.requests.Z.sha256", "d"*64),
    ("steps.8.progress.limit_list_evidence.days.2026-12-16.requests.Z.error", "empty"),
    ("steps.-1.progress.blocking_field_results", False),
    ("steps.-1.progress.blocking_rule_count", 1), ("steps.-1.progress.blocking_rules", [{}]),
    ("steps.-1.progress.field_results", 1), ("steps.-1.progress.verification_run_id", ""),
    ("summary", None), ("summary.version", True), ("summary.started_at", "2026-12-16T17:00:00"),
    ("summary.run_id", "tushare-sync-170000-123"), ("summary.session", "2026-12-15"),
    ("summary.daily_rows", 0), ("summary.daily_sha256", "xyz"), ("summary.st_sha256", None),
    ("summary.valid_amounts", 4), ("summary.valid_prices", -1), ("summary.valid_amounts", False),
    ("summary.limits.U.rows", True), ("summary.limits.Z.rows", 0), ("summary.limits", {}),
    ("summary.verification_run_id", "20261216T180000000000"), ("summary.verification.rows", 0),
    ("summary.verification.results_sha256", ""), ("summary.verification.rules_sha256", "f"*64),
])
def test_bad_latest_attempt_never_falls_back(key, value):
    run = attempt()
    obj = run
    fields = key.replace("summary", "steps.-1.progress.sync_consistency").split(".")
    for part in fields[:-1]:
        obj = obj[int(part)] if isinstance(obj, list) else obj[part]
    obj[fields[-1]] = value
    result = check(run, attempt(START-timedelta(hours=2)))
    assert result.status == "rejected"
    assert result.run_id is None
    assert result.sources == (path(run),)


def test_missing_step_or_summary_and_stale_verification_id():
    run = attempt()
    run["steps"].pop(4)
    assert check(run).reason == "incomplete_steps"
    run = attempt()
    progress = run["steps"][-1]["progress"]
    for vid in ("20261216T170000000000", "20261316T190000000000"):
        progress["verification_run_id"] = progress["sync_consistency"]["verification_run_id"] = vid
        assert check(run).status == "rejected"
    del progress["sync_consistency"]
    assert check(run, attempt(START-timedelta(hours=2))).status == "rejected"


def test_reused_verification_identity_and_misplaced_summary():
    old, run = attempt(START-timedelta(hours=2)), attempt()
    progress = run["steps"][-1]["progress"]
    old["steps"][-1]["progress"]["verification_run_id"] = progress["verification_run_id"]
    assert check(old, run).reason == "reused_verification"
    run["steps"][1]["progress"] = progress
    assert check(run).reason == "misplaced_evidence"


def test_limit_receipt_with_previous_day_preserves_target_counts():
    run = attempt()
    step = run["steps"][8]
    days = step["progress"]["limit_list_evidence"]["days"]
    days["2026-12-15"] = dict(error="request_rejected", requests={
        "U": dict(rows=1, sha256="d"*64, error=None),
        "Z": dict(rows=0, sha256=None, error="empty"),
    })
    assert check(run).reason == "invalid_limits"
    step["rows"] = 3
    assert check(run).status == "candidate_consistent"
    days["2026-12-15"]["error"] = "cross_day"
    assert check(run).reason == "invalid_limits"
    days["2026-12-15"]["error"] = "incomplete_observation"
    assert check(run).reason == "invalid_limits"
    days["2026-12-15"]["error"] = "request_rejected"
    del days["2026-12-15"]["requests"]["Z"]["sha256"]
    assert check(run).status == "rejected"


def test_inner_verification_reuse_and_misplaced_outer_id():
    old, run = attempt(START-timedelta(hours=2)), attempt()
    vid = run["steps"][-1]["progress"]["verification_run_id"]
    old["steps"][-1]["progress"]["sync_consistency"]["verification_run_id"] = vid
    assert check(run, old).reason == "reused_verification"
    run["steps"][2]["progress"]["verification_run_id"] = vid
    assert check(run).reason == "misplaced_evidence"


def test_observation_cannot_predate_known_verification_in_same_second():
    run = attempt()
    run["finished_at"] = START.isoformat()
    progress = run["steps"][-1]["progress"]
    progress["verification_run_id"] = progress["sync_consistency"]["verification_run_id"] = (
        "20261216T190000900000"
    )
    assert check(run, cutoff=START.replace(microsecond=1)).reason == "invalid_verification"
    assert check(run, cutoff=START.replace(microsecond=900000)).status == "candidate_consistent"


@pytest.mark.parametrize("index,key", [(8, "limit_list_evidence"), (-1, "sync_consistency")])
@pytest.mark.parametrize("field,value", [
    ("session", "2026-12-15"), ("run_id", "tushare-sync-190000-123"),
    ("started_at", "2026-12-16T19:00:00"), ("version", True),
])
def test_earlier_claims_must_bind_to_their_attempt(index, key, field, value):
    old = attempt(START-timedelta(hours=2))
    old["steps"][index]["progress"][key][field] = value
    assert check(old, attempt()).reason == "conflicting_identity"


def test_previous_request_cannot_have_duplicate_before_second_row():
    run = attempt()
    step = run["steps"][8]
    duplicate = dict(rows=1, sha256=None, error="duplicate")
    step["progress"]["limit_list_evidence"]["days"]["2026-12-15"] = dict(
        error="request_rejected", requests={
            "U": duplicate, "Z": dict(rows=0, sha256=None, error="empty"),
        },
    )
    for rows in (1, 2500):
        duplicate["rows"] = rows
        step["rows"] = 2 + rows
        assert check(run).reason == "invalid_limits"


def test_no_summary_on_earlier_failure_does_not_block_recovery():
    old = attempt(START-timedelta(hours=2))
    old["steps"][8]["progress"]["limit_list_evidence"] = dict(version=1, error="observation_failed")
    old["steps"][-1].update(status="failed", progress={})
    old.update(status="failed", error="interrupted")
    assert check(old, attempt()).status == "candidate_consistent"
