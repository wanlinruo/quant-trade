"""生产只读运维快照（#697 第一步）：生成的文件必须通过 Web 契约，缺失如实记录。"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from qsys.ops import ops_snapshot as snap
from qsys.ops.health import HealthStore, HealthStoreReader, LinkSample
from qsys.ops.storage import GIB
from qsys.webapp.contracts.operations import NodesView, ReleasesView

NOW = datetime(2026, 11, 22, 8, 0, tzinfo=timezone.utc)


def proc_fixture(root, step=[0]):
    """每次读取 /proc/stat 与 diskstats 时计数推进，模拟 1 秒间隔的两次采样。"""
    root.mkdir(exist_ok=True)
    (root / "meminfo").write_text("MemTotal:       8000000 kB\nMemAvailable:   2000000 kB\n")

    def write(n):
        (root / "stat").write_text(f"cpu  {100 + 30 * n} 0 {50 + 10 * n} {800 + 60 * n} 0 0 0 0 0 0\n")
        (root / "diskstats").write_text(
            f" 252 0 vda 1 0 0 0 0 0 0 0 0 {1000 + 250 * n} 0\n 252 16 vdb 1 0 0 0 0 0 0 0 0 {500 + 900 * n} 0\n")
    write(0)
    return write


def statvfs(free_gib, total_gib=100, reserved_gib=5):
    # f_bfree 含 root 保留块，f_bavail 不含：已用 = blocks - bfree，与 df 一致
    return lambda _m: SimpleNamespace(f_bavail=free_gib * GIB // 4096, f_frsize=4096,
                                      f_bfree=(free_gib + reserved_gib) * GIB // 4096,
                                      f_blocks=total_gib * GIB // 4096)


def show(unit):
    if unit == "qsys-shadow-core.service":
        return {"ActiveState": "inactive", "UnitFileState": "disabled", "MainPID": "0", "LoadState": "loaded"}
    if unit == "qsys-paper.service":
        return {"ActiveState": "failed", "UnitFileState": "enabled", "MainPID": "0", "NRestarts": "3",
                "LoadState": "loaded"}
    return {"ActiveState": "active", "MainPID": "4242", "NRestarts": "0", "User": "qsys-x",
            "MemoryMax": "1073741824", "CPUQuotaPerSecUSec": "500ms", "LoadState": "loaded"}


def test_linux_sampling_is_pure_difference(tmp_path):
    write = proc_fixture(tmp_path / "proc")
    m = snap.sample_linux(tmp_path / "proc", sleep=lambda _s: write(1))
    assert abs(m["cpu"] - 40 / 100) < 1e-9            # 忙 40 / 总 100
    assert m["memory"] == 0.75
    assert m["io"] == 0.9                              # vdb 900ms / 1000ms 繁忙


def test_nodes_validate_and_record_disks_processes_and_missing(tmp_path):
    write = proc_fixture(tmp_path / "proc")
    body = snap.build_nodes(NOW, proc=tmp_path / "proc", health=None, previous=None,
                            statvfs=statvfs(15), show=show, sleep=lambda _s: write(1))
    view = NodesView.model_validate(body)
    linux = view.nodes[0]
    assert [d.mount for d in linux.disks] == ["/", "/data/qsys"]
    assert {d.state for d in linux.disks} == {"warning"} and linux.state == "warning"   # 15 GiB < 20 GiB
    # 已用按 df 口径（100 - 15 - 5 保留 = 80 GiB），不是 total - free 的 85 GiB
    assert {d.used_bytes for d in linux.disks} == {80 * GIB}
    procs = {p.id: p for p in view.processes}
    assert procs["qsys-live-core"].state == "ok" and procs["qsys-live-core"].pid == 4242
    assert procs["qsys-live-core"].resource_limit == "内存 1.0 GiB · CPU 500ms/s"
    assert procs["qsys-shadow-core"].state == "paused"
    assert procs["qsys-paper"].state == "failed" and procs["qsys-paper"].restart_count == 3
    assert procs["shadow-agent"].state == "unknown" and view.nodes[1].state == "unknown"
    assert {"windows", "links", "windows_metrics", "security"} <= set(view.missing)


def test_history_rolls_from_previous_snapshot(tmp_path):
    write = proc_fixture(tmp_path / "proc")
    previous = None
    for i in range(3):
        write(0)
        previous = snap.build_nodes(NOW + timedelta(minutes=i), proc=tmp_path / "proc", health=None,
                                    previous=previous, statvfs=statvfs(50), show=show, sleep=lambda _s: write(1))
    assert len(previous["nodes"][0]["cpu"]) == 3
    kept = snap.build_nodes(NOW + timedelta(hours=2), proc=tmp_path / "proc", health=None, previous=previous,
                            statvfs=statvfs(50), show=show, sleep=lambda _s: None)
    assert len(kept["nodes"][0]["cpu"]) == 4                                   # 24 小时内的点都保留（#697）
    late = snap.build_nodes(NOW + timedelta(hours=27), proc=tmp_path / "proc", health=None, previous=kept,
                            statvfs=statvfs(50), show=show, sleep=lambda _s: None)
    assert len(late["nodes"][0]["cpu"]) == 1                                   # 超过 24 小时的点丢弃


def test_disk_read_failure_is_unknown_not_ok(tmp_path):
    def broken(_m):
        raise PermissionError
    rows, missing = snap.disk_rows(broken)
    assert {r["state"] for r in rows} == {"unknown"} and rows[0]["free_bytes"] is None
    assert rows[0]["used_bytes"] is None
    assert set(missing) == {"disk_system", "disk_data"}


def test_windows_and_links_from_health_store(tmp_path):
    from qsys.ops.health import HealthObservation
    path = tmp_path / "h.sqlite3"
    store = HealthStore(path)
    for sid, state in (("shadow-agent", "healthy"), ("market-gateway", "degraded"), ("watchdog", "healthy")):
        store.record(HealthObservation(service_id=sid, observed_at_utc=NOW, phase="off_hours",
                                       expected_interval_s=30, warn_after_s=60, down_after_s=90, state=state,
                                       process_state=state, business_state="unknown", reason_code="r",
                                       source="redis_heartbeat", details={}))
    beat = NOW - timedelta(seconds=2)
    store.record_link_samples([
        LinkSample("agent", beat, 2.0, 10.0, True, {}),
        LinkSample("market", beat - timedelta(seconds=60), 62.0, 45.0, False, {})], now=NOW - timedelta(seconds=30))
    reader = HealthStoreReader((path,))
    rows, node, _ = snap.windows_rows(reader)
    assert node == "warning" and {r["id"]: r["state"] for r in rows}["market-gateway"] == "warning"
    samples, missing = snap.read_samples(reader, NOW)
    by = {r["id"]: r for r in snap.heartbeat_links(samples, NOW)}
    assert by["agent"]["state"] == "ok" and by["agent"]["last_ok_at"] is not None
    assert by["agent"]["series_label"] == "心跳年龄" and by["agent"]["latency_ms"][-1]["value"] == 2000.0
    assert by["market"]["state"] == "failed" and "62s" in by["market"]["last_error"]
    assert by["market"]["events"][0]["state"] == "failed"
    assert by["executor"]["state"] == "unknown" and by["redis_rtt"]["state"] == "unknown" and not missing


def test_releases_from_managed_whitelist_and_pointer_check(tmp_path):
    def component(name, sha, recorded):
        rel = tmp_path / name / "releases" / sha
        rel.mkdir(parents=True)
        (rel / "release.json").write_text(json.dumps({"source_sha": recorded}))
        (tmp_path / name / "current").symlink_to(rel)
        return str(tmp_path / name / "current")
    a, b = "a" * 40, "b" * 40
    whitelist = tmp_path / "component-releases.json"
    whitelist.write_text(json.dumps({"schema_version": 1, "components": {
        "web": {"current": component("web", a, a)},
        "paper": {"current": component("paper", a, b)},
        "new": {"current": str(tmp_path / "new" / "current")}}}))
    view = ReleasesView.model_validate(snap.build_releases(NOW, whitelist=whitelist))
    by = {c.id: c for c in view.components}
    assert by["web"].state == "ok" and by["web"].current_sha == a and by["web"].released_at is not None
    assert by["paper"].state == "failed" and "≠" in by["paper"].steps[0].detail
    assert by["new"].state == "unknown" and by["new"].current_sha is None
    assert view.component_count == 3 and view.main_sha is None and view.consistent_components is None
    assert by["web"].rollback_sha is None and "rollback" in view.missing


def test_main_writes_atomically_with_group_readable_mode(tmp_path):
    whitelist = tmp_path / "w.json"
    whitelist.write_text(json.dumps({"schema_version": 1, "components": {}}))
    out = tmp_path / "ops-snapshots"
    assert snap.main(["--output", str(out), "--whitelist", str(whitelist)]) == 0
    for name in ("nodes.json", "releases.json"):
        assert oct(os.stat(out / name).st_mode & 0o777) == "0o640"
    assert sorted(p.name for p in out.iterdir()) == ["nodes.json", "releases.json"]   # 无残留临时文件
    NodesView.model_validate_json((out / "nodes.json").read_text())


def test_releases_use_public_summary_for_rollback_history_and_retained(tmp_path):
    """#697 第二步：回滚目标、record、历史来自公开摘要；保留数按 release_root 计数。"""
    a, b, c = "a" * 40, "b" * 40, "c" * 40

    def component(name, sha, extra=()):
        root = tmp_path / name / "releases"
        for s in (sha, *extra):
            (root / s).mkdir(parents=True)
            (root / s / "release.json").write_text(json.dumps({"source_sha": s}))
        (tmp_path / name / "current").symlink_to(root / sha)
        return {"current": str(tmp_path / name / "current"), "release_root": str(root)}

    whitelist = tmp_path / "w.json"
    whitelist.write_text(json.dumps({"schema_version": 1, "components": {
        "web": component("web", b, extra=(a,)), "paper": component("paper", a), "solo": component("solo", c)}}))
    summary = tmp_path / "release-summary.json"
    summary.write_text(json.dumps({"schema_version": 1, "generated_at": NOW.isoformat(), "components": {
        "web": {"latest_success": {"run_id": "web-r2", "completed_at": "2026-11-23T01:28:12+00:00",
                                   "source_sha": b, "pr_number": 716, "rollback_sha": a},
                "recent_successes": [
                    {"run_id": "web-r2", "completed_at": "2026-11-23T01:28:12+00:00", "source_sha": b, "pr_number": 716},
                    {"run_id": "web-r1", "completed_at": "2026-11-22T17:00:00+00:00", "source_sha": a, "pr_number": None}]},
        "paper": {"latest_success": {"run_id": "paper-r1", "completed_at": "2026-11-12T12:00:00+00:00",
                                     "source_sha": b, "pr_number": None, "rollback_sha": None},
                  "recent_successes": []}}}))
    view = ReleasesView.model_validate(snap.build_releases(NOW, whitelist=whitelist, summary=summary))
    by = {x.id: x for x in view.components}
    assert by["web"].state == "ok" and by["web"].rollback_sha == a and by["web"].record_id == "web-r2"
    assert by["web"].retained_releases == 2 and by["paper"].retained_releases == 1
    # 记录的最近成功 SHA 与 current 不同：不默认为一致
    assert by["paper"].state == "warning" and by["paper"].steps[-1].id == "record"
    assert by["solo"].state == "ok" and by["solo"].record_id is None and by["solo"].steps[-1].state == "unknown"
    assert [(e.id, e.current) for e in view.events] == [("web:web-r2", True), ("web:web-r1", False)]
    assert "rollback" not in view.missing and "three_way" in view.missing and by["web"].three_way_consistent is None


def test_releases_missing_or_corrupt_summary_is_reported(tmp_path):
    whitelist = tmp_path / "w.json"
    whitelist.write_text(json.dumps({"schema_version": 1, "components": {}}))
    view = ReleasesView.model_validate(snap.build_releases(NOW, whitelist=whitelist, summary=tmp_path / "none.json"))
    assert "尚未生成" in view.missing["rollback"]
    bad = tmp_path / "bad.json"
    bad.write_text("{oops")
    view = ReleasesView.model_validate(snap.build_releases(NOW, whitelist=whitelist, summary=bad))
    assert "读取失败" in view.missing["rollback"]


def test_process_memory_start_and_windows_host_from_heartbeat(tmp_path):
    """#697：Linux 进程带当前内存与启动时刻；Windows 节点与 QMT / Redis 进程来自网关心跳主机观测。"""
    row = snap.process_row("qsys-x.service", "x", {"ActiveState": "active", "MainPID": "7", "LoadState": "loaded",
                                                   "MemoryCurrent": "2147483648", "ActiveEnterTimestamp": "@1794485692"})
    assert row["memory_bytes"] == 2 * GIB and row["started_at"].startswith("2026-")
    stopped = snap.process_row("qsys-y.service", "y", {"ActiveState": "inactive", "LoadState": "loaded",
                                                       "MemoryCurrent": "123", "ActiveEnterTimestamp": "@1"})
    assert stopped["memory_bytes"] is None and stopped["started_at"] is None

    host = lambda at, cpu, qmt_pid: {"sampled_at": at, "cpu_ratio": cpu, "memory_ratio": 0.6, "disk_mount": "C:\\",
                                     "disk_free_bytes": 8 * GIB, "disk_total_bytes": 100 * GIB, "error": None,
                                     "processes": [{"name": "QMT 客户端", "pid": qmt_pid, "memory_bytes": GIB},
                                                   {"name": "Redis", "pid": 1676, "memory_bytes": 2 * GIB}]}
    samples = [{"source": "agent", "details": {"host": host("2026-11-22T15:58:00", 0.2, 972)}},
               {"source": "agent", "details": {"host": host("2026-11-22T15:59:00", None, None)}},
               {"source": "market", "details": {}}]
    node, procs, missing = snap.windows_host(samples, NOW)       # NOW = 16:00 上海
    assert [p["value"] for p in node["cpu"]] == [0.2, None]
    assert node["disks"][0]["state"] == "failed" and node["state"] == "failed"   # C: 余 8 GiB < 10 GiB
    assert {p["label"]: p["state"] for p in procs} == {"QMT 客户端": "failed", "Redis": "ok"}
    assert "windows_metrics" not in missing and "windows_io" in missing
    stale, stale_procs, stale_missing = snap.windows_host(samples, NOW + timedelta(minutes=30))
    assert stale["state"] == "unknown" and stale_procs == [] and "已过期" in stale_missing["windows_metrics"]
    empty, _, empty_missing = snap.windows_host([], NOW)
    assert empty["cpu"] == [] and "未升级" in empty_missing["windows_metrics"]


def test_call_links_from_service_runs_and_alert_ledger(tmp_path):
    from qsys.ops.alert_events import AlertEventLog
    from qsys.ops.alerts import AlertEvent, Severity
    runs = tmp_path / "runs" / "2026" / "11" / "22"
    runs.mkdir(parents=True)
    (runs / "a.json").write_text(json.dumps({"run_id": "a", "service": "daily-archive", "status": "failed",
        "started_at": "2026-11-22T15:40:00+08:00", "finished_at": "2026-11-22T15:58:00+08:00"}))
    (runs / "b.json").write_text(json.dumps({"run_id": "b", "service": "tushare-sync", "status": "succeeded",
        "started_at": "2026-11-21T17:00:00+08:00", "finished_at": "2026-11-21T17:05:00+08:00"}))
    gw = snap._run_link(tmp_path / "runs", "daily-archive", "g", "d", "n", NOW)
    assert gw["state"] == "failed" and gw["latency_ms"] == [] and "failed" in gw["last_error"]
    ts = snap._run_link(tmp_path / "runs", "tushare-sync", "t", "d", "n", NOW)
    assert ts["state"] == "ok" and ts["last_ok_at"] is not None
    assert snap._run_link(None, "x", "x", "d", "n", NOW)["state"] == "unknown"

    log = AlertEventLog(tmp_path / "alerts")
    for failed in ((), ("WebhookAlertSink",)):
        log.append(AlertEvent(event_id=f"e{len(failed)}", key="k", source="s", subject="", severity=Severity.WARNING,
                              state="firing", title="t", detail="", occurred_at=NOW - timedelta(minutes=5),
                              delivered=1, failed=failed))
    wx = snap.notify_link(tmp_path / "alerts", NOW)
    assert wx["state"] == "warning" and "失败 1 次" in wx["last_error"] and wx["events"]
    assert snap.notify_link(tmp_path / "empty", NOW)["state"] == "unknown"


def test_security_result_read_with_staleness(tmp_path):
    path = tmp_path / "security.json"
    checks = [{"id": "sshd", "label": "sshd 生效配置", "state": "ok", "mismatches": [],
               "failed_logins_24h": None, "rejected_unauthenticated_24h": None}]
    path.write_text(json.dumps({"captured_at": NOW.isoformat(), "checks": checks}))
    assert snap.security_rows(path, NOW) == (checks, {})
    rows, missing = snap.security_rows(path, NOW + timedelta(hours=4))
    assert rows == [] and "过期" in missing["security"]
    assert "尚未生成" in snap.security_rows(tmp_path / "none.json", NOW)[1]["security"]


def test_releases_include_failures_steps_attestation_and_prune_count(tmp_path):
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    root = tmp_path / "web" / "releases"
    for s in (a, b, c):
        (root / s).mkdir(parents=True)
        (root / s / "release.json").write_text(json.dumps({"source_sha": s}))
    (tmp_path / "web" / "current").symlink_to(root / b)
    whitelist = tmp_path / "w.json"
    whitelist.write_text(json.dumps({"schema_version": 1, "components": {
        "web": {"current": str(tmp_path / "web" / "current"), "release_root": str(root)}}}))
    import hashlib
    digest = hashlib.sha256(whitelist.read_bytes()).hexdigest()
    att = {"workflow_run_id": "1", "deployment_id": "2", "main_sha": c, "whitelist_sha256": digest,
           "deployment_state": "success", "attested_at": "2026-11-22T07:00:00+00:00"}
    summary = tmp_path / "s.json"
    summary.write_text(json.dumps({"schema_version": 1, "components": {"web": {
        "latest_success": {"run_id": "r2", "completed_at": "2026-11-22T06:00:00+00:00", "source_sha": b,
                           "pr_number": 7, "rollback_sha": a, "checks": [{"name": "test-tree-evidence", "status": "passed"}],
                           "attestation": att},
        "recent_releases": [
            {"run_id": "r2", "status": "success", "completed_at": "2026-11-22T06:00:00+00:00", "source_sha": b,
             "checks": [], "attestation": att},
            {"run_id": "r1", "status": "rolled_back", "completed_at": "2026-11-21T06:00:00+00:00", "source_sha": c,
             "checks": [{"name": "restart-window", "status": "failed"}], "attestation": None}]}}}))
    view = ReleasesView.model_validate(snap.build_releases(NOW, whitelist=whitelist, summary=summary))
    web = view.components[0]
    assert web.three_way_consistent is True and web.deployment_id == "2" and web.pr_number == 7
    assert [s.id for s in web.steps] == ["test-tree-evidence", "switch", "three-way"]
    assert view.main_sha == c and view.whitelist_consistent is True and view.consistent_components == 1
    assert view.pending_prune == 1                                   # c 既不是 current 也不是回退目标
    failed = next(e for e in view.events if e.run_id == "r1")
    assert failed.state == "failed" and failed.current is False and failed.steps[0].state == "failed"
    assert "main_sha" not in view.missing and "three_way" not in view.missing


def test_production_nodes_extra_disk_unavailable_during_data_warning(tmp_path, monkeypatch):
    from qsys.ops import storage

    def unavailable():
        raise PermissionError("研究盘不可读")

    monkeypatch.setattr(storage, "extra_disk_status", unavailable)
    write = proc_fixture(tmp_path / "proc")
    payload = snap.build_nodes(NOW, proc=tmp_path / "proc", health=None, previous=None,
                               statvfs=statvfs(15), show=show, sleep=lambda _: write(1), include_extra=True)
    view = NodesView.model_validate(payload)
    linux = view.nodes[0]
    assert [d.id for d in linux.disks] == ["system", "data", "extra"]
    assert linux.state == "unknown" and linux.disks[-1].free_bytes is None
    assert "disk_extra" in view.missing
