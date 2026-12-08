from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qsys.live import core_cli
from qsys.live.config import AlertConfig, DeployConfig, SafetyConfig
from qsys.live.kill_switch import KillSwitch
from qsys.live.transport import MemoryTransport
from qsys.live.validation_transport import ValidationTransport

PREFIX = "component-validation:issue497"


class Stop(BaseException):
    pass


def isolated_args(root):
    return ["--validation-namespace", PREFIX, "--validation-root", str(root),
            "--workspace", str(root / "workspace"), "--state", str(root / "isolated/state.sqlite3"),
            "--lock", str(root / "isolated/core.lock"), "--kill-switch", str(root / "isolated/KILL"),
            "--journal-warehouse", str(root / "journal"), "--alert-ledger", str(root / "alerts")]


@pytest.mark.parametrize("mode,enabled", [
    ("disabled", False), ("disabled", True), ("shadow", False),
    ("shadow", True), ("live", False),
])
def test_live_posture_guard_precedes_transport_and_state(monkeypatch, mode, enabled):
    config = DeployConfig(safety=SafetyConfig(mode=mode, orders_enabled=enabled))
    monkeypatch.setattr(core_cli, "load_deploy_config", lambda _: config)
    forbidden = Mock(side_effect=AssertionError("guard too late"))
    monkeypatch.setattr(core_cli.RedisTransport, "from_config", forbidden)
    monkeypatch.setattr(core_cli, "LiveStore", forbidden)
    with pytest.raises(RuntimeError, match="实盘核心只在"):
        core_cli.main(["--validation-namespace", PREFIX])
    forbidden.assert_not_called()


def setup_entry(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = DeployConfig(safety=SafetyConfig(mode="live", orders_enabled=True))
    raw = MemoryTransport()
    monkeypatch.setattr(core_cli, "load_deploy_config", lambda _: config)
    monkeypatch.setattr(core_cli.RedisTransport, "from_config", lambda _: raw)
    monkeypatch.setattr(core_cli, "load_trading_calendar", lambda _: object())
    monkeypatch.setattr(core_cli, "resolve_strategy", lambda *a: SimpleNamespace(
        path=tmp_path / "strategy.py", params={"fixed": 7}, paper_account_id="",
    ))
    monkeypatch.setattr(core_cli.time, "sleep", lambda _: None)
    return raw


@pytest.mark.parametrize("isolated", [False, True])
def test_default_protocol_and_explicit_isolated_paths(monkeypatch, tmp_path, isolated):
    raw = setup_entry(monkeypatch, tmp_path)
    seen = []
    ledger_calls = []
    monkeypatch.setattr(core_cli, "ledger", lambda root: ledger_calls.append(root))

    def runtime(*args, **kwargs):
        assert args[6]._reader_anchor is not None
        assert not args[6]._reader_anchor.in_transaction
        seen.append((args, kwargs))
        return SimpleNamespace(heartbeats=nullcontext(), tick=lambda: (_ for _ in ()).throw(Stop()))

    monkeypatch.setattr(core_cli, "LiveRuntime", runtime)
    argv = isolated_args(tmp_path) if isolated else []
    with pytest.raises(Stop):
        core_cli.main(argv)
    args, options = seen[0]
    assert args[6]._reader_anchor is None  # Stop异常退出也必须关闭生产者锚点。
    assert options["shadow"] is False and options["params"] == {"fixed": 7}
    if isolated:
        assert isinstance(args[4], ValidationTransport)
        assert args[4].inner is raw and args[4].namespace == PREFIX
        assert args[6].path == tmp_path / "isolated/state.sqlite3"
        assert options["local_kill_path"] == tmp_path / "isolated/KILL"
        assert options["journal_warehouse"] == tmp_path / "journal"
        assert ledger_calls == [str(tmp_path / "alerts")]
        args[4].append("cmd:orders", {"payload": "test only"})
        raw.ensure_group("cmd:orders", "outside", "0")
        assert raw.read_group("cmd:orders", "outside", "outside") == []
    else:
        assert args[4] is raw
        assert args[6].path == Path("var/live-state.sqlite3")
        assert options["local_kill_path"] == Path("var/KILL")
        assert options["journal_warehouse"] is None and ledger_calls == [None]


def test_three_error_fuse_keeps_isolated_kill_and_existing_cancel_behavior(monkeypatch, tmp_path):
    raw = setup_entry(monkeypatch, tmp_path)
    raw.set_key("control:kill", "production untouched")
    cancel = Mock()
    critical = Mock()
    local = tmp_path / "isolated/KILL"

    def runtime(*args, **kwargs):
        calls = 0

        def tick():
            nonlocal calls
            calls += 1
            if calls == 4:
                raise Stop()
            raise RuntimeError("isolated failure")

        return SimpleNamespace(
            heartbeats=nullcontext(), tick=tick,
            kill_switch=KillSwitch(args[4], key="control:kill", local_path=kwargs["local_kill_path"]),
            broker=SimpleNamespace(cancel_all=cancel), alerts=SimpleNamespace(emit=critical),
        )

    monkeypatch.setattr(core_cli, "LiveRuntime", runtime)
    with pytest.raises(Stop):
        core_cli.main(isolated_args(tmp_path))
    cancel.assert_called_once()
    critical.assert_called_once()
    assert local.is_file()
    assert raw.get_key("control:kill") == "production untouched"
    assert "three consecutive" in raw.get_key(PREFIX + ":control:kill")
    assert not (tmp_path / "var/KILL").exists()


def _fuse_runtime(cancel, critical, *, ticks):
    """tick 前 3 次失败触发熔断，之后按 ticks 给出的结果继续；用尽后抛 Stop。"""
    plan = ["fail"] * 3 + list(ticks)

    def runtime(*args, **kwargs):
        def tick():
            if not plan:
                raise Stop()
            if plan.pop(0) == "fail":
                raise RuntimeError("Timeout reading from socket")

        return SimpleNamespace(
            heartbeats=nullcontext(), tick=tick,
            kill_switch=KillSwitch(args[4], key="control:kill", local_path=kwargs["local_kill_path"]),
            broker=SimpleNamespace(cancel_all=cancel), alerts=SimpleNamespace(emit=critical),
        )

    return runtime


def test_fuse_survives_cancel_all_redis_timeout_and_retries_cancel(monkeypatch, tmp_path):
    """#535：熔断撤单再遇 Redis 超时不能让进程退出，本地 KILL 保持并稍后重试撤单。"""
    setup_entry(monkeypatch, tmp_path)
    clock = iter(range(0, 10_000, 20))
    monkeypatch.setattr(core_cli.time, "monotonic", lambda: next(clock))
    cancel = Mock(side_effect=[TimeoutError("Timeout reading from socket"),
                               TimeoutError("Timeout reading from socket"), None])
    critical = Mock()
    monkeypatch.setattr(core_cli, "LiveRuntime", _fuse_runtime(cancel, critical, ticks=["fail"] * 6))
    with pytest.raises(Stop):
        core_cli.main(isolated_args(tmp_path))
    assert cancel.call_count == 3
    assert (tmp_path / "isolated/KILL").is_file()
    keys = [c.args[0] for c in critical.call_args_list]
    assert keys[0] == "live.core.fuse"
    assert "撤单未确认" in critical.call_args_list[0].kwargs["detail"]
    assert keys[-1] == "live.fuse.cancel_resent"


def test_fuse_cancel_success_is_not_repeated(monkeypatch, tmp_path):
    setup_entry(monkeypatch, tmp_path)
    cancel = Mock()
    critical = Mock()
    monkeypatch.setattr(core_cli, "LiveRuntime", _fuse_runtime(cancel, critical, ticks=["fail"] * 5))
    with pytest.raises(Stop):
        core_cli.main(isolated_args(tmp_path))
    cancel.assert_called_once()
    critical.assert_called_once()


def test_fuse_alert_failure_does_not_exit(monkeypatch, tmp_path):
    setup_entry(monkeypatch, tmp_path)
    cancel = Mock()
    critical = Mock(side_effect=OSError("ledger disk full"))
    monkeypatch.setattr(core_cli, "LiveRuntime", _fuse_runtime(cancel, critical, ticks=["ok"]))
    with pytest.raises(Stop):
        core_cli.main(isolated_args(tmp_path))
    cancel.assert_called_once()
    assert (tmp_path / "isolated/KILL").is_file()


def test_live_core_dropin_caps_restart_storm():
    """#535：失败后最多 3 次启动尝试，之后保持 failed 等人工处理，不无限重启。"""
    import json
    spec = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    lines = spec["components"]["live-core"]["dropin_lines"]
    assert lines[:3] == ["[Unit]", "StartLimitIntervalSec=900", "StartLimitBurst=3"]
    assert lines[3] == "[Service]"


@pytest.mark.parametrize("kind", ["missing-root", "filesystem-root", "outside-journal", "symlink-escape", "live-notification", "ops-notification"])
def test_isolation_rejects_unsafe_paths_and_notifications_before_transport(monkeypatch, tmp_path, kind):
    argv = isolated_args(tmp_path)
    alerts = AlertConfig()
    if kind == "missing-root":
        offset = argv.index("--validation-root")
        del argv[offset:offset + 2]
    elif kind == "filesystem-root":
        argv[argv.index("--validation-root") + 1] = "/"
    elif kind == "outside-journal":
        argv[argv.index("--journal-warehouse") + 1] = str(tmp_path.parent / "production")
    elif kind == "symlink-escape":
        (tmp_path / "journal").symlink_to(tmp_path.parent)
    elif kind == "live-notification":
        alerts = AlertConfig(webhook_url="https://example.invalid/hook")
    else:
        alerts = AlertConfig(ops_webhook_url="https://example.invalid/hook")
    config = DeployConfig(safety=SafetyConfig(mode="live", orders_enabled=True), alerts=alerts)
    monkeypatch.setattr(core_cli, "load_deploy_config", lambda _: config)
    forbidden = Mock(side_effect=AssertionError("isolation guard too late"))
    monkeypatch.setattr(core_cli.RedisTransport, "from_config", forbidden)
    monkeypatch.setattr(core_cli, "LiveStore", forbidden)
    with pytest.raises(SystemExit) as exc:
        core_cli.main(argv)
    assert exc.value.code == 2
    forbidden.assert_not_called()


def test_held_instance_lock_prevents_all_runtime_initialization(monkeypatch, tmp_path):
    from qsys.agent.locking import AlreadyRunning, single_instance

    lock = tmp_path / "live-core.lock"
    config = DeployConfig(safety=SafetyConfig(mode="live", orders_enabled=True))
    monkeypatch.setattr(core_cli, "load_deploy_config", lambda _: config)
    forbidden = Mock(side_effect=AssertionError("duplicate instance initialized before locking"))
    monkeypatch.setattr(core_cli.RedisTransport, "from_config", forbidden)
    for name in ("resolve_strategy", "LiveStore", "LiveRuntime"):
        monkeypatch.setattr(core_cli, name, forbidden)
    with single_instance(lock):
        with pytest.raises(AlreadyRunning):
            core_cli.main(["--lock", str(lock)])
    forbidden.assert_not_called()


# ---- #746 分级熔断 ----



def _scripted_runtime(plan, clock, cancel, emit, seen):
    """plan：[(秒, 异常或 None), ...]；用尽后抛 Stop。"""
    from datetime import datetime, timedelta

    start = datetime(2026, 11, 27, 11, 25, 1)

    def runtime(*args, **kwargs):
        seen.append(kwargs)

        def tick():
            if not plan:
                raise Stop()
            second, exc = plan.pop(0)
            clock["now"] = start + timedelta(seconds=second)
            if exc is not None:
                raise exc

        return SimpleNamespace(
            heartbeats=nullcontext(), tick=tick,
            kill_switch=KillSwitch(args[4], key="control:kill",
                                   local_path=kwargs["local_kill_path"]),
            broker=SimpleNamespace(cancel_all=cancel), alerts=SimpleNamespace(emit=emit),
        )

    return runtime


def _run_plan(monkeypatch, tmp_path, plan, *, graded=True):
    raw = setup_entry(monkeypatch, tmp_path)
    clock, cancel, emit, seen = {}, Mock(), Mock(), []
    monkeypatch.setattr(core_cli, "_now", lambda: clock["now"])
    monkeypatch.setattr(core_cli, "LiveRuntime",
                        _scripted_runtime(plan, clock, cancel, emit, seen))
    with pytest.raises(Stop):
        core_cli.main(isolated_args(tmp_path) + (["--graded-fuse"] if graded else []))
    return raw.get_key(PREFIX + ":control:kill"), cancel, emit, seen


def _stale():
    from qsys.live.pricing import QuoteError
    return QuoteError("STALE_QUOTE", "行情年龄 4.348s")


def _account():
    from qsys.live.runtime import AccountSnapshotError
    return AccountSnapshotError("券商账户快照已过期: 5.1s")


def test_graded_fuse_rides_out_the_11_27_sequence(monkeypatch, tmp_path):
    plan = [(0, _stale()), (2, _stale()), (3, _stale()), (5, _account()), (6, None)]
    kill, cancel, emit, seen = _run_plan(monkeypatch, tmp_path, plan)
    assert kill is None
    cancel.assert_not_called()
    assert seen[0]["graded_fuse"] is True


def test_without_graded_fuse_the_11_27_sequence_still_fuses(monkeypatch, tmp_path):
    plan = [(0, _stale()), (2, _stale()), (3, _stale()), (5, _account()), (6, None)]
    kill, cancel, emit, seen = _run_plan(monkeypatch, tmp_path, plan, graded=False)
    assert "three consecutive live-core loop failures" in kill
    cancel.assert_called_once()
    assert seen[0]["graded_fuse"] is False


def test_graded_fuse_engages_when_quotes_stay_stale_for_the_window(monkeypatch, tmp_path):
    plan = [(second, _stale()) for second in range(0, 61, 1)]
    kill, cancel, emit, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert "live-core fuse[quote]" in kill
    cancel.assert_called_once()
    # 落闸前持续 10s 已先发出降级告警（#745）
    assert [c.args[0] for c in emit.call_args_list] == ["live.core.degraded", "live.core.fuse"]


def test_graded_fuse_engages_when_the_account_stays_unconfirmed(monkeypatch, tmp_path):
    plan = [(second, _account()) for second in range(0, 16)]
    kill, cancel, _, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert "live-core fuse[account]" in kill
    cancel.assert_called_once()


def test_graded_fuse_keeps_three_strikes_for_unclassified_failures(monkeypatch, tmp_path):
    bug = AttributeError("'AlertBus' object has no attribute 'info'")
    plan = [(0, bug), (1, bug), (2, bug)]
    kill, cancel, emit, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert "three consecutive live-core loop failures" in kill
    cancel.assert_called_once()


# ---- #745 降级告警：持续 10s 才发，恢复时 resolved ----

def _emits(emit):
    return [(c.args[0], c.kwargs.get("state"), c.kwargs.get("severity"), c.kwargs.get("subject"))
            for c in emit.call_args_list]


def test_short_degradation_only_logs(monkeypatch, tmp_path):
    plan = [(0, _stale()), (2, _stale()), (3, _stale()), (5, _account()), (6, None)]
    _, _, emit, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert emit.call_args_list == []


def test_lasting_quote_degradation_fires_then_resolves(monkeypatch, tmp_path):
    from qsys.ops.alert_events import Severity

    plan = [(s, _stale()) for s in range(0, 13)] + [(13, None)]
    kill, cancel, emit, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert kill is None
    cancel.assert_not_called()
    assert _emits(emit) == [
        ("live.core.degraded", "firing", Severity.WARNING, "quote"),
        ("live.core.degraded", "resolved", Severity.INFO, "quote"),
    ]
    assert "STALE_QUOTE" in emit.call_args_list[0].kwargs["detail"]


def test_account_degradation_alert_uses_its_own_subject(monkeypatch, tmp_path):
    from qsys.live.degradation import Degradation

    monkeypatch.setattr(core_cli, "Degradation", lambda: Degradation(account_escalate=60))
    plan = [(s, _account()) for s in range(0, 12)] + [(12, None)]
    _, _, emit, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert [e[3] for e in _emits(emit)] == ["account", "account"]


def test_fuse_does_not_also_emit_a_degraded_resolution(monkeypatch, tmp_path):
    plan = [(s, _stale()) for s in range(0, 61)] + [(62, None)]
    kill, _, emit, _ = _run_plan(monkeypatch, tmp_path, plan)
    assert "live-core fuse[quote]" in kill
    keys = [e[0] for e in _emits(emit)]
    assert keys == ["live.core.degraded", "live.core.fuse"]


# ---- #747 降级事件持久化 ----

def _degradation_rows(tmp_path):
    import sqlite3
    con = sqlite3.connect(tmp_path / "isolated/state.sqlite3")
    return con.execute("SELECT failure_class, outcome, failures, held_s, reason "
                       "FROM live_degradation_events ORDER BY id").fetchall()


def test_each_streak_is_recorded_once(monkeypatch, tmp_path):
    plan = ([(0, _stale()), (2, _stale()), (3, _stale()), (5, _account()), (6, None)]
            + [(100 + s, _stale()) for s in range(0, 61)])
    _run_plan(monkeypatch, tmp_path, plan)
    rows = _degradation_rows(tmp_path)
    assert rows[0][:4] == ("account", "recovered", 4, 6.0)
    assert rows[1][:2] == ("quote", "fused") and rows[1][4].startswith("live-core fuse[quote]")
    assert len(rows) == 2


def test_a_store_failure_never_breaks_the_loop(monkeypatch, tmp_path):
    from qsys.live.store import LiveStore

    monkeypatch.setattr(LiveStore, "record_degradation",
                        lambda self, **kw: (_ for _ in ()).throw(RuntimeError("disk full")))
    kill, cancel, _, _ = _run_plan(monkeypatch, tmp_path, [(0, _stale()), (1, None)])
    assert kill is None


def test_without_graded_fuse_nothing_is_recorded(monkeypatch, tmp_path):
    _run_plan(monkeypatch, tmp_path, [(0, _stale()), (1, None)], graded=False)
    assert _degradation_rows(tmp_path) == []


def test_degraded_alert_formats_subject_through_real_alert_bus(monkeypatch, tmp_path):
    """使用真实 AlertBus 验证 live.core.degraded 模板不再触发 alert.build_failed（#747）。"""
    from datetime import timedelta
    from types import SimpleNamespace
    from qsys.live.degradation import Degradation
    from qsys.ops.alert_events import Severity
    from qsys.ops.alerts import AlertBus

    delivered = []

    class MemorySink:
        def send(self, event):
            delivered.append(event)

    bus = AlertBus(source="live-core", sinks=[MemorySink()])
    runtime = SimpleNamespace(alerts=bus)
    deg = Degradation()
    t0 = core_cli._now()
    deg.record_failure(_stale(), t0)
    sent = core_cli._degraded_alert(runtime, deg, _stale(), t0 + timedelta(seconds=12), None)
    assert sent == "quote"
    core_cli._alert(
        runtime,
        "live.core.degraded",
        "已恢复正常 tick，未落闸",
        subject=sent,
        params={"subject": sent},
        state="resolved",
        severity=Severity.INFO,
    )

    assert len(delivered) == 2
    firing, resolved = delivered
    assert firing.key == "live.core.degraded"
    assert firing.title == "实盘降级：quote"
    assert firing.severity == Severity.WARNING
    assert firing.state == "firing"
    assert resolved.key == "live.core.degraded"
    assert resolved.title == "实盘降级：quote"
    assert resolved.severity == Severity.INFO
    assert resolved.state == "resolved"
