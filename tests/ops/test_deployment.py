from __future__ import annotations

import argparse
import base64
import io
import json
import importlib.util
import os
import shutil
import stat
import subprocess
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from qsys.ops.deployment import (
    ContractError,
    DeploymentManifest,
    config_fingerprints,
    require_full_sha,
    validate_config,
    validate_record,
)

MANIFEST = Path("deploy/deployment.toml")


def _contract_module():
    path = Path("scripts/deployment_contract.py")
    spec = importlib.util.spec_from_file_location("qsys_deployment_contract", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _entrypoint_module():
    path = Path("deploy/linux/qsys-deploy-entrypoint.py")
    spec = importlib.util.spec_from_file_location("qsys_deploy_entrypoint", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _dispatcher_module():
    path = Path("deploy/linux/qsys-deploy-ssh.py")
    spec = importlib.util.spec_from_file_location("qsys_deploy_ssh", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _key_installer_module():
    path = Path("deploy/linux/install-test-deploy-key.py")
    spec = importlib.util.spec_from_file_location("qsys_install_test_key", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _production_entrypoint_module():
    path = Path("deploy/linux/qsys-production-deploy-entrypoint.py")
    spec = importlib.util.spec_from_file_location("qsys_production_entrypoint", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _production_dispatcher_module():
    path = Path("deploy/linux/qsys-production-deploy-ssh.py")
    spec = importlib.util.spec_from_file_location("qsys_production_ssh", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _emergency_authorization(entrypoint, tmp_path, monkeypatch):
    from types import SimpleNamespace

    path = tmp_path / "emergency.json"
    monkeypatch.setattr(entrypoint, "EMERGENCY_RESTART_AUTHORIZATION", path)
    original = entrypoint.os.fstat

    def trusted_file(fd):
        info = original(fd)
        return SimpleNamespace(st_uid=0, st_mode=info.st_mode, st_size=info.st_size)

    monkeypatch.setattr(entrypoint.os, "fstat", trusted_file)
    now = datetime.now(UTC)
    value = {
        "schema_version": 1, "confirmation": "ALLOW_EMERGENCY_RESTART",
        "target_sha": "a" * 40, "run_id": "incident-linux", "actor": "maintainer",
        "repository": "owner/repo", "authorized_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=30)).isoformat(),
        "reason": "维护者明确授权本次紧急修复在交易时段发布",
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    args = argparse.Namespace(
        sha=value["target_sha"], run_id=value["run_id"], actor=value["actor"],
        repository=value["repository"], failure_point="none", drill_confirmation="",
        dry_run=False, components=["linux-resident"], pr_number=1,
    )
    return path, value, args


@pytest.mark.parametrize("field,bad", [
    ("schema_version", 2), ("confirmation", "yes"), ("target_sha", "b" * 40),
    ("run_id", "other-release"), ("actor", "other-maintainer"),
    ("repository", "other/repo"), ("reason", ""),
    ("expires_at", "2020-01-01T00:00:00+00:00"),
    ("expires_at", "2099-01-01T00:00:00+00:00"),
    ("authorized_at", "2099-01-01T00:00:00+00:00"),
    ("authorized_at", "2020-01-01T00:00:00"),
])
def test_emergency_release_rejects_unbound_or_expired_authorization(monkeypatch, tmp_path, field, bad):
    entrypoint = _production_entrypoint_module()
    path, value, args = _emergency_authorization(entrypoint, tmp_path, monkeypatch)
    value[field] = bad
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ValueError):
        entrypoint._emergency_restart_authorization(args)


@pytest.mark.parametrize("unsafe", ["owner", "writable", "symlink", "drill"])
def test_emergency_release_rejects_unsafe_approval_file(monkeypatch, tmp_path, unsafe):
    from types import SimpleNamespace

    entrypoint = _production_entrypoint_module()
    path, value, args = _emergency_authorization(entrypoint, tmp_path, monkeypatch)
    if unsafe == "owner":
        monkeypatch.setattr(entrypoint.os, "fstat", lambda fd: SimpleNamespace(
            st_uid=1000, st_mode=0o100644, st_size=500,
        ))
    elif unsafe == "writable":
        path.chmod(0o666)
    elif unsafe == "symlink":
        link = tmp_path / "link"
        link.symlink_to(path)
        monkeypatch.setattr(entrypoint, "EMERGENCY_RESTART_AUTHORIZATION", link)
    else:
        args.failure_point = "linux-health"
    with pytest.raises((ValueError, OSError)):
        entrypoint._emergency_restart_authorization(args)


@pytest.mark.parametrize("approved", [False, True])
def test_emergency_release_preserves_gate_and_validates_real_record(monkeypatch, tmp_path, approved):
    entrypoint = _production_entrypoint_module()
    path, approval, args = _emergency_authorization(entrypoint, tmp_path, monkeypatch)
    if not approved:
        path.unlink()
    commands, records = [], []
    monkeypatch.setattr(entrypoint, "_branch", lambda repo: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda repo: False)
    monkeypatch.setattr(entrypoint, "_head", lambda repo: args.sha)
    monkeypatch.setattr(entrypoint, "_fetch_and_validate_target", lambda *a: "b" * 40)
    monkeypatch.setattr(entrypoint, "_successful_test_run", lambda *a: "test-1")
    monkeypatch.setattr(entrypoint, "_plan", lambda *a: {
        "components": ["linux-resident"], "unknown_paths": [], "changed_paths": [],
        "linux_units": ["qsys-live-core.service"], "health_checks": [],
    })
    monkeypatch.setattr(entrypoint, "_active", lambda *a: True)
    monkeypatch.setattr(entrypoint, "_restart_window", lambda *a: {
        "checked_at": datetime.now(UTC).isoformat(), "trading_day": True,
        "restart_allowed": False,
    })
    monkeypatch.setattr(entrypoint, "_resources", lambda *a: {
        "ok": True, "disk_free_bytes": 10 ** 10, "memory_available_bytes": 10 ** 9,
    })
    monkeypatch.setattr(entrypoint, "_rollback_ready", lambda *a: True)
    monkeypatch.setattr(entrypoint, "_fingerprints", lambda *a: {})
    monkeypatch.setattr(entrypoint, "_wait_healthy", lambda *a: True)
    monkeypatch.setattr(entrypoint, "_run", lambda cmd, **kw:
        commands.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))

    def write_record(config, run_id, record):
        validate_record(record)
        records.append(record)
        return tmp_path / "record.json"

    monkeypatch.setattr(entrypoint, "_write_record", write_record)
    config = {"production_repo": str(tmp_path), "production_record_root": str(tmp_path / "records")}
    if not approved:
        with pytest.raises(ValueError, match="prohibited during the trading window"):
            entrypoint.deploy(args, config)
        assert commands == records == []
    else:
        assert entrypoint.deploy(args, config) == 0
        assert records[0]["status"] == "success"
        check = next(c for c in records[0]["checks"] if c["name"] == "restart-window")
        assert "restart_allowed=false" in check["detail"]
        assert approval["reason"] in check["detail"]
        assert ["sudo", "-n", "systemctl", "restart", "qsys-live-core.service"] in commands
        (tmp_path / "records" / args.run_id).mkdir(parents=True)
        before_commands = list(commands)
        with pytest.raises(ValueError, match="run-id already exists"):
            entrypoint.deploy(args, config)
        assert commands == before_commands


def _production_key_installer_module():
    path = Path("deploy/linux/install-production-deploy-key.py")
    spec = importlib.util.spec_from_file_location("qsys_install_production_key", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _test_config(path: Path, *, password: str = "test-secret") -> Path:
    streams = (
        "orders", "control", "fills", "rejects", "order_status", "dispatch_status", "account",
        "heartbeat", "quote_requests", "quote_snapshots", "quote_latest",
        "market_snapshot", "market_schedule", "price_limits",
    )
    stream_lines = "\n".join(f'{name} = "test:{name}"' for name in streams)
    path.write_text(
        f'''schema_version = 1

[redis]
host = "127.0.0.1"
db = 9
password = "{password}"

[streams]
{stream_lines}

[safety]
mode = "disabled"
orders_enabled = false
protected_account_ids = []
local_kill_path = "/data/qsys-test/var/AGENT_KILL"

[strategy]
workbench = "/data/qsys-test/var/workbench.sqlite3"
''',
        encoding="utf-8",
    )
    return path


def _production_config(path: Path) -> Path:
    path.write_text(
        '''schema_version = 1

[redis]
host = "127.0.0.1"
db = 0
password = "prod-secret"

[safety]
mode = "shadow"
orders_enabled = false
local_kill_path = "/data/qsys/var-prod/SHADOW_KILL"

[strategy]
workbench = "/data/qsys/var-prod/workbench.sqlite3"
''',
        encoding="utf-8",
    )
    return path


def _record() -> dict:
    sha = "a" * 40
    return {
        "schema_version": 1,
        "run_id": "github-123-1",
        "environment": "test",
        "status": "success",
        "actor": "maintainer",
        "started_at": "2026-10-07T10:00:00+08:00",
        "completed_at": "2026-10-07T10:01:00+08:00",
        "repository": "wanlinruo/quant-trade",
        "pr_number": 151,
        "source_sha": sha,
        "source_tree": "b" * 40,
        "components": ["linux-web"],
        "before": {"linux": "c" * 40},
        "after": {"linux": sha},
        "config_fingerprints": {"linux": "d" * 64},
        "checks": [{"name": "healthz", "status": "passed", "detail": "HTTP 200"}],
        "rollback_targets": {"linux": "c" * 40},
        "migration_summary": "none",
    }


def test_manifest_covers_resident_services_and_windows_tasks() -> None:
    manifest = DeploymentManifest.load(MANIFEST)
    units = {unit for component in manifest.components for unit in component.linux_units}
    tasks = {task for component in manifest.components for task in component.windows_tasks}

    assert {
        "qsys-monitor.service", "qsys-paper.service", "qsys-shadow-core.service",
        "qsys-health-observer.service", "qsys-live-core.service",
    } <= units
    assert {"qsys-agent-shadow", "qsys-market-gateway", "qsys-watchdog"} <= tasks


def test_research_runner_unit_enforces_identity_resources_and_denials() -> None:
    entrypoint = _production_entrypoint_module()
    unit = Path("deploy/systemd/qsys-research-runner.service").read_text(
        encoding="utf-8",
    )
    installer = Path("scripts/install_research_runner_isolation.sh").read_text(
        encoding="utf-8",
    )

    assert "User=qsys-research" in unit
    assert "Group=qsys-research" in unit
    assert "ConditionPathExists=/etc/qsys/research-runner.activation-approved" in unit
    assert "ExecStart=/usr/bin/env /opt/qsys-research/current/venv/bin/qsys-research-runner" in unit
    assert "MemoryHigh=3G" in unit
    assert "MemoryMax=4G" in unit and "--memory-max-mb 4096" in unit
    assert "MemorySwapMax=0" in unit
    assert "CPUQuota=100%" in unit and "--cpu-quota-percent 100" in unit
    assert "CPUWeight=10" in unit
    assert "IOWeight=10" in unit and "--io-weight 10" in unit
    assert "OOMScoreAdjust=750" in unit
    assert "ManagedOOMMemoryPressure=kill" in unit
    assert "BindReadOnlyPaths=/data/qsys/warehouse-snapshot-store:" in unit
    assert "ReadWritePaths=/data/qsys/research-jobs" in unit
    assert "InaccessiblePaths=-/data/qsys/warehouse" in unit
    assert "InaccessiblePaths=" in unit and "/data/qsys/var-prod" in unit
    assert "PrivateNetwork=true" in unit
    assert "IPAddressDeny=any" in unit
    assert "CapabilityBoundingSet=" in unit
    assert "useradd --system --gid qsys-research" in installer
    assert '"$job_store/inbox" "$job_store/control"' in installer
    assert '"$job_store/jobs" "$job_store/rejected"' in installer
    assert 'find "$release_root" -xdev ! -type l -perm /022' in installer
    assert "enable --now qsys-research-runner.service" not in installer
    assert "staged inactive isolated Research Runner release" in installer
    assert "qsys-research-runner.service" not in entrypoint.SYSTEMD_ENABLE_ON_INSTALL
    assert "qsys-research-runner-test.service" in entrypoint.SYSTEMD_EXCLUDED


def test_test_research_runner_is_staged_inactive_with_test_only_paths() -> None:
    unit = Path("deploy/systemd/qsys-research-runner-test.service").read_text(
        encoding="utf-8",
    )
    installer = Path("scripts/install_test_research_runner_isolation.sh").read_text(
        encoding="utf-8",
    )

    assert "User=qsys-research-test" in unit
    assert "MemoryHigh=480M" in unit
    assert "MemoryMax=512M" in unit and "MemorySwapMax=0" in unit
    assert "CPUQuota=25%" in unit
    assert "--allow-test-drills" in unit
    assert "BindReadOnlyPaths=/data/qsys-test/warehouse-snapshot-store:" in unit
    assert "ReadWritePaths=/data/qsys-test/research-jobs" in unit
    assert "/data/qsys/warehouse-snapshot-store" in unit
    assert "PrivateNetwork=true" in unit and "IPAddressDeny=any" in unit
    assert "[Install]" not in unit
    assert "qsys-research-test" in installer
    assert "systemctl enable" not in installer
    assert "systemctl start" not in installer
    assert "systemctl is-enabled qsys-research-runner-test.service" in installer
    assert "-m 0751 /data/qsys-test/research-jobs" in installer


def test_catalog_verifier_uses_an_independent_immutable_release() -> None:
    wrapper = Path("scripts/install_catalog_verify_release.sh").read_text(
        encoding="utf-8",
    )
    installer = Path("scripts/install_component_release.py").read_text(encoding="utf-8")
    specs = Path("deploy/component-releases.json").read_text(encoding="utf-8")

    assert "install_component_release.py" in wrapper
    assert "--component catalog-verify" in wrapper
    assert "/opt/qsys-data/catalog-verify/current/venv/bin/qsys-catalog-verify" in specs
    assert "/opt/qsys-data/releases/catalog-verify" in specs
    assert "QSYS_CATALOG_SOURCE_ROOT=/opt/qsys-data/catalog-verify/current/source" in specs
    assert "QSYS_CATALOG_FROZEN_BASELINE=/data/qsys/catalog-verify-state/frozen_baseline.json" in specs
    assert "QSYS_CATALOG_LEGACY_BASELINE" in specs
    assert "refusing to initialize component state without seed" in installer
    assert "zz-isolated-release.conf" in specs
    assert "refusing to switch component while its unit is active" in installer
    assert "_writable_by_group_or_other" in installer
    assert "_restore(current, previous, dropin, previous_dropin)" in installer
    assert "systemctl restart qsys-live-core.service" not in installer
    assert "git reset" not in installer

    plan = DeploymentManifest.load(MANIFEST).plan([
        "scripts/build_component_release.py",
        "scripts/component_release_config.py",
        "scripts/install_component_release.py",
        "scripts/install_catalog_verify_release.sh",
        "deploy/component-releases.json",
    ], environment="production")
    assert plan.components == ()
    assert plan.unknown_paths == ()

    entrypoint = Path(
        "deploy/linux/qsys-production-deploy-entrypoint.py"
    ).read_text(encoding="utf-8")
    assert 'installer_environment[str(seed["source_environment"])]' in entrypoint
    assert 'repo / str(seed["source"])' in entrypoint
    assert "env=installer_environment" in entrypoint


def test_service_checks_component_has_an_isolated_release_and_state_boundary() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    service = specs["components"]["service-checks"]

    assert service["entrypoint"] == {
        "command": "qsys-service-checks",
        "target": "qsys.ops.service_checks_cli:main",
    }
    assert service["release_root"] == "/opt/qsys/components/service-checks/releases"
    assert service["current"] == "/opt/qsys/components/service-checks/current"
    assert service["unit"] == "qsys-service-checks.service"
    assert service["state_directories"] == [
        {
            "path": "/home/ubuntu/qsys/var/service-runs/service-checks",
            "owner": "qsys-service-checks", "group": "qsys-service-checks", "mode": "0750",
        },
        {
            "path": "/home/ubuntu/qsys/var/alerts/service-checks",
            "owner": "qsys-service-checks", "group": "qsys-service-checks", "mode": "0750",
        },
    ]
    dropin = "\n".join(service["dropin_lines"])
    assert "User=qsys-service-checks" in dropin
    assert "WorkingDirectory=/" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/service-runs/service-checks" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/alerts/service-checks" in dropin
    assert "--config /etc/qsys/components/service-checks/deploy.toml" in dropin
    assert "--config /home/ubuntu/qsys/config/deploy.local.toml" not in dropin
    assert "MemoryMax=1G" in dropin and "CPUQuota=50%" in dropin
    assert "--record-root /home/ubuntu/qsys/var/service-runs/service-checks" in dropin
    assert "--alert-ledger /home/ubuntu/qsys/var/alerts/service-checks" in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin
    assert "scripts/service_checks.py" not in dropin


def test_backtest_worker_component_is_separate_from_web_and_write_bounded() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    worker = specs["components"]["backtest-worker"]

    # worker 已由独立不可变制品发布，不能同时残留一个固定入口不接受的
    # ``linux-backtest-worker`` 共享发布组件；否则共享 checkout 落后时，
    # 历史路径会让 production dry-run 在节点门禁处失败。
    legacy = DeploymentManifest.load(MANIFEST)
    assert "linux-backtest-worker" not in {item.name for item in legacy.components}

    assert worker["entrypoint"] == {
        "command": "qsys-backtest-worker",
        "target": "qsys.backtest.worker_cli:main",
    }
    assert worker["scan_roots"] == [
        "src/qsys/backtest", "src/qsys/core", "src/qsys/data",
        "src/qsys/markets", "src/qsys/strategy",
    ]
    assert worker["release_root"] == "/opt/qsys/components/backtest-worker/releases"
    assert worker["current"] == "/opt/qsys/components/backtest-worker/current"
    assert worker["unit"] == "qsys-backtest-worker.service"
    assert worker["state_directories"] == [
        {
            "path": "/home/ubuntu/qsys/var/workbench",
            "owner": "qsys-backtest-worker", "group": "qsys-workbench", "mode": "0770",
        },
        {
            "path": "/home/ubuntu/qsys/var/runs",
            "owner": "qsys-backtest-worker", "group": "qsys-workbench", "mode": "0770",
        },
    ]
    dropin = "\n".join(worker["dropin_lines"])
    assert "User=qsys-backtest-worker" in dropin
    assert "Group=qsys-workbench" in dropin
    assert dropin.count("ReadWritePaths=") == 3  # reset plus two explicit namespaces
    assert "ReadWritePaths=/data/qsys/warehouse" not in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin

    unit = Path("deploy/systemd/qsys-backtest-worker.service").read_text(encoding="utf-8")
    assert "/venv/bin/qsys-backtest-worker" in unit
    assert "--workspace /home/ubuntu/qsys/var/workbench" in unit
    assert "ReadWritePaths=/home/ubuntu/qsys/var/workbench" in unit
    assert "ReadWritePaths=/home/ubuntu/qsys/var/runs" in unit
    assert "ReadWritePaths=/data/qsys/warehouse" not in unit


def test_web_component_has_an_isolated_release_and_minimal_write_boundary() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    web = specs["components"]["web"]

    assert web["entrypoint"] == {
        "command": "qsys-web", "target": "qsys.webapp.cli:main",
    }
    assert web["scan_roots"] == ["src/qsys"]
    assert web["release_root"] == "/opt/qsys/components/web/releases"
    assert web["current"] == "/opt/qsys/components/web/current"
    assert web["unit"] == "qsys-monitor.service"
    assert web["state_directories"] == [
        {
            "path": "/home/ubuntu/qsys/var/workbench",
            "owner": "qsys-web", "group": "qsys-workbench", "mode": "0770",
        },
        {
            "path": "/home/ubuntu/qsys/var/workbench/strategies",
            "owner": "qsys-web", "group": "qsys-workbench", "mode": "0770",
        },
        {
            "path": "/home/ubuntu/qsys/var/web",
            "owner": "qsys-web", "group": "qsys-web", "mode": "0750",
        },
    ]
    dropin = "\n".join(web["dropin_lines"])
    assert "User=qsys-web" in dropin
    assert "Group=qsys-web" in web["dropin_lines"]
    assert "Group=qsys-workbench" not in web["dropin_lines"]
    assert "SupplementaryGroups=\nSupplementaryGroups=qsys-observers" in dropin
    # Workbench保留原owner/共享worker组；Web通过精确named ACL写入，
    # 不继承该共享组对回测结果的额外Unix写权限。私有配置仍由私有组读取。
    assert "WorkingDirectory=/" in dropin
    assert "QSYS_WINDOWS_SSH_KEY" not in dropin
    assert "ExecStart=/opt/qsys/components/web/current/venv/bin/qsys-web" in dropin
    assert "--strategies /home/ubuntu/qsys/var/workbench/strategies" in dropin
    assert dropin.count("ReadWritePaths=") == 3  # reset plus two explicit namespaces
    assert "ReadWritePaths=/home/ubuntu/qsys/var/web" in web["dropin_lines"]
    assert "ReadOnlyPaths=/home/ubuntu/qsys/var/alerts" in web["dropin_lines"]
    assert "ReadOnlyPaths=-/home/ubuntu/qsys/var/ops-snapshots" in web["dropin_lines"]
    assert "--alert-root /home/ubuntu/qsys/var/alerts" in dropin
    assert "--alert-acks /home/ubuntu/qsys/var/web/alert-acks.sqlite3" in dropin
    assert "--kill-review-record /home/ubuntu/qsys/var/web/live-kill-review.json" in dropin
    assert "--ops-snapshot-root /home/ubuntu/qsys/var/ops-snapshots" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys" not in web["dropin_lines"]
    assert "ReadWritePaths=/data/qsys" not in web["dropin_lines"]
    assert "/home/ubuntu/qsys/.venv" not in dropin
    assert "scripts/run_monitor.py" not in dropin


def test_web_component_reads_kpl_shadow_without_paper_write_access() -> None:
    import shlex

    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    lines = specs["components"]["web"]["dropin_lines"]

    def values(key: str) -> list[str]:
        result = []
        for line in lines:
            name, sep, value = line.partition("=")
            if sep and name.strip() == key:
                result.append(value.strip())
        return result

    assert values("ReadOnlyPaths") == [
        "/home/ubuntu/qsys/var/alerts",
        "-/home/ubuntu/qsys/var/ops-snapshots",
        "-/home/ubuntu/limit-up-arena",
        "/data/qsys/kpl-shadow",
    ]
    assert values("ReadWritePaths") == [
        "",
        "/home/ubuntu/qsys/var/workbench",
        "/home/ubuntu/qsys/var/web",
    ]
    commands = values("ExecStart")
    assert len(commands) == 2 and commands[0] == ""
    args = shlex.split(commands[1])
    # argparse 默认接受无歧义的长选项缩写，后置缩写也会覆盖已指定的目录。
    kpl_options = [
        arg for arg in args
        if arg.startswith("--") and "--kpl-shadow-root".startswith(arg.partition("=")[0])
    ]
    assert kpl_options == ["--kpl-shadow-root"]
    assert args[args.index("--kpl-shadow-root") + 1] == "/data/qsys/kpl-shadow"


def test_paper_and_shadow_components_have_independent_release_boundaries() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    paper = specs["components"]["paper"]
    shadow = specs["components"]["shadow-core"]

    assert paper["entrypoint"] == {
        "command": "qsys-paper", "target": "qsys.paper.runner_cli:main",
    }
    assert paper["release_root"] == "/opt/qsys/components/paper/releases"
    assert paper["current"] == "/opt/qsys/components/paper/current"
    assert paper["unit"] == "qsys-paper.service"
    assert paper["state_directories"] == [
        {"path": "/home/ubuntu/qsys/var/workbench",
         "owner": "qsys-web", "group": "qsys-workbench", "mode": "0770"},
        {"path": "/home/ubuntu/qsys/var/alerts/paper",
         "owner": "qsys-paper", "group": "qsys-paper", "mode": "0770"},
    ]
    paper_dropin = "\n".join(paper["dropin_lines"])
    assert "User=qsys-paper" in paper_dropin
    assert "Group=qsys-paper" in paper_dropin
    assert "SupplementaryGroups=qsys-observers" in paper_dropin
    assert "qsys-workbench" not in paper_dropin
    assert "--config /etc/qsys/components/paper/deploy.toml" in paper_dropin
    assert "--alert-ledger /home/ubuntu/qsys/var/alerts/paper" in paper_dropin
    assert "ExecStart=/opt/qsys/components/paper/current/venv/bin/qsys-paper" in paper_dropin
    # 保留重置和顺序，KPL 根只读，仅允许写入其 live 子目录。
    assert [
        line for line in paper_dropin.splitlines()
        if line.partition("=")[0].strip() in {"ReadOnlyPaths", "ReadWritePaths"}
    ] == [
        "ReadWritePaths=",
        "ReadWritePaths=/home/ubuntu/qsys/var/workbench",
        "ReadWritePaths=/home/ubuntu/qsys/var/alerts/paper",
        "ReadOnlyPaths=/etc/qsys/components/paper",
        "ReadOnlyPaths=/data/qsys/kpl-shadow",
        "ReadWritePaths=/data/qsys/kpl-shadow/live",
    ]
    assert "scripts/run_paper.py" not in paper_dropin

    assert shadow["entrypoint"] == {
        "command": "qsys-shadow-core", "target": "qsys.live.shadow_cli:main",
    }
    assert shadow["release_root"] == "/opt/qsys/components/shadow-core/releases"
    assert shadow["current"] == "/opt/qsys/components/shadow-core/current"
    assert shadow["unit"] == "qsys-shadow-core.service"
    shadow_dropin = "\n".join(shadow["dropin_lines"])
    assert "User=qsys-shadow-core" in shadow_dropin
    assert "SupplementaryGroups=qsys-observers" in shadow_dropin
    assert "qsys-workbench" not in shadow_dropin
    assert "src/qsys/agent" in shadow["scan_roots"]
    assert "--config /etc/qsys/components/shadow-core/deploy.toml" in shadow_dropin
    assert "--validation-namespace" not in shadow_dropin
    assert "InaccessiblePaths=/home/ubuntu/qsys/config" in shadow_dropin
    assert {item["mode"] for item in shadow["state_directories"]} == {"0770"}
    assert "qsys-live-preflight" in shadow_dropin
    assert "ExecStart=/opt/qsys/components/shadow-core/current/venv/bin/qsys-shadow-core" in shadow_dropin
    assert "--journal-warehouse /home/ubuntu/qsys/var/shadow-core/journal" in shadow_dropin
    assert "--kill-switch /home/ubuntu/qsys/var/shadow-core/SHADOW_KILL" in shadow_dropin
    assert shadow_dropin.count("ReadWritePaths=") == 3
    assert "ReadWritePaths=/data/qsys" not in shadow_dropin
    assert "scripts/run_shadow.py" not in shadow_dropin
    assert "/opt/qsys/.venv" not in shadow_dropin


def test_limit_up_shadow_is_retired_from_component_releases_and_web_execstart():
    import shlex

    specs = json.loads(Path("deploy/component-releases.json").read_text())
    assert "limit-up-shadow" not in specs["components"]
    web_command = next(line for line in specs["components"]["web"]["dropin_lines"]
                       if line.startswith("ExecStart=") and line != "ExecStart=")
    web_args = shlex.split(web_command.removeprefix("ExecStart="))
    assert "--limit-up-shadow-state" not in web_args
    assert "--limit-up-research-run" not in web_args
    assert "--limit-up-arena-state" in web_args


def test_storage_report_component_has_a_read_only_release_boundary() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    storage = specs["components"]["storage-report"]

    assert storage["entrypoint"] == {
        "command": "qsys-storage-report",
        "target": "qsys.ops.storage_report_cli:main",
    }
    assert storage["scan_roots"] == ["src/qsys/ops"]
    assert storage["release_root"] == "/opt/qsys/components/storage-report/releases"
    assert storage["current"] == "/opt/qsys/components/storage-report/current"
    assert storage["unit"] == "qsys-storage-report.service"
    assert storage["state_directories"] == [{
        "path": "/home/ubuntu/qsys/var/storage-history",
        "owner": "qsys-storage-report", "group": "qsys-storage-report", "mode": "0750",
    }]
    assert storage["dropin_lines"][:-1] == [
        "[Service]",
        "User=qsys-storage-report",
        "Group=qsys-storage-report",
        "WorkingDirectory=/",
        "ExecStart=",
        "ReadWritePaths=",
        "ReadWritePaths=/home/ubuntu/qsys/var/storage-history",
    ]
    command = storage["dropin_lines"][-1]
    assert command.startswith(
        "ExecStart=/opt/qsys/components/storage-report/current/venv/bin/qsys-storage-report "
    )
    assert "--base /data/qsys" in command
    assert "--scratch /home/ubuntu/scratch" in command
    assert "--history-root /home/ubuntu/qsys/var/storage-history" in command
    assert "/home/ubuntu/qsys/.venv" not in command
    assert "scripts/storage_report.py" not in command


def test_daily_digest_component_has_one_owned_write_namespace() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    digest = specs["components"]["daily-digest"]

    assert digest["entrypoint"] == {
        "command": "qsys-daily-digest",
        "target": "qsys.ops.daily_digest_cli:main",
    }
    assert digest["scan_roots"] == [
        "src/qsys/data", "src/qsys/live", "src/qsys/ops", "src/qsys/paper",
    ]
    assert digest["release_root"] == "/opt/qsys/components/daily-digest/releases"
    assert digest["current"] == "/opt/qsys/components/daily-digest/current"
    assert digest["unit"] == "qsys-daily-digest.service"
    assert digest["state_directories"] == [{
        "path": "/home/ubuntu/qsys/var/service-runs/daily-digest",
        "owner": "qsys-daily-digest", "group": "qsys-daily-digest", "mode": "0750",
    }]
    dropin = "\n".join(digest["dropin_lines"])
    assert "User=qsys-daily-digest" in dropin
    assert "WorkingDirectory=/" in dropin
    assert dropin.count("ReadWritePaths=/home") == 1
    assert "ReadWritePaths=/home/ubuntu/qsys/var/service-runs/daily-digest" in dropin
    assert "--service-runs /home/ubuntu/qsys/var/service-runs" in dropin
    assert "--record-root /home/ubuntu/qsys/var/service-runs/daily-digest" in dropin
    assert "--alert-ledger /home/ubuntu/qsys/var/alerts" in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin
    assert "scripts/send_daily_digest.py" not in dropin


def test_daily_archive_component_has_explicit_data_writer_boundaries() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    archive = specs["components"]["daily-archive"]

    assert archive["entrypoint"] == {
        "command": "qsys-daily-archive",
        "target": "qsys.data.daily_archive_cli:main",
    }
    assert archive["scan_roots"] == [
        "src/qsys/core",
        "src/qsys/data",
        "src/qsys/live",
        "src/qsys/ops",
        "src/qsys/paper",
        "scripts/win_download_minutes.py", "scripts/win_download_auction_ticks.py",
    ]
    assert archive["release_root"] == "/opt/qsys/components/daily-archive/releases"
    assert archive["current"] == "/opt/qsys/components/daily-archive/current"
    assert archive["unit"] == "qsys-daily-archive.service"
    assert archive["state_directories"] == [
        {
            "path": "/home/ubuntu/qsys/var/daily-archive",
            "owner": "qsys-daily-archive", "group": "qsys-daily-archive",
            "mode": "0770",
        },
        {
            "path": "/home/ubuntu/qsys/var/service-runs/daily-archive",
            "owner": "qsys-daily-archive", "group": "qsys-daily-archive",
            "mode": "0770",
        },
    ]
    dropin = "\n".join(archive["dropin_lines"])
    assert "User=qsys-daily-archive" in dropin
    assert "ReadWritePaths=/data/qsys/warehouse" not in archive["dropin_lines"]
    assert "ReadWritePaths=/data/qsys/warehouse/auction_ticks /data/qsys/warehouse/minute_bars /data/qsys/warehouse/bar_minute_1m /data/qsys/warehouse/suspend_daily" in dropin
    assert "SupplementaryGroups=qsys-observers" in dropin
    assert "qsys-workbench" not in dropin
    assert "--win-transport gateway" in dropin
    assert "--config /etc/qsys/components/daily-archive/deploy.toml" in dropin
    assert "--win-known-hosts /etc/qsys/components/daily-archive/windows-known-hosts" in dropin
    assert "--win-auction-script-source /opt/qsys/components/daily-archive/current/source/scripts/win_download_auction_ticks.py" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/warehouse-write.lock" not in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/daily-archive" in dropin
    assert "--work-root /home/ubuntu/qsys/var/daily-archive" in dropin
    assert "--record-root /home/ubuntu/qsys/var/service-runs/daily-archive" in dropin
    assert "--win-key /etc/qsys/components/daily-archive/windows-data-writer" in dropin
    assert "current/source/scripts/win_download_minutes.py" in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin


def test_premarket_limits_component_has_minimal_writer_boundaries() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    premarket = specs["components"]["premarket-limits"]

    assert premarket["entrypoint"] == {
        "command": "qsys-premarket-limits",
        "target": "qsys.data.premarket_limits_cli:main",
    }
    assert premarket["scan_roots"] == [
        "src/qsys/core", "src/qsys/data", "src/qsys/live", "src/qsys/ops",
    ]
    assert premarket["release_root"] == (
        "/opt/qsys/components/premarket-limits/releases"
    )
    assert premarket["current"] == "/opt/qsys/components/premarket-limits/current"
    assert premarket["unit"] == "qsys-premarket-limits.service"
    assert premarket["state_directories"] == [{
        "path": "/home/ubuntu/qsys/var/service-runs/premarket-limits",
        "owner": "qsys-premarket-limits", "group": "qsys-premarket-limits",
        "mode": "0770",
    }]
    dropin = "\n".join(premarket["dropin_lines"])
    assert "User=qsys-premarket-limits" in dropin
    assert "IPAddressDeny=127.0.0.1/32 ::1/128 ::ffff:127.0.0.1/128" in dropin
    assert "ReadWritePaths=/data/qsys/warehouse" not in premarket["dropin_lines"]
    assert "ReadWritePaths=/data/qsys/warehouse/price_limits_daily /data/qsys/warehouse/suspend_daily /data/qsys/warehouse/price_limit_daily" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/warehouse-write.lock" not in dropin
    assert "SupplementaryGroups=qsys-observers" in dropin
    assert "qsys-workbench" not in dropin
    assert "--config /etc/qsys/components/premarket-limits/deploy.toml" in dropin
    assert "--publisher-key /etc/qsys/components/premarket-limits/price-limits-publisher" in dropin
    assert "--publisher-known-hosts /etc/qsys/components/premarket-limits/publisher-known-hosts" in dropin
    assert (
        "ReadWritePaths=/home/ubuntu/qsys/var/service-runs/premarket-limits"
        in dropin
    )
    assert dropin.count("ReadWritePaths=/home") == 1
    assert "--service-runs /home/ubuntu/qsys/var/service-runs/premarket-limits" in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin
    assert "scripts/tushare_premarket_limits.py" not in dropin


def test_tushare_sync_component_owns_bounded_writer_and_convergence_paths() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    sync = specs["components"]["tushare-sync"]

    assert sync["entrypoint"] == {
        "command": "qsys-tushare-sync",
        "target": "qsys.data.tushare_sync_cli:main",
    }
    assert sync["scan_roots"] == [
        "src/qsys/core", "src/qsys/data", "src/qsys/strategy", "src/qsys/live", "src/qsys/ops",
        "src/qsys/paper", "scripts/win_download_minutes.py", "scripts/win_download_auction_ticks.py",
        "scripts/win_download_dividends.py",
    ]
    assert sync["release_root"] == "/opt/qsys/components/tushare-sync/releases"
    assert sync["current"] == "/opt/qsys/components/tushare-sync/current"
    assert sync["unit"] == "qsys-tushare-sync.service"
    assert sync["state_directories"] == [
        {
            "path": "/home/ubuntu/qsys/var/tushare-sync",
            "owner": "qsys-tushare-sync", "group": "qsys-tushare-sync",
            "mode": "0750",
        },
        {
            "path": "/home/ubuntu/qsys/var/service-runs/tushare-sync",
            "owner": "qsys-tushare-sync", "group": "qsys-tushare-sync",
            "mode": "0750",
        },
    ]
    dropin = "\n".join(sync["dropin_lines"])
    assert "Environment=QSYS_CATALOG_SOURCE_ROOT=/opt/qsys/components/tushare-sync/current/source" in dropin
    assert "User=qsys-tushare-sync" in dropin
    assert "WorkingDirectory=/" in dropin
    assert "ReadWritePaths=/data/qsys/warehouse" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/warehouse-write.lock" not in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/tushare-sync" in dropin
    assert "ReadWritePaths=/home/ubuntu/qsys/var/service-runs/tushare-sync" in dropin
    assert dropin.count("ReadWritePaths=/home") == 3
    assert "--late-minute-convergence" in dropin
    assert "--dividend-sync --dividend-initial-start 2026-10-28" in dropin
    assert dropin.count("--dividend-cash-source tushare") == 1
    assert "--dividend-win-script-source /opt/qsys/components/tushare-sync/current/source/scripts/win_download_dividends.py" in dropin
    assert any("/data/qsys/warehouse/corporate_actions" in line
               for line in sync["dropin_lines"] if line.startswith("ReadWritePaths="))
    # #608：大宗交易直取入库须同时具备写路径与显式开关，二者缺一即重演 11-10 沙箱拒写。
    assert any("/data/qsys/warehouse/block_trade_daily" in line.split()
               for line in sync["dropin_lines"] if line.startswith("ReadWritePaths="))
    assert dropin.count("--block-trade-sync") == 1
    assert "--late-minute-work-root /home/ubuntu/qsys/var/tushare-sync" in dropin
    assert "--late-minute-record-root /home/ubuntu/qsys/var/service-runs/tushare-sync" in dropin
    assert "--late-minute-paper-store /home/ubuntu/qsys/var/workbench/workbench.sqlite3" in dropin
    assert "Group=qsys-tushare-sync" in dropin
    assert "SupplementaryGroups=qsys-observers" in dropin
    assert "qsys-workbench" not in dropin
    assert "--late-minute-win-transport gateway" in dropin
    assert "--late-minute-win-known-hosts /etc/qsys/components/tushare-sync/windows-known-hosts" in dropin
    assert "--config /etc/qsys/components/tushare-sync/deploy.toml" in dropin
    assert "ReadWritePaths=/data/qsys/warehouse" not in sync["dropin_lines"]
    assert "--late-minute-win-key /etc/qsys/components/tushare-sync/windows-data-writer" in dropin
    assert "current/source/scripts/win_download_minutes.py" in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin
    assert "scripts/tushare_daily_sync.py" not in dropin


def test_health_observer_component_owns_only_timeline_and_alert_namespaces() -> None:
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    observer = specs["components"]["health-observer"]

    assert observer["entrypoint"] == {
        "command": "qsys-health-observer",
        "target": "qsys.ops.health_observer_cli:main",
    }
    assert observer["scan_roots"] == [
        "src/qsys/data", "src/qsys/live", "src/qsys/ops", "src/qsys/paper",
    ]
    assert observer["release_root"] == "/opt/qsys/components/health-observer/releases"
    assert observer["current"] == "/opt/qsys/components/health-observer/current"
    assert observer["unit"] == "qsys-health-observer.service"
    assert observer["state_directories"] == [
        {
            "path": "/home/ubuntu/qsys/var/health-observer",
            "owner": "qsys-health-observer", "group": "qsys-health-observer",
            "mode": "0750",
        },
        {
            "path": "/home/ubuntu/qsys/var/alerts/health-observer",
            "owner": "qsys-health-observer", "group": "qsys-health-observer",
            "mode": "0750",
        },
    ]
    dropin = "\n".join(observer["dropin_lines"])
    assert "User=qsys-health-observer" in dropin
    assert dropin.count("ReadWritePaths=/home") == 2
    assert "--state /home/ubuntu/qsys/var/health-observer/service-health.sqlite3" in dropin
    assert "--alert-ledger /home/ubuntu/qsys/var/alerts/health-observer" in dropin
    assert "QSYS_WINDOWS_SSH_KEY=/etc/qsys/health-observer/windows-task-readonly" in dropin
    assert "/home/ubuntu/qsys/.venv" not in dropin
    assert "scripts/run_health_observer.py" not in dropin


def test_shared_redis_change_targets_both_nodes() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["src/qsys/live/redis_transport.py"], environment="production",
    )

    assert plan.nodes == ("linux", "windows")
    assert set(plan.components) == {"linux-resident", "windows-gateway"}
    assert set(plan.windows_tasks) == {"qsys-market-gateway"}
    assert plan.retired_components == ("windows-agent",)
    assert plan.unknown_paths == ()


def test_commissioning_change_no_longer_targets_retired_windows_agent() -> None:
    """2026-11-12 维护者：windows-agent（live_app/qsys-agent-shadow）退役，#601 执行链另行管理。"""
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["src/qsys/live/commissioning.py"], environment="production",
    )

    assert plan.nodes == ("linux",)
    assert set(plan.components) == {"linux-resident"}
    assert plan.windows_apps == () and plan.windows_tasks == ()
    assert plan.retired_components == ("windows-agent",)
    assert plan.unknown_paths == ()


def test_retired_agent_paths_stay_classified_but_never_plan_live_app() -> None:
    manifest = DeploymentManifest.load(MANIFEST)
    plan = manifest.plan(["src/qsys/agent/qmt/adapter.py", "scripts/run_qmt_agent.py"],
                         environment="production")
    assert "windows-agent" not in plan.components and plan.unknown_paths == ()
    assert plan.windows_apps == () and "windows" not in plan.nodes
    assert plan.retired_components == ("windows-agent",)
    everything = manifest.plan(["src/qsys/agent/qmt/adapter.py", "deploy/windows/qsys_watchdog.ps1",
                                "scripts/run_market_gateway.py"], environment="production")
    assert "live_app" not in everything.windows_apps
    assert "qsys-agent-shadow" not in everything.windows_tasks


def test_docs_only_change_is_recorded_without_a_runtime_deployment() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["HANDOFF.md", "docs/deploy/linux-core.md"], environment="production",
    )

    assert plan.components == ()
    assert plan.ignored_paths == ("HANDOFF.md", "docs/deploy/linux-core.md")


def test_ci_runner_control_plane_never_deploys_to_application_nodes() -> None:
    paths = [
        ".github/ci-runner/job-started.sh",
        ".github/ci-runner/job-completed.sh",
        ".github/ci-runner/ci_runner_hook.py",
        ".github/ci-runner/install.sh",
    ]
    manifest = DeploymentManifest.load(MANIFEST)

    for environment in ("test", "production"):
        plan = manifest.plan(paths, environment=environment)
        assert plan.deployable is False
        assert plan.components == ()
        assert plan.unknown_paths == ()
        assert plan.ignored_paths == tuple(sorted(paths))
    assert plan.deployable is False


def test_live_preparation_helper_is_shipped_without_resident_restarts() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["scripts/prepare_live_core_release.py"], environment="production",
    )
    assert plan.components == ("linux-data-jobs",)
    assert plan.linux_units == ()
    assert plan.ignored_paths == ()
    assert plan.unknown_paths == ()


def test_structural_gate_research_module_targets_linux_data_jobs() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["src/qsys/research/structural_gate_attribution.py"],
        environment="production",
    )

    assert plan.components == ("linux-data-jobs",)
    assert plan.nodes == ("linux",)
    assert plan.unknown_paths == ()


@pytest.mark.parametrize("path", [
    "src/qsys/research/jobs.py",
    "src/qsys/research/runner.py",
    "src/qsys/research/runner_cli.py",
    "src/qsys/research/task_worker.py",
])
def test_research_runner_modules_target_an_isolated_component(path: str) -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        [path], environment="production",
    )

    assert plan.components == ("linux-research-runner",)
    assert plan.nodes == ("linux",)
    assert plan.linux_units == ()
    assert plan.health_checks == ("preflight",)
    assert plan.unknown_paths == ()


def test_builtin_research_strategies_target_only_the_isolated_runner() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["src/qsys/research/builtin_strategies/structural_v1_2.py"],
        environment="production",
    )

    assert plan.components == ("linux-research-runner",)
    assert plan.nodes == ("linux",)
    assert plan.linux_units == ()
    assert plan.health_checks == ("preflight",)
    assert plan.unknown_paths == ()


def test_contract_change_does_not_restart_runtime_services() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["src/qsys/ops/deployment.py", "scripts/deployment_contract.py"],
        environment="production",
    )

    assert plan.components == ()
    assert plan.ignored_paths == (
        "scripts/deployment_contract.py", "src/qsys/ops/deployment.py",
    )
    assert plan.unknown_paths == ()


def test_changed_paths_includes_deleted_runtime_files(tmp_path, monkeypatch) -> None:
    contract = _contract_module()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "test"], cwd=repo, check=True,
                   capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"],
                   cwd=repo, check=True)
    marker = repo / "src" / "qsys" / "data" / "marker.py"
    marker.parent.mkdir(parents=True)
    marker.write_text("DRILL = True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "add marker"], cwd=repo, check=True,
                   capture_output=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo,
                                   text=True).strip()
    marker.unlink()
    subprocess.run(["git", "add", "-u"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "delete marker"], cwd=repo, check=True,
                   capture_output=True)
    target = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo,
                                     text=True).strip()
    monkeypatch.chdir(repo)

    assert contract._changed_paths(base, target) == [
        "src/qsys/data/marker.py",
    ]


def test_every_tracked_path_is_explicitly_classified() -> None:
    tracked = subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0")
    tracked = [path for path in tracked if path]
    manifest = DeploymentManifest.load(MANIFEST)

    for environment in ("test", "production"):
        assert manifest.plan(tracked, environment=environment).unknown_paths == ()


def test_unknown_runtime_path_fails_closed() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["native/new_executor.rs"], environment="production",
    )

    assert plan.unknown_paths == ("native/new_executor.rs",)
    assert plan.deployable is False


@pytest.mark.parametrize("value", ["a" * 39, "a" * 7, "A" * 40, "main"])
def test_deployment_input_requires_an_exact_lowercase_sha(value: str) -> None:
    with pytest.raises(ContractError, match="full 40-character lowercase SHA"):
        require_full_sha(value, field="target")


def test_fixed_node_entrypoint_accepts_only_test_runtime() -> None:
    entrypoint = _entrypoint_module()

    entrypoint.validate_request("test", "a" * 40, ["test-runtime"])
    with pytest.raises(ValueError, match="not allowed"):
        entrypoint.validate_request("test", "a" * 40, ["windows-agent"])
    with pytest.raises(ValueError, match="not enabled"):
        entrypoint.validate_request("production", "a" * 40, ["linux-web"])


def test_test_research_artifact_extraction_rejects_unexpected_files(tmp_path) -> None:
    entrypoint = _entrypoint_module()
    archive = tmp_path / "research.zip"
    destination = tmp_path / "release"
    destination.mkdir()
    with zipfile.ZipFile(archive, "w") as value:
        value.writestr("release.json", "{}")
        value.writestr("dist/qsys-0.1.0-py3-none-any.whl", b"wheel")
        value.writestr("unexpected", b"no")

    with pytest.raises(ValueError, match="release.json and one wheel"):
        entrypoint._extract_research_archive(archive, destination)


def test_test_web_artifact_extraction_is_strict(tmp_path) -> None:
    entrypoint = _entrypoint_module()
    destination = tmp_path / "release"
    destination.mkdir()
    archive = tmp_path / "web.zip"
    with zipfile.ZipFile(archive, "w") as value:
        value.writestr("release.json", "{}")
        value.writestr("dist/qsys.whl", b"wheel")
        value.writestr("source/src/qsys/webapp/app.py", b"source")
    entrypoint._extract_web_archive(archive, destination)
    assert (destination / "dist" / "qsys.whl").read_bytes() == b"wheel"

    planted = tmp_path / "planted.zip"
    with zipfile.ZipFile(planted, "w") as value:
        value.writestr("release.json", "{}")
        value.writestr("unexpected", b"no")
    with pytest.raises(ValueError, match="unexpected path"):
        entrypoint._extract_web_archive(planted, tmp_path / "unused")

    duplicate = tmp_path / "duplicate.zip"
    with pytest.warns(UserWarning, match="Duplicate name"):
        with zipfile.ZipFile(duplicate, "w") as value:
            value.writestr("release.json", "{}")
            value.writestr("release.json", "{}")
    with pytest.raises(ValueError, match="duplicate files"):
        entrypoint._extract_web_archive(duplicate, tmp_path / "duplicate")

    linked = tmp_path / "linked.zip"
    item = zipfile.ZipInfo("source/link.py")
    item.create_system = 3
    item.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(linked, "w") as value:
        value.writestr("release.json", "{}")
        value.writestr(item, "target")
    with pytest.raises(ValueError, match="must not contain symlinks"):
        entrypoint._extract_web_archive(linked, tmp_path / "linked")


def test_test_web_artifact_receive_binds_exact_hash(monkeypatch, tmp_path) -> None:
    entrypoint = _entrypoint_module()
    monkeypatch.setattr(entrypoint.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"web")))

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        entrypoint._receive_archive(
            "0" * 64, tmp_path / "web.zip", limit=1024, label="web",
        )

def test_test_web_release_pointer_switches_atomically(monkeypatch, tmp_path) -> None:
    entrypoint = _entrypoint_module()
    root = tmp_path / "web-releases"
    sha = "a" * 40
    (root / sha).mkdir(parents=True)
    config = {"test_web_release_root": str(root)}

    assert entrypoint._activate_web_release(config, sha) is True
    assert entrypoint._current_web_release(config) == sha
    assert (root / "current").resolve() == root / sha
    assert entrypoint._activate_web_release(config, "uninstalled") is True
    assert entrypoint._current_web_release(config) == "uninstalled"


def test_test_research_release_does_not_hardlink_shared_uv_cache() -> None:
    source = Path("deploy/linux/qsys-deploy-entrypoint.py").read_text(encoding="utf-8")

    assert 'environment["UV_LINK_MODE"] = "copy"' in source
    assert "uv dependency sync failed" in source
    assert 'environment["PYTHONDONTWRITEBYTECODE"] = "1"' in source
    assert '["chmod", "-R", "go-w", str(release)]' in source
    assert "test Runner installer failed" in source


def test_test_research_staging_paths_do_not_expand_production_install() -> None:
    manifest = DeploymentManifest.load(MANIFEST)
    installer = manifest.plan(
        ["scripts/install_test_research_runner_isolation.sh"],
        environment="production",
    )

    assert installer.components == ()
    assert installer.unknown_paths == ()
    entrypoint = _production_entrypoint_module()
    assert entrypoint._systemd_targets(
        "deploy/systemd/qsys-research-runner-test.service",
    ) == ()


def test_restricted_ssh_dispatcher_never_invokes_a_shell(monkeypatch) -> None:
    dispatcher = _dispatcher_module()
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND",
        "deploy --environment test --sha " + "a" * 40 + " --component test-runtime",
    )

    command = dispatcher.command_from_environment()

    assert command[0] == "/usr/local/libexec/qsys-deploy-entrypoint"
    assert command[1:] == [
        "deploy", "--environment", "test", "--sha", "a" * 40,
        "--component", "test-runtime",
    ]
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bash -c whoami")
    with pytest.raises(ValueError, match="not allowed"):
        dispatcher.command_from_environment()

    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "attest --environment test")
    assert dispatcher.command_from_environment()[:2] == [
        "/usr/local/libexec/qsys-deploy-entrypoint", "attest",
    ]
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND", "research-stage --sha " + "a" * 40,
    )
    assert dispatcher.command_from_environment()[:2] == [
        "/usr/local/libexec/qsys-deploy-entrypoint", "research-stage",
    ]
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND", "web-data-refresh --sha " + "a" * 40,
    )
    assert dispatcher.command_from_environment()[:2] == [
        "/usr/local/libexec/qsys-deploy-entrypoint", "web-data-refresh",
    ]
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND", "research-drill --sha " + "a" * 40,
    )
    assert dispatcher.command_from_environment()[:2] == [
        "/usr/local/libexec/qsys-deploy-entrypoint", "research-drill",
    ]


def test_test_web_data_refresh_is_manual_allowlisted_and_rollback_capable() -> None:
    workflow = Path(".github/workflows/refresh-test-web-data.yml").read_text(
        encoding="utf-8",
    )
    entrypoint = Path("deploy/linux/qsys-deploy-entrypoint.py").read_text(encoding="utf-8")
    unit = Path("deploy/systemd/qsys-web-test.service").read_text(encoding="utf-8")

    assert "workflow_dispatch:" in workflow
    assert "REFRESH_TEST_WEB_DATA" in workflow
    assert "web-data-refresh-v1" in workflow
    assert "timeout-minutes: 45" in workflow
    assert "cancel-in-progress: false" in workflow
    assert 'test -n "$ci_run"' in workflow
    assert "head_sha=$TARGET_SHA&per_page=100" in workflow
    assert '(.event == "push" or .event == "workflow_dispatch")' in workflow
    assert "head_sha=$TARGET_SHA&event=push" not in workflow
    assert "web-data-refresh --sha $TARGET_SHA" in workflow
    assert "Production mutation: none" in workflow
    for source in (
        'PRODUCTION_WAREHOUSE = Path("/data/qsys/warehouse")',
        'PRODUCTION_WAREHOUSE_LOCK = Path("/home/ubuntu/qsys/var/warehouse-write.lock")',
        'PRODUCTION_REPO = Path("/home/ubuntu/qsys")',
        'PRODUCTION_SERVICE_RUNS = PRODUCTION_REPO / "var/service-runs"',
        'PRODUCTION_HEALTH_STATE = PRODUCTION_REPO / "var/health-observer/service-health.sqlite3"',
        'PRODUCTION_ALERTS = PRODUCTION_REPO / "var/alerts"',
        'PRODUCTION_BOARD = Path("/data/qsys/var-prod/limit-up-board")',
    ):
        assert source in entrypoint
    assert "fcntl.LOCK_SH" in entrypoint
    assert "time.monotonic() + 120" in entrypoint
    assert "production warehouse write lock remained busy" in entrypoint
    assert "_activate_snapshot_pointer" in entrypoint
    assert "_restore_symlink" in entrypoint
    assert '"test-web-data"' in entrypoint
    # 默认人工验收入口已切为候选 SPA + 生产只读 API；历史快照仍可生成，但不挂载进预览服务。
    assert "web-ops-snapshot-store" not in unit
    assert "--read-only-api-upstream http://127.0.0.1:8420" in unit
    assert "InaccessiblePaths=/home/ubuntu/qsys" in unit
    assert "/data/qsys/warehouse" in unit
    assert "/data/qsys/var-prod" in unit
    assert "InaccessiblePaths=/data/qsys\n" not in unit
    assert "ReadOnlyPaths=/data/qsys-test/var/web-releases /data/qsys-test/warehouse-current" in unit
    assert "ReadWritePaths=/data/qsys-test/var" in unit
    assert "IPAddressAllow=127.0.0.0/8 ::1/128" in unit


def test_test_web_snapshot_pointer_can_be_activated_and_restored(tmp_path: Path) -> None:
    entrypoint = _entrypoint_module()
    store = tmp_path / "store"
    (store / "snapshots" / "new").mkdir(parents=True)

    assert entrypoint._activate_snapshot_pointer(store, "new")
    assert (store / "current").is_symlink()
    assert os.readlink(store / "current") == "snapshots/new"
    assert entrypoint._activate_snapshot_pointer(store, "uninstalled")
    assert not (store / "current").exists()


def test_test_deploy_key_is_forced_and_rotated_atomically(tmp_path) -> None:
    installer = _key_installer_module()
    public = tmp_path / "deploy.pub"
    authorized = tmp_path / ".ssh" / "authorized_keys"
    encoded = base64.b64encode(b"a" * 32).decode()
    public.write_text(f"ssh-ed25519 {encoded} generated\n", encoding="utf-8")
    authorized.parent.mkdir()
    authorized.write_text("ssh-ed25519 YWJj existing\n", encoding="utf-8")

    installer.install(public, authorized)
    installer.install(public, authorized)

    lines = authorized.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "ssh-ed25519 YWJj existing"
    assert lines[1].startswith(
        'restrict,command="/usr/local/libexec/qsys-deploy-ssh" ssh-ed25519 '
    )
    assert lines[1].endswith(" qsys-github-testing")
    assert len(lines) == 2
    assert authorized.stat().st_mode & 0o777 == 0o600


def test_production_key_uses_a_distinct_forced_command(tmp_path) -> None:
    installer = _production_key_installer_module()
    public = tmp_path / "production.pub"
    authorized = tmp_path / "authorized_keys"
    encoded = base64.b64encode(b"p" * 32).decode()
    public.write_text(f"ssh-ed25519 {encoded} generated\n", encoding="utf-8")

    installer.install(public, authorized)

    line = authorized.read_text(encoding="utf-8").strip()
    assert line.startswith(
        'restrict,command="/usr/local/libexec/qsys-production-deploy-ssh" '
    )
    assert line.endswith(" qsys-github-production")
    assert "qsys-deploy-ssh\"" not in line


def test_production_dispatcher_rejects_shell_commands(monkeypatch) -> None:
    dispatcher = _production_dispatcher_module()
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "status")
    assert dispatcher.command_from_environment() == [
        "/usr/local/libexec/qsys-production-deploy-entrypoint", "status",
    ]
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "bash -c id")
    with pytest.raises(ValueError, match="not allowed"):
        dispatcher.command_from_environment()
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND",
        "windows-deploy --sha " + "a" * 40 + " --component windows-agent",
    )
    assert dispatcher.command_from_environment()[:2] == [
        "/usr/local/libexec/qsys-production-deploy-entrypoint", "windows-deploy",
    ]
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND",
        "component-deploy --sha " + "a" * 40 + " --component catalog-verify",
    )
    assert dispatcher.command_from_environment()[:2] == [
        "/usr/local/libexec/qsys-production-deploy-entrypoint", "component-deploy",
    ]
    monkeypatch.setenv(
        "SSH_ORIGINAL_COMMAND", "review-live --run-id issue745-r1",
    )
    assert dispatcher.command_from_environment() == [
        "/usr/local/libexec/qsys-production-deploy-entrypoint", "review-live",
        "--run-id", "issue745-r1",
    ]


def test_production_requires_exact_planned_linux_components() -> None:
    entrypoint = _production_entrypoint_module()
    plan = {"components": ["linux-web", "windows-agent"], "unknown_paths": []}

    assert entrypoint._validate_components(plan, ["linux-web"]) == ["linux-web"]
    with pytest.raises(ValueError, match="do not match"):
        entrypoint._validate_components(plan, ["linux-resident"])
    with pytest.raises(ValueError, match="production Linux"):
        entrypoint._validate_components(plan, ["windows-agent"])


def test_production_requires_exact_planned_windows_components() -> None:
    entrypoint = _production_entrypoint_module()
    plan = {
        "components": ["linux-web", "windows-agent", "windows-control"],
        "unknown_paths": [],
    }

    assert entrypoint._validate_windows_components(
        plan, ["windows-control", "windows-agent"],
    ) == ["windows-agent", "windows-control"]
    with pytest.raises(ValueError, match="do not match"):
        entrypoint._validate_windows_components(plan, ["windows-agent"])
    with pytest.raises(ValueError, match="production Windows"):
        entrypoint._validate_windows_components(plan, ["linux-web"])


def test_production_windows_bootstraps_the_coordinator_from_the_target() -> None:
    source = Path("deploy/linux/qsys-production-deploy-entrypoint.py").read_text(
        encoding="utf-8",
    )

    assert 'WINDOWS_COORDINATOR_PATH = "deploy/linux/qsys-windows-deploy-coordinator.py"' in source
    assert '_git_blob(repo, args.sha, WINDOWS_COORDINATOR_PATH)' in source
    assert 'sys.executable, str(coordinator)' in source
    assert 'WINDOWS_COORDINATOR = "/usr/local/libexec/' not in source


def test_production_windows_real_result_declares_not_dry_run() -> None:
    source = Path("deploy/linux/qsys-production-deploy-entrypoint.py").read_text(
        encoding="utf-8",
    )

    assert '"ok": success, "dry_run": False,' in source


def test_production_target_requires_successful_test_tree(tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    root = tmp_path / "records"
    record_dir = root / "github-1"
    record_dir.mkdir(parents=True)
    sha = "a" * 40
    tree = "b" * 40
    (record_dir / "record.json").write_text(json.dumps({
        "schema_version": 1,
        "run_id": "github-1",
        "environment": "test",
        "status": "success",
        "source_sha": sha,
        "source_tree": tree,
        "after": {"linux": sha},
        "completed_at": "2026-10-07T00:00:00+00:00",
    }), encoding="utf-8")

    assert entrypoint._successful_test_run({"test_record_root": str(root)}, tree) == "github-1"
    with pytest.raises(ValueError, match="no successful test deployment"):
        entrypoint._successful_test_run({"test_record_root": str(root)}, "c" * 40)


def test_production_accepts_control_plane_test_attestation(tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    root = tmp_path / "records"
    record_dir = root / "github-control"
    record_dir.mkdir(parents=True)
    tree = "d" * 40
    (record_dir / "record.json").write_text(json.dumps({
        "schema_version": 1,
        "run_id": "github-control",
        "environment": "test",
        "status": "success",
        "source_sha": "a" * 40,
        "source_tree": tree,
        "components": [],
        "after": {"linux": "b" * 40},
        "completed_at": "2026-10-07T00:00:00+00:00",
    }), encoding="utf-8")

    assert entrypoint._successful_test_run({"test_record_root": str(root)}, tree) == "github-control"


def test_production_status_declares_fixed_entrypoint_capabilities(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    monkeypatch.setattr(entrypoint, "_head", lambda repo: "a" * 40)
    monkeypatch.setattr(entrypoint, "_branch", lambda repo: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda repo: False)
    monkeypatch.setattr(entrypoint, "_active", lambda unit, repo: True)
    monkeypatch.setattr(entrypoint, "_web_healthy", lambda config: True)

    state = entrypoint.status({"production_repo": str(tmp_path)})

    assert state["entrypoint_version"] == 43
    assert set(state["capabilities"]) == {
        "systemd-apply-v1", "systemd-retire-v1", "systemd-component-boundary-v1", "systemd-changed-artifacts-v1",
        "systemd-preview-v1", "systemd-runtime-paths-v1", "systemd-rollback-v1",
        "release-checklist-v1", "controlled-failure-injection-v1",
        "successful-release-index-v1",
        "release-attestation-v1",
        "windows-baseline-plan-v1",
        "systemd-enable-state-v1",
        "monitor-shadow-state-v1",
        "monitor-shadow-command-v1",
        "monitor-research-command-v1",
        "component-release-v1",
        "component-release-v2",
        "component-release-v3",
        "component-release-v4",
        "component-release-v5",
        "component-release-v6",
        "component-release-v7",
        "component-release-v8",
        "component-release-v9",
        "component-release-v10",
        "component-release-v11",
        "component-release-v12",
        "component-release-v13",
        "component-release-v14",
        "component-release-v15",
        "component-web-readiness-v1",
        "component-sqlite-seed-v1",
        "component-live-continuity-v1",
        "component-spec-fingerprint-v1",
        "component-state-reader-maintenance-v1",
        "component-tushare-maintenance-v1",
        "component-tushare-failed-terminal-v1",
        "component-catalog-maintenance-v1",
        "component-web-evidence-maintenance-v1",
        "component-service-checks-maintenance-v1",
        "component-daily-archive-maintenance-v1",
        "component-limit-up-shadow-maintenance-v1",
        "component-observer-maintenance-v1",
        "component-idle-paper-maintenance-v1",
        "emergency-restart-authorization-v1",
    }


def test_component_artifact_extraction_is_exact_and_rejects_traversal(tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    archive = tmp_path / "component.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("release.json", "{}")
        output.writestr("dist/qsys-0.1.0-py3-none-any.whl", b"wheel")
        output.writestr("source/src/qsys/data/example.py", b"DATA = 1\n")
        output.writestr("source/src/qsys/strategy/example.py", b"STRATEGY = 1\n")

    destination = tmp_path / "release"
    entrypoint._extract_component_archive(archive, destination, "catalog-verify")
    assert (destination / "release.json").read_text() == "{}"
    assert (destination / "dist/qsys-0.1.0-py3-none-any.whl").read_bytes() == b"wheel"
    assert (destination / "source/src/qsys/data/example.py").is_file()

    unsafe = tmp_path / "unsafe.zip"
    with zipfile.ZipFile(unsafe, "w") as output:
        output.writestr("release.json", "{}")
        output.writestr("dist/qsys-0.1.0-py3-none-any.whl", b"wheel")
        output.writestr("source/src/qsys/data/example.py", b"DATA = 1\n")
        output.writestr("../escape", b"bad")
    with pytest.raises(ValueError, match="unsafe path"):
        entrypoint._extract_component_archive(
            unsafe, tmp_path / "unsafe-release", "catalog-verify",
        )

    wrong_root = tmp_path / "wrong-root.zip"
    with zipfile.ZipFile(wrong_root, "w") as output:
        output.writestr("release.json", "{}")
        output.writestr("dist/qsys-0.1.0-py3-none-any.whl", b"wheel")
        output.writestr("source/src/qsys/webapp/example.py", b"WEB = 1\n")
    with pytest.raises(ValueError, match="manifest, one wheel and scan sources"):
        entrypoint._extract_component_archive(
            wrong_root, tmp_path / "wrong-root-release", "catalog-verify",
        )


def test_component_artifact_extraction_supports_an_exact_file_scan_root(
    tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    archive = tmp_path / "daily-archive.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("release.json", "{}")
        output.writestr("dist/qsys-0.1.0-py3-none-any.whl", b"wheel")
        output.writestr("source/src/qsys/data/example.py", b"DATA = 1\n")
        output.writestr(
            "source/scripts/win_download_minutes.py", b"WINDOWS_DOWNLOADER = 1\n",
        )

    destination = tmp_path / "daily-archive-release"
    entrypoint._extract_component_archive(archive, destination, "daily-archive")
    assert (destination / "source/scripts/win_download_minutes.py").is_file()

    archive_with_sibling = tmp_path / "daily-archive-with-sibling.zip"
    with zipfile.ZipFile(archive_with_sibling, "w") as output:
        output.writestr("release.json", "{}")
        output.writestr("dist/qsys-0.1.0-py3-none-any.whl", b"wheel")
        output.writestr("source/src/qsys/data/example.py", b"DATA = 1\n")
        output.writestr(
            "source/scripts/win_download_minutes.py", b"WINDOWS_DOWNLOADER = 1\n",
        )
        output.writestr("source/scripts/unrelated.py", b"UNRELATED = 1\n")

    with pytest.raises(ValueError, match="manifest, one wheel and scan sources"):
        entrypoint._extract_component_archive(
            archive_with_sibling,
            tmp_path / "daily-archive-with-sibling-release",
            "daily-archive",
        )


def test_component_verifier_rejects_target_whitelist_drift(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    (tmp_path / "deploy").mkdir()
    value = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    value["components"]["catalog-verify"]["executable"] = "venv/bin/tampered"
    (tmp_path / "deploy/component-releases.json").write_text(
        json.dumps(value), encoding="utf-8",
    )
    monkeypatch.setattr(
        entrypoint, "_run",
        lambda *args, **kwargs: pytest.fail("verification command must not run"),
    )

    with pytest.raises(ValueError, match="differs from installed whitelist"):
        entrypoint._verify_component_release(
            tmp_path, "a" * 40, "catalog-verify", tmp_path / "release",
        )


def test_component_rollback_uses_whitelisted_dropin(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    dropin = tmp_path / "systemd/example.conf"
    current = tmp_path / "component/current"
    monkeypatch.setitem(entrypoint.COMPONENT_RELEASES, "example", {
        "release_root": str(tmp_path / "releases"),
        "current": str(current),
        "dropin": str(dropin),
    })
    commands = []

    def fake_run(command, **kwargs):
        commands.append([str(item) for item in command])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)
    monkeypatch.setattr(entrypoint, "_current_component_sha", lambda component: "uninstalled")

    assert entrypoint._rollback_component("example", "uninstalled", tmp_path) is True
    assert [
        "sudo", "-n", "rm", "-f", "--", str(dropin),
    ] in commands
    assert not any("qsys-catalog-verify" in item for command in commands for item in command)


def test_component_stage_installs_wheel_with_its_standard_filename(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    sha = "a" * 40
    releases = tmp_path / "releases"
    extracted = tmp_path / "artifact"
    wheel_name = "qsys-0.1.0-py3-none-any.whl"
    (extracted / "dist").mkdir(parents=True)
    (extracted / "release.json").write_text(
        json.dumps({"wheel_filename": wheel_name}), encoding="utf-8",
    )
    (extracted / "dist" / wheel_name).write_bytes(b"wheel")
    (extracted / "source/src/qsys/data").mkdir(parents=True)
    (extracted / "source/src/qsys/data/example.py").write_text(
        "DATA = 1\n", encoding="utf-8",
    )
    monkeypatch.setitem(entrypoint.COMPONENT_RELEASES, "catalog-verify", {
        "release_root": releases,
        "current": tmp_path / "current",
        "executable": "venv/bin/qsys-catalog-verify",
        "installer": "unused",
    })
    monkeypatch.setattr(entrypoint, "_verify_component_release", lambda *args: None)
    commands: list[list[str]] = []
    command_environments: list[dict[str, str] | None] = []

    def run(command, **kwargs):
        command = [str(item) for item in command]
        commands.append(command)
        command_environments.append(kwargs.get("env"))
        if command[:3] == ["sudo", "-n", "install"] and "-d" in command:
            for item in command[command.index("-m") + 2:]:
                Path(item).mkdir(parents=True, exist_ok=True)
        elif command[:3] == ["sudo", "-n", "install"]:
            shutil.copyfile(command[-2], command[-1])
        elif command[1:3] == ["sync", "--frozen"]:
            executable = releases / sha / "venv/bin/qsys-catalog-verify"
            executable.parent.mkdir(parents=True)
            executable.write_text("#!/bin/sh\n", encoding="utf-8")
            executable.chmod(0o755)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "_run", run)
    release = entrypoint._stage_component_release(
        {"uv_bin": "/usr/bin/uv"}, tmp_path, sha, "catalog-verify", extracted,
    )

    assert release == releases / sha
    assert [
        "sudo", "-n", "chown", "-R", "ubuntu:ubuntu", str(release),
    ] in commands
    sync_index = next(
        index for index, command in enumerate(commands)
        if command[1:3] == ["sync", "--frozen"]
    )
    assert command_environments[sync_index]["UV_LINK_MODE"] == "copy"
    assert command_environments[sync_index]["UV_PROJECT_ENVIRONMENT"] == str(
        release / "venv"
    )
    pip_index = next(
        index for index, command in enumerate(commands)
        if command[1:3] == ["pip", "install"]
    )
    pip_command = commands[pip_index]
    assert pip_command[-1] == str(release / "dist" / wheel_name)
    assert command_environments[pip_index] is command_environments[sync_index]
    seal = ["sudo", "-n", "chown", "-R", "root:root", str(release)]
    assert commands.index(seal) > pip_index
    count = len(commands)
    assert entrypoint._stage_component_release(
        {"uv_bin": "/usr/bin/uv"}, tmp_path, sha, "catalog-verify", extracted,
    ) == release
    assert len(commands) == count


def test_production_failure_detail_keeps_captured_stderr() -> None:
    entrypoint = _production_entrypoint_module()
    error = subprocess.CalledProcessError(
        2, ["uv", "sync"], output="less useful stdout", stderr="hardlink EPERM",
    )

    detail = entrypoint._failure_detail(error)

    assert "returned non-zero exit status 2" in detail
    assert "hardlink EPERM" in detail
    assert "less useful stdout" not in detail


def test_test_failure_detail_keeps_captured_stderr_and_is_bounded() -> None:
    entrypoint = _entrypoint_module()
    error = subprocess.CalledProcessError(
        1,
        ["python", "-m", "qsys.data.snapshot_cli"],
        output="less useful stdout",
        stderr="Traceback start\n" + "x" * 600 + "\nOSError: snapshot failed",
    )

    detail = entrypoint._failure_detail(error)

    assert detail.startswith("command failed with exit status 1 | ...")
    assert detail.endswith("OSError: snapshot failed")
    assert "less useful stdout" not in detail
    assert len(detail) == 500


def test_live_identity_binds_pid_start_time_and_checkout(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    monkeypatch.setattr(entrypoint, "_head", lambda repo: "a" * 40)
    monkeypatch.setattr(
        entrypoint, "_run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0,
            "ActiveState=active\nMainPID=4321\n"
            "ExecMainStartTimestampMonotonic=123456789\n", "",
        ),
    )

    assert entrypoint._live_identity(tmp_path) == {
        "pid": "4321", "started_monotonic": "123456789", "repo_sha": "a" * 40,
    }


def test_component_deploy_dry_run_proves_live_without_reading_artifact(
    simulated_component, monkeypatch, tmp_path, capsys,
) -> None:
    entrypoint = _production_entrypoint_module()
    simulated_component(entrypoint)
    sha = "a" * 40
    monkeypatch.setattr(entrypoint, "_branch", lambda repo: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda repo: False)
    monkeypatch.setattr(entrypoint, "_head", lambda repo: "b" * 40)
    monkeypatch.setattr(entrypoint, "_fetch_and_validate_target", lambda repo, value: "c" * 40)
    monkeypatch.setattr(entrypoint, "_successful_test_run", lambda config, tree: "test-1")
    monkeypatch.setattr(entrypoint, "_current_component_sha", lambda component: "uninstalled")
    monkeypatch.setattr(entrypoint, "_active", lambda unit, repo: unit == "qsys-live-core.service")
    monkeypatch.setattr(entrypoint, "_unit_identity_token", lambda *a: "stable-peer")
    monkeypatch.setattr(entrypoint, "_live_identity", lambda repo: {
        "pid": "42", "started_monotonic": "99", "repo_sha": "b" * 40,
    })
    monkeypatch.setattr(entrypoint, "_live_preflight", lambda repo: None)
    monkeypatch.setattr(entrypoint, "_fingerprints", lambda config, repo: {"linux": "f"})
    args = argparse.Namespace(
        sha=sha, component="catalog-verify", artifact_sha256="", run_id="release-1",
        actor="maintainer", repository="owner/repo", pr_number=302, dry_run=True,
    )

    assert entrypoint.component_deploy(
        args, {
            "production_repo": str(tmp_path), "test_record_root": str(tmp_path),
            "production_record_root": str(tmp_path / "records"),
        },
    ) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["live_restart"] is False
    assert result["live_identity"]["pid"] == "42"


def test_protected_unit_identity_is_stable_and_record_safe(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    monkeypatch.setattr(
        entrypoint, "_run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0,
            "LoadState=loaded\nActiveState=active\nMainPID=77\n"
            "ExecMainStartTimestampMonotonic=1234\n", "",
        ),
    )

    assert json.loads(entrypoint._unit_identity_token(
        "qsys-backtest-worker.service", tmp_path,
    )) == {
        "load": "loaded", "active": "active", "pid": "77", "started": "1234",
    }


def test_paper_and_shadow_protect_each_other_and_non_trading_peers() -> None:
    entrypoint = _production_entrypoint_module()

    assert entrypoint.COMPONENT_PROTECTED_PEERS["paper"] == {
        "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service",
        "backtest-worker": "qsys-backtest-worker.service",
    }
    assert entrypoint.COMPONENT_PROTECTED_PEERS["shadow-core"] == {
        "paper": "qsys-paper.service",
        "web": "qsys-monitor.service",
        "backtest-worker": "qsys-backtest-worker.service",
    }


@pytest.mark.parametrize("component,active", [("health-observer", True), ("storage-report", False),
                                            ("live-state-reader", False),
                                            ("tushare-sync", False), ("tushare-sync", True)])
def test_component_record_preserves_state_and_matches_contract(
    simulated_component, monkeypatch, tmp_path, capsys, component, active,
) -> None:
    entrypoint = _production_entrypoint_module()
    simulated_component(entrypoint)
    target = "a" * 40
    production = "b" * 40
    previous = "c" * 40 if active else "uninstalled"
    live = {"pid": "42", "started_monotonic": "99", "repo_sha": production}
    if component == "live-state-reader" or (component == "tushare-sync" and not active):
        live = {"pid": "0", "started_monotonic": "99", "repo_sha": production,
                "maintenance_facts": "existing state and KILL"}
    state = {"active": active, "component": previous}
    records = []
    commands = []
    monkeypatch.setattr(entrypoint, "_branch", lambda repo: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda repo: False)
    monkeypatch.setattr(entrypoint, "_head", lambda repo: production)
    monkeypatch.setattr(entrypoint, "_fetch_and_validate_target", lambda repo, sha: "d" * 40)
    monkeypatch.setattr(entrypoint, "_successful_test_run", lambda config, tree: "test-1")
    monkeypatch.setattr(
        entrypoint, "_current_component_sha", lambda component: state["component"],
    )
    # Live 的运行状态跟随 fixture 的 Live 身份：pid 非 0 即正常路径（#636 新增停用 Live 维护通道）。
    monkeypatch.setattr(entrypoint, "_active", lambda unit, repo: (
        live["pid"] != "0" if unit == "qsys-live-core.service" and component == "limit-up-shadow"
        else state["active"]))
    monkeypatch.setattr(entrypoint, "_live_identity", lambda repo: dict(live))
    monkeypatch.setattr(entrypoint, "_state_reader_maintenance_identity", lambda repo: dict(live))
    monkeypatch.setattr(entrypoint, "_tushare_maintenance_identity", lambda repo: {
        **live, "tushare_terminal": "fixture-inactive",
    })
    monkeypatch.setattr(entrypoint, "_backup_tushare_dropin", lambda *a: None)
    monkeypatch.setattr(entrypoint, "_live_preflight", lambda repo: None)
    monkeypatch.setattr(entrypoint, "_fingerprints", lambda config, repo: {"linux": "f"})
    monkeypatch.setattr(entrypoint, "_unit_identity_token", lambda unit, repo: "unchanged")
    monkeypatch.setattr(
        entrypoint, "_receive_component_archive",
        lambda digest, root: root / "component.zip",
    )
    monkeypatch.setattr(entrypoint, "_extract_component_archive", lambda *args: None)
    monkeypatch.setattr(entrypoint, "_verify_component_release", lambda *args: None)
    monkeypatch.setattr(entrypoint, "_stage_component_release", lambda *args: tmp_path / target)

    def fake_run(command, **kwargs):
        command = [str(item) for item in command]
        commands.append(command)
        if command[:3] == ["systemctl", "show", "qsys-limit-up-shadow.service"]:
            return subprocess.CompletedProcess(command, 0, "inactive\n", "")
        if command[-2:] == ["stop", f"qsys-{component}.service"]:
            state["active"] = False
        elif entrypoint.GENERIC_COMPONENT_INSTALLER in command:
            assert state["active"] is False
            state["component"] = target
        elif command[-2:] == ["start", f"qsys-{component}.service"]:
            state["active"] = True
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)
    monkeypatch.setattr(
        entrypoint, "_write_record",
        lambda config, run_id, record: records.append(record) or tmp_path / "record.json",
    )
    args = argparse.Namespace(
        sha=target, component=component, artifact_sha256="e" * 64,
        run_id="release-observer", actor="maintainer", repository="owner/repo",
        pr_number=381, dry_run=False,
    )

    assert entrypoint.component_deploy(
        args, {
            "production_repo": str(tmp_path), "test_record_root": str(tmp_path),
            "production_record_root": str(tmp_path / "records"),
        },
    ) == 0
    assert state == {"active": active, "component": target}
    if active:
        stop = next(i for i, command in enumerate(commands) if command[-2:] == [
            "stop", f"qsys-{component}.service",
        ])
        install = next(i for i, command in enumerate(commands)
                       if entrypoint.GENERIC_COMPONENT_INSTALLER in command)
        start = next(i for i, command in enumerate(commands) if command[-2:] == [
            "start", f"qsys-{component}.service",
        ])
        assert stop < install < start
    else:
        assert not any("systemctl" in command and
                       any(action in command for action in ("start", "stop", "restart"))
                       for command in commands)
    assert records[0]["before"][f"{component}-active"] == str(active).lower()
    assert records[0]["after"][f"{component}-active"] == str(active).lower()
    if component == "limit-up-shadow":
        assert "initial SQLite history seed" in records[0]["migration_summary"]
    validate_record(records[0])
    assert json.loads(capsys.readouterr().out)["status"] == "success"


@pytest.mark.parametrize("component,active,peer_drift,busy_after_stage", [
    ("tushare-sync", False, False, False),
    ("tushare-sync", False, True, False),
    ("web", True, False, False),
    ("reboot-drill", False, False, False),
    ("reboot-drill", False, True, False),
    ("reboot-drill", False, False, True),
])
def test_component_health_and_peer_identity_gate(
    simulated_component, monkeypatch, tmp_path, capsys, component, active, peer_drift, busy_after_stage,
) -> None:
    entrypoint = _production_entrypoint_module()
    simulated_component(entrypoint)
    target = "a" * 40
    production = "b" * 40
    previous = "c" * 40
    live = {"pid": "42", "started_monotonic": "99", "repo_sha": production}
    state = {"active": active, "component": previous}
    worker_identity = json.dumps({
        "load": "loaded", "active": "active", "pid": "77", "started": "1234",
    }, sort_keys=True, separators=(",", ":"))
    commands = []
    idle_probes = 0
    records = []
    health_checks = []
    monkeypatch.setattr(entrypoint, "_branch", lambda repo: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda repo: False)
    monkeypatch.setattr(entrypoint, "_head", lambda repo: production)
    monkeypatch.setattr(entrypoint, "_fetch_and_validate_target", lambda repo, sha: "d" * 40)
    monkeypatch.setattr(entrypoint, "_successful_test_run", lambda config, tree: "test-1")
    monkeypatch.setattr(
        entrypoint, "_current_component_sha", lambda component: state["component"],
    )
    # Live 的运行状态跟随 fixture 的 Live 身份：pid 非 0 即正常路径（#636 新增停用 Live 维护通道）。
    monkeypatch.setattr(entrypoint, "_active", lambda unit, repo: (
        live["pid"] != "0" if unit == "qsys-live-core.service" and component == "limit-up-shadow"
        else state["active"]))
    monkeypatch.setattr(entrypoint, "_live_identity", lambda repo: dict(live))
    monkeypatch.setattr(entrypoint, "_tushare_maintenance_identity", lambda repo: {
        **live, "pid": "0", "maintenance_facts": "unchanged stopped state and KILL",
        "tushare_terminal": "fixture-inactive",
    })
    monkeypatch.setattr(entrypoint, "_backup_tushare_dropin", lambda *a: tmp_path / "old-dropin")
    restored_dropins = []
    monkeypatch.setattr(entrypoint, "_restore_tushare_dropin", lambda *a, **kw:
                        restored_dropins.append(a[-1]) is None)
    monkeypatch.setattr(entrypoint, "_live_preflight", lambda repo: None)
    monkeypatch.setattr(entrypoint, "_fingerprints", lambda config, repo: {"linux": "f"})
    monkeypatch.setattr(entrypoint, "_unit_identity_token", lambda unit, repo:
                        "changed" if peer_drift and state["component"] == target
                        and unit == "qsys-monitor.service" else worker_identity)
    monkeypatch.setattr(entrypoint, "_rollback_component", lambda *args:
                        state.update(component=previous) is None)
    monkeypatch.setattr(
        entrypoint, "_web_healthy",
        lambda config: health_checks.append(True) is None or True,
    )
    monkeypatch.setattr(
        entrypoint, "_receive_component_archive",
        lambda digest, root: root / "component.zip",
    )
    monkeypatch.setattr(entrypoint, "_extract_component_archive", lambda *args: None)
    monkeypatch.setattr(entrypoint, "_verify_component_release", lambda *args: None)
    monkeypatch.setattr(entrypoint, "_stage_component_release", lambda *args: tmp_path / target)

    def fake_run(command, **kwargs):
        nonlocal idle_probes
        command = [str(item) for item in command]
        commands.append(command)
        if command[:3] == ["systemctl", "show", "qsys-reboot-drill.service"]:
            idle_probes += 1
            value = "activating" if busy_after_stage and idle_probes > 1 else "inactive"
            return subprocess.CompletedProcess(command, 0, value + "\n", "")
        if command[:3] == ["systemctl", "show", "qsys-reboot-drill.timer"]:
            return subprocess.CompletedProcess(command, 0, "inactive\n", "")
        if command[:3] == ["systemctl", "show", "qsys-limit-up-shadow.service"]:
            return subprocess.CompletedProcess(command, 0, "inactive\n", "")
        if command[-2:] == ["stop", "qsys-monitor.service"]:
            state["active"] = False
        elif entrypoint.GENERIC_COMPONENT_INSTALLER in command:
            assert state["active"] is False
            state["component"] = target
        elif command[-2:] == ["start", "qsys-monitor.service"]:
            state["active"] = True
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)
    monkeypatch.setattr(
        entrypoint, "_write_record",
        lambda config, run_id, record: records.append(record) or tmp_path / "record.json",
    )
    args = argparse.Namespace(
        sha=target, component=component, artifact_sha256="e" * 64,
        run_id="release-web", actor="maintainer", repository="owner/repo",
        pr_number=396, dry_run=False,
    )

    assert entrypoint.component_deploy(
        args, {
            "production_repo": str(tmp_path), "test_record_root": str(tmp_path),
            "production_record_root": str(tmp_path / "records"),
        },
    ) == (1 if peer_drift or busy_after_stage else 0)
    validate_record(records[0])
    assert health_checks == ([True] if component == "web" else [])
    if component == "reboot-drill":
        assert idle_probes == (2 if busy_after_stage else 3)
        assert not any("systemctl" in c and any(v in c for v in ("start", "stop", "restart")) for c in commands)
    if busy_after_stage:
        assert state["component"] == previous
        assert json.loads(capsys.readouterr().out)["status"] == "failure"
        assert not any(entrypoint.GENERIC_COMPONENT_INSTALLER in c for c in commands)
        return
    if peer_drift:
        assert state["component"] == previous
        if component == "tushare-sync":
            assert restored_dropins == [tmp_path / "old-dropin"]
        assert json.loads(capsys.readouterr().out)["status"] == "rolled_back"
        return
    assert state["active"] == active
    assert set(entrypoint.COMPONENT_PROTECTED_PEERS[component]) == (
        {"backtest-worker"} if component == "web" else
        {"paper", "shadow-core", "web", "backtest-worker", "health-observer", "live-state-reader"}
        if component == "tushare-sync" else
        {"paper", "shadow-core", "web", "backtest-worker"}
    )
    for peer in entrypoint.COMPONENT_PROTECTED_PEERS[component]:
        assert records[0]["before"][f"{peer}-identity"] == worker_identity
        assert records[0]["after"][f"{peer}-identity"] == worker_identity
    assert records[0]["before"]["backtest-worker-identity"] == worker_identity
    assert records[0]["after"]["backtest-worker-identity"] == worker_identity
    assert any(
        check["name"] == "backtest-worker-continuity"
        for check in records[0]["checks"]
    )
    assert json.loads(capsys.readouterr().out)["status"] == "success"


def test_component_activation_failure_rolls_back_and_preserves_live_identity(
    simulated_component, monkeypatch, tmp_path, capsys,
) -> None:
    entrypoint = _production_entrypoint_module()
    simulated_component(entrypoint)
    target = "a" * 40
    production = "b" * 40
    previous = "c" * 40
    live = {"pid": "42", "started_monotonic": "99", "repo_sha": production}
    records = []
    monkeypatch.setattr(entrypoint, "_branch", lambda repo: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda repo: False)
    monkeypatch.setattr(entrypoint, "_head", lambda repo: production)
    monkeypatch.setattr(entrypoint, "_fetch_and_validate_target", lambda repo, sha: "d" * 40)
    monkeypatch.setattr(entrypoint, "_successful_test_run", lambda config, tree: "test-1")
    monkeypatch.setattr(entrypoint, "_current_component_sha", lambda component: previous)
    monkeypatch.setattr(entrypoint, "_active", lambda unit, repo: unit == "qsys-live-core.service")
    monkeypatch.setattr(entrypoint, "_unit_identity_token", lambda *a: "stable-peer")
    monkeypatch.setattr(entrypoint, "_live_identity", lambda repo: dict(live))
    monkeypatch.setattr(entrypoint, "_live_preflight", lambda repo: None)
    monkeypatch.setattr(entrypoint, "_fingerprints", lambda config, repo: {"linux": "f"})
    monkeypatch.setattr(
        entrypoint, "_receive_component_archive",
        lambda digest, root: root / "component.zip",
    )
    monkeypatch.setattr(entrypoint, "_extract_component_archive", lambda *args: None)
    monkeypatch.setattr(entrypoint, "_verify_component_release", lambda *args: None)
    monkeypatch.setattr(entrypoint, "_stage_component_release", lambda *args: tmp_path / target)
    monkeypatch.setattr(entrypoint, "_rollback_component", lambda *args: True)

    def fake_run(command, **kwargs):
        if entrypoint.GENERIC_COMPONENT_INSTALLER in [str(item) for item in command]:
            raise subprocess.CalledProcessError(1, command, stderr="activation failed")
        return subprocess.CompletedProcess(command, 0, "", "")

    def write_record(config, run_id, record):
        records.append(record)
        return tmp_path / "record.json"

    monkeypatch.setattr(entrypoint, "_run", fake_run)
    monkeypatch.setattr(entrypoint, "_write_record", write_record)
    args = argparse.Namespace(
        sha=target, component="catalog-verify", artifact_sha256="e" * 64,
        run_id="release-rollback", actor="maintainer", repository="owner/repo",
        pr_number=366, dry_run=False,
    )

    assert entrypoint.component_deploy(
        args, {
            "production_repo": str(tmp_path), "test_record_root": str(tmp_path),
            "production_record_root": str(tmp_path / "records"),
        },
    ) == 1

    validate_record(records[0])
    assert records[0]["status"] == "rolled_back"
    assert records[0]["before"] == records[0]["after"]
    assert records[0]["rollback_targets"] == {"catalog-verify": previous}
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "rolled_back"
    assert "activation failed" in result["error"]


def test_windows_plans_are_merged_from_each_windows_baseline() -> None:
    entrypoint = _production_entrypoint_module()
    first = {
        "changed_paths": ["src/a.py"], "ignored_paths": [],
        "components": ["windows-agent"], "nodes": ["windows"],
        "linux_units": [], "windows_apps": ["live_app"],
        "windows_tasks": ["qsys-agent-shadow"],
        "health_checks": ["agent-heartbeat"], "unknown_paths": [],
    }
    second = {
        "changed_paths": ["src/b.py"], "ignored_paths": [],
        "components": ["windows-gateway"], "nodes": ["windows"],
        "linux_units": [], "windows_apps": ["paper_app"],
        "windows_tasks": ["qsys-market-gateway"],
        "health_checks": ["market-heartbeat"], "unknown_paths": [],
    }

    merged = entrypoint._merge_plans([first, second])

    assert merged["components"] == ["windows-agent", "windows-gateway"]
    assert merged["windows_apps"] == ["live_app", "paper_app"]
    assert entrypoint._validate_windows_components(merged, ["auto"]) == [
        "windows-agent", "windows-gateway",
    ]


def test_failure_injection_requires_explicit_drill_identity() -> None:
    entrypoint = _production_entrypoint_module()
    valid = argparse.Namespace(
        failure_point="linux-health", run_id="drill-156-linux",
        drill_confirmation="DRILL_ROLLBACK",
    )

    entrypoint._validate_drill(valid, expected="linux-health")
    valid.run_id = "release-156-linux"
    with pytest.raises(ValueError, match="requires a drill run-id"):
        entrypoint._validate_drill(valid, expected="linux-health")


def test_success_history_indexes_latest_ten_and_last_thirty_days(tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    root = tmp_path / "github"
    now = datetime.now(UTC)
    for index in range(12):
        folder = root / f"release-{index}"
        folder.mkdir(parents=True)
        completed = now - timedelta(days=index * 4)
        (folder / "record.json").write_text(json.dumps({
            "run_id": f"release-{index}", "status": "success",
            "completed_at": completed.isoformat(), "source_sha": f"{index:040x}",
            "after": {"linux": f"{index:040x}"},
        }), encoding="utf-8")
    failed = root / "failed"
    failed.mkdir()
    (failed / "record.json").write_text(json.dumps({
        "run_id": "failed", "status": "failure", "completed_at": now.isoformat(),
    }), encoding="utf-8")

    history = entrypoint.deployment_history({"production_record_root": str(root)})

    assert len(history["latest_successes"]) == 10
    assert [item["run_id"] for item in history["latest_successes"][:2]] == [
        "release-0", "release-1",
    ]
    assert all(
        datetime.fromisoformat(item["completed_at"]) >= now - timedelta(days=30)
        for item in history["successes_within_30_days"]
    )
    assert history["policy"] == {
        "minimum_successes": 10, "minimum_days": 30, "records_pruned": False,
    }


def test_systemd_artifact_mapping_is_explicit_and_excludes_site_templates(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    unit_root = tmp_path / "etc" / "systemd" / "system"
    qsys_etc = tmp_path / "etc" / "qsys"
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", unit_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", qsys_etc)

    assert entrypoint._systemd_targets("deploy/systemd/qsys-daily-archive.timer") == (
        unit_root / "qsys-daily-archive.timer",
    )
    assert entrypoint._systemd_targets("deploy/systemd/qsys-market-data.env") == (
        qsys_etc / "market-data.env",
    )
    assert entrypoint._systemd_targets(
        "deploy/systemd/qsys-limit-up-shadow-web.conf"
    ) == (
        unit_root / "qsys-monitor.service.d" / "limit-up-shadow.conf",
    )
    assert entrypoint._systemd_targets(
        "deploy/systemd/qsys-zz-limit-up-shadow-web.conf"
    ) == (
        unit_root / "qsys-monitor.service.d" / "zz-limit-up-shadow.conf",
    )
    assert entrypoint._systemd_targets("deploy/systemd/qsys-web-test.service") == ()
    assert entrypoint._systemd_targets("deploy/systemd/qsys-shadow-core.service") == ()
    assert entrypoint._systemd_targets("deploy/systemd/qsys-live-core.service") == ()
    assert len(entrypoint._systemd_targets("deploy/systemd/qsys-market-data.conf")) == 4


def test_systemd_artifacts_only_include_changed_deployable_files(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    changed = source_root / "qsys-example.timer"
    changed.write_text("[Timer]\nOnCalendar=09:24\n", encoding="utf-8")
    unrelated = source_root / "qsys-unrelated.service"
    unrelated.write_text("[Service]\nExecStart=/bin/false\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")

    artifacts = entrypoint._systemd_artifacts(
        repo, ["deploy/systemd/qsys-example.timer"],
    )

    assert artifacts == {target_root / changed.name: changed}
    assert target_root / unrelated.name not in artifacts


def test_limit_up_shadow_web_dropin_restarts_monitor(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    unit_root = tmp_path / "etc" / "systemd" / "system"
    source = tmp_path / "zz-limit-up-shadow.conf"
    source.write_text("[Service]\nReadOnlyPaths=/data/qsys/var-prod\n", encoding="utf-8")
    target = unit_root / "qsys-monitor.service.d" / source.name
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", unit_root)

    assert entrypoint._systemd_restart_units({target: source}) == [
        "qsys-monitor.service",
    ]


def test_limit_up_shadow_web_dropin_verifies_effective_execstart(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    target = (
        tmp_path / "qsys-monitor.service.d" / "zz-limit-up-shadow.conf"
    )
    target.parent.mkdir(parents=True)
    target.write_text("[Service]\n", encoding="utf-8")
    artifacts = {target: target}

    def effective(command, *, cwd, check=True):
        return subprocess.CompletedProcess(
            command, 0,
            "python scripts/run_monitor.py "
            "--limit-up-shadow-state /data/qsys/var-prod/limit-up-shadow.sqlite3 "
            "--limit-up-research-run /data/qsys/research/issue-210/run-20261010\n",
            "",
        )

    monkeypatch.setattr(entrypoint, "_run", effective)
    entrypoint._verify_systemd_artifacts(artifacts, [], {}, tmp_path)

    def overridden(command, *, cwd, check=True):
        return subprocess.CompletedProcess(
            command, 0, "python scripts/run_monitor.py\n", "",
        )

    monkeypatch.setattr(entrypoint, "_run", overridden)
    with pytest.raises(ValueError, match="effective ExecStart lacks"):
        entrypoint._verify_systemd_artifacts(artifacts, [], {}, tmp_path)


def test_systemd_artifacts_fail_closed_for_only_excluded_template(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    source_root = tmp_path / "repo" / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    (source_root / "qsys-shadow-core.service").write_text(
        "[Service]\nExecStart=/bin/true\n", encoding="utf-8",
    )
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", tmp_path / "etc")

    with pytest.raises(ValueError, match="no deployable production artifact changed"):
        entrypoint._systemd_artifacts(
            tmp_path / "repo", ["deploy/systemd/qsys-shadow-core.service"],
        )


def test_systemd_preview_reports_dynamic_restart_and_inactive_units(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    source = tmp_path / "source.timer"
    source.write_text("[Timer]\nOnCalendar=09:24\n", encoding="utf-8")
    active_target = tmp_path / "qsys-active.timer"
    inactive_target = tmp_path / "qsys-inactive.timer"
    active_target.write_text("[Timer]\nOnCalendar=08:58\n", encoding="utf-8")
    inactive_target.write_text("[Timer]\nOnCalendar=08:58\n", encoding="utf-8")
    artifacts = {active_target: source, inactive_target: source}
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", tmp_path)
    monkeypatch.setattr(entrypoint, "_systemd_artifacts", lambda repo, paths: artifacts)
    monkeypatch.setattr(entrypoint, "_active", lambda unit, repo: unit == active_target.name)

    def fake_run(command, *, cwd, check=True):
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)

    preview = entrypoint._preview_systemd(
        tmp_path, "a" * 40, ["deploy/systemd/qsys-active.timer"],
    )

    assert preview == {
        "targets": sorted((str(active_target), str(inactive_target))),
        "restart_units": [active_target.name],
        "inactive_units": [inactive_target.name],
        "enable_units": [],
    }


def test_systemd_verify_rejects_repository_unit_not_installed_to_etc(tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    source = tmp_path / "repo.timer"
    target = tmp_path / "etc.timer"
    source.write_text("OnCalendar=09:24\n", encoding="utf-8")
    target.write_text("OnCalendar=08:58\n", encoding="utf-8")

    with pytest.raises(ValueError, match="differs from target"):
        entrypoint._verify_systemd_artifacts({target: source}, [], {}, tmp_path)


def _fake_systemd_run(command, *, cwd, check=True, env=None):
    if command[:4] == ["sudo", "-n", "install", "-D"]:
        source, target = Path(command[-2]), Path(command[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        return subprocess.CompletedProcess(command, 0, "", "")
    if command[:4] == ["sudo", "-n", "rm", "-f"]:
        Path(command[-1]).unlink(missing_ok=True)
        return subprocess.CompletedProcess(command, 0, "", "")
    if command[:2] == ["systemctl", "is-active"]:
        return subprocess.CompletedProcess(command, 0, "active\n", "")
    if command[:2] == ["systemctl", "show"]:
        value = ("" if "--property=ReadWritePaths" in command else
                 "loaded\n" if "--property=LoadState" in command else "simple\n")
        return subprocess.CompletedProcess(command, 0, value, "")
    return subprocess.CompletedProcess(command, 0, "", "")


@pytest.mark.parametrize("fail_at", [None, 1, 2])
def test_systemd_verify_uses_existing_generated_units_and_fails_closed(
    monkeypatch, tmp_path, fail_at,
) -> None:
    entrypoint = _production_entrypoint_module()
    source = tmp_path / "deploy/systemd/qsys-example.service"
    source.parent.mkdir(parents=True)
    source.write_text("[Service]\nExecStart=/bin/true\n")
    target = tmp_path / "etc/systemd/system" / source.name
    target.parent.mkdir(parents=True)
    old = b"[Service]\nExecStart=/bin/false\n"
    target.write_bytes(old)
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target.parent)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc/qsys")
    monkeypatch.setenv("SYSTEMD_UNIT_PATH", "/untrusted")
    parent = dict(os.environ)
    expected = {
        **parent,
        "SYSTEMD_UNIT_PATH": (
            "/etc/systemd/system:/run/systemd/system:/run/systemd/generator:"
            "/usr/local/lib/systemd/system:/lib/systemd/system:/usr/lib/systemd/system"
        ),
    }
    calls = []

    def run(command, *, cwd, check=True, env=None):
        if command[0] == "systemd-analyze":
            assert command == ["systemd-analyze", "verify", str(target)]
            assert check is True and env == expected
            calls.append(command)
            if len(calls) == fail_at:
                raise subprocess.CalledProcessError(1, command, stderr="missing mount")
        else:
            assert env is None
        return _fake_systemd_run(command, cwd=cwd, check=check, env=env)

    monkeypatch.setattr(entrypoint, "_run", run)
    config = {"production_record_root": str(tmp_path / "records/github")}
    args = (config, tmp_path, "github-generator", [str(source.relative_to(tmp_path))])
    if fail_at is None:
        result, _ = entrypoint._apply_systemd(*args)
        assert result["status"] == "passed"
        assert target.read_bytes() == source.read_bytes()
    else:
        with pytest.raises(entrypoint.SystemdApplyError, match="rollback=succeeded"):
            entrypoint._apply_systemd(*args)
        assert target.read_bytes() == old
    assert len(calls) == (fail_at or 2)
    assert dict(os.environ) == parent


def test_systemd_apply_installs_reloads_verifies_and_preserves_backup(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    source = source_root / "qsys-example.timer"
    source.write_text("[Timer]\nOnCalendar=09:24\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    target_root.mkdir(parents=True)
    target = target_root / source.name
    target.write_text("[Timer]\nOnCalendar=08:58\n", encoding="utf-8")
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_run", _fake_systemd_run)
    config = {"production_record_root": str(tmp_path / "records" / "github")}

    check, backup = entrypoint._apply_systemd(
        config, repo, "github-1", ["deploy/systemd/qsys-example.timer"],
    )

    assert check["name"] == "systemd-verify" and check["status"] == "passed"
    assert target.read_bytes() == source.read_bytes()
    assert (backup / target.relative_to("/")).read_text(encoding="utf-8").endswith(
        "OnCalendar=08:58\n"
    )
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["active_units"] == {"qsys-example.timer": True}
    assert manifest["enabled_units"] == {"qsys-example.timer": False}


def test_systemd_apply_enables_and_starts_declared_new_timer(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    source = source_root / "qsys-new.timer"
    source.write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    state = {"active": False, "enabled": False}
    commands: list[list[str]] = []

    def fake_run(command, *, cwd, check=True, env=None):
        commands.append(command)
        if command[:4] == ["sudo", "-n", "install", "-D"]:
            target = Path(command[-1])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(command[-2]), target)
        elif command[:5] == ["sudo", "-n", "systemctl", "enable", "--now"]:
            state.update(active=True, enabled=True)
        elif command[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(command, 0, "loaded\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "SYSTEMD_ENABLE_ON_INSTALL", frozenset({source.name}))
    monkeypatch.setattr(entrypoint, "_active", lambda unit, cwd: state["active"])
    monkeypatch.setattr(entrypoint, "_enabled", lambda unit, cwd: state["enabled"])
    monkeypatch.setattr(entrypoint, "_run", fake_run)

    check, backup = entrypoint._apply_systemd(
        {"production_record_root": str(tmp_path / "records" / "github")},
        repo,
        "github-enable",
        ["deploy/systemd/qsys-new.timer"],
    )

    assert check["status"] == "passed"
    assert ["sudo", "-n", "systemctl", "enable", "--now", source.name] in commands
    assert state == {"active": True, "enabled": True}
    manifest = json.loads((backup / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["active_units"] == {source.name: False}
    assert manifest["enabled_units"] == {source.name: False}


def test_systemd_apply_failure_restores_new_timer_disabled_and_inactive(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    source = source_root / "qsys-new.timer"
    source.write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    state = {"active": False, "enabled": False}
    failed = False

    def fake_run(command, *, cwd, check=True, env=None):
        nonlocal failed
        if command[:4] == ["sudo", "-n", "install", "-D"]:
            target = Path(command[-1])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(command[-2]), target)
        elif command[:4] == ["sudo", "-n", "rm", "-f"]:
            Path(command[-1]).unlink(missing_ok=True)
        elif command[:5] == ["sudo", "-n", "systemctl", "enable", "--now"]:
            state.update(active=True, enabled=True)
        elif command[:4] == ["sudo", "-n", "systemctl", "disable"]:
            state["enabled"] = False
        elif command[:4] == ["sudo", "-n", "systemctl", "stop"]:
            state["active"] = False
        elif command[0] == "systemd-analyze" and not failed:
            failed = True
            raise subprocess.CalledProcessError(1, command, stderr="invalid unit")
        elif command[:2] == ["systemctl", "show"]:
            return subprocess.CompletedProcess(command, 0, "loaded\n", "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "SYSTEMD_ENABLE_ON_INSTALL", frozenset({source.name}))
    monkeypatch.setattr(entrypoint, "_active", lambda unit, cwd: state["active"])
    monkeypatch.setattr(entrypoint, "_enabled", lambda unit, cwd: state["enabled"])
    monkeypatch.setattr(entrypoint, "_run", fake_run)

    with pytest.raises(RuntimeError, match="rollback=succeeded"):
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            "github-enable-failure",
            ["deploy/systemd/qsys-new.timer"],
        )

    assert state == {"active": False, "enabled": False}
    assert not (target_root / source.name).exists()


def test_systemd_verify_failure_restores_installed_files(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    source = source_root / "qsys-example.service"
    source.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    target_root.mkdir(parents=True)
    target = target_root / source.name
    old = b"[Service]\nExecStart=/bin/false\n"
    target.write_bytes(old)
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    failed = False

    def fail_verify_once(command, *, cwd, check=True, env=None):
        nonlocal failed
        result = _fake_systemd_run(command, cwd=cwd, check=check, env=env)
        if command[0] == "systemd-analyze" and not failed:
            failed = True
            raise subprocess.CalledProcessError(1, command, stderr="invalid unit")
        return result

    monkeypatch.setattr(entrypoint, "_run", fail_verify_once)
    config = {"production_record_root": str(tmp_path / "records" / "github")}

    with pytest.raises(RuntimeError, match="rollback=succeeded"):
        entrypoint._apply_systemd(
            config, repo, "github-2", ["deploy/systemd/qsys-example.service"],
        )
    assert target.read_bytes() == old


def _strict_systemd_runner(
    target_root: Path,
    *,
    commands: list[list[str]],
    props_by_unit: dict[str, dict[str, str]],
    active_units: set[str] | None = None,
    enabled_units: set[str] | None = None,
    runtime_enabled_units: set[str] | None = None,
    jobs_by_unit: dict[str, str] | None = None,
    show_rc_by_unit: dict[str, int] | None = None,
    jobs_rc_by_unit: dict[str, int] | None = None,
    post_delete_props: dict[str, dict[str, str]] | None = None,
):
    active_set = set(active_units or ())
    enabled_set = set(enabled_units or ())
    runtime_enabled_set = set(runtime_enabled_units or ())
    jobs_map = dict(jobs_by_unit or {})
    show_rc = dict(show_rc_by_unit or {})
    jobs_rc = dict(jobs_rc_by_unit or {})
    post_props = dict(post_delete_props or {})

    def fake_run(command: list[str], *, cwd, check: bool = True, env=None):
        commands.append(list(command))
        if command[:4] == ["sudo", "-n", "install", "-D"]:
            target = Path(command[-1])
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(command[-2]), target)
            if "-m" in command:
                mode_str = command[command.index("-m") + 1]
                os.chmod(target, int(mode_str, 8))
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["sudo", "-n", "rm", "-f"]:
            Path(command[-1]).unlink(missing_ok=True)
            return subprocess.CompletedProcess(command, 0, "", "")
        if command == ["sudo", "-n", "systemctl", "daemon-reload"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["sudo", "-n", "systemctl", "restart"]:
            active_set.add(command[4])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["sudo", "-n", "systemctl", "stop"]:
            active_set.discard(command[4])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:5] == ["sudo", "-n", "systemctl", "enable", "--now"]:
            active_set.add(command[5])
            enabled_set.add(command[5])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["sudo", "-n", "systemctl", "enable"]:
            enabled_set.add(command[4])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:5] == ["sudo", "-n", "systemctl", "disable", "--runtime"]:
            runtime_enabled_set.discard(command[5])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:4] == ["sudo", "-n", "systemctl", "disable"]:
            enabled_set.discard(command[4])
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["systemd-analyze", "verify"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["systemctl", "is-active"]:
            unit = command[2]
            is_act = unit in active_set
            return subprocess.CompletedProcess(command, 0 if is_act else 3, "active\n" if is_act else "inactive\n", "")
        if command[:2] == ["systemctl", "is-enabled"]:
            unit = command[2]
            if unit in enabled_set:
                return subprocess.CompletedProcess(command, 0, "enabled\n", "")
            if unit in runtime_enabled_set:
                return subprocess.CompletedProcess(command, 0, "enabled-runtime\n", "")
            return subprocess.CompletedProcess(command, 1, "disabled\n", "")
        if command[:2] == ["systemctl", "list-jobs"]:
            unit = command[-1]
            rc = jobs_rc.get(unit, 0)
            return subprocess.CompletedProcess(command, rc, jobs_map.get(unit, ""), "")
        if command[:2] == ["systemctl", "show"]:
            unit = command[2]
            rc = show_rc.get(unit, 0)
            if rc != 0:
                return subprocess.CompletedProcess(command, rc, "", "dbus error")
            if "--value" in command:
                prop = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--property="))
                if prop == "ReadWritePaths":
                    return subprocess.CompletedProcess(command, 0, "", "")
                if prop == "LoadState":
                    loaded = (target_root / unit).exists()
                    return subprocess.CompletedProcess(command, 0, "loaded\n" if loaded else "not-found\n", "")
                if prop == "Type":
                    return subprocess.CompletedProcess(command, 0, "simple\n", "")
                if prop == "ActiveState":
                    return subprocess.CompletedProcess(
                        command, 0, "active\n" if unit in active_set else "inactive\n", "",
                    )
                if prop == "Unit":
                    return subprocess.CompletedProcess(
                        command, 0, f"{props_by_unit.get(unit, {}).get('Unit', '')}\n", "",
                    )
                raise AssertionError(f"unexpected --value property: {command}")
            prop_arg = next(arg.split("=", 1)[1] for arg in command if arg.startswith("--property="))
            req_props = prop_arg.split(",")
            unit_exists = (target_root / unit).exists() or (target_root / unit).is_symlink()
            base = {
                "Id": unit,
                "Names": unit,
                "Type": "simple",
                "LoadState": "loaded" if unit_exists else "not-found",
                "ActiveState": "active" if unit in active_set else "inactive",
                "SubState": "running" if unit in active_set else "dead",
                "UnitFileState": "enabled" if unit in enabled_set else ("disabled" if unit_exists else "not-found"),
                "FragmentPath": str(target_root / unit) if unit_exists else "",
                "TriggeredBy": "",
                "DropInPaths": "",
            }
            if unit_exists:
                base.update(props_by_unit.get(unit, {}))
            else:
                base.update(post_props.get(unit, {}))
            body = "\n".join(f"{k}={base[k]}" for k in req_props) + "\n"
            return subprocess.CompletedProcess(command, 0, body, "")
        raise AssertionError(f"unexpected command in strict systemd runner: {command}")

    return fake_run


def test_systemd_apply_deletes_retired_units_distinguishes_absent_and_verifies_kept(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    kept_source = source_root / "qsys-kept.timer"
    kept_source.write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")

    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    retired_service = target_root / "qsys-retired.service"
    kept_target = target_root / "qsys-kept.timer"
    retired_service.write_text("[Service]\nType=oneshot\nExecStart=/bin/true\n", encoding="utf-8")
    kept_target.write_text("[Timer]\nOnCalendar=19:30\n", encoding="utf-8")

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(
        target_root,
        commands=commands,
        props_by_unit={"qsys-retired.service": {"TriggeredBy": "qsys-retired.timer"}},
        active_units={"qsys-kept.timer"},
        enabled_units={"qsys-kept.timer"},
    )
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_run", runner)

    check, backup = entrypoint._apply_systemd(
        {"production_record_root": str(tmp_path / "records" / "github")},
        repo,
        "github-retire-ok",
        [
            "deploy/systemd/qsys-retired.service",
            "deploy/systemd/qsys-retired.timer",
            "deploy/systemd/qsys-kept.timer",
        ],
    )

    assert check["status"] == "passed"
    assert "removed 1 retired units (1 already absent)" in check["detail"]
    assert not retired_service.exists()
    assert kept_target.read_bytes() == kept_source.read_bytes()
    assert ["sudo", "-n", "systemctl", "restart", "qsys-kept.timer"] in commands
    assert ["sudo", "-n", "systemctl", "restart", "qsys-retired.timer"] not in commands
    assert ["sudo", "-n", "systemctl", "restart", "qsys-retired.service"] not in commands
    assert (backup / retired_service.relative_to("/")).is_file()


@pytest.mark.parametrize(
    ("case", "error_pattern"),
    [
        ("show_fail", "failed to query systemd properties"),
        ("jobs_fail", "failed to query systemd jobs"),
        ("mask_symlink", "symlink or mask"),
        ("zero_mask", "zero-byte mask"),
        ("masked_state", "masked systemd unit"),
        ("enabled_runtime", "UnitFileState=enabled-runtime"),
        ("runtime_wants", "enablement symlink"),
        ("alias_symlink", "enablement symlink"),
        ("activating", "non-inactive systemd unit"),
        ("failed", "non-inactive systemd unit"),
        ("queued", "queued jobs"),
        ("remaining_trigger", "trigger remains"),
        ("residual_dropin", "residual drop-in"),
        ("loaded_empty_fragment", "unexpected fragment"),
    ],
)
def test_systemd_retire_rejects_unsafe_or_unobservable_unit_with_zero_writes(
    monkeypatch, tmp_path, case: str, error_pattern: str,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    (repo / "deploy" / "systemd").mkdir(parents=True)
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    retired = target_root / "qsys-retired.service"
    original = b"[Service]\nType=oneshot\nExecStart=/bin/true\n"

    if case == "mask_symlink":
        retired.symlink_to("/dev/null")
    elif case == "zero_mask":
        retired.write_bytes(b"")
    else:
        retired.write_bytes(original)

    if case == "runtime_wants":
        wants = runtime_root / "multi-user.target.wants"
        wants.mkdir()
        (wants / retired.name).symlink_to(retired)
    elif case == "alias_symlink":
        (target_root / "qsys-alias.service").symlink_to(retired.name)
    elif case == "residual_dropin":
        dropin_dir = target_root / f"{retired.name}.d"
        dropin_dir.mkdir()
        (dropin_dir / "zz-isolated-release.conf").write_text("[Service]\n", encoding="utf-8")

    props: dict[str, dict[str, str]] = {}
    if case == "masked_state":
        props[retired.name] = {"LoadState": "masked", "UnitFileState": "masked"}
    elif case == "enabled_runtime":
        props[retired.name] = {"UnitFileState": "enabled-runtime"}
    elif case == "activating":
        props[retired.name] = {"ActiveState": "activating", "SubState": "start"}
    elif case == "failed":
        props[retired.name] = {"ActiveState": "failed", "SubState": "failed"}
    elif case == "remaining_trigger":
        props[retired.name] = {"TriggeredBy": "qsys-active.timer"}
    elif case == "loaded_empty_fragment":
        props[retired.name] = {"LoadState": "loaded", "FragmentPath": ""}

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(
        target_root,
        commands=commands,
        props_by_unit=props,
        jobs_by_unit={retired.name: "42 qsys-retired.service start waiting\n"} if case == "queued" else {},
        show_rc_by_unit={retired.name: 1} if case == "show_fail" else {},
        jobs_rc_by_unit={retired.name: 1} if case == "jobs_fail" else {},
    )
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_run", runner)

    with pytest.raises(ValueError, match=error_pattern):
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            f"github-retire-refuse-{case}",
            ["deploy/systemd/qsys-retired.service"],
        )
    # Zero write side effects: no sudo/rm/install issued, original target untouched.
    assert not any(cmd[0] == "sudo" for cmd in commands)
    if case == "mask_symlink":
        assert retired.is_symlink() and os.readlink(retired) == "/dev/null"
    elif case == "zero_mask":
        assert retired.read_bytes() == b""
    else:
        assert retired.read_bytes() == original


def test_systemd_retire_failure_restores_deleted_unit_with_original_mode_and_marks_rolled_back(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    (repo / "deploy" / "systemd").mkdir(parents=True)
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    retired = target_root / "qsys-retired.service"
    original = b"[Service]\nType=oneshot\nExecStart=/bin/true\n"
    retired.write_bytes(original)
    retired.chmod(0o640)

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(
        target_root,
        commands=commands,
        props_by_unit={},
        # Simulate another fragment on disk keeping the deleted unit loaded after rm.
        post_delete_props={retired.name: {"LoadState": "loaded"}},
    )
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_run", runner)

    with pytest.raises(entrypoint.SystemdApplyError, match="rollback=succeeded.*still loaded") as excinfo:
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            "github-retire-rollback",
            ["deploy/systemd/qsys-retired.service"],
        )
    assert excinfo.value.rolled_back is True
    assert retired.read_bytes() == original
    restore_installs = [cmd for cmd in commands if cmd[:4] == ["sudo", "-n", "install", "-D"]]
    assert restore_installs and "0640" in restore_installs[-1]


def test_platform_component_boundary_requires_migrated_legacy_dropin_removed_first(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    dropin_dir = tmp_path / "qsys-monitor.service.d"
    dropin_dir.mkdir(parents=True)
    owned = dropin_dir / "zz-isolated-release.conf"
    owned.write_text("[Service]\nExecStart=/opt/qsys/components/web/current/venv/bin/qsys-web\n", encoding="utf-8")
    legacy = dropin_dir / "zz-limit-up-shadow.conf"
    legacy.write_text("[Service]\nExecStart=\nExecStart=/old/cmd\n", encoding="utf-8")
    monkeypatch.setattr(
        entrypoint,
        "COMPONENT_RELEASES",
        {"web": {"dropin": str(owned), "dropin_lines": ["ExecStart=/opt/qsys/components/web/current/venv/bin/qsys-web"]}},
    )

    # While conflicting legacy drop-in still exists on disk, platform deletion is refused.
    with pytest.raises(ValueError, match="platform conflicts with isolated component web"):
        entrypoint._require_platform_component_boundary({legacy: None})
    # Once migrated off the node, deleting the retired repository source is permitted.
    legacy.unlink()
    entrypoint._require_platform_component_boundary({legacy: None})
    # Deleting the component-owned drop-in is always refused.
    with pytest.raises(ValueError, match="cannot replace component-owned drop-in"):
        entrypoint._require_platform_component_boundary({owned: None})


def test_deploy_blocks_systemd_dynamic_restart_or_enable_during_trading_window(
    monkeypatch, tmp_path,
) -> None:
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    repo.mkdir()
    sha = "a" * 40
    monkeypatch.setattr(entrypoint, "load_config", lambda: {"production_repo": str(repo)})
    monkeypatch.setattr(entrypoint, "_branch", lambda r: "main")
    monkeypatch.setattr(entrypoint, "_dirty", lambda r: False)
    monkeypatch.setattr(entrypoint, "_head", lambda r: sha)
    monkeypatch.setattr(entrypoint, "_fetch_and_validate_target", lambda r, s: "b" * 40)
    monkeypatch.setattr(entrypoint, "_successful_test_run", lambda c, t: 101)
    monkeypatch.setattr(entrypoint, "_plan", lambda r, b, s: {
        "components": ["linux-systemd"],
        "linux_units": [],
        "changed_paths": ["deploy/systemd/qsys-storage-report.timer"],
        "health_checks": ["preflight"],
        "unknown_paths": [],
        "deployable": True,
    })
    monkeypatch.setattr(entrypoint, "_restart_window", lambda r: {"restart_allowed": False, "reason": "trading"})
    monkeypatch.setattr(entrypoint, "_emergency_restart_authorization", lambda a: None)
    monkeypatch.setattr(entrypoint, "_resources", lambda c: {"ok": True})
    monkeypatch.setattr(entrypoint, "_rollback_ready", lambda c, b: True)
    monkeypatch.setattr(entrypoint, "_preview_systemd", lambda r, s, p: {
        "targets": ["/etc/systemd/system/qsys-storage-report.timer"],
        "restart_units": [],
        "inactive_units": ["qsys-storage-report.timer"],
        "enable_units": ["qsys-storage-report.timer"],
    })

    args = entrypoint.argparse.Namespace(
        sha=sha, components=["linux-systemd"], run_id="r-window",
        actor="tester", repository="wanlinruo/quant-trade", pr_number=1,
        dry_run=False, failure_point="none", emergency_restart_reason=None,
    )
    with pytest.raises(ValueError, match="prohibited during the trading window"):
        entrypoint.deploy(args, {
            "production_repo": str(repo),
            "production_record_root": str(tmp_path / "records"),
        })


def test_systemd_retire_prewrite_mask_race_refuses_without_overwriting_mask(
    monkeypatch, tmp_path,
) -> None:
    """Protect B-1: a mask introduced after backup and before rm must NOT be overwritten by rollback."""
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    (repo / "deploy" / "systemd").mkdir(parents=True)
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    retired = target_root / "qsys-retired.service"
    retired.write_text("[Service]\nType=oneshot\nExecStart=/bin/true\n", encoding="utf-8")

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(target_root, commands=commands, props_by_unit={})

    def inject_mask_during_prepare(artifacts, r):
        retired.unlink()
        retired.symlink_to("/dev/null")

    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_prepare_systemd_runtime", inject_mask_during_prepare)
    monkeypatch.setattr(entrypoint, "_run", runner)

    with pytest.raises(ValueError, match="symlink or mask"):
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            "github-mask-race",
            ["deploy/systemd/qsys-retired.service"],
        )
    assert retired.is_symlink() and os.readlink(retired) == "/dev/null"
    assert not any(cmd[0] == "sudo" for cmd in commands)


def test_systemd_rollback_disables_newly_installed_timer_before_removing_unit_file(
    monkeypatch, tmp_path,
) -> None:
    """Protect H-3: rollback disables/stops newly installed unit BEFORE rm so no dangling .wants link remains."""
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    source = source_root / "qsys-new.timer"
    source.write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(target_root, commands=commands, props_by_unit={})
    verify_calls = 0

    def fail_post_enable_verify(command: list[str], *, cwd, check: bool = True, env=None):
        nonlocal verify_calls
        if command[:2] == ["systemd-analyze", "verify"]:
            verify_calls += 1
            if verify_calls == 2:
                raise subprocess.CalledProcessError(1, command, stderr="post-enable check failed")
        return runner(command, cwd=cwd, check=check, env=env)

    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "SYSTEMD_ENABLE_ON_INSTALL", frozenset({source.name}))
    monkeypatch.setattr(entrypoint, "_run", fail_post_enable_verify)

    with pytest.raises(entrypoint.SystemdApplyError, match="rollback=succeeded"):
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            "github-disable-before-rm",
            ["deploy/systemd/qsys-new.timer"],
        )
    disable_idx = commands.index(["sudo", "-n", "systemctl", "disable", source.name])
    rm_idx = commands.index(["sudo", "-n", "rm", "-f", "--", str(target_root / source.name)])
    assert disable_idx < rm_idx
    assert not (target_root / source.name).exists()


def test_deployment_contract_changed_paths_emits_both_paths_on_rename(
    monkeypatch, tmp_path,
) -> None:
    """Protect H-6: git rename must emit both old and new paths so retired units are never skipped."""
    import importlib
    contract = importlib.import_module("scripts.deployment_contract")
    repo = tmp_path / "gitrepo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True)
    (repo / "old.service").write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    subprocess.run(["git", "add", "old.service"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "mv", "old.service", "new.service"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "rename"], cwd=repo, check=True)
    target = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

    monkeypatch.chdir(repo)
    paths = contract._changed_paths(base, target)
    assert paths == ["new.service", "old.service"] or set(paths) == {"old.service", "new.service"}


def test_systemd_apply_refuses_to_overwrite_existing_mask_symlink(
    monkeypatch, tmp_path,
) -> None:
    """Protect B-01: install path must never overwrite an existing /dev/null mask symlink."""
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    (source_root / "qsys-masked.timer").write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    masked = target_root / "qsys-masked.timer"
    masked.symlink_to("/dev/null")

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(target_root, commands=commands, props_by_unit={})
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_run", runner)

    with pytest.raises(ValueError, match="symlink or mask"):
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            "github-install-mask",
            ["deploy/systemd/qsys-masked.timer"],
        )
    assert masked.is_symlink() and os.readlink(masked) == "/dev/null"
    assert not any(cmd[0] == "sudo" for cmd in commands)


def test_systemd_apply_refuses_to_shadow_runtime_mask(monkeypatch, tmp_path) -> None:
    """Protect B-01: installing an /etc unit must not shadow a /run runtime mask."""
    entrypoint = _production_entrypoint_module()
    repo = tmp_path / "repo"
    source_root = repo / "deploy" / "systemd"
    source_root.mkdir(parents=True)
    (source_root / "qsys-runtime-masked.timer").write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    (runtime_root / "qsys-runtime-masked.timer").symlink_to("/dev/null")

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(target_root, commands=commands, props_by_unit={})
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "QSYS_ETC_ROOT", tmp_path / "etc" / "qsys")
    monkeypatch.setattr(entrypoint, "_run", runner)

    with pytest.raises(ValueError, match="shadow runtime mask"):
        entrypoint._apply_systemd(
            {"production_record_root": str(tmp_path / "records" / "github")},
            repo,
            "github-runtime-mask",
            ["deploy/systemd/qsys-runtime-masked.timer"],
        )
    assert not (target_root / "qsys-runtime-masked.timer").exists()
    assert not any(cmd[0] == "sudo" for cmd in commands)


def test_systemd_preview_rejects_active_retired_unit(monkeypatch, tmp_path) -> None:
    entrypoint = _production_entrypoint_module()
    target_root = tmp_path / "etc" / "systemd" / "system"
    runtime_root = tmp_path / "run" / "systemd" / "system"
    target_root.mkdir(parents=True)
    runtime_root.mkdir(parents=True)
    retired = target_root / "qsys-retired.timer"
    retired.write_text("[Timer]\nOnCalendar=19:35\n", encoding="utf-8")

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(
        target_root,
        commands=commands,
        props_by_unit={retired.name: {"ActiveState": "active", "SubState": "waiting"}},
        active_units={retired.name},
    )

    def preview_run(command: list[str], *, cwd, check: bool = True):
        if command[:2] == ["git", "worktree"]:
            return subprocess.CompletedProcess(command, 0, "", "")
        return runner(command, cwd=cwd, check=check)

    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", runtime_root)
    monkeypatch.setattr(entrypoint, "_systemd_artifacts", lambda repo, paths: {retired: None})
    monkeypatch.setattr(entrypoint, "_run", preview_run)

    with pytest.raises(ValueError, match="non-inactive systemd unit"):
        entrypoint._preview_systemd(
            tmp_path, "a" * 40, ["deploy/systemd/qsys-retired.timer"],
        )


def test_failed_deployment_rollback_restores_code_dependencies_and_service(monkeypatch, tmp_path) -> None:
    entrypoint = _entrypoint_module()
    calls: list[list[str]] = []

    def fake_run(command, *, cwd, check=True):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "active\n", "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)
    monkeypatch.setattr(entrypoint, "_healthy", lambda config, repo: True)
    monkeypatch.setattr(entrypoint, "_activate_web_release", lambda config, identity: True)
    config = {"uv_bin": "/opt/uv", "test_service": "qsys-web-test.service"}

    assert entrypoint._rollback(config, tmp_path, "b" * 40, "a" * 40) is True
    assert calls == [
        ["git", "reset", "--hard", "b" * 40],
        ["/opt/uv", "sync", "--frozen"],
        ["sudo", "-n", "systemctl", "restart", "qsys-web-test.service"],
    ]


def test_test_gateway_loads_deployer_from_exact_verified_target(monkeypatch, tmp_path) -> None:
    entrypoint = _entrypoint_module()
    sha = "a" * 40
    commands: list[list[str]] = []

    def fake_run(command, *, cwd, check=True):
        commands.append(command)
        stdout = sha if command == ["git", "rev-parse", "origin/test"] else "deployer\n"
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)

    assert entrypoint._target_deployer(tmp_path, sha) == "deployer\n"
    assert commands == [
        ["git", "fetch", "--no-tags", "origin", "test"],
        ["git", "rev-parse", "origin/test"],
        ["git", "show", f"{sha}:scripts/deploy_test_linux.sh"],
    ]


def test_test_gateway_rejects_deployer_from_moved_target(monkeypatch, tmp_path) -> None:
    entrypoint = _entrypoint_module()

    def fake_run(command, *, cwd, check=True):
        return subprocess.CompletedProcess(command, 0, "b" * 40, "")

    monkeypatch.setattr(entrypoint, "_run", fake_run)

    with pytest.raises(ValueError, match="origin/test is"):
        entrypoint._target_deployer(tmp_path, "a" * 40)


def test_rollback_health_wait_tolerates_service_startup(monkeypatch, tmp_path) -> None:
    entrypoint = _entrypoint_module()
    states = iter((False, False, True))
    sleeps: list[int] = []
    monkeypatch.setattr(entrypoint, "_healthy", lambda config, repo: next(states))
    monkeypatch.setattr(entrypoint.time, "sleep", sleeps.append)

    assert entrypoint._wait_healthy({}, tmp_path, attempts=3) is True
    assert sleeps == [1, 1]


def test_privileged_workflow_uses_trusted_main_controller() -> None:
    workflow = Path(".github/workflows/deploy-test.yml").read_text(encoding="utf-8")

    assert "github.event.workflow_run.event == 'push'" in workflow
    assert "github.event.workflow_run.head_branch == 'test'" in workflow
    assert "ref: main" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "TEST_DEPLOY_SSH_KEY" in workflow
    assert 'git fetch --no-tags origin "$BEFORE_SHA"' in workflow
    assert "Attest control-plane-only target" in workflow
    assert "scripts/release_evidence.py create-deployment" in workflow
    assert "CI_CHECK_SUITE_ID" in workflow
    assert 'record["source_tree"]' in workflow


def test_post_merge_alignment_is_evidence_bound_and_lease_safe() -> None:
    workflow = Path(".github/workflows/align-test-after-main.yml").read_text(
        encoding="utf-8",
    )

    assert "contents: write" in workflow
    assert 'merge_commit_sha == $main' in workflow
    assert "qsys-test-release-evidence" in workflow
    assert "scripts/release_evidence.py validate" in workflow
    assert "ci_check_suite_id" in workflow
    assert 'github_api_read.py select-ci-run' in workflow
    assert '"$REPOSITORY" "$PR_HEAD" pr' in workflow
    assert "record --environment test" in workflow
    assert "scripts/check_secrets.py" in workflow
    assert "scripts/check_repo_policy.py" in workflow
    assert '--force-with-lease="refs/heads/test:$PR_HEAD"' in workflow
    assert "actions: write" in workflow
    assert "gh workflow run ci.yml --ref test" in workflow


def test_pr_ci_reuses_valid_tree_evidence_or_runs_full_checks() -> None:
    workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert "reuse-evidence:" in workflow
    assert "ref: ${{ github.event.pull_request.base.sha }}" in workflow
    assert ".trusted-controller/scripts/verify_github_release_evidence.py" in workflow
    assert '--checkout "$GITHUB_WORKSPACE"' in workflow
    assert "Evidence unavailable or mismatched; full PR verification is required." in workflow
    assert "needs.reuse-evidence.outputs.reusable != 'true'" in workflow
    assert "Reuse full-suite evidence for the identical tree" in workflow
    assert "Reuse package evidence for the identical tree" in workflow


def test_production_workflow_is_manual_and_fail_closed() -> None:
    workflow = Path(".github/workflows/deploy-production-linux.yml").read_text(
        encoding="utf-8",
    )

    assert "workflow_dispatch:" in workflow
    assert "push:" not in workflow
    assert "ref: main" in workflow
    assert "DEPLOY_PRODUCTION" in workflow
    assert "git merge-base --is-ancestor" in workflow
    assert 'github_api_read.py select-ci-run' in workflow
    assert '"$GITHUB_REPOSITORY" "$pr_head" pr' in workflow
    assert "check-suites/$check_suite_id/check-runs?per_page=100" in workflow
    assert '.status == "completed" and .conclusion == "success"' in workflow
    assert "PRODUCTION_DEPLOY_SSH_KEY" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "production entrypoint lacks required deployment capabilities" in workflow
    assert "successful-release-index-v1" in workflow
    assert "release=$RELEASE_ID node=linux" in workflow
    assert "DRILL_ROLLBACK" in workflow


def test_windows_workflow_uses_only_the_linux_production_credential() -> None:
    workflow = Path(".github/workflows/deploy-production-windows.yml").read_text(
        encoding="utf-8",
    )

    assert "workflow_dispatch:" in workflow
    assert "push:" not in workflow
    assert "ref: main" in workflow
    assert "DEPLOY_WINDOWS" in workflow
    assert "windows-deploy" in workflow
    assert "PRODUCTION_DEPLOY_SSH_KEY" in workflow
    assert "WINDOWS_DEPLOY_SSH_KEY" not in workflow
    assert "cancel-in-progress: false" in workflow
    assert "set -euo pipefail" in workflow
    assert "jq -e '.ok == true' result.json" in workflow
    assert "production entrypoint lacks required deployment capabilities" in workflow
    assert "successful-release-index-v1" in workflow
    assert "windows-baseline-plan-v1" in workflow
    assert "release=$RELEASE_ID node=windows" in workflow
    assert "DRILL_ROLLBACK" in workflow


def test_component_workflow_streams_only_a_verified_artifact() -> None:
    workflow = Path(".github/workflows/deploy-production-component.yml").read_text(
        encoding="utf-8",
    )

    assert "workflow_dispatch:" in workflow
    assert "push:" not in workflow
    assert "DEPLOY_COMPONENT" in workflow
    assert "qsys-$COMPONENT-$TARGET_SHA" in workflow
    assert 'github_api_read.py select-ci-run' in workflow
    assert '"$GITHUB_REPOSITORY" "$TARGET_SHA" artifact' in workflow
    assert "actions/artifacts/$ARTIFACT_ID/zip" in workflow
    assert "component-deploy --sha $TARGET_SHA" in workflow
    assert "<component.zip" in workflow
    assert '.before["live-core-pid"] == .after["live-core-pid"]' in workflow
    assert '.before["live-core-started"] == .after["live-core-started"]' in workflow
    assert ".before.linux == .after.linux" in workflow
    assert "PRODUCTION_DEPLOY_SSH_KEY" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "backtest-worker|web|paper|shadow-core|live-core|live-state-reader|limit-up-board|reboot-drill|catalog-verify|service-checks|storage-report|ops-snapshot|daily-digest|health-observer|daily-archive|premarket-limits|tushare-sync" in workflow
    assert 'required = {"component-release-v15", "systemd-component-boundary-v1", "component-web-readiness-v1"}' in workflow
    assert 'entrypoint_version", 0) < 27' in workflow
    assert '.before["backtest-worker-identity"] == .after["backtest-worker-identity"]' in workflow
    assert '.before["shadow-core-identity"] == .after["shadow-core-identity"]' in workflow
    assert '.before["paper-identity"] == .after["paper-identity"]' in workflow
    assert '.before["web-identity"] == .after["web-identity"]' in workflow


def test_test_research_workflow_streams_ci_artifact_without_activation() -> None:
    workflow = Path(".github/workflows/stage-test-research-runner.yml").read_text(
        encoding="utf-8",
    )

    assert "workflow_dispatch:" in workflow
    assert "STAGE_TEST_RESEARCH" in workflow
    assert "qsys-research-$TARGET_SHA" in workflow
    assert "research-stage --sha $TARGET_SHA" in workflow
    assert "<research.zip" in workflow
    assert "ServerAliveInterval=30" in workflow
    assert "ServerAliveCountMax=30" in workflow
    assert "research-stage-v1" in workflow
    assert ".before.linux == .after.linux" in workflow
    assert "Runner activation: never performed" in workflow


def test_test_deploy_workflow_streams_exact_web_artifact() -> None:
    workflow = Path(".github/workflows/deploy-test.yml").read_text(encoding="utf-8")

    assert 'gh run download "$UPSTREAM_RUN_ID"' in workflow
    assert '--name "qsys-web-$TARGET_SHA"' in workflow
    assert "web-artifact-deploy-v1" in workflow
    assert "--artifact-sha256 $WEB_ARTIFACT_SHA256" in workflow
    assert "<web-release.zip" in workflow
    assert "Bootstrap exact trusted controller through N-1 gateway" in workflow
    assert 'CONTROLLER_SHA: ${{ steps.source.outputs.controller_sha }}' in workflow
    assert 'test "$TARGET_SHA" = "$CONTROLLER_SHA"' in workflow
    assert "lacks Web artifact capability for a non-bootstrap target" in workflow


def test_test_research_drill_is_manual_bounded_and_preserves_service_identity() -> None:
    workflow = Path(".github/workflows/drill-test-research-runner.yml").read_text(
        encoding="utf-8",
    )

    assert "workflow_dispatch:" in workflow
    assert "DRILL_TEST_RESEARCH" in workflow
    assert "research-drill --sha $TARGET_SHA" in workflow
    assert "research-drill-v1" in workflow
    assert "timeout-minutes: 45" in workflow
    assert "ServerAliveInterval=30" in workflow
    assert "ServerAliveCountMax=90" in workflow
    assert '.before["live-core"] == .after["live-core"]' in workflow
    assert '.before["test-web"] == .after["test-web"]' in workflow
    assert "Runner activation after drill: forbidden" in workflow


def test_production_entrypoint_installer_preserves_bootstrap_backup() -> None:
    installer = Path("scripts/install_production_deployment_entrypoint.sh").read_text(
        encoding="utf-8",
    )

    assert "/data/qsys/var-deployments/bootstrap-backups" in installer
    assert "cp -p" in installer
    assert "/etc/qsys/component-releases.json" in installer
    assert "deploy/component-releases.json" in installer
    assert installer.index("deploy/linux/production-deployment-entrypoint.json") < installer.index(
        "deploy/linux/qsys-production-deploy-entrypoint.py"
    )
    assert installer.index("deploy/component-releases.json") < installer.index(
        "deploy/linux/qsys-production-deploy-entrypoint.py"
    )


def test_windows_control_targets_both_independent_apps() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["scripts/check_agent_alive.py"], environment="production",
    )

    assert plan.components == ("linux-data-jobs", "windows-control")
    assert plan.windows_apps == ("paper_app",)
    assert plan.windows_tasks == ("qsys-watchdog",)


def test_windows_coordinator_config_is_readable_by_forced_command_user() -> None:
    installer = Path("scripts/install_windows_deployment_coordinator.sh").read_text(
        encoding="utf-8",
    )

    assert "-m 0644" in installer
    assert "-m 0600" not in installer


def test_test_deployment_verifies_web_release_and_supports_control_plane_bootstrap() -> None:
    script = Path("scripts/deploy_test_linux.sh").read_text(encoding="utf-8")

    assert 'if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then' in script
    assert 'web_release=${2:-}' in script
    assert 'artifact_mode=false' in script
    assert '"$web_release/spa_dist/build-info.json"' in script
    assert "test deployment already at target" not in script
    assert "http://127.0.0.1:8421/app/today" in script
    assert 'value.get("mode") == "production-read-only-preview"' in script
    assert 'value.get("candidate_sha") == sys.argv[1]' in script


def test_test_deployment_switches_to_the_verified_exact_sha() -> None:
    script = Path("scripts/deploy_test_linux.sh").read_text(encoding="utf-8")

    assert 'remote_sha=$(git rev-parse origin/test)' in script
    assert 'if [ "$remote_sha" != "$target_sha" ]; then' in script
    assert 'git reset --hard "$target_sha"' in script
    assert "git merge --ff-only" not in script


@pytest.mark.parametrize("case", [
    "absent", "active", "inactive", "empty", "directory", "symlink", "dangling", "verify_error",
])
def test_test_deployment_checks_generated_mount_before_install(tmp_path, case):
    script = Path("scripts/deploy_test_linux.sh").read_text(encoding="utf-8")
    path = "/run/systemd/generator/data-qsys.mount"
    start = script.index("data_mount=" + path)
    check = script[start:script.index("unit_changed=true", start)]
    mount = tmp_path / "data-qsys.mount"
    if case == "directory":
        mount.mkdir()
    elif case in {"symlink", "dangling"}:
        target = tmp_path / "other"
        if case == "symlink":
            target.write_text("[Mount]")
        mount.symlink_to(target)
    elif case != "absent":
        mount.write_text("" if case == "empty" else "[Mount]")
    for name, status in (("systemctl", 3 if case == "inactive" else 0),
                         ("systemd-analyze", 4 if case == "verify_error" else 0)):
        stub = tmp_path / name
        stub.write_text(f'#!/bin/sh\necho "{name} $*"\nexit {status}\n')
        stub.chmod(0o700)
    result = subprocess.run(
        ["/bin/sh", "-eu", "-c", check.replace(path, '"$mount"')],
        env={"PATH": str(tmp_path), "repo": "/repo", "mount": str(mount)},
        capture_output=True, text=True,
    )
    verify = "systemd-analyze verify /repo/deploy/systemd/qsys-web-test.service"
    expected = []
    if case == "absent":
        expected.append(verify)
    elif case in {"active", "inactive", "verify_error"}:
        expected.append("systemctl is-active --quiet data-qsys.mount")
        if case != "inactive":
            expected.append(f"{verify} {mount}")
    assert result.stdout.splitlines() == expected
    assert (result.returncode == 0) == (case in {"absent", "active"})


def test_test_deployment_installs_and_rolls_back_its_web_unit() -> None:
    script = Path("scripts/deploy_test_linux.sh").read_text(encoding="utf-8")

    assert 'unit_target=/etc/systemd/system/qsys-web-test.service' in script
    assert 'systemd-analyze verify "$repo/deploy/systemd/qsys-web-test.service"' in script
    assert '"$repo/deploy/systemd/qsys-web-test.service" "$unit_target"' in script
    assert '"$unit_backup_dir/qsys-web-test.service" "$unit_target"' in script
    assert 'rm -f -- "$unit_target"' in script
    assert 'cmp -s "$repo/deploy/systemd/qsys-web-test.service" "$unit_target"' in script
    assert "systemctl daemon-reload" in script
    assert "trap cleanup EXIT" in script
    assert "trap 'exit 143' TERM" in script
    unit = Path("deploy/systemd/qsys-web-test.service").read_text(encoding="utf-8")
    assert "QSYS_WEB_SPA_ROOT=/data/qsys-test/var/web-releases/current/spa_dist" in unit
    assert "--read-only-api-upstream http://127.0.0.1:8420" in unit
    entrypoint = Path("deploy/linux/qsys-deploy-entrypoint.py").read_text(encoding="utf-8")
    assert 'required_inaccessible.issubset(set(inaccessible))' in entrypoint


def test_test_plan_never_targets_windows() -> None:
    plan = DeploymentManifest.load(MANIFEST).plan(
        ["src/qsys/live/redis_transport.py", "scripts/run_agent.py"],
        environment="test",
    )

    assert plan.components == ("test-runtime",)
    assert plan.nodes == ("linux",)
    assert plan.linux_units == ("qsys-web-test.service",)
    assert plan.windows_apps == ()
    assert plan.windows_tasks == ()


def test_test_config_is_isolated_and_fingerprinted(tmp_path) -> None:
    test = _test_config(tmp_path / "test.toml")
    production = _production_config(tmp_path / "production.toml")

    result = validate_config(test, "test", against=production, hmac_key=b"node-key")

    assert result["ok"] is True
    assert result["errors"] == []
    assert set(result["fingerprints"]) == {"public_sha256", "private_hmac_sha256"}
    assert "test-secret" not in json.dumps(result)


def test_test_config_accepts_n_minus_one_optional_dispatch_stream(tmp_path) -> None:
    test = _test_config(tmp_path / "test.toml")
    test.write_text(
        test.read_text(encoding="utf-8").replace(
            'dispatch_status = "test:dispatch_status"\n', ""
        ),
        encoding="utf-8",
    )
    production = _production_config(tmp_path / "production.toml")

    result = validate_config(test, "test", against=production)

    assert result["ok"] is True
    assert result["errors"] == []


@pytest.mark.parametrize("value", ["evt:dispatch_status", "test:orders"])
def test_explicit_dispatch_stream_keeps_isolation_rules(tmp_path, value: str) -> None:
    path = _test_config(tmp_path / "test.toml")
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'dispatch_status = "test:dispatch_status"',
            f'dispatch_status = "{value}"',
        ),
        encoding="utf-8",
    )

    result = validate_config(path, "test")

    assert result["ok"] is False
    expected = "test: prefix" if value.startswith("evt:") else "must be unique"
    assert any(expected in error for error in result["errors"])


def test_test_config_rejects_a_production_stream_and_order_mode(tmp_path) -> None:
    path = _test_config(tmp_path / "test.toml")
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace('orders = "test:orders"', 'orders = "cmd:orders"')
        .replace('mode = "disabled"', 'mode = "live"')
        .replace("orders_enabled = false", "orders_enabled = true"),
        encoding="utf-8",
    )

    result = validate_config(path, "test")

    assert result["ok"] is False
    assert any("safety" in error for error in result["errors"])
    assert any("test: prefix" in error for error in result["errors"])


def test_config_requires_known_schema_version(tmp_path) -> None:
    path = _test_config(tmp_path / "test.toml")
    path.write_text(
        path.read_text(encoding="utf-8").replace("schema_version = 1", "schema_version = 2"),
        encoding="utf-8",
    )

    with pytest.raises(ContractError, match="schema_version must be 1"):
        validate_config(path, "test")


def test_cross_environment_collisions_are_rejected(tmp_path) -> None:
    production = _production_config(tmp_path / "production.toml")
    collision = _production_config(tmp_path / "collision.toml")

    result = validate_config(collision, "production", against=production)

    assert result["ok"] is False
    assert any("Redis endpoint" in error for error in result["errors"])
    assert any("stream names" in error for error in result["errors"])


def test_public_fingerprint_redacts_secrets_and_private_hmac_tracks_rotation() -> None:
    first = {"redis": {"host": "127.0.0.1", "password": "alpha"}}
    second = {"redis": {"host": "127.0.0.1", "password": "beta"}}

    a = config_fingerprints(first, hmac_key=b"node-only")
    b = config_fingerprints(second, hmac_key=b"node-only")

    assert a["public_sha256"] == b["public_sha256"]
    assert a["private_hmac_sha256"] != b["private_hmac_sha256"]
    assert "alpha" not in json.dumps(a)


def test_deployment_record_matches_the_versioned_contract() -> None:
    record = _record()

    validate_record(record)

    schema = json.loads(Path("deploy/record.schema.json").read_text(encoding="utf-8"))
    assert set(schema["required"]) == set(record)


def test_deployment_record_rejects_secret_shaped_fields() -> None:
    record = _record()
    record["before"]["password"] = "must-not-be-recorded"

    with pytest.raises(ContractError, match="sensitive key"):
        validate_record(record)


@pytest.mark.parametrize("unit", ["qsys-reboot-drill.service", "qsys-reboot-drill.timer"])
@pytest.mark.parametrize("state", ["active", "activating", "deactivating", "reloading", ""])
def test_reboot_release_refuses_busy_or_unknown_service_and_timer(monkeypatch, tmp_path, unit, state):
    entrypoint = _production_entrypoint_module()
    def probe(command, **kwargs):
        value = state if unit in command else "inactive"
        return subprocess.CompletedProcess(command, 0, value + "\n", "")
    monkeypatch.setattr(entrypoint, "_run", probe)
    with pytest.raises(ValueError, match="running or unknown"):
        entrypoint._require_idle_reboot_drill(tmp_path)


def test_reboot_component_never_encodes_execution_confirmation():
    import shlex
    from scripts.component_release_config import load_component_releases
    spec = load_component_releases(Path("."))["reboot-drill"]
    lines = spec["dropin_lines"]
    command = shlex.split(next(line for line in lines if line.startswith("ExecStart=/"))[10:])
    assert "--dry-run" in command
    assert not {"--execute", "--approved-day", "--approved-host", "--force"} & set(command)
    assert command[0] == spec["current"] + "/venv/bin/qsys-reboot-drill"
    assert command[command.index("--known-hosts") + 1] == "/etc/qsys/reboot-drill/known_hosts"
    assert command[command.index("--key") + 1] == "/etc/qsys/reboot-drill/windows-reboot"
    writes = [line for line in lines if line.startswith("ReadWritePaths=")]
    assert writes == ["ReadWritePaths=", "ReadWritePaths=/home/ubuntu/qsys/var/service-runs/reboot-drill",
                      "ReadWritePaths=/home/ubuntu/qsys/var/alerts/reboot-drill"]
    assert "User=qsys-reboot-drill" in lines
    assert "Group=qsys-reboot-drill" in lines
    assert {x["path"] for x in spec["state_directories"]} == {line.split("=", 1)[1] for line in writes[1:]}


def test_reboot_rollback_refuses_mutation_when_timer_resumes(monkeypatch, tmp_path):
    entrypoint = _production_entrypoint_module()
    commands = []
    def probe(command, **kwargs):
        commands.append(command)
        value = "active" if "qsys-reboot-drill.timer" in command else "inactive"
        return subprocess.CompletedProcess(command, 0, value + "\n", "")
    monkeypatch.setattr(entrypoint, "_run", probe)
    assert entrypoint._rollback_component("reboot-drill", "uninstalled", tmp_path) is False
    assert not any("sudo" in c for c in commands)


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("directive", ["ExecStart", "User", "ReadWritePaths", "ExecStartPre", "Environment"])
def test_platform_cannot_override_installed_component(monkeypatch, tmp_path, delete, directive):
    entrypoint = _production_entrypoint_module()
    dropin = tmp_path / "unit.service.d/zz-isolated-release.conf"
    dropin.parent.mkdir()
    dropin.write_text("[Service]\nExecStart=/immutable/current/bin/app\n")
    monkeypatch.setattr(entrypoint, "COMPONENT_RELEASES", {"example": {
        "dropin": str(dropin), "dropin_lines": ["ExecStart=", "Environment=BOUND=value"],
    }})
    other = dropin.parent / "zz-legacy.conf"
    other.write_text(f"[Service]\n{directive}=/legacy/checkout\n")
    with pytest.raises(ValueError, match="platform conflicts"):
        entrypoint._require_platform_component_boundary({other: None if delete else other})


def test_platform_preserves_legacy_and_base_unit_updates(monkeypatch, tmp_path):
    entrypoint = _production_entrypoint_module()
    dropin = tmp_path / "unit.service.d/zz-isolated-release.conf"
    dropin.parent.mkdir()
    monkeypatch.setattr(entrypoint, "COMPONENT_RELEASES", {"example": {
        "dropin": str(dropin), "dropin_lines": ["ExecStart="],
    }})
    legacy = dropin.parent / "zz-legacy.conf"
    legacy.write_text("[Service]\nExecStart=/shared/checkout\n")
    entrypoint._require_platform_component_boundary({legacy: legacy})
    dropin.write_text("[Service]\nExecStart=/immutable/current\n")
    base = tmp_path / "unit.service"
    base.write_text("[Service]\nExecStart=/shared/checkout\n")
    env = dropin.parent / "market-data.conf"
    env.write_text("[Service]\nEnvironment=MARKET_DATA=canonical\n")
    entrypoint._require_platform_component_boundary({base: base, env: env})
    with pytest.raises(ValueError, match="component-owned"):
        entrypoint._require_platform_component_boundary({dropin: None})


@pytest.mark.parametrize("preview", [True, False])
def test_platform_conflict_rejected_before_backup_or_restart(monkeypatch, tmp_path, preview):
    entrypoint = _production_entrypoint_module()
    calls = []
    monkeypatch.setattr(entrypoint, "_systemd_artifacts", lambda *args: {})
    def reject(_):
        raise ValueError("platform conflicts")
    monkeypatch.setattr(entrypoint, "_require_platform_component_boundary", reject)
    monkeypatch.setattr(entrypoint, "_run", lambda command, **kw:
                        calls.append(command) or subprocess.CompletedProcess(command, 0, "", ""))
    monkeypatch.setattr(entrypoint, "_backup_systemd", lambda *args: pytest.fail("backup reached"))
    with pytest.raises(ValueError, match="platform conflicts"):
        if preview:
            entrypoint._preview_systemd(tmp_path, "a" * 40, [])
        else:
            entrypoint._apply_systemd({}, tmp_path, "run-1", [])
    assert not any("sudo" in c or "systemctl" in c for c in calls)


@pytest.mark.parametrize("ready_after", [0, 3, None])
def test_component_web_readiness_retries_and_times_out(monkeypatch, ready_after):
    entrypoint = _production_entrypoint_module()
    clock = [0.0]
    probes = []
    monkeypatch.setattr(entrypoint.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(entrypoint.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds))

    def probe(config):
        probes.append(clock[0])
        return ready_after is not None and clock[0] >= ready_after

    monkeypatch.setattr(entrypoint, "_web_healthy", probe)
    assert entrypoint._wait_for_web_healthy({}, timeout_seconds=5) is (ready_after is not None)
    assert probes == ([0.0] if ready_after == 0 else list(range(4 if ready_after == 3 else 6)))
    assert clock[0] <= 5


def test_systemd_apply_prepares_archive_before_loading_inactive_oneshot(monkeypatch, tmp_path):
    entrypoint = _production_entrypoint_module()
    source = tmp_path / 'source.service'
    source.write_text('[Service]\nType=oneshot\nExecStart=/bin/true\n')
    unit_root = tmp_path / 'etc'
    target = unit_root / 'qsys-daily-archive.service'
    work = tmp_path / 'var' / 'daily-archive'
    records = tmp_path / 'var' / 'service-runs' / 'daily-archive'
    records.parent.mkdir(parents=True)
    monkeypatch.setattr(entrypoint, 'SYSTEMD_UNIT_ROOT', unit_root)
    monkeypatch.setattr(entrypoint, 'SYSTEMD_RUNTIME_DIRECTORIES', {target.name: (work, records)})
    monkeypatch.setattr(entrypoint, 'COMPONENT_RELEASES', {})
    monkeypatch.setattr(entrypoint, '_systemd_artifacts', lambda *a: {target: source})
    monkeypatch.setattr(entrypoint, '_active', lambda *a: False)
    monkeypatch.setattr(entrypoint, '_enabled', lambda *a: False)
    def run(command, *, cwd, check=True, env=None):
        if command[:4] == ['sudo', '-n', 'install', '-d']:
            Path(command[-1]).mkdir()
        if command[:4] == ['sudo', '-n', 'systemctl', 'daemon-reload']:
            assert work.is_dir() and records.is_dir()
        if '--property=ReadWritePaths' in command:
            return subprocess.CompletedProcess(command, 0, f'{work} {records}', '')
        return _fake_systemd_run(command, cwd=cwd, check=check, env=env)
    monkeypatch.setattr(entrypoint, '_run', run)
    result, _ = entrypoint._apply_systemd(
        {'production_record_root': str(tmp_path / 'records' / 'github')},
        tmp_path, 'archive-paths', ['deploy/systemd/qsys-daily-archive.service'])
    assert result['status'] == 'passed'


def test_systemd_runtime_rejects_missing_required_path_even_for_inactive_service(monkeypatch, tmp_path):
    entrypoint = _production_entrypoint_module()
    missing = tmp_path / 'missing'
    monkeypatch.setattr(entrypoint, '_run', lambda command, **kw:
        subprocess.CompletedProcess(command, 0, str(missing), ''))
    with pytest.raises(ValueError, match='required writable path missing'):
        entrypoint._verify_systemd_runtime('qsys-example.service', tmp_path)
    monkeypatch.setattr(entrypoint, '_run', lambda command, **kw:
        subprocess.CompletedProcess(command, 0, '-' + str(missing), ''))
    entrypoint._verify_systemd_runtime('qsys-example.service', tmp_path)


def test_systemd_runtime_preparation_refuses_redirected_parent(monkeypatch, tmp_path):
    entrypoint = _production_entrypoint_module()
    outside = tmp_path / 'outside'
    outside.mkdir()
    link = tmp_path / 'link'
    link.symlink_to(outside, target_is_directory=True)
    target = tmp_path / 'qsys-daily-archive.service'
    monkeypatch.setattr(entrypoint, 'SYSTEMD_UNIT_ROOT', tmp_path)
    monkeypatch.setattr(entrypoint, 'COMPONENT_RELEASES', {})
    monkeypatch.setattr(entrypoint, 'SYSTEMD_RUNTIME_DIRECTORIES', {target.name: (link / 'work',)})
    with pytest.raises(ValueError, match='symlink'):
        entrypoint._prepare_systemd_runtime({target: Path('source')}, tmp_path)
    assert not (outside / 'work').exists()


def test_production_workflow_requires_runtime_path_capability():
    workflow = Path('.github/workflows/deploy-production-linux.yml').read_text()
    assert '"systemd-runtime-paths-v1"' in workflow


@pytest.mark.parametrize("component", ["catalog-verify"])
def test_readonly_component_identity_never_inherits_workbench_write_group(component):
    from scripts.component_release_config import load_component_releases
    spec = load_component_releases(Path("."))[component]
    assert "Group=qsys-" + component in spec["dropin_lines"]
    assert "SupplementaryGroups=qsys-observers" in spec["dropin_lines"]
    assert not any("qsys-workbench" in line for line in spec["dropin_lines"]
                   if line.startswith(("Group=", "SupplementaryGroups=")))


def test_reboot_component_has_private_dry_only_baseline_transport():
    import json
    from pathlib import Path
    spec = json.loads(Path("deploy/component-releases.json").read_text())["components"]["reboot-drill"]
    lines = "\n".join(spec["dropin_lines"])
    assert "SupplementaryGroups=qsys-observers" in lines
    assert "--dry-run" in lines and "--win-transport readonly-baseline" in lines
    assert "--execute" not in lines
    assert "--config /etc/qsys/components/reboot-drill/deploy.toml" in lines
    assert "InaccessiblePaths=/home/ubuntu/qsys/config" in lines
    assert {p["mode"] for p in spec["state_directories"]} == {"0770"}


@pytest.mark.parametrize('failure', [None, 'binding', 'activation', 'peer'])
def test_live_target_record_uses_latest_binding_and_preserves_other_peers(simulated_component, monkeypatch, tmp_path, capsys, failure):
    entrypoint = _production_entrypoint_module()
    simulated_component(entrypoint)
    target, production = 'a'*40, 'b'*40
    state = {'active': True, 'current': 'uninstalled', 'pid': '42', 'started': '99', 'bound': False, 'latest': 0}
    records, calls = [], []
    for name, value in {'_branch': lambda repo:'main', '_dirty':lambda repo:False,
                        '_head':lambda repo:production, '_fetch_and_validate_target':lambda *a:'d'*40,
                        '_successful_test_run':lambda *a:'test-1', '_live_preflight':lambda *a:None,
                        '_fingerprints':lambda *a:{'linux':'f'},
                        '_require_live_release_ready':lambda *a,**kw:{'private_config_sha256':'f'*64,'private_strategy_sha256':'e'*64},
                        '_wait_live_ready':lambda *a:True,
                        '_receive_component_archive':lambda digest,root:root/'component.zip',
                        '_extract_component_archive':lambda *a:None, '_verify_component_release':lambda *a:None,
                        '_stage_component_release':lambda *a:None}.items():
        monkeypatch.setattr(entrypoint,name,value)
    monkeypatch.setattr(entrypoint,'_current_component_sha',lambda c:state['current'])
    monkeypatch.setattr(entrypoint,'_active',lambda unit,repo:state['active'])
    monkeypatch.setattr(entrypoint,'_live_identity',lambda repo:{'pid':state['pid'],'started_monotonic':state['started'],'repo_sha':production})
    monkeypatch.setattr(entrypoint,'_unit_identity_token',lambda unit,repo:'changed' if failure=='peer' and state['current']==target and unit=='qsys-monitor.service' else 'same')
    monkeypatch.setattr(entrypoint,'_write_record',lambda config,run_id,record:records.append(record) or tmp_path/'record.json')
    def rollback(component, previous, repo):
        state['current']=previous
        assert state['bound'] and state['latest']==2  # 恢复代码，绝不恢复旧状态。
        return True
    monkeypatch.setattr(entrypoint,'_rollback_component',rollback)
    def run(command, **kwargs):
        calls.append(command)
        if command[-2:]==['stop','qsys-live-core.service']:
            state['active']=False
        elif '--bind' in command:
            assert not state['active']
            state.update(bound=True, latest=1)
            if failure=='binding': raise ValueError('after-marker failure')
            return subprocess.CompletedProcess(command,0,json.dumps({'ok':True,'original_state_retained':True}),'')
        elif entrypoint.GENERIC_COMPONENT_INSTALLER in command:
            assert state['bound'] and not state['active']
            state.update(current=target,latest=2)
            if failure=='activation': raise ValueError('after-activation failure')
        elif command[-2:]==['start','qsys-live-core.service']:
            state.update(active=True,pid=str(int(state['pid'])+1),started=str(int(state['started'])+1))
        return subprocess.CompletedProcess(command,0,'','')
    monkeypatch.setattr(entrypoint,'_run',run)
    args=argparse.Namespace(sha=target,component='live-core',artifact_sha256='e'*64,run_id='live-release',actor='maintainer',repository='owner/repo',pr_number=503,dry_run=False)
    result=entrypoint.component_deploy(args,{'production_repo':str(tmp_path),'production_record_root':str(tmp_path/'records')})
    validate_record(records[0])
    assert result==(0 if failure is None else 1)
    assert records[0]['status']==('success' if failure is None else 'rolled_back')
    assert state['bound'] and state['latest']==(1 if failure=='binding' else 2)
    assert records[0]['before']['live-core-pid']!=records[0]['after']['live-core-pid']
    assert set(entrypoint.COMPONENT_PROTECTED_PEERS['live-core'])=={'paper','shadow-core','web','backtest-worker','health-observer'}
    if failure is None:
        assert any(c['name']=='live-core-transition' and c['status']=='passed' for c in records[0]['checks'])
        if shutil.which('jq'):
            workflow=Path('.github/workflows/deploy-production-component.yml').read_text()
            filter_text=chr(10).join(workflow.split("jq -e --arg sha",1)[1].splitlines()[1:]).split("' record.json",1)[0]
            def accepted(record,component):
                result=subprocess.run(['jq','-e','--arg','sha',target,'--arg','component',component,filter_text],input=json.dumps(record),text=True,capture_output=True)
                return result.returncode==0
            assert accepted(records[0],'live-core')
            changed=json.loads(json.dumps(records[0]))
            changed['after']['web-identity']='changed'
            assert not accepted(changed,'live-core')
            other=json.loads(json.dumps(records[0]))
            other['components']=['health-observer'];other['after']['health-observer']=target
            assert not accepted(other,'health-observer')  # 普通组件不得借Live例外改变PID。



def test_live_release_gate_blocks_trading_window_before_source_or_network(monkeypatch, tmp_path):
    e = _production_entrypoint_module()
    monkeypatch.setattr(e, '_restart_window', lambda repo:{'restart_allowed':False})
    monkeypatch.setattr(e, '_run', lambda *a,**kw:pytest.fail('blocked window must not run preparation'))
    with pytest.raises(ValueError, match='maintenance window'):
        e._require_live_release_ready(tmp_path, 'a'*40, initial=True)


def test_first_live_migration_requires_installed_consumers_but_upgrades_do_not_republish_shared_code(monkeypatch, tmp_path):
    e = _production_entrypoint_module()
    monkeypatch.setattr(e, '_restart_window', lambda repo:{'restart_allowed':True})
    critical=('src/qsys/live/state_binding.py','src/qsys/live/store.py','src/qsys/live/core_cli.py',
              'scripts/kill.py','scripts/prepare_live_core_release.py','src/qsys/webapp/live_kill_status.py')
    for relative in critical:
        path=tmp_path/relative;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('exact source\n')
    specs={}
    for name in ('web','daily-digest','health-observer','service-checks'):
        current=tmp_path/name;specs[name]={'current':str(current)}
        for module in ('live/state_binding.py','live/store.py','webapp/live_kill_status.py'):
            path=current/'venv/lib/python3.12/site-packages/qsys'/module
            path.parent.mkdir(parents=True,exist_ok=True);path.write_text('exact source\n')
    monkeypatch.setattr(e,'COMPONENT_RELEASES',specs)
    def run(command,**kw):
        value='exact source\n' if command[:2]==['git','show'] else json.dumps({'private_config_sha256':'f'*64,'private_strategy_sha256':'e'*64})
        return subprocess.CompletedProcess(command,0,value,'')
    monkeypatch.setattr(e,'_run',run)
    assert e._require_live_release_ready(tmp_path,'a'*40,initial=True)['private_config_sha256']=='f'*64
    (tmp_path/'web/venv/lib/python3.12/site-packages/qsys/live/store.py').unlink()
    with pytest.raises(ValueError,match='current production consumer'):
        e._require_live_release_ready(tmp_path,'a'*40,initial=True)
    # 已独立的组件正常升级不再依赖共享源码/四消费者逐字相同，保留稳定v1绑定。
    assert e._require_live_release_ready(tmp_path,'a'*40,initial=False)['private_config_sha256']=='f'*64


def test_restart_calendar_probe_has_budgets_and_runs_outside_checkout(monkeypatch,tmp_path):
    e=_production_entrypoint_module();seen=[]
    def run(command,**kw):
        seen.append((command,kw))
        code=command[command.index('-c')+1]
        compile(code,'restart-probe','exec')
        assert 'memory_limit_mb=128' in code and 'max_temp_directory_mb=128' in code
        assert 'rows.height != 1' in code and 'open_only=False' in code
        return subprocess.CompletedProcess(command,0,json.dumps({'checked_at':'2026-10-22T14:00:00+08:00','trading_day':True,'restart_allowed':False}),'')
    monkeypatch.setattr(e,'_run',run)
    assert not e._restart_window(tmp_path)['restart_allowed']
    assert seen[0][0][:6]==['nice','-n','10','ionice','-c3','timeout']
    assert seen[0][1]['cwd']==Path('/data/qsys/var-deployments')


def test_frontend_paths_belong_to_web_components() -> None:
    # 新前端源码随 web 组件发布；测试部署由可信 main 的 planner 规划，未分类路径会失败（#662）。
    manifest = DeploymentManifest.load(MANIFEST)
    prod = manifest.plan(
        ["frontend/src/main.tsx", "frontend/package-lock.json"],
        environment="production",
    )
    assert set(prod.components) == {"linux-web"}
    assert prod.unknown_paths == ()
    test = manifest.plan(["frontend/src/main.tsx"], environment="test")
    assert set(test.components) == {"test-runtime"}
    assert test.unknown_paths == ()


def test_ops_snapshot_component_is_read_only_and_writes_only_snapshot_dir() -> None:
    """#697：快照账号独立、只写快照目录；目录属组 qsys-observers 供 Web 只读。"""
    specs = json.loads(Path("deploy/component-releases.json").read_text(encoding="utf-8"))
    spec = specs["components"]["ops-snapshot"]
    assert spec["entrypoint"] == {"command": "qsys-ops-snapshot", "target": "qsys.ops.ops_snapshot:main"}
    assert spec["scan_roots"] == ["src/qsys/ops"]
    assert spec["state_directories"] == [{
        "path": "/home/ubuntu/qsys/var/ops-snapshots", "owner": "qsys-ops-snapshot",
        "group": "qsys-observers", "mode": "0750"}, {
        "path": "/home/ubuntu/qsys/var/security-snapshot", "owner": "root",
        "group": "qsys-observers", "mode": "0750"}]   # root 定时任务写安全结论（#697），快照账号只读
    lines = spec["dropin_lines"]
    assert "User=qsys-ops-snapshot" in lines and "Group=qsys-ops-snapshot" in lines
    writable = [line for line in lines if line.startswith("ReadWritePaths=") and line != "ReadWritePaths="]
    assert writable == ["ReadWritePaths=/home/ubuntu/qsys/var/ops-snapshots"]
    command = next(line for line in lines if line.startswith("ExecStart=/"))
    assert "--output /home/ubuntu/qsys/var/ops-snapshots" in command
    for forbidden in ("redis", "ssh", "deploy.toml", "var-deployments/github"):
        assert forbidden not in command.lower()
    # 只读发布控制面写出的公开摘要（#697），不读私有 record
    assert [a for a in command.split() if "var-deployments" in a] == ["/data/qsys/var-deployments/release-summary.json"]
    # 账号与组件激活前不得自动启用定时任务，否则会每分钟失败
    entrypoint = _production_entrypoint_module()
    assert "qsys-ops-snapshot.timer" not in entrypoint.SYSTEMD_ENABLE_ON_INSTALL
    assert "qsys-security-snapshot.timer" not in entrypoint.SYSTEMD_ENABLE_ON_INSTALL   # root 任务须单独授权启用


def test_release_summary_exposes_only_validated_public_fields(tmp_path) -> None:
    """#697：发布控制面写出的公开摘要只含白名单字段，畸形值记 null 或跳过，文件 0644。"""
    entrypoint = _production_entrypoint_module()
    root = tmp_path / "var-deployments" / "github"
    now = datetime.now(UTC)

    def record(name, **fields):
        folder = root / name
        folder.mkdir(parents=True)
        (folder / "record.json").write_text(json.dumps(fields), encoding="utf-8")

    record("web-new", run_id="web-new", status="success", completed_at=now.isoformat(),
           components=["web"], source_sha="b" * 40, pr_number=716,
           rollback_targets={"web": "a" * 40}, repository="owner/secret-repo", actor="someone",
           config_fingerprints={"web": "deadbeef"})
    record("web-old", run_id="web-old", status="success",
           completed_at=(now - timedelta(days=40)).isoformat(), components=["web"],
           source_sha="a" * 40, pr_number=700, rollback_targets={})
    record("web-failed", run_id="web-failed", status="failure", completed_at=now.isoformat(),
           components=["web"], source_sha="c" * 40)
    record("bad-sha", run_id="bad-sha", status="success", completed_at=now.isoformat(),
           components=["ops-snapshot", "not-a-component"], source_sha="xyz", pr_number=True,
           rollback_targets={"ops-snapshot": "../../etc"})
    record("bad id", run_id="bad id/../x", status="success", completed_at=now.isoformat(),
           components=["web"], source_sha="d" * 40)
    (root / "broken").mkdir()
    (root / "broken" / "record.json").write_text("{not json", encoding="utf-8")

    summary = entrypoint.release_summary({"production_record_root": str(root)})
    web = summary["components"]["web"]
    assert web["latest_success"] == {
        "run_id": "web-new", "completed_at": web["latest_success"]["completed_at"],
        "source_sha": "b" * 40, "pr_number": 716, "rollback_sha": "a" * 40,
        "checks": [], "attestation": None}
    # 失败发布保留在 recent_releases（#697），旧读者用的 recent_successes 不含失败
    assert [(i["run_id"], i["status"]) for i in web["recent_releases"]] in (
        [("web-new", "success"), ("web-failed", "failure")], [("web-failed", "failure"), ("web-new", "success")])
    assert [item["run_id"] for item in web["recent_successes"]] == ["web-new"]   # 40 天前的不在近 30 天
    bad = summary["components"]["ops-snapshot"]["latest_success"]
    assert bad["source_sha"] is None and bad["pr_number"] is None and bad["rollback_sha"] is None
    assert set(summary["components"]) == {"web", "ops-snapshot"}
    text = json.dumps(summary)
    for secret in ("secret-repo", "someone", "deadbeef", "fingerprint", "record.json"):
        assert secret not in text

    entrypoint._refresh_success_index({"production_record_root": str(root)})
    target = root.parent / "release-summary.json"
    assert json.loads(target.read_text(encoding="utf-8"))["components"]["web"]["latest_success"]["run_id"] == "web-new"
    assert target.stat().st_mode & 0o777 == 0o644
    assert (root.parent / "success-index.json").exists()


def test_deleted_legacy_web_paths_stay_classified_as_linux_web() -> None:
    """#662 删除 src/qsys/web 后，跨越该提交的计划（11-23 Windows 发布）不得把删除记录判为 unknown。"""
    manifest = DeploymentManifest.load(MANIFEST)
    plan = manifest.plan(["src/qsys/web/app.py", "src/qsys/web/templates/services.html"], environment="production")
    assert plan.unknown_paths == () and "linux-web" in plan.components


def test_attestation_is_validated_written_once_and_exposed(tmp_path) -> None:
    """#697：workflow 回执只给成功 record 写一次；摘要里带出回执与清洗后的检查项。"""
    import argparse
    entrypoint = _production_entrypoint_module()
    root = tmp_path / "var-deployments" / "github"
    folder = root / "web-r1"
    folder.mkdir(parents=True)
    now = datetime.now(UTC)
    (folder / "record.json").write_text(json.dumps({
        "run_id": "web-r1", "status": "success", "completed_at": now.isoformat(), "components": ["web"],
        "source_sha": "c" * 40, "checks": [
            {"name": "test-tree-evidence", "status": "passed", "detail": "/secret/path run=1"},
            {"name": "bad name with spaces", "status": "passed"}]}), encoding="utf-8")
    failed = root / "web-r0"
    failed.mkdir()
    (failed / "record.json").write_text(json.dumps({"run_id": "web-r0", "status": "failure",
        "completed_at": now.isoformat(), "components": ["web"], "source_sha": "d" * 40}), encoding="utf-8")
    config = {"production_record_root": str(root)}

    def ns(**kw):
        base = dict(run_id="web-r1", workflow_run_id="45140574847", deployment_id="7994114972",
                    main_sha="c" * 40, whitelist_sha256="e" * 64)
        return argparse.Namespace(**(base | kw))

    for bad in (dict(workflow_run_id="12x"), dict(main_sha="C" * 40), dict(whitelist_sha256="e" * 63)):
        with pytest.raises(ValueError):
            entrypoint.attest_release(ns(**bad), config)
    with pytest.raises(ValueError, match="successful"):
        entrypoint.attest_release(ns(run_id="web-r0"), config)
    assert entrypoint.attest_release(ns(), config)["ok"] is True
    assert entrypoint.attest_release(ns(), config)["unchanged"] is True      # 同内容重放幂等
    with pytest.raises(ValueError, match="different"):
        entrypoint.attest_release(ns(deployment_id="1"), config)
    summary = json.loads((root.parent / "release-summary.json").read_text(encoding="utf-8"))
    latest = summary["components"]["web"]["latest_success"]
    assert latest["attestation"]["deployment_id"] == "7994114972" and latest["attestation"]["main_sha"] == "c" * 40
    assert latest["checks"] == [{"name": "test-tree-evidence", "status": "passed"}]   # 不带 detail
    assert "/secret/path" not in json.dumps(summary)


def test_systemd_batch_retire_unit_with_planned_dropin_and_partial_install_rollback(
    tmp_path, monkeypatch,
) -> None:
    """#785 PR1b r10 回归：同批退役 unit+drop-in 不误拒；第二条命令写前失败不阻断第一条回滚；非法 manifest 被拒。"""
    entrypoint = _production_entrypoint_module()
    target_root = tmp_path / "etc-systemd"
    target_root.mkdir()
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    monkeypatch.setattr(entrypoint, "SYSTEMD_RUNTIME_ROOT", tmp_path / "run-systemd")

    repo = tmp_path / "repo"
    (repo / "deploy" / "systemd").mkdir(parents=True)
    unit_file = target_root / "qsys-monitor.service"
    dropin_dir = target_root / "qsys-monitor.service.d"
    dropin_dir.mkdir()
    dropin_file = dropin_dir / "limit-up-shadow.conf"
    unit_file.write_text("[Unit]\nDescription=old\n", encoding="utf-8")
    dropin_file.write_text("[Service]\nEnvironment=A=1\n", encoding="utf-8")

    commands: list[list[str]] = []
    runner = _strict_systemd_runner(
        target_root,
        commands=commands,
        props_by_unit={
            "qsys-monitor.service": {
                "Id": "qsys-monitor.service",
                "Names": "qsys-monitor.service",
                "LoadState": "loaded",
                "ActiveState": "inactive",
                "SubState": "dead",
                "UnitFileState": "disabled",
                "FragmentPath": str(unit_file),
                "TriggeredBy": "",
                "DropInPaths": str(dropin_file),
            },
        },
        post_delete_props={
            "qsys-monitor.service": {
                "Id": "qsys-monitor.service",
                "Names": "qsys-monitor.service",
                "LoadState": "not-found",
                "ActiveState": "inactive",
                "SubState": "dead",
                "UnitFileState": "",
                "FragmentPath": "",
                "TriggeredBy": "",
                "DropInPaths": "",
            },
        },
    )
    monkeypatch.setattr(entrypoint, "_run", runner)
    config = {"production_record_root": str(tmp_path / "records" / "github")}

    # 1. H3: 同批退役 unit 与其 drop-in 应通过逐文件复核并完成删除
    result, _ = entrypoint._apply_systemd(
        config,
        repo,
        "github-retire-dropin",
        ["deploy/systemd/qsys-monitor.service", "deploy/systemd/qsys-limit-up-shadow-web.conf"],
    )
    assert "removed 1 retired units" in result["detail"]
    assert not unit_file.exists() and not dropin_file.exists()

    # 2. H2: 第一条安装成功、第二条写前 sudo 拒绝，第一条必须成功回滚
    u1_src = repo / "deploy" / "systemd" / "qsys-a.service"
    u2_src = repo / "deploy" / "systemd" / "qsys-b.service"
    u1_src.write_text("[Unit]\nDescription=a-new\n", encoding="utf-8")
    u2_src.write_text("[Unit]\nDescription=b-new\n", encoding="utf-8")
    u1_dst = target_root / "qsys-a.service"
    u2_dst = target_root / "qsys-b.service"
    u1_dst.write_text("[Unit]\nDescription=a-old\n", encoding="utf-8")
    u2_dst.write_text("[Unit]\nDescription=b-old\n", encoding="utf-8")

    def fail_second_install(command: list[str], *, cwd, check: bool = True):
        if command[:4] == ["sudo", "-n", "install", "-D"] and command[-1] == str(u2_dst):
            raise subprocess.CalledProcessError(1, command, "", "sudo rejected")
        return runner(command, cwd=cwd, check=check)

    monkeypatch.setattr(entrypoint, "_run", fail_second_install)
    with pytest.raises(entrypoint.SystemdApplyError, match="rollback=succeeded"):
        entrypoint._apply_systemd(
            config,
            repo,
            "github-second-install-fail",
            ["deploy/systemd/qsys-a.service", "deploy/systemd/qsys-b.service"],
        )
    assert u1_dst.read_text(encoding="utf-8") == "[Unit]\nDescription=a-old\n"
    assert u2_dst.read_text(encoding="utf-8") == "[Unit]\nDescription=b-old\n"

    # 3. M1: _validate_systemd_manifest 拒绝 delete 带哈希及非字符串 applied_action（不抛 TypeError）
    p = target_root / "qsys-a.service"
    base_manifest = {
        "active_units": {},
        "enabled_units": {},
        "pre_inactive_units": {},
        "targets": [{"path": str(p), "existed": True, "sha256": "a" * 64, "applied_action": "delete", "applied_sha256": "b" * 64}],
    }
    assert entrypoint._validate_systemd_manifest(base_manifest, {p}) is None
    bad_action_manifest = {
        "active_units": {},
        "enabled_units": {},
        "pre_inactive_units": {},
        "targets": [{"path": str(p), "existed": True, "sha256": "a" * 64, "applied_action": ["delete"]}],
    }
    assert entrypoint._validate_systemd_manifest(bad_action_manifest, {p}) is None

    # 4. r11 High 1: 字节相同但权限被 install 改成 0600 后失败，必须触发回滚恢复 0644
    u1_src.write_text("[Unit]\nDescription=same\n", encoding="utf-8")
    u1_dst.write_text("[Unit]\nDescription=same\n", encoding="utf-8")
    os.chmod(u1_dst, 0o644)

    def chmod_then_fail(command: list[str], *, cwd, check: bool = True):
        if command[:4] == ["sudo", "-n", "install", "-D"] and command[-1] == str(u1_dst):
            if str(u1_src) == command[-2]:
                os.chmod(u1_dst, 0o600)
                raise subprocess.CalledProcessError(1, command, "", "chmod failed")
        return runner(command, cwd=cwd, check=check)

    monkeypatch.setattr(entrypoint, "_run", chmod_then_fail)
    with pytest.raises(entrypoint.SystemdApplyError, match="rollback=succeeded"):
        entrypoint._apply_systemd(
            config, repo, "github-mode-change-fail", ["deploy/systemd/qsys-a.service"],
        )
    assert (u1_dst.stat().st_mode & 0o7777) == 0o644

    # 5. r11 High 2: drop-in 父目录为符号链接时必须拒绝，不得删除外部目录内文件
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "limit-up-shadow.conf"
    outside_file.write_text("[Service]\nEnvironment=KEEP=1\n", encoding="utf-8")
    shutil.rmtree(dropin_dir)
    dropin_dir.symlink_to(outside_dir)
    monkeypatch.setattr(entrypoint, "_run", runner)
    with pytest.raises(ValueError, match="symlinked or non-directory systemd parent"):
        entrypoint._apply_systemd(
            config, repo, "github-symlink-parent", ["deploy/systemd/qsys-limit-up-shadow-web.conf"],
        )
    assert outside_file.exists()

    # 6. r12 High 1: 第二条安装中途写入截断字节后失败，两条目标均应成功回滚到原内容
    u1_src.write_text("[Unit]\nDescription=a-v2\n", encoding="utf-8")
    u2_src.write_text("[Unit]\nDescription=b-v2\n", encoding="utf-8")
    u1_dst.write_text("[Unit]\nDescription=a-v1\n", encoding="utf-8")
    u2_dst.write_text("[Unit]\nDescription=b-v1\n", encoding="utf-8")

    def partial_second_install(command: list[str], *, cwd, check: bool = True):
        if command[:4] == ["sudo", "-n", "install", "-D"] and command[-1] == str(u2_dst) and command[-2] == str(u2_src):
            u2_dst.write_text("[Un", encoding="utf-8")
            raise subprocess.CalledProcessError(1, command, "", "ENOSPC")
        return runner(command, cwd=cwd, check=check)

    monkeypatch.setattr(entrypoint, "_run", partial_second_install)
    with pytest.raises(entrypoint.SystemdApplyError, match="rollback=succeeded"):
        entrypoint._apply_systemd(
            config, repo, "github-partial-second-install",
            ["deploy/systemd/qsys-a.service", "deploy/systemd/qsys-b.service"],
        )
    assert u1_dst.read_text(encoding="utf-8") == "[Unit]\nDescription=a-v1\n"
    assert u2_dst.read_text(encoding="utf-8") == "[Unit]\nDescription=b-v1\n"

    # 7. r12 High 2: 受管根目录 SYSTEMD_UNIT_ROOT 本身为符号链接时必须拦截
    symlink_root = tmp_path / "etc-systemd-link"
    symlink_root.symlink_to(outside_dir)
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", symlink_root)
    monkeypatch.setattr(entrypoint, "_run", runner)
    with pytest.raises(ValueError, match="symlinked or non-directory systemd parent"):
        entrypoint._apply_systemd(
            config, repo, "github-symlink-root", ["deploy/systemd/qsys-a.service"],
        )

    # 8. r13/r14 High 1: 第二条安装留下不可读文件（模拟 root:root 0600），第一条恢复、未验明 active 服务不重启、整批报 rollback=failed
    monkeypatch.setattr(entrypoint, "SYSTEMD_UNIT_ROOT", target_root)
    u1_src.write_text("[Unit]\nDescription=a-v3\n", encoding="utf-8")
    u2_src.write_text("[Unit]\nDescription=b-v3\n", encoding="utf-8")
    u1_dst.write_text("[Unit]\nDescription=a-v1\n", encoding="utf-8")
    u2_dst.write_text("[Unit]\nDescription=b-v1\n", encoding="utf-8")
    os.chmod(u2_dst, 0o644)
    unreadable_cmds: list[list[str]] = []
    active_runner = _strict_systemd_runner(
        target_root,
        commands=unreadable_cmds,
        props_by_unit={},
        active_units={"qsys-b.service"},
    )
    orig_sha256 = entrypoint._sha256
    block_u2_read = False

    def guarded_sha256(path: Path) -> str:
        if block_u2_read and path == u2_dst:
            raise PermissionError("simulated root:root 0600")
        return orig_sha256(path)

    def unreadable_second_install(command: list[str], *, cwd, check: bool = True):
        nonlocal block_u2_read
        if command[:4] == ["sudo", "-n", "install", "-D"] and command[-1] == str(u2_dst) and command[-2] == str(u2_src):
            u2_dst.write_text("[Un", encoding="utf-8")
            block_u2_read = True
            raise subprocess.CalledProcessError(1, command, "", "ENOSPC")
        return active_runner(command, cwd=cwd, check=check)

    monkeypatch.setattr(entrypoint, "_sha256", guarded_sha256)
    monkeypatch.setattr(entrypoint, "_run", unreadable_second_install)
    try:
        with pytest.raises(entrypoint.SystemdApplyError, match="rollback=failed"):
            entrypoint._apply_systemd(
                config, repo, "github-unreadable-second-install",
                ["deploy/systemd/qsys-a.service", "deploy/systemd/qsys-b.service"],
            )
        assert u1_dst.read_text(encoding="utf-8") == "[Unit]\nDescription=a-v1\n"
        assert u2_dst.read_text(encoding="utf-8") == "[Un"
        assert ["sudo", "-n", "systemctl", "restart", "qsys-b.service"] not in unreadable_cmds
    finally:
        block_u2_read = False
        monkeypatch.setattr(entrypoint, "_sha256", orig_sha256)

    # 9. r13 High 2: 零字节候选 unit 文件必须在任何写入前被拒绝
    u2_src.write_text("", encoding="utf-8")
    monkeypatch.setattr(entrypoint, "_run", runner)
    with pytest.raises(ValueError, match="refusing to install empty systemd source"):
        entrypoint._apply_systemd(
            config, repo, "github-empty-unit",
            ["deploy/systemd/qsys-a.service", "deploy/systemd/qsys-b.service"],
        )
    assert u1_dst.read_text(encoding="utf-8") == "[Unit]\nDescription=a-v1\n"

    # 10. r17/r18 High 1: 门禁禁止停止新增 timer 时，回滚必须保留显式异名（含等号前空白）与 drop-in 覆盖的目标 .service 及 drop-in，且不发出 rm
    timer_dst = target_root / "qsys-newpair.timer"
    timer_dropin_dir = target_root / "qsys-newpair.timer.d"
    timer_dropin_dir.mkdir(exist_ok=True)
    timer_dropin = timer_dropin_dir / "override.conf"
    svc_custom = target_root / "qsys-custom-worker.service"
    svc_dropin = target_root / "qsys-dropin-worker.service"
    timer_dst.write_text("[Timer]\nOnCalendar=19:35\nUnit = qsys-custom-worker.service\n", encoding="utf-8")
    timer_dropin.write_text("[Timer]\nUnit = qsys-dropin-worker.service\n", encoding="utf-8")
    svc_custom.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    svc_dropin.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    pair_cmds: list[list[str]] = []
    pair_runner = _strict_systemd_runner(
        target_root,
        commands=pair_cmds,
        props_by_unit={},
    )
    monkeypatch.setattr(entrypoint, "_run", pair_runner)
    pair_manifest = {
        "active_units": {
            "qsys-newpair.timer": False,
            "qsys-custom-worker.service": False,
            "qsys-dropin-worker.service": False,
        },
        "enabled_units": {
            "qsys-newpair.timer": False,
            "qsys-custom-worker.service": False,
            "qsys-dropin-worker.service": False,
        },
        "pre_inactive_units": {
            "qsys-newpair.timer": True,
            "qsys-custom-worker.service": True,
            "qsys-dropin-worker.service": True,
        },
        "targets": [
            {
                "path": str(p),
                "existed": False,
                "applied_action": "install",
                "applied_sha256": entrypoint._sha256(p),
            }
            for p in (timer_dst, timer_dropin, svc_custom, svc_dropin)
        ],
    }
    restored = entrypoint._restore_systemd(
        tmp_path / "unused-backup",
        pair_manifest,
        ["qsys-newpair.timer", "qsys-custom-worker.service", "qsys-dropin-worker.service"],
        repo,
        mutated_targets={timer_dst, timer_dropin, svc_custom, svc_dropin},
        started_units={"qsys-newpair.timer"},
        restart_state=False,
        stop_new_units=False,
    )
    assert restored is False
    assert all(p.exists() for p in (timer_dst, timer_dropin, svc_custom, svc_dropin))
    assert not any(cmd[:3] == ["sudo", "-n", "rm"] for cmd in pair_cmds)

    # 11. r19 High 3: /run 存在同 unit runtime mask 时，退役预检必须在删除前拒绝
    runtime_root = tmp_path / "run-systemd"
    runtime_root.mkdir(exist_ok=True)
    masked_retire_unit = target_root / "qsys-masked-retire.service"
    masked_retire_unit.write_text("[Unit]\nDescription=old\n", encoding="utf-8")
    (runtime_root / "qsys-masked-retire.service").symlink_to("/dev/null")
    with pytest.raises(ValueError, match="runtime mask"):
        entrypoint._apply_systemd(
            config, repo, "github-retire-runtime-mask", ["deploy/systemd/qsys-masked-retire.service"],
        )
    assert masked_retire_unit.exists()

    # 12. r19/r21/r22 High: 候选 unit 含 [Install] Also=（含 BOM/注释后 BOM/偶数反斜杠/反斜杠续行夹注释 LF/CRLF）必须在写入前拒绝
    also_src = repo / "deploy" / "systemd" / "qsys-also.timer"
    for payload in (
        "[Timer]\nOnCalendar=19:35\n[Install]\nAlso=other.service\n",
        "\ufeff[Install]\nAlso\\\n# comment\n=other.service\n",
        "[Install]\r\nAlso\\\r\n; comment\r\n=other.service\r\n",
        "[Unit]\nDescription=x\\\\\n[Install]\nAlso=other.service\n",
        "# leading comment\n\ufeff[Install]\nAlso=other.service\n",
    ):
        also_src.write_bytes(payload.encode("utf-8"))
        with pytest.raises(ValueError, match=r"\[Install\] Also=|UTF-8 BOM"):
            entrypoint._apply_systemd(
                config, repo, "github-install-also", ["deploy/systemd/qsys-also.timer"],
            )

    # 13. r21 High 2: 仅 restart（started 为空）间接拉起同批新增 active service 时，回滚必须保留新增文件并返回 False
    indirect_svc = target_root / "qsys-indirect-new.service"
    indirect_svc.write_text("[Service]\nExecStart=/bin/true\n", encoding="utf-8")
    indirect_cmds: list[list[str]] = []
    indirect_runner = _strict_systemd_runner(
        target_root,
        commands=indirect_cmds,
        props_by_unit={},
        active_units={"qsys-indirect-new.service"},
    )
    monkeypatch.setattr(entrypoint, "_run", indirect_runner)
    indirect_manifest = {
        "active_units": {"qsys-a.service": True, "qsys-indirect-new.service": False},
        "enabled_units": {"qsys-a.service": True, "qsys-indirect-new.service": False},
        "pre_inactive_units": {"qsys-a.service": False, "qsys-indirect-new.service": True},
        "targets": [
            {
                "path": str(indirect_svc),
                "existed": False,
                "applied_action": "install",
                "applied_sha256": entrypoint._sha256(indirect_svc),
            },
        ],
    }
    assert entrypoint._restore_systemd(
        tmp_path / "unused-backup-2",
        indirect_manifest,
        ["qsys-a.service", "qsys-indirect-new.service"],
        repo,
        mutated_targets={indirect_svc},
        started_units=set(),
        restarted_units={"qsys-a.service"},
        restart_state=True,
    ) is False
    assert indirect_svc.exists()
    assert not any(cmd[:3] == ["sudo", "-n", "rm"] for cmd in indirect_cmds)

    # 14. r22 High 2: 同批既有 inactive service B 被重启的 A 间接拉起后，回滚必须将其 stop 恢复为 inactive
    stop_cmds: list[list[str]] = []
    stop_runner = _strict_systemd_runner(
        target_root,
        commands=stop_cmds,
        props_by_unit={},
        active_units={"qsys-a.service", "qsys-b.service"},
    )
    monkeypatch.setattr(entrypoint, "_run", stop_runner)
    assert entrypoint._restore_systemd_state(
        ["qsys-a.service", "qsys-b.service"],
        {"qsys-a.service": True, "qsys-b.service": False},
        {"qsys-a.service": True, "qsys-b.service": False},
        repo,
        started_units=set(),
        restarted_units={"qsys-a.service"},
        pre_inactive={"qsys-a.service": False, "qsys-b.service": True},
    ) is True
    assert ["sudo", "-n", "systemctl", "stop", "qsys-b.service"] in stop_cmds


@pytest.fixture
def premarket_node(tmp_path, monkeypatch):
    gateway = _production_entrypoint_module()
    monkeypatch.setattr(gateway, "_require_switch_protocol", lambda *a: None)
    root = tmp_path / "premarket"
    systemd = tmp_path / "systemd"
    unit = gateway._PREMARKET_UNIT
    dropin = systemd / (unit + ".d") / "zz-isolated-release.conf"
    guard = dropin.with_name("zzz-qsys-deploy-guard.conf")
    old, new = "a" * 40, "b" * 40
    for sha in (old, new):
        (root / "releases" / sha).mkdir(parents=True)
    current = root / "current"
    current.symlink_to(root / "releases" / old)
    dropin.parent.mkdir(parents=True)
    dropin.write_text("[Service]\nExecStart=/old\n")
    monkeypatch.setattr(gateway, "SYSTEMD_UNIT_ROOT", systemd)
    monkeypatch.setattr(gateway, "SYSTEMD_RUNTIME_ROOT", tmp_path / "run")
    monkeypatch.setattr(gateway, "_PREMARKET_ROOT", root)
    spec = gateway.COMPONENT_RELEASES[gateway._PREMARKET]
    spec.update(current=str(current), release_root=str(root / "releases"), dropin=str(dropin),
                dropin_lines=["[Service]", "ExecStart=/new"])
    node = SimpleNamespace(gateway=gateway, old=old, new=new, current=current, guard=guard,
                           dropin=dropin, commands=[], fail=None, queued=False, timer="inactive",
                           loaded="/old", fenced=False, present=True, dirty=False)
    # Model a root-owned test tree without requiring privileges on developer machines.
    lstat = Path.lstat

    def owned(path):
        info = lstat(path)
        if path in tmp_path.parents:
            return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_gid=0, st_size=info.st_size,
                               st_nlink=info.st_nlink, st_mtime_ns=info.st_mtime_ns,
                               st_dev=info.st_dev, st_ino=info.st_ino)

    monkeypatch.setattr(Path, "lstat", owned)

    def props(name, keys, repo):
        files = ([str(dropin)] if node.present else []) + ([str(guard)] if node.fenced else [])
        return dict(LoadState="loaded", ActiveState=node.timer if name.endswith(".timer") else "inactive",
                    NeedDaemonReload="yes" if node.dirty and name == unit else "no",
                    DropInPaths=" ".join(files), RefuseManualStart="yes" if node.fenced else "no",
                    ExecStart="{ path=" + node.loaded.split()[0] + " ; argv[]=" + node.loaded + " ; }")

    monkeypatch.setattr(gateway, "_systemd_show_props", props)
    monkeypatch.setattr(gateway, "_systemd_list_jobs", lambda *args: ["queued"] if node.queued else [])

    def run(cmd, **kwargs):
        node.commands.append(cmd)
        if cmd[0] == "getfacl":
            return subprocess.CompletedProcess(cmd, 0, "user::rw-\n", "")
        if cmd[0] == "git":
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if gateway.GENERIC_COMPONENT_INSTALLER in cmd:
            current.unlink()
            current.symlink_to(root / "releases" / new)
            dropin.write_text("[Service]\nExecStart=/new\n")
            node.dirty = True
            if node.fail:
                raise subprocess.CalledProcessError(1, cmd)
            node.loaded, node.dirty = "/new", False
            return subprocess.CompletedProcess(cmd, 0, "", "")
        assert cmd[:2] == ["sudo", "-n"]
        op = cmd[2]
        if node.fail == "second-move" and op == "mv" and cmd[-1] == str(dropin):
            raise OSError("second move failed")
        if op == "systemctl":
            assert cmd[3:] == ["daemon-reload"]
            if node.fail == "reload" and node.dirty:
                raise subprocess.CalledProcessError(1, cmd)
            node.fenced, node.present = guard.exists(), dropin.exists()
            node.loaded = dropin.read_text().split("ExecStart=")[-1].splitlines()[0].strip() if node.present else "/base"
            if node.fail == "readback" and node.dirty:
                node.loaded = "/stale"
            node.dirty = False
        elif op == "mkdir":
            Path(cmd[-1]).mkdir()
        elif op in ("cp", "install"):
            shutil.copy2(cmd[-2], cmd[-1])
        elif op == "ln":
            Path(cmd[-1]).symlink_to(cmd[-2])
        elif op == "mv":
            if "-Tn" not in cmd or not os.path.lexists(cmd[-1]):
                Path(cmd[-2]).replace(cmd[-1])
        elif op == "rm":
            for path in cmd[cmd.index("--") + 1:]:
                Path(path).unlink(missing_ok=True)
        else:
            pytest.fail(f"unexpected operation {op}")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(gateway, "_run", run)
    return node


@pytest.mark.parametrize("fault", ["missing", "empty", "symlink", "parent", "mode", "timer",
                                   "queued", "backup", "foreign-current"])
def test_premarket_refuses_unsafe_preview(premarket_node, tmp_path, fault):
    n = premarket_node
    if fault == "missing":
        n.dropin.unlink()
    elif fault == "empty":
        n.dropin.write_bytes(b"")
    elif fault == "symlink":
        n.dropin.unlink()
        n.dropin.symlink_to("/dev/null")
    elif fault == "parent":
        n.dropin.parent.rename(tmp_path / "real")
        n.dropin.parent.symlink_to(tmp_path / "real")
    elif fault == "mode":
        n.dropin.chmod(0o666)
    elif fault == "timer":
        n.timer = "active"
    elif fault == "queued":
        n.queued = True
    elif fault == "backup":
        n.dropin.with_name(".premarket-run.bak").symlink_to(tmp_path / "missing")
    else:
        n.current.unlink()
        n.current.symlink_to(tmp_path / n.old)
    with pytest.raises((ValueError, OSError)):
        n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    assert not any(cmd[0] == "sudo" for cmd in n.commands)


@pytest.mark.parametrize("fault,status", [(None, "success"), ("installer", "rolled_back"),
                                         ("second-move", "failure"), ("reload", "failure"),
                                         ("readback", "failure"), ("live-change", "failure"),
                                         ("live-error", "failure"), ("head-change", "failure"),
                                         ("head-error", "failure")])
def test_premarket_outer_compensation(premarket_node, tmp_path, monkeypatch, fault, status):
    n = premarket_node
    g = n.gateway
    n.fail = fault
    records = []
    live = {"pid": "42", "started_monotonic": "99", "repo_sha": n.old}
    for name, value in {
        "_branch": "main", "_dirty": False, "_head": n.old, "_fetch_and_validate_target": n.new,
        "_successful_test_run": "test", "_active": False, "_unit_identity_token": "stable",
        "_live_identity": live, "_live_preflight": None, "_fingerprints": {"linux": "f"},
        "_receive_component_archive": tmp_path / "archive", "_extract_component_archive": None,
        "_verify_component_release": None, "_stage_component_release": tmp_path / n.new,
    }.items():
        monkeypatch.setattr(g, name, lambda *args, result=value: result)
    if fault in {"live-change", "live-error", "head-change", "head-error"}:
        def identity(repo):
            if not n.fenced:
                return live
            if fault == "live-error":
                raise OSError("live unavailable")
            return dict(live, pid="43") if fault == "live-change" else live

        monkeypatch.setattr(g, "_live_identity", identity)
        def head(repo):
            if n.fenced and fault == "head-error":
                raise OSError("head unavailable")
            return n.new if n.fenced and fault == "head-change" else n.old

        monkeypatch.setattr(g, "_head", head)
    monkeypatch.setattr(g, "_write_record", lambda config, run, record: records.append(record))
    args = argparse.Namespace(component=g._PREMARKET, run_id="run", sha=n.new, actor="maintainer",
                              repository="owner/repo", dry_run=False, pr_number=810,
                              artifact_sha256="f" * 64)
    rc = g.component_deploy(args, {"production_repo": tmp_path, "production_record_root": tmp_path})
    assert rc == (0 if status == "success" else 1)
    validate_record(records[0])
    assert records[0]["status"] == status
    assert n.fenced == n.guard.exists() == (status == "failure")
    assert n.current.readlink().name == (n.new if not fault else n.old)
    assert n.dropin.read_text().strip().endswith("/new" if fault in (None, "second-move") else "/old")
    assert not any("start" in cmd for cmd in n.commands)


def test_premarket_first_install_restores_absence(premarket_node, tmp_path):
    n = premarket_node
    n.current.unlink()
    n.dropin.unlink()
    n.dropin.parent.rmdir()
    n.present, n.loaded = False, "/base"
    switch = n.gateway._PremarketSwitch(tmp_path, "run", "uninstalled")
    switch.protect()
    n.current.symlink_to(n.current.parent / "releases" / n.new)
    n.dropin.write_text("[Service]\nExecStart=/new\n")
    n.dirty = True
    switch.restore(n.new)
    switch.release("uninstalled", restored=True)
    assert not os.path.lexists(n.current) and not os.path.lexists(n.dropin)
    assert not n.fenced and n.loaded == "/base"


def test_premarket_corrupt_backup_blocks_pointer_restore(premarket_node, tmp_path):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    n.current.unlink()
    n.current.symlink_to(n.current.parent / "releases" / n.new)
    switch.backup.write_text("corrupt")
    with pytest.raises(ValueError, match="backup changed"):
        switch.restore(n.new)
    assert n.current.readlink().name == n.new and n.fenced


def test_premarket_guard_release_failure_rearms(premarket_node, tmp_path, monkeypatch):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    verify = switch.verify

    def failed_readback(sha, *, guarded, restored):
        verify(sha, guarded=guarded, restored=restored)
        if not guarded:
            raise OSError("guard readback failed")

    monkeypatch.setattr(switch, "verify", failed_readback)
    with pytest.raises(OSError, match="guard readback failed"):
        switch.release(n.old, restored=True)
    assert n.fenced and n.guard.exists()


def test_premarket_simultaneous_deploy_refused(premarket_node, monkeypatch):
    gateway = premarket_node.gateway
    args = argparse.Namespace(component=gateway._PREMARKET, dry_run=False)

    def nested(*unused):
        with pytest.raises(BlockingIOError):
            gateway.component_deploy(args, {})
        return 1

    monkeypatch.setattr(gateway, "_component_deploy", nested)
    assert gateway.component_deploy(args, {}) == 1


def test_premarket_candidate_symlink_rejected_before_staging(premarket_node, tmp_path):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    candidate = n.current.parent / "releases" / n.new
    candidate.rename(tmp_path / "foreign")
    candidate.symlink_to(tmp_path / "foreign")
    with pytest.raises(ValueError, match="unsafe premarket candidate"):
        switch.candidate(n.new)
    assert not n.guard.exists() and n.current.readlink().name == n.old


@pytest.mark.parametrize("first", [True, False])
def test_premarket_unknown_dropin_is_not_overwritten(premarket_node, tmp_path, first):
    n = premarket_node
    if first:
        n.dropin.unlink()
        n.current.unlink()
        n.present, n.loaded = False, "/base"
    switch = n.gateway._PremarketSwitch(tmp_path, "run", "uninstalled" if first else n.old)
    switch.protect()
    n.dropin.write_text("[Service]\nExecStart=/external\n")
    with pytest.raises(ValueError, match="foreign premarket"):
        switch.restore(n.new)
    assert n.fenced and "/external" in n.dropin.read_text()


@pytest.mark.parametrize("loaded", [True, False])
def test_premarket_protection_reload_error(premarket_node, tmp_path, monkeypatch, loaded):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    sudo = switch._sudo

    def fail_reload(*args):
        if args[0] == "systemctl" and n.guard.exists():
            if loaded:
                sudo(*args)
            raise OSError("reload response lost")
        sudo(*args)

    monkeypatch.setattr(switch, "_sudo", fail_reload)
    if loaded:
        with pytest.raises(OSError, match="reload response lost"):
            switch.protect()
        assert not n.guard.exists() and not n.fenced
    else:
        with pytest.raises(ValueError, match="keep timer paused"):
            switch.protect()
        assert n.guard.exists()
    assert n.current.readlink().name == n.old


def test_premarket_release_rename_failure_uses_independent_guard(premarket_node, tmp_path, monkeypatch):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    sudo = switch._sudo

    def fail_release(*args):
        if args[0] == "systemctl" and not n.guard.exists():
            sudo(*args)
            raise OSError("release failed")
        if args[0] == "mv" and args[-1] == str(n.guard):
            raise OSError("rename failed")
        sudo(*args)

    monkeypatch.setattr(switch, "_sudo", fail_release)
    with pytest.raises(ValueError, match="guard restored by fallback: release failed .*rename failed"):
        switch.release(n.old, restored=True)
    assert n.fenced and n.guard.exists() and n.loaded == "/old"


def test_premarket_restored_guard_on_disk_must_also_be_loaded(premarket_node, tmp_path, monkeypatch):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    sudo = switch._sudo
    reloads = []

    def fail_twice(*args):
        if args[0] == "systemctl":
            reloads.append(n.guard.exists())
            if len(reloads) == 1:
                sudo(*args)
                raise OSError("release response lost")
            if len(reloads) == 2:
                raise OSError("recovery reload failed")
        sudo(*args)

    monkeypatch.setattr(switch, "_sudo", fail_twice)
    with pytest.raises(ValueError, match="release response lost .*recovery reload failed"):
        switch.release(n.old, restored=True)
    assert reloads == [False, True, True]
    assert n.fenced and n.guard.exists()


@pytest.mark.parametrize("race", ["before-displace", "before-restore"])
def test_premarket_preserves_racing_dropin(premarket_node, tmp_path, monkeypatch, race):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    sudo = switch._sudo

    def external_writer(*args):
        if args[0] == "mv" and args[-1] == str(switch.displaced):
            if race == "before-displace":
                n.dropin.write_text("foreign")
            sudo(*args)
            if race == "before-restore":
                n.dropin.write_text("foreign")
            return
        sudo(*args)

    monkeypatch.setattr(switch, "_sudo", external_writer)
    with pytest.raises(ValueError, match="changed during move|destination occupied"):
        switch.restore(n.new)
    preserved = switch.displaced if race == "before-displace" else n.dropin
    assert preserved.read_text() == "foreign" and n.fenced


@pytest.mark.parametrize("fail_inner", [True, False])
def test_premarket_real_installer(premarket_node, tmp_path, monkeypatch, fail_inner):
    from scripts import install_component_release as installer
    from scripts.component_release_config import load_component_releases

    n = premarket_node
    g = n.gateway
    spec = g.COMPONENT_RELEASES[g._PREMARKET]
    spec["dropin_lines"] = load_component_releases(Path("."))[g._PREMARKET]["dropin_lines"]
    release = n.current.parent / "releases" / n.new
    executable = release / spec["executable"]
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    (release / "release.json").write_text("{}")
    monkeypatch.setattr(installer, "load_component_releases", lambda repo: g.COMPONENT_RELEASES)
    monkeypatch.setattr(installer, "verify", lambda *args: None)

    def run(cmd, **kwargs):
        if cmd[:2] == ["systemctl", "is-active"]:
            return subprocess.CompletedProcess(cmd, 3, "inactive\n")
        assert cmd[:2] == ["sudo", "-n"]
        if cmd[2] == "chown" or cmd[2:4] == ["install", "-d"]:
            return subprocess.CompletedProcess(cmd, 0)
        if cmd[2] == "systemctl" and fail_inner and n.current.readlink() == release:
            raise OSError("installer reload failed")
        result = g._run(cmd, **kwargs)
        if cmd[2] == "install":
            Path(cmd[-1]).chmod(int(cmd[cmd.index("-m") + 1], 8))
        return result

    monkeypatch.setattr(installer, "_run", run)
    n.dropin.chmod(0o640)
    switch = g._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    if fail_inner:
        with pytest.raises(OSError, match="installer reload failed"):
            installer.activate(tmp_path, n.new, g._PREMARKET)
        assert n.current.readlink().name == n.old and n.fenced
        assert n.dropin.read_text().endswith("/old\n")
        assert stat.S_IMODE(n.dropin.stat().st_mode) == 0o644
        switch.restore(n.new)
        switch.release(n.old, restored=True)
        assert g._premarket_file(n.dropin, tmp_path) == switch.original
    else:
        assert installer.activate(tmp_path, n.new, g._PREMARKET) == release
        switch.release(n.new, restored=False)
        assert n.current.readlink() == release and n.loaded.startswith("/usr/bin/flock ")
    assert not n.fenced


def test_premarket_move_skip_preserves_both(premarket_node, tmp_path, monkeypatch):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    sudo = switch._sudo

    def race(*args):
        if args[0] == "mv":
            switch.saved_guard.write_text("foreign")
        sudo(*args)

    monkeypatch.setattr(switch, "_sudo", race)
    with pytest.raises(ValueError, match="paths changed during move"):
        switch.release(n.old, restored=True)
    assert switch.saved_guard.read_text() == "foreign"
    assert n.guard.exists() and n.fenced


def test_premarket_all_guard_reloads_fail(premarket_node, tmp_path, monkeypatch):
    n = premarket_node
    switch = n.gateway._PremarketSwitch(tmp_path, "run", n.old)
    switch.protect()
    sudo = switch._sudo
    attempts = []

    def reload_failure(*args):
        if args[0] == "systemctl":
            attempts.append(n.guard.exists())
            if not n.guard.exists():
                sudo(*args)
            raise OSError("lost reload")
        sudo(*args)

    monkeypatch.setattr(switch, "_sudo", reload_failure)
    with pytest.raises(ValueError, match="isolation unverified; keep timer paused"):
        switch.release(n.old, restored=True)
    assert attempts == [False, True, True]
    assert n.guard.exists() and not n.fenced


@pytest.fixture
def component_pair(monkeypatch, tmp_path):
    g = _production_entrypoint_module()
    unit = "qsys-monitor.service"
    current = tmp_path / "current"
    releases = tmp_path / "releases"
    old, new = "a" * 40, "b" * 40
    for name in (old, new):
        (releases / name).mkdir(parents=True)
    current.symlink_to(releases / old)
    systemd = tmp_path / "systemd"
    dropin = systemd / (unit + ".d") / "zz-isolated-release.conf"
    dropin.parent.mkdir(parents=True)
    dropin.write_text("[Service]\nExecStart=/old\n")
    dropin.chmod(0o640)
    os.utime(dropin, (1600000000, 1600000000))
    spec = g.COMPONENT_RELEASES["web"]
    spec.update(current=str(current), release_root=str(releases), dropin=str(dropin),
                dropin_lines=["[Service]", "User=web", "Group=web", "WorkingDirectory=/srv", "ExecStart=/new"])
    monkeypatch.setattr(g, "SYSTEMD_UNIT_ROOT", systemd)
    monkeypatch.setattr(g, "SYSTEMD_RUNTIME_ROOT", tmp_path / "run")
    args = argparse.Namespace(component="web", run_id="run", sha=new, actor="maintainer",
                              repository="owner/repo", dry_run=False, pr_number=895, artifact_sha256="f" * 64)
    n = SimpleNamespace(g=g, current=current, previous=releases / old, old=old, new=new, args=args,
                        dropin=dropin, original=dropin.stat(), active=False, queued=False, loaded="/old",
                        fault=None, moves=0, starts=[], reloads=0, acl="user::rw-\nuser:1000:r--\n")
    lstat = Path.lstat

    def owned(path):
        info = lstat(path)
        return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755 if path in tmp_path.parents else info.st_mode,
                               st_uid=0, st_gid=0, st_size=info.st_size, st_nlink=info.st_nlink,
                               st_mtime_ns=info.st_mtime_ns, st_dev=info.st_dev, st_ino=info.st_ino)

    monkeypatch.setattr(Path, "lstat", owned)

    def props(name, keys, repo):
        return dict(LoadState="loaded", ActiveState="active" if n.active else "inactive",
                    TriggeredBy="", InvocationID="a" * 32, Result="exit-code", ExecMainStatus="1",
                    NeedDaemonReload="no", DropInPaths=str(dropin) if dropin.exists() else "",
                    User="web", Group="web", WorkingDirectory="/srv", FragmentPath=str(systemd / unit),
                    ExecStart="{ path=" + n.loaded + " ; argv[]=" + n.loaded + " ; }")

    monkeypatch.setattr(g, "_systemd_show_props", props)
    monkeypatch.setattr(g, "_systemd_list_jobs", lambda *a: ["job"] if n.queued else [])

    def run(cmd, **kw):
        ok = subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == "getfacl":
            return subprocess.CompletedProcess(cmd, 0, n.acl, "")
        if cmd[0] == "git":
            return ok
        if g.GENERIC_COMPONENT_INSTALLER in cmd:
            assert "--prepare-only" in cmd and not n.active
            return ok
        assert cmd[:2] == ["sudo", "-n"]
        op = cmd[2]
        if op == "systemctl":
            if cmd[3] == "daemon-reload":
                n.reloads += 1
                if n.fault == "reload" and n.reloads == 2:
                    raise subprocess.CalledProcessError(1, cmd)
                if n.fault != "stale" or n.reloads != 2:
                    n.loaded = dropin.read_text().split("ExecStart=")[-1].strip() if dropin.exists() else "/base"
            elif cmd[3] == "stop":
                n.active = False
            elif cmd[3] == "start":
                n.active = True
                n.starts.append((current.readlink().name, n.loaded))
            else:
                raise AssertionError(cmd)
        elif op == "install":
            shutil.copyfile(cmd[-2], cmd[-1])
            Path(cmd[-1]).chmod(0o644)
        elif op == "ln":
            Path(cmd[-1]).symlink_to(cmd[-2])
        elif op == "mv":
            n.moves += 1
            if n.fault == n.moves:
                raise OSError("before rename")
            assert not os.path.lexists(cmd[-1])
            os.rename(cmd[-2], cmd[-1])
            if n.fault == -n.moves:
                raise OSError("after rename")
        else:
            raise AssertionError(cmd)
        return ok

    monkeypatch.setattr(g, "_run", run)
    return n


@pytest.mark.parametrize("fault", [1, 2, 3, 4, -1, -2, -3, -4])
def test_component_pair_recovers_each_partial_move(component_pair, tmp_path, fault):
    n = component_pair
    switch = n.g._ComponentSwitch(tmp_path, n.args, n.old, False)
    n.fault = fault
    with pytest.raises(OSError):
        switch.activate()
    switch.restore()
    assert n.current.readlink() == n.previous and n.loaded == "/old"
    assert n.dropin.stat().st_ino == n.original.st_ino
    assert n.dropin.stat().st_mode == n.original.st_mode
    assert n.dropin.stat().st_mtime_ns == n.original.st_mtime_ns


@pytest.mark.parametrize("fault", ["file", "link", "acl", "queue", "backup", "mode"])
def test_component_pair_rejects_unowned_changes(component_pair, tmp_path, fault):
    n = component_pair
    switch = n.g._ComponentSwitch(tmp_path, n.args, n.old, False)
    switch.activate()
    if fault == "file":
        n.dropin.write_text("foreign")
    elif fault == "link":
        n.current.unlink()
        n.current.symlink_to(tmp_path)
    elif fault == "backup":
        switch.old_file.write_text("invalid")
    elif fault == "queue":
        n.queued = True
    elif fault == "mode":
        n.dropin.chmod(0o600)
    else:
        n.acl = "user::rw-\n"
    observed = n.current.readlink(), n.dropin.read_bytes()
    with pytest.raises(ValueError):
        switch.restore()
    assert n.moves == 4
    assert (n.current.readlink(), n.dropin.read_bytes()) == observed


@pytest.mark.parametrize("fault", [None, 5, 7, "reload", "stale", "health"])
@pytest.mark.parametrize("auto_restart", [False, True])
def test_component_real_outer_recovery(component_pair, tmp_path, monkeypatch, fault, auto_restart):
    n = component_pair
    g = n.g
    n.active = True
    n.fault = fault
    live = dict(pid="42", started_monotonic="99", repo_sha="c" * 40)
    records = []
    for name, value in {
        "_branch": "main", "_dirty": False, "_head": live["repo_sha"],
        "_fetch_and_validate_target": "d" * 40, "_successful_test_run": "test",
        "_live_identity": live, "_live_preflight": None, "_fingerprints": {},
        "_unit_identity_token": "stable", "_require_switch_protocol": None,
        "_receive_component_archive": tmp_path / "archive", "_extract_component_archive": None,
        "_verify_component_release": None, "_stage_component_release": None,
    }.items():
        monkeypatch.setattr(g, name, lambda *args, value=value: value)
    if auto_restart:
        run, show = g._run, g._systemd_show_props

        def restart_pending(cmd, **kw):
            result = run(cmd, **kw)
            if cmd[2:4] == ["systemctl", "start"] and n.loaded == "/new":
                n.active = False
                n.queued = True
                raise OSError("start failed, auto-restart scheduled")
            if cmd[2:4] == ["systemctl", "stop"]:
                n.queued = False
            return result

        def show_pending(*args):
            props = show(*args)
            if n.queued:
                props["ActiveState"] = "activating"
            return props

        monkeypatch.setattr(g, "_run", restart_pending)
        monkeypatch.setattr(g, "_systemd_show_props", show_pending)
    monkeypatch.setattr(g, "_active", lambda *a: n.active)
    monkeypatch.setattr(g, "_wait_for_web_healthy", lambda *a: n.loaded == "/old" and fault != "health")
    monkeypatch.setattr(g, "_write_record", lambda cfg, rid, rec: records.append(rec))
    assert g.component_deploy(n.args, {"production_repo": tmp_path, "production_record_root": tmp_path}) == 1
    assert records[0]["status"] == ("failure" if fault else "rolled_back")
    assert n.starts == [(n.new, "/new")] + ([(n.old, "/old")] if fault in (None, "health") else [])
    if fault is None:
        assert n.current.readlink() == n.previous and n.dropin.stat().st_ino == n.original.st_ino


@pytest.mark.parametrize("controller,installer", [(False, False), (False, True), (True, False), (True, True)])
def test_component_workflow_requires_matching_switch_protocol(controller, installer, tmp_path):
    workflow = Path(".github/workflows/deploy-production-component.yml").read_text()
    marker = 'SWITCH_PROTOCOL = "component-pair-v1"'
    assert marker in Path("scripts/install_component_release.py").read_text().splitlines()
    assert workflow.index(marker) < workflow.index("Download exact immutable artifact")
    assert workflow.index('state.get("component_switch_protocol")') < workflow.index("Download exact immutable artifact")
    # Run the actual gateway preflight from the trusted workflow.
    import textwrap
    check = workflow.split('          NODE_JSON="$node_json" python3', 1)[1].split("\n", 1)[1].split("\n          PY", 1)[0]
    state = dict(branch="main", dirty=False, healthy=True, entrypoint_version=43, sha="a" * 40,
                 capabilities=list(_production_entrypoint_module().ENTRYPOINT_CAPABILITIES))
    if controller:
        state["component_switch_protocol"] = "component-pair-v1"
    result = subprocess.run(
        ["python3", "-c", textwrap.dedent(check)], capture_output=True,
        env={**os.environ, "COMPONENT": "web", "NODE_JSON": json.dumps(state)}, cwd=tmp_path,
    )
    assert (result.returncode == 0) == controller
    g = _production_entrypoint_module()

    def run(cmd, **kw):
        assert cmd[:2] == ["git", "show"]
        source = marker if installer else "# older installer"
        if cmd[2].endswith(".json"):
            source = Path("deploy/component-releases.json").read_text()
        return subprocess.CompletedProcess(cmd, 0, source, "")

    g._run = run
    if installer:
        g._require_switch_protocol(tmp_path, "a" * 40, "web")
    else:
        with pytest.raises(ValueError, match="incompatible"):
            g._require_switch_protocol(tmp_path, "a" * 40, "web")


def test_component_first_install_restores_absence(component_pair, tmp_path):
    n = component_pair
    n.current.unlink()
    n.dropin.unlink()
    n.loaded = "/base"
    switch = n.g._ComponentSwitch(tmp_path, n.args, "uninstalled", False)
    switch.activate()
    switch.restore()
    assert not os.path.lexists(n.current) and not os.path.lexists(n.dropin)
    assert n.loaded == "/base"


@pytest.mark.parametrize("fault", ["orphan", "mask", "ancestor", "empty", "backup", "target", "unit"])
def test_component_pair_preflight_rejects_unsafe_state(component_pair, tmp_path, fault):
    n = component_pair
    if fault == "orphan":
        n.current.unlink()
    elif fault == "mask":
        n.dropin.unlink()
        n.dropin.symlink_to("/dev/null")
    elif fault == "ancestor":
        n.dropin.parent.rename(tmp_path / "actual")
        n.dropin.parent.symlink_to(tmp_path / "actual")
    elif fault == "empty":
        n.dropin.write_bytes(b"")
    elif fault == "backup":
        n.dropin.with_name(".component-run.old").touch()
    elif fault == "target":
        (n.previous.parent / n.new).rmdir()
        (n.previous.parent / n.new).symlink_to(n.previous)
    else:
        n.queued = True
    with pytest.raises(ValueError):
        n.g._ComponentSwitch(tmp_path, n.args, "uninstalled" if fault == "orphan" else n.old, False)
    assert n.moves == n.reloads == 0 and n.starts == []


@pytest.mark.parametrize("code,output", [(1, ""), (0, ""), (0, "ActiveState=inactive\n")])
def test_component_peer_requires_complete_observations(tmp_path, code, output):
    gateway = _production_entrypoint_module()
    gateway._run = lambda *a, **kw: subprocess.CompletedProcess([], code, output)
    with pytest.raises(ValueError):
        gateway._unit_identity_token("qsys-monitor.service", tmp_path)


def test_component_preserves_failed_terminal(component_pair, tmp_path, monkeypatch):
    n = component_pair
    probe = n.g._systemd_show_props
    monkeypatch.setattr(n.g, "_systemd_show_props", lambda *a: {**probe(*a), "ActiveState": "failed"})
    switch = n.g._ComponentSwitch(tmp_path, n.args, n.old, False)
    monkeypatch.setattr(n.g, "_systemd_show_props", probe)
    with pytest.raises(ValueError, match="terminal state"):
        switch.verify_previous(False)
    assert n.moves == 0


@pytest.mark.parametrize("command,after", [("install", True), ("ln", False), ("ln", True)])
def test_component_partial_preparation_is_recoverable(component_pair, tmp_path, command, after):
    n = component_pair
    switch = n.g._ComponentSwitch(tmp_path, n.args, n.old, False)
    sudo = switch._sudo

    def fail(*cmd):
        if cmd[0] != command:
            return sudo(*cmd)
        if after:
            sudo(*cmd)
        raise OSError("preparation interrupted")

    switch._sudo = fail
    with pytest.raises(OSError, match="interrupted"):
        switch.activate()
    switch.restore()
    assert n.moves == 0 and n.current.readlink() == n.previous
    assert n.dropin.stat().st_ino == n.original.st_ino


def test_component_staged_directory_replacement_blocks_stop(component_pair, tmp_path):
    n = component_pair
    switch = n.g._ComponentSwitch(tmp_path, n.args, n.old, False)
    switch.before_stage(False)
    switch.target.rename(tmp_path / "displaced")
    switch.target.mkdir()
    with pytest.raises(ValueError, match="directory changed"):
        switch.after_stage(False)
    assert n.moves == 0


@pytest.mark.parametrize("fault", ["timer", "invocation", "status", "result"])
def test_component_trigger_and_terminal_guard(component_pair, tmp_path, monkeypatch, fault):
    n = component_pair
    probe = n.g._systemd_show_props
    state = {"ActiveState": "failed", "TriggeredBy": "scheduled.timer"}
    timer = dict(LoadState="loaded", ActiveState="inactive", SubState="dead")

    def show(unit, *args):
        if unit == "scheduled.timer":
            return timer
        return {**probe(unit, *args), **state}

    monkeypatch.setattr(n.g, "_systemd_show_props", show)
    switch = n.g._ComponentSwitch(tmp_path, n.args, n.old, False)
    if fault == "timer":
        timer.update(ActiveState="active", SubState="waiting")
    elif fault == "invocation":
        state["InvocationID"] = "b" * 32
    elif fault == "status":
        state["ExecMainStatus"] = "2"
    else:
        state["Result"] = "timeout"
    with pytest.raises(ValueError):
        switch.activate()
    assert n.moves == n.reloads == 0


@pytest.mark.parametrize("pid,started", [(0, 123), (42, 0)])
def test_component_rejects_unidentified_active_peer(tmp_path, pid, started):
    gateway = _production_entrypoint_module()
    output = (f"LoadState=loaded\nActiveState=active\nMainPID={pid}\n"
              f"ExecMainStartTimestampMonotonic={started}\n")
    gateway._run = lambda *a, **kw: subprocess.CompletedProcess([], 0, output)
    with pytest.raises(ValueError, match="identity"):
        gateway._unit_identity_token("qsys-monitor.service", tmp_path)


def test_gate_study_unit_uses_yesterday_year_for_start_date() -> None:
    """#980：1 月 1 日触发时 --start 须与 --end 同源取 yesterday 年份，避免跨年区间倒挂。"""
    unit_path = Path(__file__).resolve().parents[2] / "deploy/systemd/qsys-gate-study.service"
    active_lines = "\n".join(
        line for line in unit_path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    assert '--start $(date -d "yesterday" +%%Y)-01-01' in active_lines
    assert '--end $(date -d "yesterday" +%%Y-%%m-%%d)' in active_lines
    assert "--start $(date +%%Y)-01-01" not in active_lines
