#!/usr/bin/env python3
"""Fixed production Linux deployment gateway installed outside the worktree."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sqlite3
from contextlib import closing
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

CONFIG_PATH = Path("/etc/qsys/production-deployment-entrypoint.json")
EMERGENCY_RESTART_AUTHORIZATION = Path("/etc/qsys/emergency-restart-authorization.json")
COMPONENT_RELEASE_CONFIG_PATH = Path("/etc/qsys/component-releases.json")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
ACTOR_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ALLOWED_COMPONENTS = frozenset({
    "linux-dependencies", "linux-web", "linux-resident", "linux-data-jobs",
    "linux-research-runner", "linux-systemd",
})
ALLOWED_WINDOWS_COMPONENTS = frozenset({
    "windows-agent", "windows-gateway", "windows-control",
})
REVIEW_EXIT_CODES = frozenset({0, 1, 3})
WINDOWS_COORDINATOR_PATH = "deploy/linux/qsys-windows-deploy-coordinator.py"
ENTRYPOINT_VERSION = 43
ENTRYPOINT_CAPABILITIES = (
    "systemd-apply-v1",
    "systemd-retire-v1",
    "systemd-component-boundary-v1",
    "systemd-changed-artifacts-v1",
    "systemd-preview-v1",
    "systemd-runtime-paths-v1",
    "systemd-rollback-v1",
    "release-checklist-v1",
    "controlled-failure-injection-v1",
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
)
FAILURE_POINTS = frozenset({"none", "linux-health", "windows-switch"})
COMPONENT_SWITCH_PROTOCOL = "component-pair-v1"
GENERIC_COMPONENT_INSTALLER = "scripts/install_component_release.py"
COMPONENT_PROTECTED_PEERS = {
    "catalog-verify": {
        "paper": "qsys-paper.service", "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service", "backtest-worker": "qsys-backtest-worker.service",
        "health-observer": "qsys-health-observer.service",
        "live-state-reader": "qsys-live-state-reader.service",
        "tushare-sync": "qsys-tushare-sync.service",
        "daily-archive": "qsys-daily-archive.service",
    },
    "tushare-sync": {
        "paper": "qsys-paper.service", "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service", "backtest-worker": "qsys-backtest-worker.service",
        "health-observer": "qsys-health-observer.service",
        "live-state-reader": "qsys-live-state-reader.service",
    },
    "live-state-reader": {
        "paper": "qsys-paper.service", "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service", "backtest-worker": "qsys-backtest-worker.service",
        "health-observer": "qsys-health-observer.service",
    },
    "live-core": {
        "paper": "qsys-paper.service", "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service", "backtest-worker": "qsys-backtest-worker.service",
        "health-observer": "qsys-health-observer.service",
    },
    "reboot-drill": {
        "paper": "qsys-paper.service",
        "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service",
        "backtest-worker": "qsys-backtest-worker.service",
    },
    "limit-up-shadow": {
        "paper": "qsys-paper.service",
        "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service",
        "backtest-worker": "qsys-backtest-worker.service",
    },
    "web": {"backtest-worker": "qsys-backtest-worker.service"},
    "paper": {
        "shadow-core": "qsys-shadow-core.service",
        "web": "qsys-monitor.service",
        "backtest-worker": "qsys-backtest-worker.service",
    },
    "shadow-core": {
        "paper": "qsys-paper.service",
        "web": "qsys-monitor.service",
        "backtest-worker": "qsys-backtest-worker.service",
    },
}


def _load_component_releases() -> dict[str, dict[str, Any]]:
    path = COMPONENT_RELEASE_CONFIG_PATH
    if not path.is_file():
        checkout_path = Path(__file__).resolve().parents[2] / "deploy/component-releases.json"
        if not checkout_path.is_file():
            raise ValueError("trusted component release whitelist is not installed")
        path = checkout_path
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or set(value) != {"schema_version", "components"}
        or value["schema_version"] != 1
        or not isinstance(value["components"], dict)
        or not value["components"]
    ):
        raise ValueError("trusted component release whitelist is invalid")
    required = {
        "entrypoint", "scan_roots", "release_root", "current", "executable",
        "unit", "dropin", "state_directories", "seed", "dropin_lines",
    }
    for component, spec in value["components"].items():
        if (
            not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", component)
            or not isinstance(spec, dict) or set(spec) != required
            or not isinstance(spec["scan_roots"], list) or not spec["scan_roots"]
        ):
            raise ValueError("trusted component release entry is invalid")
        for field in ("release_root", "current", "dropin"):
            if not isinstance(spec[field], str) or not Path(spec[field]).is_absolute():
                raise ValueError("trusted component release path is invalid")
        if any(
            not isinstance(root, str) or Path(root).is_absolute() or ".." in Path(root).parts
            for root in spec["scan_roots"]
        ):
            raise ValueError("trusted component release scan roots are invalid")
    return value["components"]


COMPONENT_RELEASES = _load_component_releases()
COMPONENT_ARCHIVE_LIMIT = 256 * 1024 * 1024
ALLOWED_UNITS = frozenset({
    "qsys-monitor.service", "qsys-paper.service", "qsys-shadow-core.service",
    "qsys-health-observer.service", "qsys-live-core.service",
})
SYSTEMD_SOURCE_ROOT = Path("deploy/systemd")
SYSTEMD_UNIT_ROOT = Path("/etc/systemd/system")
SYSTEMD_RUNTIME_ROOT = Path("/run/systemd/system")
QSYS_ETC_ROOT = Path("/etc/qsys")
# Only these legacy task directories may be provisioned by the platform.
# Component-owned releases prepare their own state via the component installer.
SYSTEMD_RUNTIME_DIRECTORIES = {
    "qsys-catalog-verify.service": (Path("/data/qsys/catalog-verify-state"),),
    "qsys-daily-archive.service": (
        Path("/home/ubuntu/qsys/var/daily-archive"),
        Path("/home/ubuntu/qsys/var/service-runs/daily-archive"),
    ),
}
# These are repository templates, not canonical production artifacts.  The two
# strategy-core units are deliberately customized for the site's user and
# checkout path after copying; the web-test unit belongs only to test.
SYSTEMD_EXCLUDED = frozenset({
    "qsys-live-core.service",
    "qsys-shadow-core.service",
    "qsys-web-test.service",
    "qsys-research-runner-test.service",
})
MARKET_DATA_CONSUMERS = (
    "qsys-monitor.service", "qsys-paper.service",
    "qsys-shadow-core.service", "qsys-live-core.service",
)
SYSTEMD_ENABLE_ON_INSTALL = frozenset({
    "qsys-limit-up-shadow.timer",
    "qsys-limit-up-arena-auction.timer",
    "qsys-storage-report.timer",
})
MONITOR_SHADOW_ARGUMENT = (
    "--limit-up-shadow-state /data/qsys/var-prod/limit-up-shadow.sqlite3"
)
MONITOR_RESEARCH_ARGUMENT = (
    "--limit-up-research-run /data/qsys/research/issue-210/run-20261010"
)


class SystemdApplyError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        backup_root: Path,
        rolled_back: bool = False,
        mutated_targets: set[Path] | None = None,
        started_units: set[str] | None = None,
        restarted_units: list[str] | None = None,
        manifest: dict[str, object] | None = None,
    ) -> None:
        super().__init__(message)
        self.backup_root = backup_root
        self.rolled_back = rolled_back
        self.mutated_targets = set(mutated_targets or ())
        self.started_units = set(started_units or ())
        self.restarted_units = list(restarted_units or ())
        self.manifest = manifest


def load_config() -> dict[str, object]:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    required = {
        "schema_version", "production_repo", "production_record_root",
        "test_record_root", "fingerprint_key", "uv_bin", "health_url",
    }
    if set(config) != required or config["schema_version"] != 1:
        raise ValueError("production entrypoint config must match schema version 1")
    for key in required - {"schema_version", "health_url"}:
        value = config[key]
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f"{key} must be an absolute path")
    if not isinstance(config["health_url"], str) or not config["health_url"]:
        raise ValueError("health_url must be a non-empty string")
    return config


def _run(
    command: list[str], *, cwd: Path, check: bool = True,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, cwd=cwd, check=check, text=True, capture_output=True, env=env,
    )


def _failure_detail(exc: BaseException) -> str:
    """Keep the first actionable subprocess diagnostic in the audit record."""
    parts = [str(exc)]
    if isinstance(exc, subprocess.CalledProcessError):
        diagnostic = (exc.stderr or exc.stdout or "").strip()
        if diagnostic:
            parts.append(diagnostic)
    return " | ".join(parts)[:500]


def _git_blob(repo: Path, sha: str, path: str) -> bytes:
    return subprocess.check_output(["git", "show", f"{sha}:{path}"], cwd=repo)


def _head(repo: Path) -> str:
    return _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()


def _branch(repo: Path) -> str:
    return _run(["git", "branch", "--show-current"], cwd=repo).stdout.strip()


def _dirty(repo: Path) -> bool:
    return bool(_run(
        ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=repo,
    ).stdout)


def _active(unit: str, repo: Path) -> bool:
    result = _run(["systemctl", "is-active", unit], cwd=repo, check=False)
    return result.returncode == 0 and result.stdout.strip() == "active"


def _enabled(unit: str, repo: Path) -> bool:
    result = _run(["systemctl", "is-enabled", unit], cwd=repo, check=False)
    return result.returncode == 0 and result.stdout.strip() == "enabled"


_STRICT_ENABLED_EXIT_CODES: dict[str, set[int]] = {
    "enabled": {0},
    "enabled-runtime": {0},
    "static": {0},
    "indirect": {0},
    "alias": {0},
    "generated": {0},
    "disabled": {1},
    "masked": {1},
    "masked-runtime": {1},
    "linked": {1},
    "linked-runtime": {1},
    "not-found": {4},
}


def _strict_is_enabled_query(unit: str, repo: Path) -> str:
    """Fail-closed is-enabled query; rejects blank, multi-line, unknown text, or contradictory exit codes."""
    result = _run(["systemctl", "is-enabled", unit], cwd=repo, check=False)
    raw = result.stdout
    if raw.endswith("\n"):
        raw = raw[:-1]
    if raw.endswith("\r"):
        raw = raw[:-1]
    if "\n" in raw or "\r" in raw:
        raise ValueError(f"multi-line systemd is-enabled output for {unit}: {result.stdout!r}")
    state = raw.strip()
    allowed_rc = _STRICT_ENABLED_EXIT_CODES.get(state)
    if allowed_rc is None or result.returncode not in allowed_rc:
        raise ValueError(
            f"unexpected systemd is-enabled result for {unit}: state={state!r} rc={result.returncode}"
        )
    return state


def _is_runtime_enabled(unit: str, repo: Path) -> bool:
    result = _run(["systemctl", "is-enabled", unit], cwd=repo, check=False)
    return result.returncode == 0 and result.stdout.strip() == "enabled-runtime"


def _web_healthy(config: dict[str, object]) -> bool:
    try:
        with urllib.request.urlopen(str(config["health_url"]), timeout=5) as response:
            return response.status == 200
    except OSError:
        return False


def _wait_for_web_healthy(config: dict[str, object], timeout_seconds: float = 60) -> bool:
    """systemctl start 对 Type=simple 只保证进程启动，HTTP 就绪须有界等待。"""
    deadline = time.monotonic() + timeout_seconds
    while True:
        if _web_healthy(config):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(1, remaining))


def status(config: dict[str, object]) -> dict[str, object]:
    repo = Path(str(config["production_repo"])).resolve(strict=True)
    return {
        "environment": "production",
        "sha": _head(repo),
        "branch": _branch(repo),
        "dirty": _dirty(repo),
        "healthy": _active("qsys-monitor.service", repo) and _web_healthy(config),
        "entrypoint_version": ENTRYPOINT_VERSION,
        "capabilities": list(ENTRYPOINT_CAPABILITIES),
        "component_switch_protocol": COMPONENT_SWITCH_PROTOCOL,
        "component_spec_sha256": {
            name: hashlib.sha256(json.dumps(
                spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            ).encode("utf-8")).hexdigest()
            for name, spec in COMPONENT_RELEASES.items()
        },
    }


def _restart_window(repo: Path) -> dict[str, object]:
    """Use the local canonical calendar; never infer a holiday from weekdays."""
    code = """
import json,sys
from pathlib import Path
from datetime import datetime, time
from zoneinfo import ZoneInfo
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse
from qsys.data.query_budget import query_budget

now = datetime.now(ZoneInfo("Asia/Shanghai"))
with query_budget(memory_limit_mb=128, temp_root=Path(sys.argv[2]), max_temp_directory_mb=128, threads=1):
    rows = WarehouseQuery(Warehouse(sys.argv[1])).trading_calendar(
        now.date(), now.date(), market="SSE", open_only=False,
    )
if rows.height != 1:
    raise RuntimeError("restart calendar coverage is missing or ambiguous")
trading = rows["is_open"][0]
if not isinstance(trading, bool):
    raise RuntimeError("restart calendar status is unknown")
blocked = trading and time(8, 45) <= now.time() < time(15, 40)
print(json.dumps({
    "checked_at": now.isoformat(), "trading_day": trading,
    "restart_allowed": not blocked,
}))
"""
    python = repo / ".venv" / "bin" / "python"
    audit = Path("/data/qsys/var-deployments")
    result = _run(["nice", "-n", "10", "ionice", "-c3", "timeout", "30s", str(python), "-B", "-c", code,
                   str(repo / "warehouse"), str(audit / "query-temp")], cwd=audit)
    value = json.loads(result.stdout)
    if set(value) != {"checked_at", "trading_day", "restart_allowed"}:
        raise ValueError("restart-window probe returned an invalid contract")
    return value


def _emergency_restart_authorization(args: argparse.Namespace) -> dict[str, Any] | None:
    """Accept only a root-installed, short-lived approval for this exact release."""
    try:
        fd = os.open(EMERGENCY_RESTART_AUTHORIZATION, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode) or info.st_uid != 0
            or info.st_mode & 0o022 or info.st_size > 8192
        ):
            raise ValueError("emergency restart authorization must be a bounded root-owned file")
        value = json.load(stream)
    fields = {
        "schema_version", "confirmation", "target_sha", "run_id", "actor",
        "repository", "authorized_at", "expires_at", "reason",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("invalid emergency restart authorization fields")
    if (
        value["schema_version"] != 1
        or value["confirmation"] != "ALLOW_EMERGENCY_RESTART"
        or value["target_sha"] != args.sha or value["run_id"] != args.run_id
        or value["actor"] != args.actor or value["repository"] != args.repository
        or args.failure_point != "none"
        or not isinstance(value["reason"], str) or not value["reason"].strip()
        or len(value["reason"]) > 1000
    ):
        raise ValueError("emergency restart authorization does not match this release")
    authorized = datetime.fromisoformat(value["authorized_at"])
    expires = datetime.fromisoformat(value["expires_at"])
    now = datetime.now(UTC)
    if (
        authorized.tzinfo is None or expires.tzinfo is None
        or not authorized <= now < expires
        or not timedelta(0) < expires - authorized <= timedelta(hours=2)
    ):
        raise ValueError("emergency restart authorization is expired or exceeds two hours")
    return value


def _resources(config: dict[str, object]) -> dict[str, object]:
    disk = shutil.disk_usage(Path(str(config["production_record_root"])).parent)
    fields: dict[str, int] = {}
    for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
        key, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            fields[key] = int(parts[0]) * 1024
    available = fields.get("MemAvailable", 0)
    return {
        "disk_free_bytes": disk.free,
        "memory_available_bytes": available,
        "ok": disk.free >= 5 * 1024 ** 3 and available >= 512 * 1024 ** 2,
    }


def _rollback_ready(config: dict[str, object], sha: str) -> bool:
    root = Path(str(config["production_record_root"]))
    for path in root.glob("*/record.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if record.get("status") == "success" and sha in record.get("after", {}).values():
            return True
    return False


def _checklist_checks(
    restart_window: dict[str, object], resources: dict[str, object],
    rollback_ready: bool, test_run: str, *, needs_rollback: bool,
    restart_authorization: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    return [
        {
            "name": "test-tree-evidence", "status": "passed",
            "detail": f"successful test deployment run={test_run}",
        },
        {
            "name": "restart-window",
            "status": "passed" if restart_window["restart_allowed"] or restart_authorization else "failed",
            "detail": (
                f"checked_at={restart_window['checked_at']}; "
                f"trading_day={str(restart_window['trading_day']).lower()}"
                f"; restart_allowed={str(restart_window['restart_allowed']).lower()}"
                + ("; explicit emergency exception=" + json.dumps(restart_authorization, ensure_ascii=False)
                   if restart_authorization else "")
            ),
        },
        {
            "name": "resource-headroom",
            "status": "passed" if resources["ok"] else "failed",
            "detail": (
                f"disk_free_bytes={resources['disk_free_bytes']}; "
                f"memory_available_bytes={resources['memory_available_bytes']}"
            ),
        },
        {
            "name": "rollback-target",
            "status": "passed" if rollback_ready or not needs_rollback else "failed",
            "detail": "previous SHA is a recorded successful release" if needs_rollback else "no version switch",
        },
    ]


def deployment_history(config: dict[str, object]) -> dict[str, object]:
    """Build the non-secret successful-release index used by rollback audits."""
    root = Path(str(config["production_record_root"]))
    successes: list[dict[str, object]] = []
    for path in root.glob("*/record.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            completed = datetime.fromisoformat(str(record["completed_at"]))
        except (KeyError, OSError, ValueError, json.JSONDecodeError):
            continue
        if record.get("status") != "success" or completed.tzinfo is None:
            continue
        successes.append({
            "run_id": str(record.get("run_id", "")),
            "completed_at": completed.isoformat(),
            "source_sha": str(record.get("source_sha", "")),
            "nodes": sorted(record.get("after", {})),
            "record": str(path),
            "_completed": completed.astimezone(UTC),
        })
    successes.sort(key=lambda item: item["_completed"], reverse=True)
    cutoff = datetime.now(UTC) - timedelta(days=30)
    recent_30_days = [item for item in successes if item["_completed"] >= cutoff]
    for item in successes:
        item.pop("_completed")
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "policy": {"minimum_successes": 10, "minimum_days": 30, "records_pruned": False},
        "latest_successes": successes[:10],
        "successes_within_30_days": recent_30_days,
    }


RELEASE_SUMMARY_HISTORY = 20
RELEASE_SUMMARY_EVENTS = 60
_RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
_CHECK_NAME = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_DIGITS = re.compile(r"^[0-9]{1,20}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
ATTESTATION_NAME = "attestation.json"


def _read_attestation(folder: Path) -> dict[str, object] | None:
    """workflow 写回的三方回执（#697）；格式不符一律当作没有，不猜。"""
    try:
        data = json.loads((folder / ATTESTATION_NAME).read_text(encoding="utf-8"))
        attested = datetime.fromisoformat(str(data["attested_at"]))
    except (KeyError, OSError, ValueError, json.JSONDecodeError):
        return None
    ok = (_DIGITS.fullmatch(str(data.get("workflow_run_id", "")))
          and _DIGITS.fullmatch(str(data.get("deployment_id", "")))
          and SHA_PATTERN.fullmatch(str(data.get("main_sha", "")))
          and _SHA256.fullmatch(str(data.get("whitelist_sha256", "")))
          and data.get("deployment_state") == "success" and attested.tzinfo is not None)
    if not ok:
        return None
    return {key: str(data[key]) for key in
            ("workflow_run_id", "deployment_id", "main_sha", "whitelist_sha256", "deployment_state")} | {
        "attested_at": attested.astimezone(UTC).isoformat()}


def release_summary(config: dict[str, object]) -> dict[str, object]:
    """Public, non-secret per-component release summary for the read-only ops snapshot (#697).

    Only whitelisted, format-validated fields leave the private records: run id, completion
    time, status, source SHA, PR number, the recorded rollback target, check names/results
    and the workflow attestation (run / Deployment ids, main SHA, whitelist digest). No
    repository, actor, check details, config fingerprints or node identities. Anything
    malformed becomes null or is skipped. Failed and rolled-back releases are kept so the
    page can show them; ``latest_success`` / ``recent_successes`` stay for older readers.
    """
    root = Path(str(config["production_record_root"]))
    cutoff = datetime.now(UTC) - timedelta(days=30)
    per: dict[str, list[dict[str, object]]] = {}
    for path in root.glob("*/record.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            completed = datetime.fromisoformat(str(record["completed_at"]))
        except (KeyError, OSError, ValueError, json.JSONDecodeError):
            continue
        status = record.get("status")
        if status not in ("success", "failure", "rolled_back") or completed.tzinfo is None:
            continue
        run_id = str(record.get("run_id", ""))
        components = record.get("components")
        if not _RUN_ID_PATTERN.fullmatch(run_id) or not isinstance(components, list):
            continue
        sha = str(record.get("source_sha", ""))
        pr = record.get("pr_number")
        targets = record.get("rollback_targets") if isinstance(record.get("rollback_targets"), dict) else {}
        checks = [{"name": str(c["name"]), "status": str(c["status"])}
                  for c in record.get("checks") or [] if isinstance(c, dict)
                  and _CHECK_NAME.fullmatch(str(c.get("name", "")))
                  and c.get("status") in ("passed", "failed", "skipped")]
        attestation = _read_attestation(path.parent) if status == "success" else None
        for component in components:
            if component not in COMPONENT_RELEASES:
                continue
            rollback = str(targets.get(component, ""))
            per.setdefault(component, []).append({
                "run_id": run_id,
                "status": status,
                "completed_at": completed.astimezone(UTC).isoformat(),
                "source_sha": sha if SHA_PATTERN.fullmatch(sha) else None,
                "pr_number": pr if isinstance(pr, int) and not isinstance(pr, bool) and pr > 0 else None,
                "rollback_sha": rollback if SHA_PATTERN.fullmatch(rollback) else None,
                "checks": checks,
                "attestation": attestation,
            })
    components_out: dict[str, object] = {}
    for component, items in sorted(per.items()):
        items.sort(key=lambda item: str(item["completed_at"]), reverse=True)
        recent = [item for item in items
                  if datetime.fromisoformat(str(item["completed_at"])) >= cutoff]
        successes = [item for item in items if item["status"] == "success"]
        legacy = lambda item: {k: item[k] for k in  # noqa: E731
                               ("run_id", "completed_at", "source_sha", "pr_number", "rollback_sha")}
        entry: dict[str, object] = {
            "recent_successes": [legacy(i) for i in recent if i["status"] == "success"][:RELEASE_SUMMARY_HISTORY],
            "recent_releases": recent[:RELEASE_SUMMARY_EVENTS],
        }
        if successes:
            entry["latest_success"] = legacy(successes[0]) | {
                "checks": successes[0]["checks"], "attestation": successes[0]["attestation"]}
        components_out[component] = entry
    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat(),
        "components": components_out,
    }


def attest_release(args: argparse.Namespace, config: dict[str, object]) -> dict[str, object]:
    """Record the workflow's view of a successful release next to its node record (#697).

    Only after the workflow has marked the GitHub Deployment successful.  The node cannot
    reach GitHub, so the record + this attestation is the three-way evidence the read-only
    snapshot shows.  Refuses unknown or non-successful records and never overwrites a
    different attestation.
    """
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    for value, name in ((args.workflow_run_id, "workflow-run-id"), (args.deployment_id, "deployment-id")):
        if not _DIGITS.fullmatch(value):
            raise ValueError(f"{name} must be digits")
    if not SHA_PATTERN.fullmatch(args.main_sha):
        raise ValueError("main-sha must be a full lowercase SHA")
    if not _SHA256.fullmatch(args.whitelist_sha256):
        raise ValueError("whitelist-sha256 must be a lowercase SHA-256")
    folder = Path(str(config["production_record_root"])) / args.run_id
    record = json.loads((folder / "record.json").read_text(encoding="utf-8"))
    if record.get("run_id") != args.run_id or record.get("status") != "success":
        raise ValueError("only a successful production record can be attested")
    payload = {
        "schema_version": 1, "run_id": args.run_id, "workflow_run_id": args.workflow_run_id,
        "deployment_id": args.deployment_id, "deployment_state": "success",
        "main_sha": args.main_sha, "whitelist_sha256": args.whitelist_sha256,
        "attested_at": datetime.now(UTC).isoformat(),
    }
    target = folder / ATTESTATION_NAME
    if target.exists():
        existing = json.loads(target.read_text(encoding="utf-8"))
        same = {k: existing.get(k) for k in payload if k != "attested_at"} == {
            k: v for k, v in payload.items() if k != "attested_at"}
        if not same:
            raise ValueError("a different attestation already exists for this run")
        return {"ok": True, "unchanged": True}
    _write_public_json(target, payload)
    _refresh_success_index(config)
    return {"ok": True, "path": str(target)}


def _write_public_json(target: Path, payload: dict[str, object]) -> None:
    fd, temporary = tempfile.mkstemp(prefix=f"{target.stem}.", suffix=".json", dir=target.parent)
    path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(path, 0o644)  # 只含非敏感摘要，供 ops-snapshot 账号只读
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)


def _refresh_success_index(config: dict[str, object]) -> Path:
    target = Path(str(config["production_record_root"])).parent / "success-index.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix="success-index.", suffix=".json", dir=target.parent)
    path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(deployment_history(config), stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        path.replace(target)
    finally:
        path.unlink(missing_ok=True)
    # 公开摘要失败不能让已成功的发布记录变成失败；下一次发布会重写（#697）
    try:
        _write_public_json(target.parent / "release-summary.json", release_summary(config))
    except (OSError, ValueError) as exc:
        print(f"release summary not refreshed: {type(exc).__name__}", file=sys.stderr)
    return target


def _validate_drill(args: argparse.Namespace, *, expected: str) -> None:
    failure = getattr(args, "failure_point", "none")
    if failure not in FAILURE_POINTS:
        raise ValueError("unsupported failure injection point")
    if failure != "none" and (
        failure != expected
        or not args.run_id.startswith("drill-")
        or getattr(args, "drill_confirmation", "") != "DRILL_ROLLBACK"
    ):
        raise ValueError("failure injection requires a drill run-id and DRILL_ROLLBACK")


def _fetch_and_validate_target(repo: Path, sha: str) -> str:
    if not SHA_PATTERN.fullmatch(sha):
        raise ValueError("sha must be a full 40-character lowercase commit SHA")
    _run(["git", "fetch", "--no-tags", "origin", "main"], cwd=repo)
    _run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], cwd=repo)
    ancestor = _run(
        ["git", "merge-base", "--is-ancestor", sha, "origin/main"],
        cwd=repo, check=False,
    )
    if ancestor.returncode != 0:
        raise ValueError("target is not an ancestor of origin/main")
    return _run(["git", "rev-parse", f"{sha}^{{tree}}"], cwd=repo).stdout.strip()


def _successful_test_run(config: dict[str, object], tree: str) -> str:
    root = Path(str(config["test_record_root"])).resolve(strict=True)
    candidates: list[tuple[str, str]] = []
    for path in root.glob("*/record.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (
            record.get("schema_version") == 1
            and record.get("environment") == "test"
            and record.get("status") == "success"
            and record.get("source_tree") == tree
            and (
                record.get("after", {}).get("linux") == record.get("source_sha")
                or record.get("components") == []
            )
        ):
            candidates.append((str(record.get("completed_at", "")), str(record["run_id"])))
    if not candidates:
        raise ValueError("no successful test deployment has the target Git tree")
    return max(candidates)[1]


def _plan(repo: Path, before: str, target: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="qsys-production-plan-") as temporary:
        worktree = Path(temporary) / "target"
        _run(["git", "worktree", "add", "--detach", str(worktree), target], cwd=repo)
        try:
            result = _run([
                "/usr/bin/env", "PYTHONPATH=src", "python3",
                "scripts/deployment_contract.py", "plan",
                "--environment", "production", "--base", before, "--target", target,
            ], cwd=worktree)
            return json.loads(result.stdout)
        finally:
            _run(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo, check=False)


def _validate_components(plan: dict[str, Any], requested: list[str]) -> list[str]:
    if len(requested) != len(set(requested)) or set(requested) - ALLOWED_COMPONENTS:
        raise ValueError("components must be unique production Linux components")
    planned = sorted(set(plan["components"]) & ALLOWED_COMPONENTS)
    if sorted(requested) != planned:
        raise ValueError(f"requested components do not match plan: expected {','.join(planned)}")
    if plan["unknown_paths"]:
        raise ValueError("deployment plan contains unknown paths")
    return planned


def _validate_windows_components(plan: dict[str, Any], requested: list[str]) -> list[str]:
    if requested == ["auto"]:
        requested = sorted(set(plan["components"]) & ALLOWED_WINDOWS_COMPONENTS)
    if len(requested) != len(set(requested)) or set(requested) - ALLOWED_WINDOWS_COMPONENTS:
        raise ValueError("components must be unique production Windows components")
    planned = sorted(set(plan["components"]) & ALLOWED_WINDOWS_COMPONENTS)
    if sorted(requested) != planned:
        raise ValueError(f"requested components do not match plan: expected {','.join(planned)}")
    if plan["unknown_paths"]:
        raise ValueError("deployment plan contains unknown paths")
    return planned


def _merge_plans(plans: list[dict[str, Any]]) -> dict[str, Any]:
    if not plans:
        raise ValueError("at least one deployment plan is required")
    fields = (
        "changed_paths", "ignored_paths", "components", "nodes", "linux_units",
        "windows_apps", "windows_tasks", "health_checks", "unknown_paths",
    )
    return {
        field: sorted({item for plan in plans for item in plan[field]})
        for field in fields
    }


def _windows_status(repo: Path, sha: str, run_id: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="qsys-windows-status-") as temporary:
        coordinator = Path(temporary) / "qsys-windows-deploy-coordinator.py"
        coordinator.write_bytes(_git_blob(repo, sha, WINDOWS_COORDINATOR_PATH))
        completed = _run([
            sys.executable, str(coordinator), "--repo", str(repo), "--sha", sha,
            "--run-id", run_id, "--status-only",
        ], cwd=repo, check=False)
    stream = completed.stdout if completed.stdout.strip() else completed.stderr
    try:
        result = json.loads(stream)
    except json.JSONDecodeError as exc:
        raise ValueError("Windows coordinator status returned invalid JSON") from exc
    if completed.returncode != 0 or not result.get("ok"):
        raise ValueError(f"Windows coordinator status failed: {result}")
    return result


def _fingerprints(config: dict[str, object], repo: Path) -> dict[str, str]:
    result = json.loads(_run([
        str(config["uv_bin"]), "run", "--frozen", "python",
        "scripts/deployment_contract.py", "validate-config",
        "--environment", "production", "--config", "config/deploy.local.toml",
        "--fingerprint-key-file", str(config["fingerprint_key"]),
    ], cwd=repo).stdout)
    if not result.get("ok"):
        raise ValueError("production configuration validation failed")
    return {f"linux_{key}": value for key, value in result["fingerprints"].items()}


def _wait_healthy(config: dict[str, object], units: list[str], repo: Path) -> bool:
    for attempt in range(20):
        if all(_active(unit, repo) for unit in units) and _web_healthy(config):
            return True
        if attempt < 19:
            time.sleep(1)
    return False


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _live_identity(repo: Path) -> dict[str, str]:
    result = _run([
        "systemctl", "show", "qsys-live-core.service",
        "--property=ActiveState", "--property=MainPID",
        "--property=ExecMainStartTimestampMonotonic",
    ], cwd=repo)
    values = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if values.get("ActiveState") != "active" or not values.get("MainPID", "").isdigit():
        raise ValueError("live core is not active with a numeric MainPID")
    if int(values["MainPID"]) <= 0 or not values.get("ExecMainStartTimestampMonotonic"):
        raise ValueError("live core identity is incomplete")
    return {
        "pid": values["MainPID"],
        "started_monotonic": values["ExecMainStartTimestampMonotonic"],
        "repo_sha": _head(repo),
    }


def _unit_identity_token(unit: str, repo: Path) -> str:
    """Return a stable, record-safe identity for a protected peer unit."""
    values = _systemd_show_props(unit, (
        "LoadState", "ActiveState", "MainPID", "ExecMainStartTimestampMonotonic",
    ), repo)
    pid, started = values["MainPID"], values["ExecMainStartTimestampMonotonic"]
    if (values["LoadState"] not in {"loaded", "not-found", "masked"}
            or values["ActiveState"] not in {"active", "inactive", "failed"}
            or not pid.isdecimal() or not started.isdecimal()
            or (values["ActiveState"] == "active" and (
                values["LoadState"] != "loaded" or int(pid) <= 0 or int(started) <= 0))):
        raise ValueError(f"invalid protected unit identity: {unit}")
    return json.dumps({
        "load": values["LoadState"], "active": values["ActiveState"],
        "pid": pid, "started": started,
    }, sort_keys=True, separators=(",", ":"))


def _live_preflight(repo: Path) -> None:
    _run([
        str(repo / ".venv/bin/python"), "scripts/live_preflight.py",
        "--config", "config/deploy.local.toml", "--require-live",
    ], cwd=repo)


LIVE_STATE_BINDING = Path("/etc/qsys/components/live-core/state-binding-v1")
LIVE_STATE_ROOT = Path("/home/ubuntu/qsys/var/live-core/var")


def _state_reader_maintenance_identity(repo: Path) -> dict[str, str]:
    """Bind trusted stopped-trading facts without initializing trading code.

    Selection is restricted at the caller. The data-writer guard additionally
    requires its timer and oneshot to remain inactive.
    """
    result = _run([
        "systemctl", "show", "qsys-live-core.service",
        "--property=LoadState,ActiveState,SubState,MainPID,UnitFileState,"
        "ExecMainStartTimestampMonotonic",
    ], cwd=repo)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    expected = {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead",
                "MainPID": "0", "UnitFileState": "disabled"}
    if any(values.get(key) != value for key, value in expected.items()):
        raise ValueError("state reader maintenance requires an inactive, disabled Live core")
    info = LIVE_STATE_BINDING.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
            or LIVE_STATE_BINDING.read_bytes() != b"qsys-live-core-state-v1\n"):
        raise ValueError("state reader maintenance requires the trusted existing state binding")
    facts = {}
    for name in ("KILL", "live-state.sqlite3"):
        path = LIVE_STATE_ROOT / name
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            raise ValueError("state reader maintenance requires existing state and local KILL")
        facts[name] = {"sha256": _sha256(path), "dev": info.st_dev, "ino": info.st_ino,
                       "mtime_ns": info.st_mtime_ns, "mode": info.st_mode,
                       "uid": info.st_uid, "gid": info.st_gid}
    return {
        "pid": "0", "started_monotonic": values.get("ExecMainStartTimestampMonotonic", "0"),
        "repo_sha": _head(repo),
        "maintenance_facts": json.dumps(facts, sort_keys=True, separators=(",", ":")),
    }


def _quiescent_data_maintenance_identity(repo: Path, component: str) -> dict[str, str]:
    """Bind the exact idle writer/verifier and stopped trading facts."""
    if component not in {"tushare-sync", "catalog-verify", "service-checks", "daily-archive",
                         "limit-up-shadow"}:
        raise ValueError("unsupported stopped-Live data maintenance component")
    identity = _state_reader_maintenance_identity(repo)
    label = {"tushare-sync": "tushare", "catalog-verify": "catalog",
             "service-checks": "service_checks", "daily-archive": "daily_archive",
             "limit-up-shadow": "limit_up_shadow"}[component]
    for unit in (f"qsys-{component}.timer", f"qsys-{component}.service"):
        result = _run([
            "systemctl", "show", unit,
            "--property=LoadState,ActiveState,MainPID,Result,ExecMainStatus,InvocationID",
        ], cwd=repo)
        values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        failed_terminal = (unit.endswith(".service") and values.get("ActiveState") == "failed"
                           and values.get("Result") == "exit-code"
                           and values.get("ExecMainStatus", "").isdigit()
                           and int(values["ExecMainStatus"]) > 0
                           and re.fullmatch(r"[0-9a-f]{32}", values.get("InvocationID", "")))
        if (values.get("LoadState") != "loaded"
                or (values.get("ActiveState") != "inactive" and not failed_terminal)
                or (unit.endswith(".service") and values.get("MainPID") != "0")):
            raise ValueError(f"{label} maintenance requires inactive timer and idle oneshot")
        if unit.endswith(".service"):
            identity[f"{label}_terminal"] = json.dumps(values, sort_keys=True, separators=(",", ":"))
    return identity


def _tushare_maintenance_identity(repo: Path) -> dict[str, str]:
    return _quiescent_data_maintenance_identity(repo, "tushare-sync")


def _catalog_maintenance_identity(repo: Path) -> dict[str, str]:
    return _quiescent_data_maintenance_identity(repo, "catalog-verify")


def _service_checks_maintenance_identity(repo: Path) -> dict[str, str]:
    return _quiescent_data_maintenance_identity(repo, "service-checks")


def _daily_archive_maintenance_identity(repo: Path) -> dict[str, str]:
    return _quiescent_data_maintenance_identity(repo, "daily-archive")


def _limit_up_shadow_maintenance_identity(repo: Path) -> dict[str, str]:
    # 只读研究榜单（#636）：timer 暂停、oneshot 空闲时才允许在停用 Live 期间升级。
    return _quiescent_data_maintenance_identity(repo, "limit-up-shadow")


PAPER_CGROUP_PROCS = Path("/sys/fs/cgroup/system.slice/qsys-paper.service/cgroup.procs")
PAPER_MAINTENANCE_TABLES = (
    "paper_accounts", "paper_positions", "paper_orders", "paper_fills", "paper_rejects",
    "paper_events", "paper_strategy_runs", "paper_equity", "paper_logs",
)


def _idle_paper_maintenance_identity(repo: Path) -> dict[str, str]:
    """Upgrade only an unarmed supervisor; never pause/resume an account here."""
    identity = _state_reader_maintenance_identity(repo)
    result = _run([
        "systemctl", "show", "qsys-paper.service",
        "--property=LoadState,ActiveState,MainPID,ControlGroup,User,Group",
    ], cwd=repo)
    unit = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    expected = {"LoadState": "loaded", "ActiveState": "active", "User": "qsys-paper",
                "Group": "qsys-paper", "ControlGroup": "/system.slice/qsys-paper.service"}
    pid = unit.get("MainPID", "")
    if (any(unit.get(k) != v for k, v in expected.items()) or not pid.isdigit()
            or int(pid) <= 0 or set(PAPER_CGROUP_PROCS.read_text().split()) != {pid}):
        raise ValueError("Paper maintenance requires only the existing isolated supervisor")
    path = repo / "var/workbench/workbench.sqlite3"
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Paper maintenance requires an existing regular Workbench database")
    facts = {"identity": [info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode],
             "tables": {}}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)) as con:
        con.execute("BEGIN")
        if con.execute("SELECT count(*) FROM paper_accounts WHERE status IN ('running','scheduled')").fetchone()[0]:
            raise ValueError("Paper maintenance forbids running or scheduled accounts")
        for table in PAPER_MAINTENANCE_TABLES:
            columns = con.execute(f'PRAGMA table_info("{table}")').fetchall()
            keys = [row[1] for row in sorted(columns, key=lambda row: row[5]) if row[5]]
            if not keys or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) for k in keys):
                raise ValueError("Paper maintenance requires known primary-key ordering")
            ordering = ",".join(f'"{k}"' for k in keys)
            digest, count = hashlib.sha256(), 0
            for row in con.execute(f'SELECT * FROM "{table}" ORDER BY {ordering}'):
                digest.update(json.dumps(row, ensure_ascii=True, separators=(",", ":")).encode() + b"\n")
                count += 1
            facts["tables"][table] = {"rows": count, "sha256": digest.hexdigest()}
    identity["paper_idle_facts"] = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    return identity


def _extract_component_archive(
    archive_path: Path, destination: Path, component: str,
) -> None:
    if component not in COMPONENT_RELEASES:
        raise ValueError("unsupported production component release")
    roots = tuple(
        str(root).rstrip("/")
        for root in COMPONENT_RELEASES[component]["scan_roots"]
    )
    with zipfile.ZipFile(archive_path) as archive:
        files: dict[str, zipfile.ZipInfo] = {}
        total = 0
        for item in archive.infolist():
            path = Path(item.filename)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("component artifact contains an unsafe path")
            if stat.S_ISLNK((item.external_attr >> 16) & 0o170000):
                raise ValueError("component artifact must not contain symlinks")
            if item.is_dir():
                continue
            if item.filename in files:
                raise ValueError("component artifact contains duplicate files")
            files[item.filename] = item
            total += item.file_size
        wheel_members = [
            name for name in files
            if Path(name).parent == Path("dist") and name.endswith(".whl")
        ]
        source_members = [
            name for name in files
            if name.endswith(".py") and name.startswith("source/") and any(
                name.removeprefix("source/") == root
                or name.removeprefix("source/").startswith(f"{root}/")
                for root in roots
            )
        ]
        if (
            set(files) != {"release.json", *wheel_members, *source_members}
            or len(wheel_members) != 1
            or not source_members
        ):
            raise ValueError(
                "component artifact must contain the manifest, one wheel and scan sources"
            )
        if total > COMPONENT_ARCHIVE_LIMIT:
            raise ValueError("component artifact expands beyond the size limit")
        for name, item in files.items():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)


def _receive_component_archive(expected_sha256: str, destination: Path) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", expected_sha256):
        raise ValueError("artifact SHA-256 must be 64 lowercase hexadecimal characters")
    archive = destination / "component.zip"
    digest = hashlib.sha256()
    size = 0
    with archive.open("wb") as output:
        while block := sys.stdin.buffer.read(1024 * 1024):
            size += len(block)
            if size > COMPONENT_ARCHIVE_LIMIT:
                raise ValueError("component artifact exceeds the size limit")
            digest.update(block)
            output.write(block)
    if size == 0 or digest.hexdigest() != expected_sha256:
        raise ValueError("component artifact SHA-256 mismatch")
    return archive


def _current_component_sha(component: str) -> str:
    current = Path(str(COMPONENT_RELEASES[component]["current"]))
    if not current.is_symlink():
        return "uninstalled"
    target = current.resolve(strict=True)
    value = target.name
    return value if SHA_PATTERN.fullmatch(value) else "unknown"


def _verify_component_release(
    target_repo: Path, sha: str, component: str, release: Path,
) -> None:
    target_config = json.loads(
        (target_repo / "deploy/component-releases.json").read_text(encoding="utf-8")
    )
    if (
        not isinstance(target_config, dict)
        or target_config.get("schema_version") != 1
        or not isinstance(target_config.get("components"), dict)
    ):
        raise ValueError("target component release whitelist is invalid")
    target_components = target_config["components"]
    if target_components.get(component) != COMPONENT_RELEASES[component]:
        raise ValueError("target component specification differs from installed whitelist")
    _run([
        sys.executable, "scripts/build_component_release.py", "--repo", str(target_repo),
        "verify", "--sha", sha, "--component", component,
        "--release", str(release),
    ], cwd=target_repo)


def _stage_component_release(
    config: dict[str, object], target_repo: Path, sha: str,
    component: str, extracted: Path,
) -> Path:
    spec = COMPONENT_RELEASES[component]
    release = Path(str(spec["release_root"])) / sha
    executable = release / str(spec["executable"])
    manifest = json.loads((extracted / "release.json").read_text(encoding="utf-8"))
    wheel_filename = str(manifest.get("wheel_filename", ""))
    if Path(wheel_filename).name != wheel_filename or not wheel_filename.endswith(".whl"):
        raise ValueError("component release wheel filename is invalid")
    wheel_relative = f"dist/{wheel_filename}"
    source_relatives = sorted(
        path.relative_to(extracted).as_posix()
        for path in (extracted / "source").rglob("*") if path.is_file()
    )
    if not source_relatives:
        raise ValueError("component release lacks scan sources")
    if release.exists():
        _verify_component_release(target_repo, sha, component, release)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("existing component release is incomplete")
        return release

    _run([
        "sudo", "-n", "install", "-d", "-o", "ubuntu", "-g", "ubuntu",
        "-m", "0755", str(release), str(release / "dist"),
    ], cwd=target_repo)
    try:
        for relative in ("release.json", wheel_relative, *source_relatives):
            target = release / relative
            _run([
                "sudo", "-n", "install", "-d", "-o", "ubuntu", "-g", "ubuntu",
                "-m", "0755", str(target.parent),
            ], cwd=target_repo)
            _run([
                "sudo", "-n", "install", "-o", "ubuntu", "-g", "ubuntu",
                "-m", "0644", str(extracted / relative), str(target),
            ], cwd=target_repo)
        # `install -d -o ubuntu` applies ownership to the requested leaf but
        # can leave automatically-created intermediate parents owned by root.
        # Normalize only this new release before running unprivileged tooling.
        _run([
            "sudo", "-n", "chown", "-R", "ubuntu:ubuntu", str(release),
        ], cwd=target_repo)
        environment = dict(os.environ)
        environment["UV_PROJECT_ENVIRONMENT"] = str(release / "venv")
        # The node cache may contain root-owned members left by historical
        # maintenance.  Copying keeps an immutable release independent of
        # shared-cache ownership and fs.protected_hardlinks policy.
        environment["UV_LINK_MODE"] = "copy"
        _run([
            str(config["uv_bin"]), "sync", "--frozen", "--no-dev",
            "--no-install-project",
        ], cwd=target_repo, env=environment)
        _run([
            str(config["uv_bin"]), "pip", "install", "--python",
            str(release / "venv/bin/python"), "--no-deps", str(release / wheel_relative),
        ], cwd=target_repo, env=environment)
        if not executable.is_file() or not os.access(executable, os.X_OK):
            raise ValueError("staged component release lacks its executable")
        _verify_component_release(target_repo, sha, component, release)
        _run(["chmod", "-R", "go-w", str(release)], cwd=target_repo)
        if component != _PREMARKET:
            _run(["sudo", "-n", "chown", "-R", "root:root", str(release)], cwd=target_repo)
            _verify_component_release(target_repo, sha, component, release)
        return release
    except (OSError, ValueError, subprocess.CalledProcessError):
        _run(["sudo", "-n", "rm", "-rf", "--", str(release)], cwd=target_repo, check=False)
        raise


def _systemd_targets(relative: str) -> tuple[Path, ...]:
    """Map one repository artifact to its production-owned destinations."""
    path = Path(relative)
    if path.parent != SYSTEMD_SOURCE_ROOT:
        raise ValueError(f"unsupported systemd artifact path: {relative}")
    if path.name in SYSTEMD_EXCLUDED:
        return ()
    if path.name == "qsys-market-data.env":
        return (QSYS_ETC_ROOT / "market-data.env",)
    if path.name == "qsys-market-data.conf":
        return tuple(
            SYSTEMD_UNIT_ROOT / f"{unit}.d" / "market-data.conf"
            for unit in MARKET_DATA_CONSUMERS
        )
    if path.name == "qsys-limit-up-shadow-web.conf":
        return (
            SYSTEMD_UNIT_ROOT / "qsys-monitor.service.d" / "limit-up-shadow.conf",
        )
    if path.name == "qsys-zz-limit-up-shadow-web.conf":
        return (
            SYSTEMD_UNIT_ROOT / "qsys-monitor.service.d" / "zz-limit-up-shadow.conf",
        )
    if path.suffix in {".service", ".timer"}:
        return (SYSTEMD_UNIT_ROOT / path.name,)
    raise ValueError(f"unsupported systemd artifact: {relative}")


def _systemd_artifacts(
    repo: Path, changed_paths: list[str],
) -> dict[Path, Path | None]:
    """Return deployable production systemd artifacts changed by this release."""
    desired: dict[Path, Path | None] = {}
    for relative in sorted(changed_paths):
        if not relative.startswith(f"{SYSTEMD_SOURCE_ROOT}/"):
            continue
        targets = _systemd_targets(relative)
        if not targets:
            continue
        source = repo / relative
        if source.is_symlink() or (source.exists() and not source.is_file()):
            raise ValueError(f"unsupported non-regular systemd source: {relative}")
        if source.is_file() and os.lstat(source).st_size == 0:
            raise ValueError(f"refusing to install empty systemd source: {relative}")
        if source.is_file():
            raw_text = source.read_text(encoding="utf-8", errors="ignore")
            if "\ufeff" in raw_text:
                raise ValueError(
                    f"refusing to install systemd unit containing UTF-8 BOM: {relative}"
                )
            buf = ""
            for raw_ln in raw_text.splitlines():
                if raw_ln.lstrip().startswith(("#", ";")):
                    continue
                trailing_bs = len(raw_ln) - len(raw_ln.rstrip("\\"))
                if trailing_bs % 2 == 1:
                    buf += raw_ln[:-1] + " "
                    continue
                logical = (buf + raw_ln).strip()
                buf = ""
                if logical and re.match(r"^Also\s*=", logical):
                    raise ValueError(
                        f"refusing to install systemd unit with [Install] Also=: {relative}"
                    )
            if buf.strip() and re.match(r"^Also\s*=", buf.strip()):
                raise ValueError(
                    f"refusing to install systemd unit with [Install] Also=: {relative}"
                )
        for target in targets:
            desired[target] = source if source.is_file() else None
    if not desired:
        raise ValueError(
            "linux-systemd selected but no deployable production artifact changed"
        )
    return desired


def _service_directives(path: Path) -> set[str]:
    """Read directive names only; never print configuration values."""
    section = ""
    keys: set[str] = set()
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line
        elif section == "[Service]" and "=" in line:
            keys.add(line.split("=", 1)[0].strip())
    return keys


def _require_platform_component_boundary(artifacts: dict[Path, Path | None]) -> None:
    for name, spec in COMPONENT_RELEASES.items():
        owned = Path(str(spec["dropin"]))
        if not owned.exists() and not owned.is_symlink():
            continue  # Legacy deployments still use their platform command.
        protected = {"ExecStart", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost", "ExecCondition", "ExecReload",
                     "User", "Group", "SupplementaryGroups", "WorkingDirectory", "ReadWritePaths",
                     "UMask", "RootDirectory", "RootImage"}
        protected.update(line.split("=", 1)[0] for line in spec["dropin_lines"] if "=" in line)
        for target, source in artifacts.items():
            if target == owned:
                raise ValueError(f"platform cannot replace component-owned drop-in: {name}")
            if target.parent != owned.parent:
                continue  # Base units remain platform-owned; the isolated drop-in overrides them.
            inspected = source if source is not None else target
            if not inspected.exists():
                continue
            conflicts = _service_directives(inspected) & protected
            if conflicts:
                raise ValueError(f"platform conflicts with isolated component {name}: "
                                 + ",".join(sorted(conflicts)))


def _systemd_deleted_units(artifacts: dict[Path, Path | None]) -> set[str]:
    return {
        target.name
        for target, source in artifacts.items()
        if source is None
        and target.parent == SYSTEMD_UNIT_ROOT
        and target.suffix in {".service", ".timer"}
    }


def _systemd_show_props(
    unit: str, props: tuple[str, ...], repo: Path,
) -> dict[str, str]:
    """Fail-closed systemd property query; refuses non-zero exit or missing keys."""
    # A first installation may have no drop-ins. Explicitly request empty fields.
    show_empty = ["--all"] if "DropInPaths" in props or "ExecMainStartTimestampMonotonic" in props else []
    result = _run(
        ["systemctl", "show", unit, *show_empty, f"--property={','.join(props)}"],
        cwd=repo, check=False,
    )
    if result.returncode != 0:
        raise ValueError(
            f"failed to query systemd properties for {unit} (rc={result.returncode})"
        )
    parsed: dict[str, str] = {}
    expected = set(props)
    for line in result.stdout.splitlines():
        if not line:
            continue
        if "=" not in line:
            raise ValueError(f"malformed systemd property line for {unit}: {line!r}")
        key, value = line.split("=", 1)
        if key not in expected:
            raise ValueError(f"unexpected systemd property {key} for {unit}")
        if key in parsed:
            raise ValueError(f"duplicate systemd property {key} for {unit}")
        parsed[key] = value.strip()
    missing = [prop for prop in props if prop not in parsed]
    if missing:
        raise ValueError(
            f"incomplete systemd properties for {unit}: missing {','.join(missing)}"
        )
    return parsed


def _systemd_list_jobs(unit: str, repo: Path) -> list[str]:
    """Fail-closed systemd job query; refuses non-zero exit."""
    result = _run(
        ["systemctl", "list-jobs", "--no-legend", "--no-pager", unit],
        cwd=repo, check=False,
    )
    if result.returncode != 0:
        raise ValueError(
            f"failed to query systemd jobs for {unit} (rc={result.returncode})"
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def _systemd_enablement_links(unit: str) -> list[Path]:
    links: list[Path] = []
    roots = (SYSTEMD_UNIT_ROOT, SYSTEMD_RUNTIME_ROOT)
    for root in roots:
        if not root.is_dir():
            continue
        for pattern in (f"*.wants/{unit}", f"*.requires/{unit}", f"*.upholds/{unit}"):
            links.extend(sorted(root.glob(pattern)))
        for entry in sorted(root.iterdir()):
            if not entry.is_symlink() or entry.name == unit:
                continue
            try:
                target = Path(os.readlink(entry))
            except OSError as exc:
                raise ValueError(f"failed to read systemd symlink {entry}: {exc}") from exc
            if target.name == unit:
                links.append(entry)
    return sorted(dict.fromkeys(links))


def _require_safe_target_parents(target: Path, unit: str) -> None:
    """Refuse symlinked or non-directory intermediate parents under managed systemd/etc roots."""
    managed_root: Path | None = None
    for root in (SYSTEMD_UNIT_ROOT, QSYS_ETC_ROOT):
        try:
            target.relative_to(root)
            managed_root = root
            break
        except ValueError:
            continue
    if managed_root is None:
        return
    try:
        root_st = os.lstat(managed_root)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        raise ValueError(
            f"refusing to traverse symlinked or non-directory systemd parent: {unit} ({managed_root})"
        )
    rel_parts = target.parent.relative_to(managed_root).parts
    current = managed_root
    for part in rel_parts:
        current = current / part
        try:
            pst = os.lstat(current)
        except FileNotFoundError:
            break
        if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
            raise ValueError(
                f"refusing to traverse symlinked or non-directory systemd parent: {unit} ({current})"
            )


def _require_safe_delete_target(target: Path, unit: str) -> bool:
    """Validate retired unit file identity before deletion; refuse masks and symlinks."""
    _require_safe_target_parents(target, unit)
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"refusing to delete symlink or mask systemd unit: {unit} ({target})")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"refusing to delete non-regular systemd unit: {unit} ({target})")
    if st.st_size == 0:
        raise ValueError(f"refusing to delete zero-byte mask systemd unit: {unit} ({target})")
    return True


def _systemd_residual_dropins(
    unit: str, artifacts: dict[Path, Path | None],
) -> list[Path]:
    planned_deletions = {target for target, source in artifacts.items() if source is None}
    residuals: list[Path] = []
    for root in (SYSTEMD_UNIT_ROOT, SYSTEMD_RUNTIME_ROOT):
        dropin_dir = root / f"{unit}.d"
        if not dropin_dir.is_dir():
            continue
        for conf in sorted(dropin_dir.glob("*.conf")):
            if conf not in planned_deletions:
                residuals.append(conf)
    return residuals


def _require_no_runtime_mask(target: Path, unit: str) -> None:
    """Refuse installing an /etc unit that would shadow a /run runtime mask."""
    if target.parent != SYSTEMD_UNIT_ROOT or target.suffix not in {".service", ".timer"}:
        return
    runtime_target = SYSTEMD_RUNTIME_ROOT / unit
    try:
        st = os.lstat(runtime_target)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_size == 0:
        raise ValueError(
            f"refusing to shadow runtime mask for systemd unit: {unit} ({runtime_target})"
        )


def _require_retired_units_idle(
    artifacts: dict[Path, Path | None], repo: Path,
    *, target_units: set[str] | None = None,
) -> tuple[dict[str, bool], dict[str, list[str]]]:
    """Fail-closed preflight for deleting retired systemd units."""
    deleted_units = _systemd_deleted_units(artifacts)
    allowed_triggers = deleted_units
    planned_deletions = {str(target) for target, source in artifacts.items() if source is None}
    if target_units is None:
        for target, source in sorted(artifacts.items(), key=lambda pair: str(pair[0])):
            if source is None and target.name not in deleted_units:
                _require_safe_delete_target(target, target.name)
    units_to_check = sorted(deleted_units if target_units is None else (deleted_units & target_units))
    existed: dict[str, bool] = {}
    observed_names: dict[str, list[str]] = {}
    allowed_file_states = {"", "disabled", "static", "not-found"}
    for unit in units_to_check:
        existed[unit] = _require_safe_delete_target(SYSTEMD_UNIT_ROOT / unit, unit)
        _require_no_runtime_mask(SYSTEMD_UNIT_ROOT / unit, unit)
        residuals = _systemd_residual_dropins(unit, artifacts)
        if residuals:
            raise ValueError(
                f"retired systemd unit still has residual drop-in: {unit} ({residuals[0]})"
            )
        props = _systemd_show_props(
            unit,
            ("Id", "Names", "LoadState", "ActiveState", "SubState", "UnitFileState",
             "FragmentPath", "TriggeredBy", "DropInPaths"),
            repo,
        )
        if not props["Id"]:
            raise ValueError(f"systemd returned empty Id for retired unit: {unit}")
        names_tokens = shlex.split(props["Names"])
        if unit not in names_tokens or (props["Id"] != unit and props["Id"] not in names_tokens):
            raise ValueError(
                f"systemd Id/Names mismatch for retired unit {unit}: id={props['Id']} names={props['Names']}"
            )
        if props["LoadState"] == "masked" or props["FragmentPath"] == "/dev/null":
            raise ValueError(f"refusing to delete masked systemd unit: {unit}")
        if props["LoadState"] not in {"loaded", "not-found"}:
            raise ValueError(
                f"refusing to delete systemd unit with LoadState={props['LoadState'] or 'empty'}: {unit}"
            )
        expected_fragment = str(SYSTEMD_UNIT_ROOT / unit)
        if props["LoadState"] == "loaded" and props["FragmentPath"] != expected_fragment:
            raise ValueError(
                f"retired systemd unit loads from unexpected fragment: {unit} ({props['FragmentPath'] or 'empty'})"
            )
        if props["UnitFileState"] not in allowed_file_states:
            raise ValueError(
                f"cannot delete systemd unit with UnitFileState={props['UnitFileState']}: {unit}"
            )
        if props["ActiveState"] != "inactive" or props["SubState"] != "dead":
            raise ValueError(
                f"cannot delete non-inactive systemd unit: {unit} "
                f"({props['ActiveState']}/{props['SubState']})"
            )
        for dropin in shlex.split(props["DropInPaths"]):
            if dropin not in planned_deletions:
                raise ValueError(
                    f"retired systemd unit still loads drop-in: {unit} ({dropin})"
                )
        for trigger in shlex.split(props["TriggeredBy"]):
            if trigger not in allowed_triggers:
                raise ValueError(
                    f"cannot delete systemd unit while trigger remains: {unit} ({trigger})"
                )
            trig_props = _systemd_show_props(
                trigger, ("ActiveState", "SubState", "UnitFileState"), repo,
            )
            if trig_props["ActiveState"] != "inactive" or trig_props["SubState"] != "dead":
                raise ValueError(
                    f"cannot delete systemd unit while trigger is active: {unit} ({trigger})"
                )
            if trig_props["UnitFileState"] not in allowed_file_states:
                raise ValueError(
                    f"cannot delete systemd unit while trigger has UnitFileState={trig_props['UnitFileState']}: {unit} ({trigger})"
                )
            if _systemd_enablement_links(trigger):
                raise ValueError(
                    f"cannot delete systemd unit while trigger has enablement symlink: {unit} ({trigger})"
                )
            if _systemd_list_jobs(trigger, repo):
                raise ValueError(
                    f"cannot delete systemd unit while trigger has queued jobs: {unit} ({trigger})"
                )
        names_to_check = list(dict.fromkeys((
            unit,
            props["Id"],
            *names_tokens,
        )))
        observed_names[unit] = names_to_check
        for name in names_to_check:
            links = _systemd_enablement_links(name)
            if links:
                raise ValueError(
                    f"cannot delete systemd unit with enablement symlink: {name} ({links[0]})"
                )
            jobs = _systemd_list_jobs(name, repo)
            if jobs:
                raise ValueError(f"cannot delete systemd unit with queued jobs: {name}")
    return existed, observed_names


def _systemd_restart_units(artifacts: dict[Path, Path | None]) -> list[str]:
    units: set[str] = set()
    for target, source in artifacts.items():
        changed = (target.exists() or target.is_symlink()) if source is None else (
            not target.is_file() or _sha256(target) != _sha256(source)
        )
        if not changed:
            continue
        if target.name == "market-data.conf" or target == QSYS_ETC_ROOT / "market-data.env":
            units.update(MARKET_DATA_CONSUMERS)
        elif (
            target.parent.name == "qsys-monitor.service.d"
            and target.name in {"limit-up-shadow.conf", "zz-limit-up-shadow.conf"}
        ):
            units.add("qsys-monitor.service")
        elif (
            source is not None
            and target.parent == SYSTEMD_UNIT_ROOT
            and target.suffix in {".service", ".timer"}
        ):
            units.add(target.name)
    return sorted(units - _systemd_deleted_units(artifacts))


def _prepare_systemd_runtime(artifacts: dict[Path, Path | None], repo: Path) -> None:
    for unit, directories in SYSTEMD_RUNTIME_DIRECTORIES.items():
        if artifacts.get(SYSTEMD_UNIT_ROOT / unit) is None:
            continue
        component = COMPONENT_RELEASES.get(unit.removeprefix("qsys-").removesuffix(".service"))
        if component and Path(component["dropin"]).exists():
            continue
        for directory in directories:
            # Refuse redirected parents; do not chown existing state or follow
            # a symlink into a different component's namespace.
            if any(parent.is_symlink() for parent in (directory, *directory.parents)):
                raise ValueError(f"runtime directory contains symlink: {directory}")
            if not directory.exists():
                if not directory.parent.is_dir():
                    raise ValueError(f"runtime parent is missing: {directory.parent}")
                _run(["sudo", "-n", "install", "-d", "-o", "ubuntu", "-g", "ubuntu",
                      "-m", "0755", str(directory)], cwd=repo)
            if not directory.is_dir():
                raise ValueError(f"runtime path is not a directory: {directory}")
            for access in ("-O", "-w", "-x"):
                _run(["sudo", "-n", "-u", "ubuntu", "test", access, str(directory)], cwd=repo)


def _verify_systemd_runtime(unit: str, repo: Path) -> None:
    if not unit.endswith(".service"):
        return
    raw = _run(["systemctl", "show", unit, "--property=ReadWritePaths", "--value"],
               cwd=repo).stdout.strip()
    for value in shlex.split(raw):
        if value.startswith("-"):
            continue  # systemd explicitly permits this path to be absent.
        path = Path(value.removeprefix("+"))
        if not path.is_absolute() or not path.exists():
            raise ValueError(f"systemd required writable path missing: {unit}: {value}")


def _unit_is_pre_inactive(unit: str, is_active: bool, repo: Path) -> bool:
    if is_active:
        return False
    st_res = _run(
        ["systemctl", "show", unit, "--property=ActiveState", "--value"],
        cwd=repo, check=False,
    )
    st_val = st_res.stdout.strip()
    unit_absent = not (SYSTEMD_UNIT_ROOT / unit).exists() and not (SYSTEMD_UNIT_ROOT / unit).is_symlink()
    return (
        (st_res.returncode == 0 and st_val == "inactive")
        or (unit_absent and st_res.returncode == 0 and st_val in {"", "loaded", "simple"})
    )


def _preview_systemd(
    repo: Path, target: str, changed_paths: list[str],
) -> dict[str, list[str]]:
    """Inspect target artifacts against /etc without changing either one."""
    with tempfile.TemporaryDirectory(prefix="qsys-production-systemd-preview-") as temporary:
        worktree = Path(temporary) / "target"
        _run(["git", "worktree", "add", "--detach", str(worktree), target], cwd=repo)
        try:
            artifacts = _systemd_artifacts(worktree, changed_paths)
            for target in sorted(artifacts, key=str):
                _require_safe_target_parents(target, target.name)
            _require_platform_component_boundary(artifacts)
            _require_retired_units_idle(artifacts, repo)
            for target, source in sorted(artifacts.items(), key=lambda pair: str(pair[0])):
                if source is not None:
                    _require_safe_target_parents(target, target.name)
                    _require_no_runtime_mask(target, target.name)
                    if target.exists() or target.is_symlink():
                        _require_safe_delete_target(target, target.name)
            units = _systemd_restart_units(artifacts)
            active_map = {unit: _active(unit, repo) for unit in units}
            active_units = [unit for unit in units if active_map[unit]]
            pre_inactive = {unit: _unit_is_pre_inactive(unit, active_map[unit], repo) for unit in units}
            enable_units = sorted(
                unit for unit in units
                if unit in SYSTEMD_ENABLE_ON_INSTALL
                and artifacts.get(SYSTEMD_UNIT_ROOT / unit) is not None
                and not _is_runtime_enabled(unit, repo)
                and (active_map[unit] or pre_inactive[unit])
                and (not _enabled(unit, repo) or not active_map[unit])
            )
            return {
                "targets": sorted(str(target_path) for target_path in artifacts),
                "restart_units": active_units,
                "inactive_units": sorted(set(units) - set(active_units)),
                "enable_units": enable_units,
            }
        finally:
            _run(
                ["git", "worktree", "remove", "--force", str(worktree)],
                cwd=repo, check=False,
            )


def _backup_systemd(
    config: dict[str, object], run_id: str, artifacts: dict[Path, Path | None],
    active: dict[str, bool], enabled: dict[str, bool],
) -> tuple[Path, dict[str, object]]:
    root = (
        Path(str(config["production_record_root"])).parent
        / "systemd-backups" / run_id
    )
    root.mkdir(parents=True, exist_ok=False)
    entries: list[dict[str, object]] = []
    for target in sorted(artifacts, key=str):
        existed = target.is_file() and not target.is_symlink()
        entry: dict[str, object] = {"path": str(target), "existed": existed}
        if existed:
            st = os.lstat(target)
            entry["mode"] = f"{st.st_mode & 0o7777:04o}"
            entry["uid"] = st.st_uid
            entry["gid"] = st.st_gid
            entry["sha256"] = _sha256(target)
            backup = root / target.relative_to("/")
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
        entries.append(entry)
    manifest: dict[str, object] = {
        "schema_version": 2,
        "targets": entries,
        "active_units": active,
        "enabled_units": enabled,
    }
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8",
    )
    return root, manifest


KNOWN_SERVICE_TYPES = frozenset({
    "simple", "exec", "forking", "oneshot", "dbus", "notify", "notify-reload", "idle",
})


def _systemd_show_value(unit: str, prop: str, repo: Path) -> str:
    """Fail-closed single-property query using --value; refuses non-zero, blank, or multi-line output."""
    result = _run(
        ["systemctl", "show", unit, f"--property={prop}", "--value"],
        cwd=repo, check=False,
    )
    if result.returncode != 0:
        raise ValueError(
            f"failed to query systemd property {prop} for {unit} (rc={result.returncode})"
        )
    raw = result.stdout
    if raw.endswith("\n"):
        raw = raw[:-1]
    if raw.endswith("\r"):
        raw = raw[:-1]
    if "\n" in raw or "\r" in raw:
        raise ValueError(f"unexpected systemd property {prop} output for {unit}: {result.stdout!r}")
    value = raw.strip()
    if not value:
        raise ValueError(f"empty systemd property {prop} output for {unit}: {result.stdout!r}")
    return value


def _restart_previously_active(
    units: list[str], active: dict[str, bool], repo: Path,
    *, window_guard: Any | None = None, restarted_out: list[str] | None = None,
) -> list[str]:
    restarted = restarted_out if restarted_out is not None else []
    for unit in units:
        if not active.get(unit, False):
            continue
        if unit.endswith(".service"):
            service_type = _systemd_show_value(unit, "Type", repo)
            if service_type not in KNOWN_SERVICE_TYPES:
                raise ValueError(f"unknown systemd service Type for {unit}: {service_type}")
            if service_type == "oneshot":
                continue
        if window_guard is not None and not window_guard():
            raise ValueError("production restart is prohibited during the trading window")
        restarted.append(unit)
        _run(["sudo", "-n", "systemctl", "restart", unit], cwd=repo)
    return restarted


def _verify_retired_units_absent(
    artifacts: dict[Path, Path | None], repo: Path,
    *, pre_names: dict[str, list[str]] | None = None,
) -> None:
    for unit in sorted(_systemd_deleted_units(artifacts)):
        residuals = _systemd_residual_dropins(unit, artifacts)
        if residuals:
            raise ValueError(
                f"deleted systemd unit still has residual drop-in: {unit} ({residuals[0]})"
            )
        props = _systemd_show_props(
            unit,
            ("Id", "Names", "LoadState", "ActiveState", "SubState",
             "UnitFileState", "TriggeredBy", "DropInPaths"),
            repo,
        )
        if not props["Id"]:
            raise ValueError(f"deleted systemd unit returned empty Id: {unit}")
        if props["LoadState"] != "not-found":
            raise ValueError(
                f"deleted systemd unit is still loaded: {unit} ({props['LoadState']})"
            )
        if props["ActiveState"] != "inactive" or props["SubState"] != "dead":
            raise ValueError(
                f"deleted systemd unit is still active: {unit} "
                f"({props['ActiveState']}/{props['SubState']})"
            )
        if props["UnitFileState"] not in {"", "not-found"}:
            raise ValueError(
                f"deleted systemd unit retains UnitFileState={props['UnitFileState']}: {unit}"
            )
        if props["TriggeredBy"]:
            raise ValueError(
                f"deleted systemd unit still triggered by: {unit} ({props['TriggeredBy']})"
            )
        if props["DropInPaths"]:
            raise ValueError(
                f"deleted systemd unit still loads drop-in: {unit} ({props['DropInPaths']})"
            )
        names_to_check = list(dict.fromkeys((
            unit,
            props["Id"],
            *shlex.split(props["Names"]),
            *((pre_names or {}).get(unit, ())),
        )))
        for name in names_to_check:
            if name != unit:
                alias_props = _systemd_show_props(name, ("LoadState", "ActiveState"), repo)
                if alias_props["LoadState"] != "not-found" or alias_props["ActiveState"] != "inactive":
                    raise ValueError(
                        f"deleted systemd alias is still present: {name} "
                        f"({alias_props['LoadState']}/{alias_props['ActiveState']})"
                    )
            links = _systemd_enablement_links(name)
            if links:
                raise ValueError(
                    f"deleted systemd unit still has enablement symlink: {name} ({links[0]})"
                )
            jobs = _systemd_list_jobs(name, repo)
            if jobs:
                raise ValueError(f"deleted systemd unit still has queued jobs: {name}")


def _systemd_verify_env() -> dict[str, str]:
    # Read existing fstab-generated mounts without running generators during verification.
    return {
        **os.environ,
        "SYSTEMD_UNIT_PATH": (
            "/etc/systemd/system:/run/systemd/system:/run/systemd/generator:"
            "/usr/local/lib/systemd/system:/lib/systemd/system:/usr/lib/systemd/system"
        ),
    }


def _verify_systemd_artifacts(
    artifacts: dict[Path, Path | None], units: list[str],
    active: dict[str, bool], repo: Path,
    *, pre_names: dict[str, list[str]] | None = None,
    expected_enable_units: set[str] | None = None,
) -> None:
    for target, source in artifacts.items():
        if source is None:
            if target.exists() or target.is_symlink():
                raise ValueError(f"deleted systemd artifact still exists: {target}")
        elif not target.is_file() or target.is_symlink() or _sha256(target) != _sha256(source):
            raise ValueError(f"installed systemd artifact differs from target: {target}")
    _verify_retired_units_absent(artifacts, repo, pre_names=pre_names)
    verify_targets = sorted({
        *(
            str(target) for target, source in artifacts.items()
            if source is not None and target.parent == SYSTEMD_UNIT_ROOT
            and target.suffix in {".service", ".timer"}
        ),
        *(
            str(SYSTEMD_UNIT_ROOT / unit) for unit in units
            if (SYSTEMD_UNIT_ROOT / unit).is_file()
        ),
    })
    if verify_targets:
        _run(["systemd-analyze", "verify", *verify_targets], cwd=repo, env=_systemd_verify_env())
    for unit in units:
        _verify_systemd_runtime(unit, repo)
        load_state = _systemd_show_value(unit, "LoadState", repo)
        if load_state != "loaded":
            raise ValueError(f"systemd unit is not loaded: {unit} ({load_state or 'unknown'})")
        if active.get(unit, False) and not _active(unit, repo):
            raise ValueError(f"previously active systemd unit is not active: {unit}")
        if (
            unit in SYSTEMD_ENABLE_ON_INSTALL
            and artifacts.get(SYSTEMD_UNIT_ROOT / unit) is not None
            and not _is_runtime_enabled(unit, repo)
            and (expected_enable_units is None or unit in expected_enable_units)
            and (not _enabled(unit, repo) or not _active(unit, repo))
        ):
            raise ValueError(f"systemd unit was not enabled and started: {unit}")
    shadow_dropin_installed = any(
        target.parent.name == "qsys-monitor.service.d"
        and target.name == "zz-limit-up-shadow.conf"
        and source is not None
        for target, source in artifacts.items()
    )
    if shadow_dropin_installed:
        effective = _run([
            "systemctl", "show", "qsys-monitor.service",
            "--property=ExecStart", "--value",
        ], cwd=repo).stdout
        if MONITOR_SHADOW_ARGUMENT not in effective:
            raise ValueError(
                "qsys-monitor effective ExecStart lacks the production shadow state"
            )
        if MONITOR_RESEARCH_ARGUMENT not in effective:
            raise ValueError(
                "qsys-monitor effective ExecStart lacks the frozen research run"
            )


def _validate_systemd_manifest(
    manifest: object, mutated_targets: set[Path] | None,
) -> tuple[list[dict[str, object]], dict[str, bool], dict[str, bool], dict[str, bool]] | None:
    if mutated_targets is None or not isinstance(manifest, dict):
        return None
    raw_targets = manifest.get("targets")
    raw_active = manifest.get("active_units")
    raw_enabled = manifest.get("enabled_units")
    if (
        not isinstance(raw_targets, list)
        or not isinstance(raw_active, dict)
        or not isinstance(raw_enabled, dict)
    ):
        return None
    if any(not isinstance(v, bool) for v in raw_active.values()):
        return None
    if any(not isinstance(v, bool) for v in raw_enabled.values()):
        return None
    if set(raw_active.keys()) != set(raw_enabled.keys()):
        return None
    raw_pre_inactive = manifest.get("pre_inactive_units")
    if (
        not isinstance(raw_pre_inactive, dict)
        or set(raw_pre_inactive.keys()) != set(raw_active.keys())
        or any(not isinstance(v, bool) for v in raw_pre_inactive.values())
    ):
        return None
    seen: set[Path] = set()
    items: list[dict[str, object]] = []
    for item in raw_targets:
        if not isinstance(item, dict):
            return None
        raw_path = item.get("path")
        existed = item.get("existed")
        if not isinstance(raw_path, str) or not raw_path or not isinstance(existed, bool):
            return None
        path = Path(raw_path)
        if path in seen:
            return None
        seen.add(path)
        if existed:
            sha = item.get("sha256")
            if not isinstance(sha, str) or not SHA256_PATTERN.fullmatch(sha):
                return None
        if path in mutated_targets:
            applied_action = item.get("applied_action")
            if not isinstance(applied_action, str) or applied_action not in {
                "delete", "install", "install_partial", "install_unreadable",
            }:
                return None
            if applied_action in {"install", "install_partial"}:
                applied_sha = item.get("applied_sha256")
                if not isinstance(applied_sha, str) or not SHA256_PATTERN.fullmatch(applied_sha):
                    return None
            elif item.get("applied_sha256") is not None:
                return None
            items.append(item)
    if {Path(str(item["path"])) for item in items} != mutated_targets:
        return None
    pre_inactive = {str(k): v for k, v in raw_pre_inactive.items()}
    return (
        items,
        {str(k): v for k, v in raw_active.items()},
        {str(k): v for k, v in raw_enabled.items()},
        pre_inactive,
    )


def _restore_systemd_state(
    units: list[str], active: dict[str, bool], enabled: dict[str, bool], repo: Path,
    *, started_units: set[str] | None = None,
    restarted_units: set[str] | None = None,
    pre_inactive: dict[str, bool] | None = None,
    window_guard: Any | None = None,
) -> bool:
    started = started_units if started_units is not None else set()
    restarted = restarted_units if restarted_units is not None else set()
    inactive_map = pre_inactive if pre_inactive is not None else {u: not active.get(u, False) for u in units}
    for unit in units:
        want_enabled = enabled.get(unit, False)
        if want_enabled and not _enabled(unit, repo):
            _run(["sudo", "-n", "systemctl", "enable", unit], cwd=repo)
        elif not want_enabled and unit in started:
            en_state = _strict_is_enabled_query(unit, repo)
            if en_state == "enabled":
                _run(["sudo", "-n", "systemctl", "disable", unit], cwd=repo)
            elif en_state == "enabled-runtime":
                _run(["sudo", "-n", "systemctl", "disable", "--runtime", unit], cwd=repo)
    actually_restarted = set(_restart_previously_active(units, active, repo, window_guard=window_guard))
    # Protect N-03: if a unit was restarted during apply (e.g. converted to resident)
    # but restored to Type=oneshot so _restart_previously_active skipped it, fail closed.
    for unit in restarted:
        if active.get(unit, False) and unit not in actually_restarted:
            return False
    for unit in units:
        if inactive_map.get(unit, False) and (bool(started) or bool(restarted)):
            cur_state = _systemd_show_value(unit, "ActiveState", repo)
            if cur_state != "inactive":
                if window_guard is not None and not window_guard():
                    return False
                _run(["sudo", "-n", "systemctl", "stop", unit], cwd=repo)
    return True


def _restore_systemd(
    backup_root: Path, manifest: dict[str, object], units: list[str], repo: Path,
    *, mutated_targets: set[Path] | None = None,
    started_units: set[str] | None = None,
    restarted_units: set[str] | None = None,
    restart_state: bool = True,
    stop_new_units: bool | None = None,
    window_guard: Any | None = None,
) -> bool:
    try:
        validated = _validate_systemd_manifest(manifest, mutated_targets)
        if validated is None:
            return False
        items, active, enabled, pre_inactive = validated
        started = set(started_units) if started_units is not None else set()
        # Verify backup integrity AND current on-disk target ownership BEFORE touching
        # runtime state (disable/stop) or writing anything back to /etc.
        unverified_targets: set[Path] = set()
        for item in items:
            target = Path(str(item["path"]))
            _require_safe_target_parents(target, target.name)
            if item["existed"]:
                backup = backup_root / target.relative_to("/")
                if not backup.is_file() or backup.is_symlink():
                    return False
                if _sha256(backup) != str(item["sha256"]):
                    return False
                _require_no_runtime_mask(target, target.name)
            applied_action = item["applied_action"]
            if applied_action == "delete":
                if target.exists() or target.is_symlink():
                    return False
            elif applied_action == "install_unreadable":
                try:
                    st = os.lstat(target)
                except FileNotFoundError:
                    return False
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    return False
                unverified_targets.add(target)
            else:
                try:
                    st = os.lstat(target)
                except FileNotFoundError:
                    return False
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    return False
                if applied_action == "install" and st.st_size == 0:
                    return False
                if _sha256(target) != str(item["applied_sha256"]):
                    return False
        restorable_items = [item for item in items if Path(str(item["path"])) not in unverified_targets]
        allow_stop_new = restart_state if stop_new_units is None else stop_new_units
        retained_new_targets: set[Path] = set()
        cannot_stop_started = bool(started) and (not allow_stop_new or bool(unverified_targets))
        # Disable/stop ALL units that this apply actually started/enabled (whether pre-existing
        # or newly installed) BEFORE removing any newly installed files.
        if not cannot_stop_started:
            for unit in sorted(started):
                en_state = _strict_is_enabled_query(unit, repo)
                if not enabled.get(unit, False) and en_state == "enabled":
                    _run(["sudo", "-n", "systemctl", "disable", unit], cwd=repo)
                elif not enabled.get(unit, False) and en_state == "enabled-runtime":
                    _run(["sudo", "-n", "systemctl", "disable", "--runtime", unit], cwd=repo)
                if pre_inactive.get(unit, False):
                    cur_state = _systemd_show_value(unit, "ActiveState", repo)
                    if cur_state != "inactive":
                        if window_guard is not None and not window_guard():
                            cannot_stop_started = True
                            break
                        _run(["sudo", "-n", "systemctl", "stop", unit], cwd=repo)
        # Fail closed: never delete any newly installed unit that is still non-inactive
        # (e.g. pulled up indirectly via Requires=/Wants= of a started or restarted unit).
        if not cannot_stop_started and (started or restarted_units):
            for item in restorable_items:
                if item["existed"]:
                    continue
                target = Path(str(item["path"]))
                if target.parent == SYSTEMD_UNIT_ROOT and target.suffix in {".service", ".timer"}:
                    if _systemd_show_value(target.name, "ActiveState", repo) != "inactive":
                        cannot_stop_started = True
                        break
        if cannot_stop_started:
            # Fail closed: when any unit started by this deploy (directly or indirectly)
            # cannot be confirmed stopped/disabled, retain ALL newly installed artifacts in
            # this batch and mark rollback failed.
            for item in restorable_items:
                if not item["existed"]:
                    retained_new_targets.add(Path(str(item["path"])))
        file_restore_items = [
            item for item in restorable_items
            if Path(str(item["path"])) not in retained_new_targets
        ]
        for item in file_restore_items:
            target = Path(str(item["path"]))
            _require_safe_target_parents(target, target.name)
            if item["existed"]:
                _require_no_runtime_mask(target, target.name)
                source = backup_root / target.relative_to("/")
                owner = str(item.get("uid", "root"))
                group = str(item.get("gid", "root"))
                mode = str(item.get("mode", "0644"))
                _run([
                    "sudo", "-n", "install", "-D", "-o", owner, "-g", group,
                    "-m", mode, str(source), str(target),
                ], cwd=repo)
            else:
                _run(["sudo", "-n", "rm", "-f", "--", str(target)], cwd=repo)
        _run(["sudo", "-n", "systemctl", "daemon-reload"], cwd=repo)
        # Verify restored files & metadata BEFORE touching runtime service state.
        for item in file_restore_items:
            target = Path(str(item["path"]))
            _require_safe_target_parents(target, target.name)
            if item["existed"]:
                backup = backup_root / target.relative_to("/")
                if not target.is_file() or target.is_symlink() or _sha256(target) != _sha256(backup):
                    return False
                _verify_target_matches_backup(target, item)
            else:
                if target.exists() or target.is_symlink():
                    return False
                if (
                    target.parent == SYSTEMD_UNIT_ROOT
                    and target.suffix in {".service", ".timer"}
                    and _systemd_enablement_links(target.name)
                ):
                    return False
        if restart_state and not unverified_targets and not retained_new_targets and not cannot_stop_started:
            state_ok = _restore_systemd_state(
                units, active, enabled, repo,
                started_units=started,
                restarted_units=restarted_units,
                pre_inactive=pre_inactive,
                window_guard=window_guard,
            )
            if not state_ok:
                return False
            for unit in units:
                if _active(unit, repo) != active.get(unit, False):
                    return False
                if pre_inactive.get(unit, False) and (bool(started) or bool(restarted_units)):
                    if _systemd_show_value(unit, "ActiveState", repo) != "inactive":
                        return False
                if unit in started:
                    en_state = _strict_is_enabled_query(unit, repo)
                    if (en_state == "enabled") != enabled.get(unit, False):
                        return False
                    if not enabled.get(unit, False) and en_state == "enabled-runtime":
                        return False
                elif _enabled(unit, repo) != enabled.get(unit, False):
                    return False
            return True
        return not unverified_targets and not retained_new_targets and not cannot_stop_started
    except (OSError, subprocess.CalledProcessError, ValueError):
        return False


def _verify_target_matches_backup(target: Path, entry: dict[str, object]) -> None:
    _require_safe_target_parents(target, target.name)
    if not entry["existed"]:
        if target.exists() or target.is_symlink():
            raise ValueError(f"systemd target appeared after backup: {target}")
        return
    try:
        st = os.lstat(target)
    except FileNotFoundError as exc:
        raise ValueError(f"systemd target disappeared after backup: {target}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"systemd target changed type after backup: {target}")
    if _sha256(target) != str(entry["sha256"]):
        raise ValueError(f"systemd target content changed after backup: {target}")
    if "mode" in entry and f"{st.st_mode & 0o7777:04o}" != str(entry["mode"]):
        raise ValueError(f"systemd target mode changed after backup: {target}")
    if "uid" in entry and st.st_uid != int(entry["uid"]):
        raise ValueError(f"systemd target uid changed after backup: {target}")
    if "gid" in entry and st.st_gid != int(entry["gid"]):
        raise ValueError(f"systemd target gid changed after backup: {target}")


def _apply_systemd(
    config: dict[str, object], repo: Path, run_id: str, changed_paths: list[str],
    *, allow_runtime_disruption: bool = True, defer_rollback: bool = False,
    window_guard: Any | None = None, tx_out: dict[str, Any] | None = None,
) -> tuple[dict[str, str], Path]:
    """Install, reload and verify the declared systemd state, rolling back on failure."""
    artifacts = _systemd_artifacts(repo, changed_paths)
    for target in sorted(artifacts, key=str):
        _require_safe_target_parents(target, target.name)
    _require_platform_component_boundary(artifacts)
    retired_existed, retired_names = _require_retired_units_idle(artifacts, repo)
    for target, source in sorted(artifacts.items(), key=lambda pair: str(pair[0])):
        if source is not None:
            _require_safe_target_parents(target, target.name)
            _require_no_runtime_mask(target, target.name)
            if target.exists() or target.is_symlink():
                _require_safe_delete_target(target, target.name)
    units = _systemd_restart_units(artifacts)
    active = {unit: _active(unit, repo) for unit in units}
    enabled = {unit: _enabled(unit, repo) for unit in units}
    pre_inactive: dict[str, bool] = {}
    runtime_enabled: set[str] = set()
    for unit in units:
        if _is_runtime_enabled(unit, repo):
            runtime_enabled.add(unit)
        pre_inactive[unit] = _unit_is_pre_inactive(unit, active[unit], repo)
    enable_units = sorted(
        unit for unit in units
        if unit in SYSTEMD_ENABLE_ON_INSTALL
        and artifacts.get(SYSTEMD_UNIT_ROOT / unit) is not None
        and unit not in runtime_enabled
        and (active.get(unit, False) or pre_inactive.get(unit, False))
        and (not enabled.get(unit, False) or not active.get(unit, False))
    )
    if not allow_runtime_disruption and (any(active.values()) or enable_units):
        raise ValueError("production restart is prohibited during the trading window")
    backup_root, manifest = _backup_systemd(
        config, run_id, artifacts, active, enabled,
    )
    manifest["pre_inactive_units"] = pre_inactive
    manifest_by_path = {
        str(item["path"]): item
        for item in manifest["targets"]
        if isinstance(item, dict)
    }
    _prepare_systemd_runtime(artifacts, repo)
    # Re-verify retired targets immediately before first write; refusal here has
    # zero write side effects and must NOT invoke rollback (protects new masks).
    if retired_existed:
        retired_existed, retired_names = _require_retired_units_idle(artifacts, repo)
    mutated_targets: set[Path] = set()
    started_units: set[str] = set()
    restarted_units: list[str] = []
    removed_count = 0
    already_absent_count = 0
    deleted_unit_names = _systemd_deleted_units(artifacts)
    if tx_out is not None:
        tx_out["mutated_targets"] = mutated_targets
        tx_out["started_units"] = started_units
        tx_out["restarted_units"] = restarted_units
        tx_out["artifacts"] = artifacts
        tx_out["retired_names"] = retired_names
        tx_out["manifest"] = manifest
    try:
        for target, source in artifacts.items():
            entry = manifest_by_path.get(str(target))
            if entry is None:
                raise ValueError(f"missing backup entry for target: {target}")
            if source is None:
                if not entry["existed"]:
                    _verify_target_matches_backup(target, entry)
                    if target.name in deleted_unit_names:
                        already_absent_count += 1
                    continue
                _require_safe_delete_target(target, target.name)
                if target.name in deleted_unit_names:
                    _, single_names = _require_retired_units_idle(
                        artifacts, repo, target_units={target.name},
                    )
                    retired_names[target.name] = list(dict.fromkeys((
                        *retired_names.get(target.name, ()),
                        *single_names.get(target.name, ()),
                    )))
                # Final identity/hash bind immediately before rm.
                _verify_target_matches_backup(target, entry)
                try:
                    _run(["sudo", "-n", "rm", "-f", "--", str(target)], cwd=repo)
                except (OSError, subprocess.CalledProcessError):
                    try:
                        _verify_target_matches_backup(target, entry)
                    except (OSError, ValueError):
                        entry["applied_action"] = "delete"
                        entry["applied_sha256"] = None
                        mutated_targets.add(target)
                    raise
                entry["applied_action"] = "delete"
                entry["applied_sha256"] = None
                mutated_targets.add(target)
                if target.name in deleted_unit_names:
                    removed_count += 1
            else:
                source_sha = _sha256(source)
                _require_safe_target_parents(target, target.name)
                _require_no_runtime_mask(target, target.name)
                if target.exists() or target.is_symlink():
                    _require_safe_delete_target(target, target.name)
                # Final identity/hash bind immediately before install.
                _verify_target_matches_backup(target, entry)
                try:
                    _run([
                        "sudo", "-n", "install", "-D", "-o", "root", "-g", "root",
                        "-m", "0644", str(source), str(target),
                    ], cwd=repo)
                except (OSError, subprocess.CalledProcessError):
                    try:
                        _verify_target_matches_backup(target, entry)
                    except (OSError, ValueError):
                        try:
                            cur_st = os.lstat(target)
                        except FileNotFoundError:
                            entry["applied_action"] = "delete"
                            entry["applied_sha256"] = None
                        else:
                            if not stat.S_ISLNK(cur_st.st_mode) and stat.S_ISREG(cur_st.st_mode):
                                try:
                                    observed_sha = _sha256(target)
                                except OSError:
                                    entry["applied_action"] = "install_unreadable"
                                    entry["applied_sha256"] = None
                                else:
                                    entry["applied_action"] = "install_partial"
                                    entry["applied_sha256"] = observed_sha
                            else:
                                entry["applied_action"] = "install"
                                entry["applied_sha256"] = source_sha
                        mutated_targets.add(target)
                    raise
                entry["applied_action"] = "install"
                entry["applied_sha256"] = source_sha
                mutated_targets.add(target)
        _run(["sudo", "-n", "systemctl", "daemon-reload"], cwd=repo)
        for unit in units:
            _verify_systemd_runtime(unit, repo)
        pre_verify_targets = sorted({
            *(
                str(target) for target, source in artifacts.items()
                if source is not None and target.parent == SYSTEMD_UNIT_ROOT
                and target.suffix in {".service", ".timer"}
            ),
            *(
                str(SYSTEMD_UNIT_ROOT / unit) for unit in units
                if (SYSTEMD_UNIT_ROOT / unit).is_file()
            ),
        })
        if pre_verify_targets:
            _run(["systemd-analyze", "verify", *pre_verify_targets], cwd=repo, env=_systemd_verify_env())
        _restart_previously_active(
            units, active, repo, window_guard=window_guard, restarted_out=restarted_units,
        )
        for unit in enable_units:
            if window_guard is not None and not window_guard():
                raise ValueError("production restart is prohibited during the trading window")
            started_units.add(unit)
            _run(
                ["sudo", "-n", "systemctl", "enable", "--now", unit],
                cwd=repo,
            )
        _verify_systemd_artifacts(
            artifacts, units, active, repo,
            pre_names=retired_names, expected_enable_units=set(enable_units),
        )
        (backup_root / "apply-state.json").write_text(
            json.dumps({
                "mutated_targets": sorted(str(p) for p in mutated_targets),
                "started_units": sorted(started_units),
                "restarted_units": sorted(restarted_units),
            }, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        if defer_rollback:
            raise SystemdApplyError(
                f"systemd apply failed; deferring coordinated rollback: {exc}",
                backup_root=backup_root,
                rolled_back=False,
                mutated_targets=mutated_targets,
                started_units=started_units,
                restarted_units=restarted_units,
                manifest=manifest,
            ) from exc
        can_restore_runtime = True
        if window_guard is not None:
            try:
                can_restore_runtime = bool(window_guard())
            except Exception:
                can_restore_runtime = False
        rollback_ok = _restore_systemd(
            backup_root, manifest, units, repo,
            mutated_targets=mutated_targets,
            started_units=started_units,
            restarted_units=set(restarted_units),
            restart_state=can_restore_runtime,
            window_guard=window_guard,
        )
        if not can_restore_runtime and (restarted_units or started_units):
            rollback_ok = False
        raise SystemdApplyError(
            f"systemd apply failed; rollback={'succeeded' if rollback_ok else 'failed'}: {exc}",
            backup_root=backup_root,
            rolled_back=rollback_ok,
            mutated_targets=mutated_targets,
            started_units=started_units,
            restarted_units=restarted_units,
            manifest=manifest,
        ) from exc
    installed_count = sum(1 for source in artifacts.values() if source is not None)
    return ({
        "name": "systemd-verify", "status": "passed",
        "detail": (
            f"installed and byte-verified {installed_count} targets; "
            f"preserved prior state for {len(units)} affected units; "
            f"removed {removed_count} retired units ({already_absent_count} already absent); "
            f"enabled {len(enable_units)} units"
        ),
    }, backup_root)


def _restore(
    config: dict[str, object], repo: Path, before: str, units: list[str],
    *, window_guard: Any | None = None,
) -> bool:
    try:
        _run(["git", "reset", "--hard", before], cwd=repo)
        _run([str(config["uv_bin"]), "sync", "--frozen"], cwd=repo)
        for unit in units:
            if window_guard is not None:
                try:
                    if not window_guard():
                        return False
                except Exception:
                    return False
            _run(["sudo", "-n", "systemctl", "restart", unit], cwd=repo)
    except (OSError, subprocess.CalledProcessError):
        return False
    return True


def _write_record(config: dict[str, object], run_id: str, record: dict[str, Any]) -> Path:
    root = Path(str(config["production_record_root"])) / run_id
    root.mkdir(parents=True, exist_ok=False)
    fd, temporary = tempfile.mkstemp(prefix="record.", suffix=".json", dir=root)
    path = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        path.replace(root / "record.json")
    finally:
        path.unlink(missing_ok=True)
    _refresh_success_index(config)
    return root / "record.json"


_PREMARKET = "premarket-limits"
_PREMARKET_ROOT = Path("/opt/qsys/components/premarket-limits")
_PREMARKET_UNIT = "qsys-premarket-limits.service"
_PREMARKET_GUARD = "[Unit]\nRefuseManualStart=yes\nConditionPathExists=!/\n"


def _trusted_directory(path: Path) -> None:
    for parent in (*reversed(path.parents), path):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(f"unsafe component parent: {parent}")


def _premarket_file(path: Path, repo: Path) -> tuple:
    return _component_file(path, repo)


def _component_file(path: Path, repo: Path) -> tuple:
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_nlink != 1
            or info.st_uid != 0 or info.st_gid != 0 or info.st_mode & 0o7022):
        raise ValueError(f"unsafe component file: {path}")
    acl = _run(["getfacl", "-cpn", "--", str(path)], cwd=repo).stdout
    if not acl.strip():
        raise ValueError("missing component ACL")
    return (_sha256(path), info.st_uid, info.st_gid, info.st_mode, info.st_mtime_ns, acl)


class _PremarketSwitch:
    """Keep the oneshot fenced across the inner installer and outer compensation."""

    def __init__(self, repo: Path, run_id: str, previous: str):
        self.repo = repo
        self.previous = previous
        spec = COMPONENT_RELEASES[_PREMARKET]
        self.current = _PREMARKET_ROOT / "current"
        self.releases = _PREMARKET_ROOT / "releases"
        self.dropin = SYSTEMD_UNIT_ROOT / (_PREMARKET_UNIT + ".d") / "zz-isolated-release.conf"
        if (spec["unit"] != _PREMARKET_UNIT or Path(spec["current"]) != self.current
                or Path(spec["release_root"]) != self.releases or Path(spec["dropin"]) != self.dropin):
            raise ValueError("unexpected premarket release paths")
        self.guard = self.dropin.with_name("zzz-qsys-deploy-guard.conf")
        self.backup = self.dropin.with_name(f".premarket-{run_id}.bak")
        self.displaced = self.dropin.with_name(f".premarket-{run_id}.displaced")
        self.displaced_link = self.current.with_name(f".premarket-{run_id}.displaced")
        self.saved_guard = self.dropin.with_name(f".premarket-{run_id}.guard")
        self.temp = self.dropin.with_name(f".premarket-{run_id}.restore")
        self.link = self.current.with_name(f".premarket-{run_id}.link")
        self._paths()
        for path in (self.backup, self.temp, self.link, self.guard, self.saved_guard,
                     self.displaced, self.displaced_link):
            if os.path.lexists(path):
                raise ValueError(f"premarket recovery artifact already present: {path}")
        self.original = self._pair(previous)
        self.loaded = self._idle(guarded=False)

    def _sudo(self, *args: str) -> None:
        _run(["sudo", "-n", *args], cwd=self.repo)

    def _paths(self) -> None:
        _trusted_directory(self.releases)
        _trusted_directory(self.dropin.parent)
        _require_no_runtime_mask(SYSTEMD_UNIT_ROOT / _PREMARKET_UNIT, _PREMARKET_UNIT)

    def candidate(self, sha: str, *, staged: bool = False) -> None:
        self._paths()
        if not SHA_PATTERN.fullmatch(sha):
            raise ValueError("invalid premarket target SHA")
        try:
            info = (self.releases / sha).lstat()
        except FileNotFoundError:
            if staged:
                raise
            return
        # Staging uses the maintenance account until the installer takes ownership.
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in {0, os.geteuid()}
                or info.st_mode & 0o022):
            raise ValueError("unsafe premarket candidate directory")

    def _pair(self, sha: str) -> tuple | None:
        self._paths()
        if sha == "uninstalled":
            if os.path.lexists(self.current) or os.path.lexists(self.dropin):
                raise ValueError("inconsistent uninstalled premarket release")
            return None
        if not SHA_PATTERN.fullmatch(sha):
            raise ValueError("unknown premarket release")
        target = self.releases / sha
        _trusted_directory(target)
        if not target.is_dir() or not self.current.is_symlink() or self.current.readlink() != target:
            raise ValueError("unexpected premarket current target")
        return _premarket_file(self.dropin, self.repo)

    def _idle_properties(self, partial: bool) -> dict[str, str]:
        self._paths()
        for unit in ("qsys-premarket-limits.timer", _PREMARKET_UNIT):
            keys = ("LoadState", "ActiveState", "NeedDaemonReload")
            if unit == _PREMARKET_UNIT:
                keys += ("DropInPaths", "RefuseManualStart", "ExecStart")
            props = _systemd_show_props(unit, keys, self.repo)
            if (props["LoadState"] != "loaded" or props["ActiveState"] != "inactive"
                    or props["NeedDaemonReload"] not in ({"no", "yes"} if partial and unit == _PREMARKET_UNIT else {"no"})
                    or _systemd_list_jobs(unit, self.repo)):
                raise ValueError(f"pause timer and ensure unit is idle and loaded: {unit}")
        return props

    def _idle(self, *, guarded: bool, partial: bool = False) -> str:
        props = self._idle_properties(partial)
        files = shlex.split(props["DropInPaths"])
        if (props["RefuseManualStart"] != ("yes" if guarded else "no")
                or (str(self.guard) in files) != guarded
                or (not partial and (str(self.dropin) in files) != os.path.lexists(self.dropin))
                or not props["ExecStart"]):
            raise ValueError("premarket loaded unit differs from disk or isolation lost")
        if guarded:
            _premarket_file(self.guard, self.repo)
            if self.guard.read_bytes() != _PREMARKET_GUARD.encode() or files[-1] != str(self.guard):
                raise ValueError("premarket isolation overridden")
        elif os.path.lexists(self.guard):
            raise ValueError("unexpected premarket guard")
        # systemctl includes mutable process timestamps after the argument vector.
        command, separator, rest = props["ExecStart"].partition(" ; argv[]=")
        argv, end, _ = rest.partition(" ;")
        if not end or not argv or props["ExecStart"].count("argv[]=") != 1:
            raise ValueError("ambiguous premarket ExecStart")
        return command + separator + argv

    def protect(self) -> None:
        if self._pair(self.previous) != self.original or self._idle(guarded=False) != self.loaded:
            raise ValueError("premarket changed while staging")
        if not self.dropin.parent.exists():
            self._sudo("mkdir", "-m", "0755", "--", str(self.dropin.parent))
        if self.original is not None:
            self._sudo("cp", "-aTn", "--", str(self.dropin), str(self.backup))
            if _premarket_file(self.backup, self.repo) != self.original:
                raise ValueError("premarket backup mismatch")
        try:
            self._arm()
            self.verify(self.previous, guarded=True, restored=True)
        except (OSError, ValueError, subprocess.CalledProcessError) as failure:
            # No installer has run. Only remove our guard if both the old
            # release and the effective fence can be positively verified.
            if os.path.lexists(self.guard):
                try:
                    self.release(self.previous, restored=True)
                except (OSError, ValueError, subprocess.CalledProcessError) as cleanup:
                    raise ValueError(
                        f"premarket protection failed; keep timer paused, check {self.guard} against DropInPaths before reload: "
                        + _failure_detail(failure) + " | " + _failure_detail(cleanup)
                    ) from cleanup
            raise

    def _arm(self) -> None:
        self._paths()
        if os.path.lexists(self.guard):
            raise ValueError("refuse to replace premarket guard")
        with tempfile.NamedTemporaryFile() as src:
            src.write(_PREMARKET_GUARD.encode())
            src.flush()
            self._sudo("install", "-o", "root", "-g", "root", "-m", "0644", src.name, str(self.guard))
        self._sudo("systemctl", "daemon-reload")

    def verify(self, sha: str, *, guarded: bool, restored: bool) -> None:
        pair = self._pair(sha)
        loaded = self._idle(guarded=guarded)
        if restored:
            if pair != self.original or loaded != self.loaded:
                raise ValueError("premarket compensation mismatch")
        else:
            lines = COMPONENT_RELEASES[_PREMARKET]["dropin_lines"]
            command, = [line.removeprefix("ExecStart=") for line in lines
                        if line.startswith("ExecStart=/")]
            if (self.dropin.read_bytes() != ("\n".join(lines) + "\n").encode()
                    or loaded != f"{{ path={command.split()[0]} ; argv[]={command}"):
                raise ValueError("premarket activated command mismatch")

    def _move_new(self, src: Path, dst: Path) -> None:
        if os.path.lexists(dst):
            raise ValueError(f"premarket destination occupied: {dst}")
        self._sudo("mv", "-Tn", "--", str(src), str(dst))
        # GNU mv -n may return success after skipping an occupied target.
        if os.path.lexists(src):
            raise ValueError(f"premarket paths changed during move: {src} -> {dst}")
        if not os.path.lexists(dst):
            raise ValueError(f"premarket destination missing: {dst}")

    def _displace(self, target: str) -> tuple | None:
        # A separate maintenance process need not honour our lock. Preserve and
        # verify the objects actually moved, including on first installation.
        link = self.current.readlink() if os.path.lexists(self.current) else None
        if link is not None and link not in {
            self.releases / sha for sha in (target, self.previous) if SHA_PATTERN.fullmatch(sha)
        }:
            raise ValueError("unknown premarket pointer during compensation")
        observed = None
        if os.path.lexists(self.dropin):
            observed = _premarket_file(self.dropin, self.repo)
            lines = COMPONENT_RELEASES[_PREMARKET]["dropin_lines"]
            candidate = ("\n".join(lines) + "\n").encode()
            if ((self.original is None or observed[0] != self.original[0])
                    and self.dropin.read_bytes() != candidate):
                raise ValueError("foreign premarket drop-in during compensation")
        if link is not None:
            self._move_new(self.current, self.displaced_link)
            if self.displaced_link.readlink() != link:
                raise ValueError("premarket pointer changed during move")
        if observed is not None:
            self._move_new(self.dropin, self.displaced)
            if _premarket_file(self.displaced, self.repo) != observed:
                raise ValueError("premarket drop-in changed during move")
        return observed

    def restore(self, target: str) -> None:
        self._idle(guarded=True, partial=True)
        if self.original is not None:
            if _premarket_file(self.backup, self.repo) != self.original:
                raise ValueError("premarket backup changed")
            old = self.releases / self.previous
            _trusted_directory(old)
            if not old.is_dir() or os.path.lexists(self.temp) or os.path.lexists(self.link):
                raise ValueError("unsafe premarket rollback target")
            self._sudo("cp", "-aT", "--", str(self.backup), str(self.temp))
            if _premarket_file(self.temp, self.repo) != self.original:
                raise ValueError("premarket restore copy mismatch")
            self._sudo("ln", "-sT", "--", str(old), str(self.link))
        observed = self._displace(target)
        if self.original is not None:
            self._move_new(self.link, self.current)
            try:
                self._move_new(self.temp, self.dropin)
            except (OSError, ValueError, subprocess.CalledProcessError) as failure:
                # Preserve the displaced file without replacing a concurrent writer.
                try:
                    if (observed and not os.path.lexists(self.dropin)
                            and _premarket_file(self.displaced, self.repo) == observed):
                        self._sudo("cp", "-aTn", "--", str(self.displaced), str(self.dropin))
                        if _premarket_file(self.dropin, self.repo) != observed:
                            raise ValueError("displaced file recovery mismatch")
                except (OSError, ValueError, subprocess.CalledProcessError) as recovery:
                    raise ValueError(
                        _failure_detail(failure) + " | displaced recovery: " + _failure_detail(recovery)
                    ) from recovery
                raise
        self._sudo("systemctl", "daemon-reload")
        self.verify(self.previous, guarded=True, restored=True)

    def release(self, sha: str, *, restored: bool) -> None:
        self.verify(sha, guarded=True, restored=restored)
        if os.path.lexists(self.saved_guard):
            raise ValueError("unexpected saved premarket guard")
        try:
            self._move_new(self.guard, self.saved_guard)
            self._sudo("systemctl", "daemon-reload")
            self.verify(sha, guarded=False, restored=restored)
        except (OSError, ValueError, subprocess.CalledProcessError) as failure:
            errors = [_failure_detail(failure)]
            try:
                self._paths()
                if not os.path.lexists(self.guard):
                    _premarket_file(self.saved_guard, self.repo)
                    if self.saved_guard.read_bytes() != _PREMARKET_GUARD.encode():
                        raise ValueError("saved guard changed")
                    self._move_new(self.saved_guard, self.guard)
                    self._sudo("systemctl", "daemon-reload")
                self._idle(guarded=True)
            except (OSError, ValueError, subprocess.CalledProcessError) as recovery:
                errors.append(_failure_detail(recovery))
                try:
                    props = self._idle_properties(partial=True)
                    if not os.path.lexists(self.guard):
                        self._arm()
                    elif (props["RefuseManualStart"] != "yes"
                          or str(self.guard) not in shlex.split(props["DropInPaths"])):
                        # Rename succeeded but the manager still has the unfenced unit.
                        _premarket_file(self.guard, self.repo)
                        if self.guard.read_bytes() != _PREMARKET_GUARD.encode():
                            raise ValueError("refusing to load a foreign guard")
                        self._sudo("systemctl", "daemon-reload")
                    self._idle(guarded=True)
                except (OSError, ValueError, subprocess.CalledProcessError) as fallback:
                    errors.append(_failure_detail(fallback))
                    raise ValueError("isolation unverified; keep timer paused: " + " | ".join(errors)) from fallback
                raise ValueError("guard restored by fallback: " + " | ".join(errors)) from recovery
            raise


def _require_switch_protocol(repo: Path, sha: str, component: str) -> None:
    # Check the exact Git objects before staging or stopping any unit. The gateway
    # is installed separately and must never import the target's recovery code.
    def source(path: str) -> str:
        return _run(["git", "show", f"{sha}:{path}"], cwd=repo).stdout

    marker = f'SWITCH_PROTOCOL = "{COMPONENT_SWITCH_PROTOCOL}"'
    if marker not in source(GENERIC_COMPONENT_INSTALLER).splitlines():
        raise ValueError("incompatible component installer")
    target = json.loads(source("deploy/component-releases.json"))
    if (not isinstance(target, dict) or target.get("schema_version") != 1
            or not isinstance(target.get("components"), dict)
            or target["components"].get(component) != COMPONENT_RELEASES[component]):
        raise ValueError("target component specification differs from installed whitelist")


class _ComponentSwitch:
    """Manage one pointer and one systemd drop-in while holding the deployment lock.

    Moves never cross filesystems. Keep old inodes (including ACLs) until the
    outcome is known. Only reverse a prefix of our own verified moves.
    """

    def __init__(self, repo: Path, args: argparse.Namespace, previous: str, active: bool):
        self.repo = repo
        self.component = args.component
        self.spec = COMPONENT_RELEASES[args.component]
        self.unit = self.spec["unit"]
        self.current = Path(self.spec["current"])
        self.dropin = Path(self.spec["dropin"])
        self.releases = Path(self.spec["release_root"])
        self.target = self.releases / args.sha
        self.previous = previous
        if not SHA_PATTERN.fullmatch(args.sha) or not RUN_ID_PATTERN.fullmatch(args.run_id):
            raise ValueError("unsafe component switch identifier")
        self.roots: dict[Path, tuple[int, int]] = {}
        prefix = f".component-{args.run_id}"
        self.old_link = self.current.with_name(prefix + ".old")
        self.old_file = self.dropin.with_name(prefix + ".old")
        self.link = self.current.with_name(prefix + ".new")
        self.file = self.dropin.with_name(prefix + ".new")
        self.moves: list[tuple[Path, Path]] = []
        self._paths()
        if os.path.lexists(self.target):
            _trusted_directory(self.target)
            self._pin(self.target)
        self.initial = self._snapshot()
        if any(self.initial[p] for p in (self.link, self.file, self.old_link, self.old_file)):
            raise ValueError("component recovery artifacts already exist")
        if previous == "uninstalled":
            if self.initial[self.current] or self.initial[self.dropin]:
                raise ValueError("unpaired component installation")
        else:
            if (not SHA_PATTERN.fullmatch(previous) or not self.initial[self.dropin]
                    or not self.initial[self.current] or self.current.readlink() != self.releases / previous):
                raise ValueError("invalid installed component pair")
        self.expected = self.initial.copy()
        self.idle_state = None
        self.originally_active = active
        self.baseline = self._effective(active, previous != "uninstalled")

    def _paths(self) -> None:
        for directory in (self.current.parent, self.dropin.parent, self.releases):
            _trusted_directory(directory)
            if directory in self.roots or os.path.lexists(directory):
                self._pin(directory)
        if self.previous != "uninstalled":
            old = self.releases / self.previous
            _trusted_directory(old)
            self._pin(old)
        if self.target in self.roots:
            self._pin(self.target)
            _trusted_directory(self.target)
        _require_no_runtime_mask(SYSTEMD_UNIT_ROOT / self.unit, self.unit)

    def _pin(self, directory: Path) -> None:
        info = directory.lstat()
        identity = (info.st_dev, info.st_ino)
        if not stat.S_ISDIR(info.st_mode) or self.roots.setdefault(directory, identity) != identity:
            raise ValueError("component directory changed")

    def _snapshot(self) -> dict:
        self._paths()
        result = {}
        for path in (self.current, self.link, self.old_link, self.dropin, self.file, self.old_file):
            try:
                st = path.lstat()
            except FileNotFoundError:
                result[path] = None
                continue
            identity = (st.st_dev, st.st_ino, st.st_mtime_ns)
            if path in (self.current, self.link, self.old_link):
                if not stat.S_ISLNK(st.st_mode) or st.st_nlink != 1 or st.st_uid != 0:
                    raise ValueError("unsafe current pointer")
                result[path] = (identity, path.readlink())
            else:
                result[path] = (identity, _component_file(path, self.repo))
        return result

    def _state(self, active: bool, *, partial: bool = False, stopping: bool = False) -> dict:
        keys = ("LoadState", "ActiveState", "NeedDaemonReload", "DropInPaths",
                "ExecStart", "User", "Group", "WorkingDirectory", "FragmentPath",
                "TriggeredBy", "InvocationID", "Result", "ExecMainStatus")
        props = _systemd_show_props(self.unit, keys, self.repo)
        allowed = {"active"} if active else {"inactive", "failed"}
        if stopping:
            # Only a verified candidate whose start was attempted may have
            # an automatic restart pending. Never move files in this state.
            allowed = {"active", "activating", "deactivating", "inactive", "failed", "reloading"}
        if (props["LoadState"] != "loaded" or not props["FragmentPath"]
                or props["ActiveState"] not in allowed
                or props["NeedDaemonReload"] not in ({"yes", "no"} if partial else {"no"})
                or (not stopping and _systemd_list_jobs(self.unit, self.repo))):
            raise ValueError("component unit not in expected stable state")
        for trigger in shlex.split(props["TriggeredBy"]):
            state = _systemd_show_props(trigger, ("LoadState", "ActiveState", "SubState"), self.repo)
            if (state != {"LoadState": "loaded", "ActiveState": "inactive", "SubState": "dead"}
                    or _systemd_list_jobs(trigger, self.repo)):
                raise ValueError(f"pause component trigger before switching: {trigger}")
        terminal = tuple(props.pop(key) for key in ("InvocationID", "Result", "ExecMainStatus"))
        if not active and not self.originally_active:
            if props["ActiveState"] == "failed" and (
                    not re.fullmatch(r"[0-9a-f]{32}", terminal[0])
                    or terminal[1] in {"", "success"} or not terminal[2].isdecimal()):
                raise ValueError("incomplete component failure identity")
            identity = (props["ActiveState"], terminal)
            if self.idle_state and identity != self.idle_state:
                raise ValueError("component terminal state changed")
            self.idle_state = identity
        if self.component == "reboot-drill":
            _require_idle_reboot_drill(self.repo)
        return props

    def _effective(self, active: bool, installed: bool, *, stopping: bool = False) -> dict:
        props = self._state(active, stopping=stopping)
        files = shlex.split(props["DropInPaths"])
        if (str(self.dropin) in files) != installed:
            raise ValueError("loaded component drop-in differs from disk")
        # Exclude only the variable process timestamps and status suffix.
        command, sep, tail = props["ExecStart"].partition(" ; argv[]=")
        argv, end, _ = tail.partition(" ;")
        if not sep or not end or not argv or props["ExecStart"].count("argv[]=") != 1:
            raise ValueError("ambiguous component ExecStart")
        props["ExecStart"] = command + sep + argv
        del props["ActiveState"]
        return props

    def _sudo(self, *args: str) -> None:
        _run(["sudo", "-n", *args], cwd=self.repo)

    def _check(self) -> None:
        if self._snapshot() != self.expected:
            raise ValueError("component pair or recovery artifacts changed")

    def verify_previous(self, active: bool) -> None:
        self._check()
        if (self.moves or self._effective(active, self.previous != "uninstalled") != self.baseline
                or any(self.expected[p] != self.initial[p] for p in (self.current, self.dropin))):
            raise ValueError("previous component state not restored")

    def verify_backup(self, backup: Path) -> None:
        if _component_file(backup, self.repo) != self.initial[self.dropin][1]:
            raise ValueError("Tushare backup does not match the installed file")

    def before_stage(self, active: bool) -> None:
        self.verify_previous(active)
        if os.path.lexists(self.target):
            _trusted_directory(self.target)

    def after_stage(self, active: bool) -> None:
        self._pin(self.target)
        self.verify_previous(active)

    def _move(self, source: Path, dest: Path, *, restoring: bool = False) -> None:
        self._state(False, partial=True)
        self._check()
        if not self.expected[source] or self.expected[dest]:
            raise ValueError("refusing to replace unknown component state")
        after = self.expected.copy()
        after[source], after[dest] = None, after[source]
        try:
            self._sudo("mv", "-Tn", "--", str(source), str(dest))
        finally:
            # A lost exit status is not evidence that the rename did not occur.
            if self._snapshot() == after:
                self.expected = after
                if restoring:
                    self.moves.pop()
                else:
                    self.moves.append((source, dest))
        if self.expected != after:
            raise ValueError("component move incomplete")

    def activate(self) -> None:
        self.verify_previous(False)
        _trusted_directory(self.target)
        self._pin(self.target)
        payload = ("\n".join(self.spec["dropin_lines"]) + "\n").encode()
        with tempfile.NamedTemporaryFile() as source:
            source.write(payload)
            source.flush()
            try:
                self._sudo("install", "-o", "root", "-g", "root", "-m", "0644",
                           source.name, str(self.file))
            finally:
                staged = self._snapshot()
                if (staged[self.file] and self.file.read_bytes() == payload
                        and stat.S_IMODE(self.file.stat().st_mode) == 0o644):
                    self.expected[self.file] = staged[self.file]
        self._check()
        if not self.expected[self.file]:
            raise ValueError("candidate component file missing")
        try:
            self._sudo("ln", "-sT", "--", str(self.target), str(self.link))
        finally:
            staged = self._snapshot()
            if staged[self.link] and self.link.readlink() == self.target:
                self.expected[self.link] = staged[self.link]
        if not self.expected[self.link]:
            raise ValueError("candidate component pointer missing")
        self.verify_previous(False)
        if self.previous != "uninstalled":
            self._move(self.current, self.old_link)
            self._move(self.dropin, self.old_file)
        self._move(self.link, self.current)
        self._move(self.file, self.dropin)
        self._sudo("systemctl", "daemon-reload")
        self.verify_candidate(False)

    def verify_candidate(self, active: bool, *, stopping: bool = False) -> None:
        self._check()
        _trusted_directory(self.target)
        props = self._effective(active, True, stopping=stopping)
        directives = dict(line.split("=", 1) for line in self.spec["dropin_lines"] if "=" in line)
        if (not self.moves or self.current.readlink() != self.target or not self.target.is_dir()
                or props["ExecStart"].split(" ; argv[]=")[1] != directives["ExecStart"]
                or any(props[key] != directives[key] for key in ("User", "Group", "WorkingDirectory"))):
            raise ValueError("effective component configuration mismatch")

    def restore(self) -> None:
        self._state(False, partial=True)
        self._check()
        while self.moves:
            source, dest = self.moves[-1]
            self._move(dest, source, restoring=True)
        self._sudo("systemctl", "daemon-reload")
        self.verify_previous(False)


def _rollback_component(component: str, previous: str, repo: Path) -> bool:
    spec = COMPONENT_RELEASES[component]
    current = Path(str(spec["current"]))
    try:
        if component == "reboot-drill":
            _require_idle_reboot_drill(repo)
        if SHA_PATTERN.fullmatch(previous):
            target = Path(str(spec["release_root"])) / previous
            if not target.is_dir():
                return False
            temporary = current.parent / f".rollback-{previous}"
            _run(["sudo", "-n", "ln", "-sfn", str(target), str(temporary)], cwd=repo)
            _run(["sudo", "-n", "mv", "-Tf", str(temporary), str(current)], cwd=repo)
        elif previous == "uninstalled":
            _run(["sudo", "-n", "rm", "-f", "--", str(current)], cwd=repo)
            _run([
                "sudo", "-n", "rm", "-f", "--",
                str(spec["dropin"]),
            ], cwd=repo)
        else:
            return False
        _run(["sudo", "-n", "systemctl", "daemon-reload"], cwd=repo)
        return _current_component_sha(component) == previous
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False


def _backup_tushare_dropin(repo: Path, record_root: Path, previous: str) -> Path | None:
    if previous == "uninstalled":
        return None
    source = Path(str(COMPONENT_RELEASES["tushare-sync"]["dropin"]))
    if not stat.S_ISREG(source.lstat().st_mode):
        raise ValueError("tushare drop-in backup requires a regular file")
    backup = record_root.with_name(record_root.name + "-tushare-dropin")
    if os.path.lexists(backup):
        raise ValueError("tushare drop-in backup already exists")
    _run(["sudo", "-n", "cp", "--archive", "-Tn", "--", str(source), str(backup)], cwd=repo)
    return backup


def _restore_tushare_dropin(repo: Path, backup: Path | None, *, verify_only: bool = False) -> bool:
    if backup is None:
        return True  # The uninstalled-component compensation removes its drop-in.
    target = Path(str(COMPONENT_RELEASES["tushare-sync"]["dropin"]))
    temporary = target.with_name(".restore-" + backup.name)
    try:
        if verify_only:
            return _component_file(backup, repo) == _component_file(target, repo)
        if temporary.exists():
            return False
        _run(["sudo", "-n", "cp", "--archive", "--", str(backup), str(temporary)], cwd=repo)
        _run(["sudo", "-n", "mv", "-Tf", "--", str(temporary), str(target)], cwd=repo)
        _run(["sudo", "-n", "systemctl", "daemon-reload"], cwd=repo)
        before, after = backup.stat(), target.stat()
        return (_sha256(backup) == _sha256(target)
                and (before.st_uid, before.st_gid, before.st_mode, before.st_mtime_ns)
                == (after.st_uid, after.st_gid, after.st_mode, after.st_mtime_ns)
                and _run(["getfacl", "-cp", "--", str(backup)], cwd=repo).stdout
                == _run(["getfacl", "-cp", "--", str(target)], cwd=repo).stdout)
    except (OSError, subprocess.CalledProcessError):
        return False


def _require_idle_limit_up_shadow(repo: Path) -> None:
    # Type=oneshot stays activating while its command runs. `is-active` alone
    # cannot establish that it is safe to switch its release.
    result = _run([
        "systemctl", "show", "qsys-limit-up-shadow.service",
        "--property=ActiveState", "--value",
    ], cwd=repo)
    if result.stdout.strip() not in {"inactive", "failed"}:
        raise ValueError("limit-up-shadow is running or unknown; wait for the oneshot to finish")


def _require_idle_reboot_drill(repo: Path) -> None:
    # Never stop or start a fault drill to deploy code. The timer must be paused
    # separately in the approved maintenance window, including rollback.
    for unit in ("qsys-reboot-drill.service", "qsys-reboot-drill.timer"):
        state = _run(["systemctl", "show", unit, "--property=ActiveState", "--value"], cwd=repo)
        if state.stdout.strip() not in {"inactive", "failed"}:
            raise ValueError(f"{unit} is running or unknown; pause timer and wait for the oneshot to finish")



def _require_live_release_ready(repo: Path, sha: str, *, initial: bool) -> dict[str, str]:
    # Only the explicit Live target may change Live identity. Bootstrap the
    # shared compensation reader and every current consumer before this route.
    if not _restart_window(repo)["restart_allowed"]:
        raise ValueError("Live component release is outside the maintenance window")
    if initial:
        critical = (
            "src/qsys/live/state_binding.py", "src/qsys/live/store.py",
            "src/qsys/live/core_cli.py", "scripts/kill.py", "scripts/prepare_live_core_release.py",
        )
        for relative in critical:
            expected = _run(["git", "show", f"{sha}:{relative}"], cwd=repo).stdout.encode()
            if not (repo / relative).is_file() or _sha256(repo / relative) != hashlib.sha256(expected).hexdigest():
                raise ValueError("shared compensation and maintenance entrypoints are not ready")
        for component in ("web", "daily-digest", "health-observer", "service-checks"):
            current = Path(str(COMPONENT_RELEASES[component]["current"]))
            paths = ["live/state_binding.py", "live/store.py"]
            if component == "web":
                paths.append("webapp/live_kill_status.py")
            for relative in paths:
                files = list((current / "venv/lib").glob(f"python*/site-packages/qsys/{relative}"))
                if len(files) != 1 or _sha256(files[0]) != _sha256(repo / "src/qsys" / relative):
                    raise ValueError(f"current production consumer lacks stable binding: {component}")
    result = _run([
        str(repo / ".venv/bin/python"), "scripts/prepare_live_core_release.py",
        "--repo", str(repo), "--check-only",
    ], cwd=repo)
    info = json.loads(result.stdout)
    if set(info) != {"private_config_sha256", "private_strategy_sha256"}:
        raise ValueError("private Live preparation returned invalid evidence")
    return info


def _wait_live_ready(repo: Path, after: float) -> bool:
    code = """
import json,sys
from datetime import datetime
from zoneinfo import ZoneInfo
from qsys.live.config import load_deploy_config
from qsys.live.redis_transport import RedisTransport
from qsys.live.messages import Heartbeat
cfg=load_deploy_config()
t=RedisTransport.from_config(cfg)
raw=t.get_key(cfg.streams.heartbeat+':core')
b=Heartbeat.model_validate_json(raw) if raw else None
now=datetime.now(ZoneInfo('Asia/Shanghai'))
at=(b.at.replace(tzinfo=ZoneInfo('Asia/Shanghai')) if b and b.at.tzinfo is None else b.at if b else None)
print(json.dumps({'ready':bool(b and b.source=='core' and at.timestamp()>=float(sys.argv[1]) and -1<=(now-at).total_seconds()<=5)}))
"""
    for attempt in range(20):
        try:
            value = json.loads(_run([str(repo / ".venv/bin/python"), "-B", "-c", code, str(after)], cwd=repo).stdout)
            if value.get("ready") is True and _active("qsys-live-core.service", repo):
                return True
        except (OSError, ValueError, subprocess.CalledProcessError):
            pass
        if attempt < 19:
            time.sleep(1)
    return False

def component_deploy(args: argparse.Namespace, config: dict[str, object]) -> int:
    if args.dry_run:
        return _component_deploy(args, config)
    import fcntl

    # Stable directory inode, shared by independent forced-command invocations.
    _trusted_directory(SYSTEMD_UNIT_ROOT)
    fd = os.open(SYSTEMD_UNIT_ROOT, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _component_deploy(args, config)
    finally:
        os.close(fd)


def _component_deploy(args: argparse.Namespace, config: dict[str, object]) -> int:
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    if args.component not in COMPONENT_RELEASES:
        raise ValueError("unsupported production component release")
    repo = Path(str(config["production_repo"])).resolve(strict=True)
    record_root = Path(str(config["production_record_root"])) / args.run_id
    if record_root.exists():
        raise ValueError("component deployment run-id already exists")
    if _branch(repo) != "main" or _dirty(repo):
        raise ValueError("production checkout must be a clean main worktree")
    production_sha = _head(repo)
    tree = _fetch_and_validate_target(repo, args.sha)
    test_run = _successful_test_run(config, tree)
    _require_switch_protocol(repo, args.sha, args.component)
    before_component = _current_component_sha(args.component)
    component_unit = str(COMPONENT_RELEASES[args.component]["unit"])
    before_component_active = _active(component_unit, repo)
    if args.component == "limit-up-shadow":
        _require_idle_limit_up_shadow(repo)
        before_component_active = False  # Idle oneshots must never be started by a release.
    if args.component == "reboot-drill":
        _require_idle_reboot_drill(repo)
        before_component_active = False
    live_info = {}
    if args.component == "live-core":
        if not before_component_active:
            raise ValueError("Live target must already be active; no trading activation by deployment")
        live_info = _require_live_release_ready(repo, args.sha, initial=before_component == "uninstalled")
    # Keep the active-Live path for normal data releases. Stopped-Live maintenance
    # is restricted to the reader, idle data tasks and already-active Web/observer upgrades.
    reader_maintenance = args.component == "live-state-reader"
    data_maintenance = args.component == "tushare-sync" and not _active("qsys-live-core.service", repo)
    catalog_maintenance = args.component == "catalog-verify" and not _active("qsys-live-core.service", repo)
    web_evidence_maintenance = args.component == "web" and not _active("qsys-live-core.service", repo)
    if web_evidence_maintenance and (not before_component_active or before_component == "uninstalled"):
        raise ValueError("Web evidence maintenance only upgrades an already active installed Web")
    checks_maintenance = args.component == "service-checks" and not _active("qsys-live-core.service", repo)
    if checks_maintenance and before_component == "uninstalled":
        raise ValueError("service-checks maintenance requires an already installed component")
    archive_maintenance = args.component == "daily-archive" and not _active("qsys-live-core.service", repo)
    if archive_maintenance and before_component == "uninstalled":
        raise ValueError("daily-archive maintenance requires an already installed component")
    shadow_maintenance = args.component == "limit-up-shadow" and not _active("qsys-live-core.service", repo)
    if shadow_maintenance and before_component == "uninstalled":
        raise ValueError("limit-up-shadow maintenance requires an already installed component")
    observer_maintenance = args.component == "health-observer" and not _active("qsys-live-core.service", repo)
    if observer_maintenance and (not before_component_active or before_component == "uninstalled"):
        raise ValueError("observer maintenance only upgrades an already active installed observer")
    paper_maintenance = args.component == "paper" and not _active("qsys-live-core.service", repo)
    if paper_maintenance and (not before_component_active or before_component == "uninstalled"):
        raise ValueError("Paper maintenance only upgrades an already active installed supervisor")
    maintenance = (reader_maintenance or data_maintenance or catalog_maintenance
                   or web_evidence_maintenance or checks_maintenance or archive_maintenance
                   or shadow_maintenance
                   or observer_maintenance or paper_maintenance)
    guard = (_idle_paper_maintenance_identity if paper_maintenance else
             _daily_archive_maintenance_identity if archive_maintenance else
             _limit_up_shadow_maintenance_identity if shadow_maintenance else
             _service_checks_maintenance_identity if checks_maintenance else
             _tushare_maintenance_identity if data_maintenance else
             _catalog_maintenance_identity if catalog_maintenance else
             _state_reader_maintenance_identity)
    live_identity = guard if maintenance else _live_identity
    preflight = guard if maintenance else _live_preflight
    before_live = live_identity(repo)
    premarket = None
    if args.component == _PREMARKET:
        if before_component_active:
            raise ValueError("premarket oneshot must be inactive")
        premarket = _PremarketSwitch(repo, args.run_id, before_component)
        premarket.candidate(args.sha)
    switch = None if premarket else _ComponentSwitch(repo, args, before_component, before_component_active)
    protected_units = COMPONENT_PROTECTED_PEERS.get(args.component, {})
    if web_evidence_maintenance:
        protected_units = {name: unit for name, unit in COMPONENT_PROTECTED_PEERS["catalog-verify"].items()
                           if name != "web"}
        protected_units = {**protected_units, "catalog-verify": "qsys-catalog-verify.service"}
    if checks_maintenance:
        protected_units = {**COMPONENT_PROTECTED_PEERS["catalog-verify"],
                           "catalog-verify": "qsys-catalog-verify.service"}
    if archive_maintenance:
        protected_units = {name: unit for name, unit in COMPONENT_PROTECTED_PEERS["catalog-verify"].items()
                           if name != "daily-archive"}
        protected_units = {**protected_units, "catalog-verify": "qsys-catalog-verify.service",
                           "service-checks": "qsys-service-checks.service"}
    if shadow_maintenance:
        protected_units = {**COMPONENT_PROTECTED_PEERS["catalog-verify"],
                           "catalog-verify": "qsys-catalog-verify.service",
                           "service-checks": "qsys-service-checks.service"}
    if observer_maintenance:
        protected_units = {name: unit for name, unit in COMPONENT_PROTECTED_PEERS["catalog-verify"].items()
                           if name != "health-observer"}
        protected_units = {**protected_units, "catalog-verify": "qsys-catalog-verify.service",
                           "service-checks": "qsys-service-checks.service"}
    if paper_maintenance:
        protected_units = {name: unit for name, unit in COMPONENT_PROTECTED_PEERS["catalog-verify"].items()
                           if name != "paper"}
        protected_units = {**protected_units, "catalog-verify": "qsys-catalog-verify.service",
                           "service-checks": "qsys-service-checks.service"}
    before_protected = {
        name: _unit_identity_token(unit, repo)
        for name, unit in protected_units.items()
    }
    verified_live = preflight(repo)
    if maintenance and verified_live != before_live:
        raise ValueError("stopped Live state or KILL changed during maintenance preflight")
    fingerprints = _fingerprints(config, repo)
    if maintenance:
        fingerprints["live_state_maintenance"] = hashlib.sha256(
            before_live["maintenance_facts"].encode(),
        ).hexdigest()
    fingerprints.update({f"live_{name}": value for name, value in live_info.items()})
    preview = {
        "ok": True,
        "dry_run": args.dry_run,
        "component": args.component,
        "target_sha": args.sha,
        "source_tree": tree,
        "test_run_id": test_run,
        "production_sha": production_sha,
        "before_component_sha": before_component,
        "before_component_active": before_component_active,
        "live_identity": before_live,
        "protected_peer_identities": before_protected,
        "live_restart": args.component == "live-core",
        "historical_reader_maintenance": reader_maintenance,
        "tushare_data_maintenance": data_maintenance,
        "catalog_readonly_maintenance": catalog_maintenance,
        "web_evidence_maintenance": web_evidence_maintenance,
        "service_checks_readonly_maintenance": checks_maintenance,
        "daily_archive_data_maintenance": archive_maintenance,
        "limit_up_shadow_readonly_maintenance": shadow_maintenance,
        "observer_readonly_maintenance": observer_maintenance,
        "paper_idle_maintenance": paper_maintenance,
    }
    if args.dry_run:
        print(json.dumps(preview, ensure_ascii=False))
        return 0

    started = datetime.now(UTC).isoformat()
    checks = [{
        "name": "test-tree-evidence", "status": "passed",
        "detail": f"successful test deployment run={test_run}",
    }, {
        "name": "stopped-live-maintenance-before" if maintenance else "live-preflight-before",
        "status": "passed",
        "detail": ("Live inactive/disabled, local KILL and historical state preserved" if maintenance
                   else "live preflight and heartbeat checks passed before component switch"),
    }]
    if checks_maintenance:
        checks.append({"name": "service-checks-terminal-preserved", "status": "passed",
                       "detail": before_live["service_checks_terminal"]})
    if archive_maintenance:
        checks.append({"name": "daily-archive-terminal-preserved", "status": "passed",
                       "detail": before_live["daily_archive_terminal"]})
    if shadow_maintenance:
        checks.append({"name": "limit-up-shadow-terminal-preserved", "status": "passed",
                       "detail": before_live["limit_up_shadow_terminal"]})
    if web_evidence_maintenance:
        checks.append({"name": "web-evidence-maintenance", "status": "passed",
                       "detail": "active installed Web upgrade only; enforce stopped Live/state/KILL and eight-peer continuity"})
    if paper_maintenance:
        checks.append({"name": "paper-idle-maintenance", "status": "passed",
                       "detail": "unarmed supervisor only; nine peer identities and all Paper table facts preserved"})
    if observer_maintenance:
        checks.append({"name": "observer-readonly-maintenance", "status": "passed",
                       "detail": "active installed observer upgrade only; preserve stopped Live/state/KILL and nine peers"})
    if data_maintenance:
        checks.append({"name": "tushare-terminal-preserved", "status": "passed",
                       "detail": before_live["tushare_terminal"]})
    if catalog_maintenance:
        checks.append({"name": "catalog-terminal-preserved", "status": "passed",
                       "detail": before_live["catalog_terminal"]})
    success = False
    rollback_ok = False
    activation_attempted = False
    component_stopped = False
    candidate_start_attempted = False
    error = ""
    live_ready_after = 0.0
    tushare_dropin_backup = None
    try:
        if args.component == "tushare-sync":
            tushare_dropin_backup = _backup_tushare_dropin(repo, record_root, before_component)
            if tushare_dropin_backup is not None:
                switch.verify_backup(tushare_dropin_backup)
        with tempfile.TemporaryDirectory(prefix="qsys-component-deploy-") as temporary:
            root = Path(temporary)
            archive = _receive_component_archive(args.artifact_sha256, root)
            extracted = root / "release"
            extracted.mkdir()
            _extract_component_archive(archive, extracted, args.component)
            worktree = root / "target"
            _run(["git", "worktree", "add", "--detach", str(worktree), args.sha], cwd=repo)
            try:
                _verify_component_release(worktree, args.sha, args.component, extracted)
                if premarket:
                    premarket.candidate(args.sha)
                if switch:
                    switch.before_stage(before_component_active)
                _stage_component_release(
                    config, worktree, args.sha, args.component, extracted,
                )
                checks.append({
                    "name": "component-artifact", "status": "passed",
                    "detail": f"archive_sha256={args.artifact_sha256}; release={args.sha}",
                })
                if maintenance and live_identity(repo) != before_live:
                    raise ValueError("stopped Live state or KILL changed during maintenance staging")
                if args.component == "limit-up-shadow":
                    _require_idle_limit_up_shadow(repo)
                if args.component == "reboot-drill":
                    _require_idle_reboot_drill(repo)
                if args.component == "live-core":
                    if _require_live_release_ready(repo, args.sha, initial=before_component == "uninstalled") != live_info:
                        raise ValueError("Live preparation changed while staging")
                if switch:
                    switch.after_stage(before_component_active)
                    if any(_unit_identity_token(unit, repo) != before_protected[name]
                           for name, unit in protected_units.items()):
                        raise ValueError("protected peer changed during staging")
                if before_component_active:
                    component_stopped = True
                    _run(["sudo", "-n", "systemctl", "stop", component_unit], cwd=repo)
                    switch.verify_previous(False)
                    live_ready_after = time.time()
                if args.component == "live-core":
                    # Stop first, then capture committed WAL facts. The marker
                    # survives code compensation; original database is retained.
                    result = _run([
                        str(repo / ".venv/bin/python"), "scripts/prepare_live_core_release.py",
                        "--repo", str(repo), "--bind", "--audit-root",
                        str(record_root.with_name(record_root.name + "-live-state")),
                    ], cwd=repo)
                    binding_evidence = json.loads(result.stdout)
                    if binding_evidence.get("ok") is not True or not binding_evidence.get("original_state_retained"):
                        raise ValueError("Live state binding did not return valid evidence")
                    checks.append({"name": "live-state-binding", "status": "passed",
                                   "detail": "latest stopped state verified; original retained; code compensation preserves binding"})
                if premarket:
                    premarket.candidate(args.sha, staged=True)
                    premarket.protect()
                if switch:
                    switch.verify_previous(False)
                activation_attempted = True
                installer = GENERIC_COMPONENT_INSTALLER
                installer_environment = dict(os.environ)
                seed = COMPONENT_RELEASES[args.component]["seed"]
                if seed is not None:
                    installer_environment[str(seed["source_environment"])] = str(
                        repo / str(seed["source"])
                    )
                _run(
                    [
                        sys.executable, installer, "--repo", str(worktree),
                        *(["--prepare-only"] if switch else []),
                        "--sha", args.sha, "--component", args.component,
                    ], cwd=worktree,
                    env=installer_environment,
                )
                if switch:
                    switch.activate()
                if before_component_active:
                    candidate_start_attempted = True
                    _run(["sudo", "-n", "systemctl", "start", component_unit], cwd=repo)
                    if not _active(component_unit, repo):
                        raise ValueError("component unit did not return to active state")
                    if args.component == "live-core" and not _wait_live_ready(repo, live_ready_after):
                        raise ValueError("new Live core did not publish a fresh post-stop heartbeat")
                    if args.component == "web" and not _wait_for_web_healthy(config):
                        raise ValueError("Web component did not return a healthy HTTP endpoint")
                elif _active(component_unit, repo):
                    raise ValueError("inactive component unit was unexpectedly started")
            finally:
                _run(["git", "worktree", "remove", "--force", str(worktree)],
                     cwd=repo, check=False)
        after_live = live_identity(repo)
        after_protected = {
            name: _unit_identity_token(unit, repo)
            for name, unit in protected_units.items()
        }
        preflight(repo)
        if args.component == "reboot-drill":
            _require_idle_reboot_drill(repo)
        if _head(repo) != production_sha or (args.component != "live-core" and after_live != before_live):
            raise ValueError("component deployment changed the live core identity or checkout")
        if args.component == "live-core" and after_live == before_live:
            raise ValueError("Live target did not change its process identity")
        if _current_component_sha(args.component) != args.sha:
            raise ValueError("component current pointer does not match target SHA")
        if _active(component_unit, repo) != before_component_active:
            raise ValueError("component unit active state changed after activation")
        if after_protected != before_protected:
            raise ValueError("component deployment changed a protected peer identity")
        checks.append({
            "name": "live-core-transition" if args.component == "live-core" else "live-core-continuity", "status": "passed",
            "detail": (
                f"pid={before_live['pid']}; started={before_live['started_monotonic']}; "
                f"after_pid={after_live['pid']}; after_started={after_live['started_monotonic']}; "
                f"repo_sha={production_sha}; "
                + ("stopped-Live/state/KILL maintenance guard passed before and after" if maintenance
                   else "heartbeat preflight passed before and after")
            ),
        })
        checks.append({
            "name": "component-unit-state", "status": "passed",
            "detail": (
                f"unit={component_unit}; preserved_active={before_component_active}"
            ),
        })
        checks.extend({
            "name": f"{name}-continuity", "status": "passed", "detail": identity,
        } for name, identity in before_protected.items())
        if switch:
            switch.verify_candidate(before_component_active)
        if premarket:
            premarket.verify(args.sha, guarded=True, restored=False)
        success = True
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError,
            json.JSONDecodeError, zipfile.BadZipFile) as exc:
        error = _failure_detail(exc)
        if activation_attempted and premarket:
            try:
                premarket.restore(args.sha)
                rollback_ok = True
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as failure:
                error += " | premarket recovery failed: " + _failure_detail(failure)
        elif switch and (activation_attempted or component_stopped):
            try:
                if candidate_start_attempted:
                    switch.verify_candidate(True, stopping=True)
                    _run(["sudo", "-n", "systemctl", "stop", component_unit], cwd=repo)
                elif component_stopped and _active(component_unit, repo):
                    raise ValueError("stop not confirmed")
                if activation_attempted:
                    switch.restore()
                    if args.component == "tushare-sync":
                        if not _restore_tushare_dropin(repo, tushare_dropin_backup, verify_only=True):
                            raise ValueError("Tushare snapshot mismatch")
                switch.verify_previous(False)
                if component_stopped:
                    recovery_after = time.time()
                    _run(["sudo", "-n", "systemctl", "start", component_unit], cwd=repo)
                    if not _active(component_unit, repo):
                        raise ValueError("previous component did not restart")
                    if args.component == "live-core" and not _wait_live_ready(repo, recovery_after):
                        raise ValueError("previous Live heartbeat missing")
                    if args.component == "web" and not _wait_for_web_healthy(config):
                        raise ValueError("previous Web health check failed")
                switch.verify_previous(before_component_active)
                rollback_ok = True
            except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as failure:
                error += " | component recovery failed: " + _failure_detail(failure)
        checks.append({"name": "component-deploy", "status": "failed", "detail": error})

    observations_ok = True
    try:
        after_live = live_identity(repo)
        if maintenance and after_live != before_live:
            success = False
            error = "stopped Live state or KILL changed during reader deployment"
            checks.append({"name": "stopped-live-maintenance-after", "status": "failed",
                           "detail": error})
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        observations_ok = False
        after_live = {
            "pid": "unavailable", "started_monotonic": "unavailable",
            "repo_sha": "unavailable",
        }
        success = False
        checks.append({
            "name": "live-core-identity-after", "status": "failed",
            "detail": str(exc)[:500],
        })
    try:
        current_component = _current_component_sha(args.component)
    except (OSError, RuntimeError, ValueError):
        observations_ok = False
        current_component = "unknown"
    try:
        after_component_active = _active(component_unit, repo)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError):
        observations_ok = False
        after_component_active = False
    try:
        after_protected = {
            name: _unit_identity_token(unit, repo)
            for name, unit in protected_units.items()
        }
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError):
        observations_ok = False
        after_protected = {name: "unavailable" for name in protected_units}
    try:
        final_head = _head(repo)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        observations_ok = False
        final_head = "unavailable"
        checks.append({"name": "component-head", "status": "failed", "detail": _failure_detail(exc)})
    if switch and (success or rollback_ok):
        try:
            if success:
                switch.verify_candidate(before_component_active)
            else:
                switch.verify_previous(before_component_active)
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as failure:
            observations_ok = False
            error += " | final component check failed: " + _failure_detail(failure)
    if success and (not observations_ok or final_head != production_sha or current_component != args.sha
                    or after_component_active != before_component_active or after_protected != before_protected
                    or (args.component != "live-core" and after_live != before_live)):
        success = False
        error += " | final state unverified"
    fully_rolled_back = (
        observations_ok and rollback_ok and current_component == before_component
        and (args.component == "live-core" or after_live == before_live)
        and final_head == production_sha
        and after_component_active == before_component_active
        and after_protected == before_protected
    )
    if premarket and activation_attempted:
        try:
            if (not observations_ok or after_live != before_live or final_head != production_sha
                    or after_protected != before_protected or after_component_active
                    or not (success or fully_rolled_back)
                    or current_component != (args.sha if success else before_component)):
                raise ValueError("final state unverified; keep timer paused and inspect premarket guard")
            premarket.release(current_component, restored=fully_rolled_back)
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as failure:
            success = fully_rolled_back = False
            error += " | premarket guard release failed: " + _failure_detail(failure)
            checks.append({"name": "premarket-guard", "status": "failed", "detail": error})
    status_value = "success" if success else ("rolled_back" if fully_rolled_back else "failure")
    before = {
        "linux": production_sha,
        args.component: before_component,
        "live-core-pid": before_live["pid"],
        "live-core-started": before_live["started_monotonic"],
        f"{args.component}-active": str(before_component_active).lower(),
        **({f"{name}-identity": value for name, value in before_protected.items()}),
    }
    after = {
        "linux": final_head,
        args.component: current_component,
        "live-core-pid": after_live["pid"],
        "live-core-started": after_live["started_monotonic"],
        f"{args.component}-active": str(after_component_active).lower(),
        **({f"{name}-identity": value for name, value in after_protected.items()}),
    }
    record = {
        "schema_version": 1, "run_id": args.run_id,
        "environment": "production", "status": status_value,
        "actor": args.actor, "started_at": started,
        "completed_at": datetime.now(UTC).isoformat(),
        "repository": args.repository, "pr_number": args.pr_number,
        "source_sha": args.sha, "source_tree": tree,
        "components": [args.component], "before": before, "after": after,
        "config_fingerprints": fingerprints, "checks": checks,
        "rollback_targets": {args.component: before_component},
        "migration_summary": (
            "Live stable state binding; original retained; code compensation never restores stale state"
            if args.component == "live-core" else
            "limit-up-shadow initial SQLite history seed; legacy database retained"
            if args.component == "limit-up-shadow" and before_component == "uninstalled"
            else "component release only; no data or state migration"
        ),
    }
    path = _write_record(config, args.run_id, record)
    print(json.dumps({
        "ok": success, "dry_run": False, "status": status_value,
        "record": str(path), "error": error,
    }, ensure_ascii=False))
    return 0 if success else 1


def deploy(args: argparse.Namespace, config: dict[str, object]) -> int:
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    if (Path(str(config["production_record_root"])) / args.run_id).exists():
        raise ValueError("production deployment run-id already exists")
    _validate_drill(args, expected="linux-health")
    repo = Path(str(config["production_repo"])).resolve(strict=True)
    if _branch(repo) != "main" or _dirty(repo):
        raise ValueError("production checkout must be a clean main worktree")
    before = _head(repo)
    tree = _fetch_and_validate_target(repo, args.sha)
    test_run = _successful_test_run(config, tree)
    plan = _plan(repo, before, args.sha)
    components = _validate_components(plan, args.components)
    units = sorted(set(plan["linux_units"]) & ALLOWED_UNITS)
    active_units = [unit for unit in units if _active(unit, repo)]
    restart_window = _restart_window(repo)
    restart_authorization = (
        _emergency_restart_authorization(args)
        if not restart_window["restart_allowed"] else None
    )
    resources = _resources(config)
    rollback_ready = _rollback_ready(config, before)
    systemd_preview = (
        _preview_systemd(repo, args.sha, list(plan["changed_paths"]))
        if "linux-systemd" in components else None
    )
    preview = {
        "ok": True, "dry_run": args.dry_run, "before_sha": before,
        "target_sha": args.sha, "source_tree": tree, "test_run_id": test_run,
        "components": components, "restart_units": active_units,
        "inactive_units": sorted(set(units) - set(active_units)),
        "health_checks": plan["health_checks"], "rollback_sha": before,
        "restart_window": restart_window, "resources": resources,
        "emergency_restart_authorization": restart_authorization,
        "rollback_ready": rollback_ready,
        **({"systemd": systemd_preview} if systemd_preview is not None else {}),
    }
    if args.dry_run:
        print(json.dumps(preview, ensure_ascii=False))
        return 0
    systemd_disrupts_runtime = bool(
        systemd_preview
        and (systemd_preview.get("restart_units") or systemd_preview.get("enable_units"))
    )
    if (active_units or systemd_disrupts_runtime) and not restart_window["restart_allowed"] and not restart_authorization:
        raise ValueError("production restart is prohibited during the trading window")
    if not resources["ok"]:
        raise ValueError("production node lacks minimum disk or memory headroom")
    if before != args.sha and not rollback_ready:
        raise ValueError("current production SHA is not a recorded successful rollback target")

    started = datetime.now(UTC).isoformat()
    checks = _checklist_checks(
        restart_window, resources, rollback_ready, test_run,
        needs_rollback=before != args.sha,
        restart_authorization=restart_authorization,
    )
    success = False
    rollback_ok = False
    fingerprints: dict[str, str] = {}
    systemd_backup: Path | None = None
    systemd_already_rolled_back: bool | None = None
    systemd_tx: dict[str, Any] = {}
    systemd_mutated_targets: set[Path] | None = None
    systemd_started_units: set[str] | None = None
    systemd_manifest_mem: dict[str, object] | None = None
    systemd_restarted: set[str] = set()
    manifest_restarted: list[str] = []

    def _window_allows_disruption() -> bool:
        win = _restart_window(repo)
        if win["restart_allowed"]:
            return True
        try:
            return _emergency_restart_authorization(args) is not None
        except (ValueError, TypeError, KeyError, OSError):
            return False

    try:
        if before != args.sha:
            _run(["git", "reset", "--hard", args.sha], cwd=repo)
        # Preserve the historical fail-closed preflight for every code switch,
        # even when a component's manifest only adds a narrower health check.
        if before != args.sha or "preflight" in plan["health_checks"]:
            _run(["/bin/sh", "scripts/preflight_linux_deploy.sh"], cwd=repo)
            checks.append({
                "name": "preflight", "status": "passed",
                "detail": "locked dependencies, imports and production entrypoints verified",
            })
        fingerprints = _fingerprints(config, repo)
        if "linux-systemd" in components:
            systemd_check, systemd_backup = _apply_systemd(
                config, repo, args.run_id, list(plan["changed_paths"]),
                allow_runtime_disruption=_window_allows_disruption(),
                defer_rollback=(before != args.sha),
                window_guard=_window_allows_disruption,
                tx_out=systemd_tx,
            )
            checks.append(systemd_check)
            systemd_mutated_targets = set(systemd_tx.get("mutated_targets", ()))
            systemd_started_units = set(systemd_tx.get("started_units", ()))
            systemd_restarted.update(systemd_tx.get("restarted_units", ()))
            systemd_manifest_mem = systemd_tx.get("manifest")
        remaining_manifest_restarts = [u for u in active_units if u not in systemd_restarted]
        if remaining_manifest_restarts:
            for unit in remaining_manifest_restarts:
                if not _window_allows_disruption():
                    raise ValueError("production restart is prohibited during the trading window")
                manifest_restarted.append(unit)
                _run(["sudo", "-n", "systemctl", "restart", unit], cwd=repo)
        if systemd_tx.get("artifacts"):
            _verify_retired_units_absent(
                systemd_tx["artifacts"], repo, pre_names=systemd_tx.get("retired_names"),
            )
        if args.failure_point == "linux-health":
            raise RuntimeError("injected Linux health failure after switch")
        healthy = _wait_healthy(
            config, sorted(set(active_units) | systemd_restarted | set(systemd_started_units or ())), repo,
        )
        success = (
            _head(repo) == args.sha and healthy
            and all(item["status"] == "passed" for item in checks)
        )
        checks.append({
            "name": "production-health", "status": "passed" if success else "failed",
            "detail": "active affected units and local health endpoint must be healthy",
        })
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        if isinstance(exc, SystemdApplyError):
            systemd_backup = exc.backup_root
            systemd_already_rolled_back = exc.rolled_back
            systemd_mutated_targets = exc.mutated_targets
            systemd_started_units = exc.started_units
            systemd_restarted.update(exc.restarted_units)
            systemd_manifest_mem = exc.manifest
        elif systemd_tx:
            systemd_mutated_targets = set(systemd_tx.get("mutated_targets", ()))
            systemd_started_units = set(systemd_tx.get("started_units", ()))
            systemd_restarted.update(systemd_tx.get("restarted_units", ()))
            systemd_manifest_mem = systemd_tx.get("manifest")
        checks.append({"name": "deploy-command", "status": "failed", "detail": str(exc)[:500]})
    code_rollback_ok = True
    systemd_rollback_active_units: list[str] = []
    can_restart_on_rollback = True
    if not success:
        try:
            can_restart_on_rollback = _window_allows_disruption()
        except Exception:
            can_restart_on_rollback = False
    if not success and _head(repo) != before:
        # Restore code without restarting yet when systemd also needs rollback or
        # when the trading window forbids restarts.
        if (systemd_backup is not None and not systemd_already_rolled_back) or not can_restart_on_rollback:
            code_rollback_ok = _restore(config, repo, before, [])
            if not can_restart_on_rollback and manifest_restarted:
                code_rollback_ok = False
        else:
            code_rollback_ok = _restore(
                config, repo, before, active_units, window_guard=_window_allows_disruption,
            )
    systemd_rollback_ok = True
    if not success and systemd_backup is not None:
        if systemd_already_rolled_back:
            systemd_rollback_ok = True
        else:
            try:
                if not isinstance(systemd_manifest_mem, dict) or not isinstance(systemd_manifest_mem.get("active_units"), dict):
                    raise ValueError("in-memory systemd rollback manifest unavailable")
                systemd_manifest = systemd_manifest_mem
                systemd_all_units = sorted(systemd_manifest["active_units"])
                systemd_rollback_active_units = sorted(
                    u for u, was_active in systemd_manifest["active_units"].items() if was_active
                )
                allow_systemd_state_restore = (
                    code_rollback_ok
                    and _head(repo) == before
                    and can_restart_on_rollback
                )
                systemd_rollback_ok = _restore_systemd(
                    systemd_backup, systemd_manifest, systemd_all_units, repo,
                    mutated_targets=systemd_mutated_targets,
                    started_units=systemd_started_units,
                    restarted_units=systemd_restarted | set(manifest_restarted),
                    restart_state=allow_systemd_state_restore,
                    stop_new_units=can_restart_on_rollback,
                    window_guard=_window_allows_disruption,
                )
                if not allow_systemd_state_restore and (systemd_restarted or systemd_started_units):
                    systemd_rollback_ok = False
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                systemd_rollback_ok = False
        checks.append({
            "name": "systemd-rollback",
            "status": "passed" if systemd_rollback_ok else "failed",
            "detail": f"restore /etc artifacts and active state from {systemd_backup}",
        })
        if (
            code_rollback_ok
            and systemd_rollback_ok
            and _head(repo) == before
            and not systemd_already_rolled_back
            and can_restart_on_rollback
        ):
            remaining_units = [u for u in active_units if u not in set(systemd_rollback_active_units)]
            try:
                for unit in remaining_units:
                    try:
                        allowed = _window_allows_disruption()
                    except Exception:
                        allowed = False
                    if not allowed:
                        code_rollback_ok = False
                        break
                    _run(["sudo", "-n", "systemctl", "restart", unit], cwd=repo)
            except (OSError, subprocess.CalledProcessError):
                code_rollback_ok = False
    if not success:
        rollback_ok = (
            code_rollback_ok and systemd_rollback_ok and _head(repo) == before
            and _wait_healthy(config, sorted(set(active_units) | set(systemd_rollback_active_units)), repo)
        )
    state = "success" if success else ("rolled_back" if rollback_ok else "failure")
    after = _head(repo)
    record = {
        "schema_version": 1, "run_id": args.run_id, "environment": "production",
        "status": state, "actor": args.actor, "started_at": started,
        "completed_at": datetime.now(UTC).isoformat(), "repository": args.repository,
        "pr_number": args.pr_number, "source_sha": args.sha, "source_tree": tree,
        "components": components, "before": {"linux": before}, "after": {"linux": after},
        "config_fingerprints": fingerprints, "checks": checks,
        "rollback_targets": {
            "linux": before,
            **({"systemd": str(systemd_backup)} if systemd_backup is not None else {}),
        },
        "migration_summary": "none",
    }
    path = _write_record(config, args.run_id, record)
    print(json.dumps({"ok": success, "status": state, "record": str(path)}))
    return 0 if success else 1


def windows_deploy(args: argparse.Namespace, config: dict[str, object]) -> int:
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    _validate_drill(args, expected="windows-switch")
    repo = Path(str(config["production_repo"])).resolve(strict=True)
    if _branch(repo) != "main" or _dirty(repo):
        raise ValueError("production checkout must be a clean main worktree")
    before_linux = _head(repo)
    restart_window = _restart_window(repo)
    resources = _resources(config)
    tree = _fetch_and_validate_target(repo, args.sha)
    test_run = _successful_test_run(config, tree)
    windows_status = _windows_status(repo, args.sha, f"{args.run_id}-status")
    current_windows = {
        str(item.get("deployed_sha", ""))
        for item in windows_status.get("apps", {}).values()
    }
    if not current_windows or any(not SHA_PATTERN.fullmatch(sha) for sha in current_windows):
        raise ValueError("Windows status contains an invalid deployed SHA")
    rollback_ready = all(_rollback_ready(config, sha) for sha in current_windows)
    windows_change = any(sha != args.sha for sha in current_windows)
    plan = _merge_plans([_plan(repo, sha, args.sha) for sha in sorted(current_windows)])
    components = _validate_windows_components(plan, args.components)
    apps = sorted(set(plan["windows_apps"]) & {"live_app", "paper_app"})
    if not apps:
        raise ValueError("production plan contains no Windows application")
    if not args.dry_run:
        if not restart_window["restart_allowed"]:
            raise ValueError("production restart is prohibited during the trading window")
        if not resources["ok"]:
            raise ValueError("production node lacks minimum disk or memory headroom")
        if windows_change and not rollback_ready:
            raise ValueError("a current Windows SHA is not a recorded successful rollback target")
    started = datetime.now(UTC).isoformat()
    # The fixed SSH entrypoint is only a bootstrap. Execute the Windows
    # coordinator from the exact validated target SHA so it can update itself
    # before either a dry-run or a real switch.
    with tempfile.TemporaryDirectory(prefix="qsys-windows-coordinator-") as temporary:
        coordinator = Path(temporary) / "qsys-windows-deploy-coordinator.py"
        coordinator.write_bytes(_git_blob(repo, args.sha, WINDOWS_COORDINATOR_PATH))
        command = [
            sys.executable, str(coordinator), "--repo", str(repo), "--sha", args.sha,
            "--run-id", args.run_id,
            *(argument for app in apps for argument in ("--app", app)),
        ]
        if args.dry_run:
            command.append("--dry-run")
        if args.failure_point == "windows-switch":
            command.extend(["--failure-point", "after-first-switch"])
        completed = _run(command, cwd=repo, check=False)
    stream = completed.stdout if completed.stdout.strip() else completed.stderr
    try:
        result = json.loads(stream)
    except json.JSONDecodeError as exc:
        raise ValueError("Windows coordinator returned invalid JSON") from exc
    result.update({
        "source_sha": args.sha, "source_tree": tree, "test_run_id": test_run,
        "components": components,
    })
    if args.dry_run:
        result.update({
            "restart_window": restart_window, "resources": resources,
            "rollback_ready": rollback_ready,
        })
        print(json.dumps(result, ensure_ascii=False))
        return completed.returncode

    windows_record = result.get("record", {})
    operation_apps = windows_record.get("apps", {})
    before = {
        f"windows:{app}": str(result.get("apps", {}).get(app, {}).get("before_sha", ""))
        for app in apps
    }
    state = str(windows_record.get("status", "failure"))
    success = completed.returncode == 0 and state == "success"
    after: dict[str, str] = {}
    checks = _checklist_checks(
        restart_window, resources, rollback_ready, test_run,
        needs_rollback=windows_change,
    )
    rollback_targets = dict(before)
    for app in apps:
        item = operation_apps.get(app, {})
        item_state = str(item.get("state", "unknown"))
        after[f"windows:{app}"] = (
            args.sha if item_state in {"verified", "noop"} else before[f"windows:{app}"]
        )
        checks.append({
            "name": f"{app}-release", "status": "passed" if item_state in {"verified", "noop"} else "failed",
            "detail": f"state={item_state}; task, manifest, DEPLOYED_SHA and fresh heartbeat",
        })
    checks.append({
        "name": "watchdog-restored",
        "status": "passed" if windows_record.get("watchdog_restored") is True or success else "failed",
        "detail": "qsys-watchdog must be re-enabled after success or compensation",
    })
    fingerprints = {
        f"windows_{app}_public_sha256": str(
            operation_apps.get(app, {}).get("config_public_sha256", "")
        )
        for app in apps if operation_apps.get(app, {}).get("config_public_sha256")
    }
    record = {
        "schema_version": 1, "run_id": args.run_id, "environment": "production",
        "status": "success" if success else ("rolled_back" if state == "rolled_back" else "failure"),
        "actor": args.actor, "started_at": started,
        "completed_at": datetime.now(UTC).isoformat(), "repository": args.repository,
        "pr_number": args.pr_number, "source_sha": args.sha, "source_tree": tree,
        "components": components, "before": before, "after": after,
        "config_fingerprints": fingerprints, "checks": checks,
        "rollback_targets": rollback_targets, "migration_summary": "none",
    }
    path = _write_record(config, args.run_id, record)
    print(json.dumps({
        "ok": success, "dry_run": False,
        "status": record["status"], "record": str(path),
    }))
    return 0 if success else 1


def read_record(config: dict[str, object], run_id: str) -> dict[str, Any]:
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("run-id contains unsupported characters")
    path = Path(str(config["production_record_root"])) / run_id / "record.json"
    return json.loads(path.read_text(encoding="utf-8"))


def review_live(args: argparse.Namespace, config: dict[str, object]) -> int:
    """Run the production live review through a read-only, fixed command.

    The review itself may conclude ``blocked`` or ``needs_confirmation``; those
    are valid evidence states, not dispatcher failures.  Only an inability to
    execute the fixed entrypoint or to read its record is an operational error.
    """
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    repo = Path(str(config["production_repo"])).resolve(strict=True)
    if _run(["git", "branch", "--show-current"], cwd=repo).stdout.strip() != "main":
        raise ValueError("production checkout must be on main")
    if _run(["git", "status", "--porcelain"], cwd=repo).stdout:
        raise ValueError("production checkout must be clean")
    root = Path(str(config["production_record_root"])).resolve(strict=True)
    folder = root / args.run_id
    if folder.exists():
        raise ValueError("review run-id already exists")
    folder.mkdir(mode=0o750)
    record = folder / "live-kill-review.json"
    completed = _run(
        [str(config["uv_bin"]), "run", "--locked", "--no-sync", "python", "scripts/kill.py", "review", "live",
         "--json", "--run-id", args.run_id, "--record", str(record)],
        cwd=repo,
        check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    if completed.returncode not in REVIEW_EXIT_CODES:
        raise RuntimeError(
            f"live review command failed with exit {completed.returncode}: "
            f"{(completed.stderr or completed.stdout).strip()[:500]}"
        )
    if not record.is_file():
        raise RuntimeError("live review did not produce a record")
    payload = json.loads(record.read_text(encoding="utf-8"))
    if payload.get("run_id") != args.run_id or not payload.get("input_fingerprint"):
        raise ValueError("live review record lacks run binding or input fingerprint")
    print(json.dumps({
        "ok": True,
        "run_id": args.run_id,
        "record": str(record),
        "overall": payload.get("overall"),
        "review": payload,
    }, ensure_ascii=False))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    deploy_parser = commands.add_parser("deploy")
    deploy_parser.add_argument("--sha", required=True)
    deploy_parser.add_argument("--component", action="append", dest="components", required=True)
    deploy_parser.add_argument("--run-id", required=True)
    deploy_parser.add_argument("--actor", required=True)
    deploy_parser.add_argument("--repository", required=True)
    deploy_parser.add_argument("--pr-number", type=int)
    deploy_parser.add_argument("--dry-run", action="store_true")
    deploy_parser.add_argument("--failure-point", default="none")
    deploy_parser.add_argument("--drill-confirmation", default="")
    component_parser = commands.add_parser("component-deploy")
    component_parser.add_argument("--sha", required=True)
    component_parser.add_argument("--component", required=True)
    component_parser.add_argument("--artifact-sha256", default="")
    component_parser.add_argument("--run-id", required=True)
    component_parser.add_argument("--actor", required=True)
    component_parser.add_argument("--repository", required=True)
    component_parser.add_argument("--pr-number", type=int)
    component_parser.add_argument("--dry-run", action="store_true")
    windows_parser = commands.add_parser("windows-deploy")
    windows_parser.add_argument("--sha", required=True)
    windows_parser.add_argument("--component", action="append", dest="components", required=True)
    windows_parser.add_argument("--run-id", required=True)
    windows_parser.add_argument("--actor", required=True)
    windows_parser.add_argument("--repository", required=True)
    windows_parser.add_argument("--pr-number", type=int)
    windows_parser.add_argument("--dry-run", action="store_true")
    windows_parser.add_argument("--failure-point", default="none")
    windows_parser.add_argument("--drill-confirmation", default="")
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--run-id", required=True)
    review_parser = commands.add_parser("review-live")
    review_parser.add_argument("--run-id", required=True)
    attest_parser = commands.add_parser("attest")
    attest_parser.add_argument("--run-id", required=True)
    attest_parser.add_argument("--workflow-run-id", required=True)
    attest_parser.add_argument("--deployment-id", required=True)
    attest_parser.add_argument("--main-sha", required=True)
    attest_parser.add_argument("--whitelist-sha256", required=True)
    commands.add_parser("history")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config()
        if args.command == "status":
            print(json.dumps(status(config)))
            return 0
        if args.command == "record":
            print(json.dumps(read_record(config, args.run_id), ensure_ascii=False))
            return 0
        if args.command == "review-live":
            return review_live(args, config)
        if args.command == "attest":
            print(json.dumps(attest_release(args, config)))
            return 0
        if args.command == "history":
            print(json.dumps(deployment_history(config), ensure_ascii=False))
            return 0
        if args.command == "component-deploy":
            return component_deploy(args, config)
        if args.command == "windows-deploy":
            return windows_deploy(args, config)
        return deploy(args, config)
    except (OSError, ValueError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
