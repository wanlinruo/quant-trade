#!/usr/bin/env python3
"""Fixed Linux deployment gateway installed outside the Git worktree."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

CONFIG_PATH = Path("/etc/qsys/deployment-entrypoint.json")
SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
ACTOR_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
ALLOWED_COMPONENTS = {"test": frozenset({"test-runtime"})}
ENTRYPOINT_VERSION = 5
ENTRYPOINT_CAPABILITIES = (
    "research-stage-v1", "research-drill-v1", "web-artifact-deploy-v1",
    "web-data-refresh-v1",
)
RESEARCH_RELEASE_ROOT = Path("/opt/qsys-research-test/releases")
RESEARCH_CURRENT = Path("/opt/qsys-research-test/current")
RESEARCH_SNAPSHOT_STORE = Path("/data/qsys-test/warehouse-snapshot-store")
RESEARCH_ARCHIVE_LIMIT = 256 * 1024 * 1024
WEB_ARCHIVE_LIMIT = 256 * 1024 * 1024
WEB_OPS_SNAPSHOT_STORE = Path("/data/qsys-test/web-ops-snapshot-store")
PRODUCTION_WAREHOUSE = Path("/data/qsys/warehouse")
PRODUCTION_WAREHOUSE_LOCK = Path("/home/ubuntu/qsys/var/warehouse-write.lock")
PRODUCTION_REPO = Path("/home/ubuntu/qsys")
PRODUCTION_SERVICE_RUNS = PRODUCTION_REPO / "var/service-runs"
PRODUCTION_HEALTH_STATE = PRODUCTION_REPO / "var/health-observer/service-health.sqlite3"
PRODUCTION_ALERTS = PRODUCTION_REPO / "var/alerts"
PRODUCTION_BOARD = Path("/data/qsys/var-prod/limit-up-board")


def validate_request(environment: str, sha: str, components: list[str]) -> None:
    if environment not in ALLOWED_COMPONENTS:
        raise ValueError(f"environment is not enabled: {environment}")
    if not SHA_PATTERN.fullmatch(sha):
        raise ValueError("sha must be a full 40-character lowercase commit SHA")
    requested = frozenset(components)
    if not requested or len(requested) != len(components):
        raise ValueError("components must be non-empty and unique")
    if not requested <= ALLOWED_COMPONENTS[environment]:
        raise ValueError("request contains a component not allowed for this environment")


def load_config() -> dict[str, object]:
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    required = {
        "schema_version", "test_repo", "test_record_root", "fingerprint_key",
        "uv_bin", "test_service", "test_health_url", "test_web_release_root",
    }
    if set(config) != required or config["schema_version"] != 1:
        raise ValueError("entrypoint config must match schema version 1")
    for key in required - {"schema_version", "test_health_url", "test_service"}:
        value = config[key]
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f"{key} must be an absolute path")
    if not all(isinstance(config[key], str) and config[key] for key in (
        "test_health_url", "test_service",
    )):
        raise ValueError("service and health URL must be non-empty strings")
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
    if isinstance(exc, subprocess.CalledProcessError):
        diagnostic = (exc.stderr or exc.stdout or "").strip()
        if diagnostic:
            prefix = f"command failed with exit status {exc.returncode} | "
            available = 500 - len(prefix)
            if len(diagnostic) > available:
                diagnostic = "..." + diagnostic[-(available - 3):]
            return prefix + diagnostic
    return str(exc)[:500]


def _head(repo: Path) -> str:
    return _run(["git", "rev-parse", "HEAD"], cwd=repo).stdout.strip()


def _healthy(config: dict[str, object], repo: Path) -> bool:
    service = _run(
        ["systemctl", "is-active", str(config["test_service"])], cwd=repo, check=False,
    )
    if service.returncode != 0 or service.stdout.strip() != "active":
        return False
    try:
        with urllib.request.urlopen(str(config["test_health_url"]), timeout=5) as response:
            return response.status == 200
    except OSError:
        return False


def _isolated(config: dict[str, object], repo: Path) -> bool:
    service = str(config["test_service"])

    def property_value(name: str) -> str:
        return _run(
            ["systemctl", "show", service, f"--property={name}", "--value"], cwd=repo,
            check=False,
        ).stdout.strip()

    working = property_value("WorkingDirectory")
    read_only = property_value("ReadOnlyPaths").split()
    read_write = property_value("ReadWritePaths").split()
    inaccessible = property_value("InaccessiblePaths").split()
    required_inaccessible = {
        "/home/ubuntu/qsys", "/data/qsys/backups", "/data/qsys/baidupan",
        "/data/qsys/catalog-verify-state", "/data/qsys/minute-rebuild",
        "/data/qsys/research", "/data/qsys/var-deployments", "/data/qsys/var-prod",
        "/data/qsys/warehouse", "/etc/qsys", "/run/qsys-redis-reader.sock",
    }
    return (
        working == "/home/ubuntu/qsys-test"
        and "/data/qsys-test/var/web-releases" in read_only
        # N-1 可信控制器仍要求下面两项；它们只暴露测试快照/测试状态，不是生产数据。
        and "/data/qsys-test/warehouse-current" in read_only
        and "/data/qsys-test/var" in read_write
        and required_inaccessible.issubset(set(inaccessible))
        and all(path != "/data/qsys" and not path.startswith("/data/qsys/") for path in read_write)
    )


def _wait_healthy(
    config: dict[str, object], repo: Path, *, attempts: int = 20,
) -> bool:
    for attempt in range(attempts):
        if _healthy(config, repo):
            return True
        if attempt + 1 < attempts:
            time.sleep(1)
    return False


def status(config: dict[str, object]) -> dict[str, object]:
    repo = Path(str(config["test_repo"])).resolve(strict=True)
    dirty = bool(_run(
        ["git", "status", "--porcelain", "--untracked-files=normal"], cwd=repo,
    ).stdout)
    research_sha = _current_research_sha()
    return {
        "environment": "test",
        "sha": _head(repo),
        "branch": _run(["git", "branch", "--show-current"], cwd=repo).stdout.strip(),
        "dirty": dirty,
        "healthy": _healthy(config, repo),
        "isolated": _isolated(config, repo),
        "entrypoint_version": ENTRYPOINT_VERSION,
        "capabilities": list(ENTRYPOINT_CAPABILITIES),
        "research_runner_test": research_sha,
        "test_web_release": _current_web_release(config),
    }


def _web_release_root(config: dict[str, object]) -> Path:
    return Path(str(config["test_web_release_root"]))


def _current_web_release(config: dict[str, object]) -> str:
    current = _web_release_root(config) / "current"
    if not current.is_symlink():
        return "uninstalled"
    try:
        candidate = current.resolve(strict=True).name
        return candidate if SHA_PATTERN.fullmatch(candidate) else "unknown"
    except OSError:
        return "broken"


def _current_research_sha() -> str:
    research_sha = "uninstalled"
    if RESEARCH_CURRENT.is_symlink():
        try:
            candidate = RESEARCH_CURRENT.resolve(strict=True).name
            research_sha = candidate if SHA_PATTERN.fullmatch(candidate) else "unknown"
        except OSError:
            research_sha = "broken"
    return research_sha


def _snapshot_pointer(store: Path) -> str:
    current = store / "current"
    if not current.is_symlink():
        return "uninstalled"
    try:
        resolved = current.resolve(strict=True)
        snapshots = (store / "snapshots").resolve(strict=True)
        return resolved.name if resolved.parent == snapshots else "unknown"
    except OSError:
        return "broken"


def _activate_snapshot_pointer(store: Path, identity: str) -> bool:
    current = store / "current"
    try:
        if identity == "uninstalled":
            current.unlink(missing_ok=True)
        elif RUN_ID_PATTERN.fullmatch(identity):
            target = store / "snapshots" / identity
            if target.is_symlink() or not target.is_dir():
                return False
            temporary = store / f".current-{os.getpid()}-{uuid.uuid4().hex}"
            temporary.symlink_to(Path("snapshots") / identity, target_is_directory=True)
            temporary.replace(current)
        else:
            return False
        return _snapshot_pointer(store) == identity
    except OSError:
        return False


def _activate_test_warehouse(snapshot_id: str) -> bool:
    link = Path("/data/qsys-test/warehouse-current")
    snapshot = RESEARCH_SNAPSHOT_STORE / "snapshots" / snapshot_id / "warehouse"
    if not snapshot.is_dir() or snapshot.is_symlink():
        return False
    temporary = link.parent / f".warehouse-current-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        temporary.symlink_to(snapshot, target_is_directory=True)
        temporary.replace(link)
        return link.is_symlink() and link.resolve(strict=True) == snapshot.resolve(strict=True)
    except OSError:
        return False
    finally:
        temporary.unlink(missing_ok=True)


def _service_identity(
    repo: Path, service: str, *, require_active: bool = True,
) -> dict[str, str]:
    result = _run([
        "systemctl", "show", service, "--property=ActiveState",
        "--property=SubState", "--property=MainPID",
        "--property=ExecMainStartTimestampMonotonic", "--property=NRestarts",
    ], cwd=repo)
    values = dict(
        line.split("=", 1) for line in result.stdout.splitlines() if "=" in line
    )
    if require_active and (
        values.get("ActiveState") != "active" or int(values.get("MainPID", "0")) <= 0
    ):
        raise ValueError(f"service is not active with a stable identity: {service}")
    return values


def _rollback(
    config: dict[str, object], repo: Path, before: str, before_web: str,
) -> bool:
    commands = (
        ["git", "reset", "--hard", before],
        [str(config["uv_bin"]), "sync", "--frozen"],
        ["sudo", "-n", "systemctl", "restart", str(config["test_service"])],
    )
    try:
        if not _activate_web_release(config, before_web):
            return False
        for command in commands:
            _run(command, cwd=repo)
    except subprocess.CalledProcessError:
        return False
    return _wait_healthy(config, repo)


def _fingerprints(config: dict[str, object], repo: Path) -> dict[str, str]:
    command = [
        str(config["uv_bin"]), "run", "--frozen", "python",
        "scripts/deployment_contract.py", "validate-config", "--environment", "test",
        "--config", "config/deploy.local.toml", "--fingerprint-key-file",
        str(config["fingerprint_key"]),
    ]
    result = json.loads(_run(command, cwd=repo).stdout)
    if not result.get("ok"):
        raise ValueError("test configuration validation failed")
    return {f"linux_{key}": value for key, value in result["fingerprints"].items()}


def _write_record(config: dict[str, object], run_id: str, record: dict[str, Any]) -> Path:
    root = Path(str(config["test_record_root"])) / run_id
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
    return root / "record.json"


def _target_deployer(repo: Path, sha: str) -> str:
    """Load the deployer from the exact verified test target.

    The node checkout can legitimately have divergent ancestry after `test` is
    squash-aligned. Loading the script from the target lets deployment logic
    bootstrap its own checkout transition without trusting a floating ref.
    """
    _run(["git", "fetch", "--no-tags", "origin", "test"], cwd=repo)
    remote = _run(["git", "rev-parse", "origin/test"], cwd=repo).stdout.strip()
    if remote != sha:
        raise ValueError(f"origin/test is {remote}, requested {sha}")
    return _run(["git", "show", f"{sha}:scripts/deploy_test_linux.sh"], cwd=repo).stdout


def _receive_archive(expected: str, target: Path, *, limit: int, label: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("artifact SHA-256 must be 64 lowercase hexadecimal characters")
    digest = hashlib.sha256()
    size = 0
    with target.open("wb") as output:
        while block := sys.stdin.buffer.read(1024 * 1024):
            size += len(block)
            if size > limit:
                raise ValueError(f"{label} artifact exceeds the size limit")
            digest.update(block)
            output.write(block)
    if size == 0 or digest.hexdigest() != expected:
        raise ValueError(f"{label} artifact SHA-256 mismatch")
    return target


def _extract_web_archive(archive_path: Path, destination: Path) -> None:
    """严格展开 CI Web release；完整内容稍后由目标 SHA verifier 复验。"""
    with zipfile.ZipFile(archive_path) as archive:
        seen: set[str] = set()
        total = 0
        for item in archive.infolist():
            name = item.filename.rstrip("/")
            path = Path(name)
            if not name or path.is_absolute() or ".." in path.parts:
                raise ValueError("web artifact contains an unsafe path")
            mode = (item.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError("web artifact must not contain symlinks")
            if item.is_dir():
                continue
            if name in seen:
                raise ValueError("web artifact contains duplicate files")
            if not (
                name == "release.json" or name.startswith("dist/")
                or name.startswith("source/")
            ):
                raise ValueError("web artifact contains an unexpected path")
            seen.add(name)
            total += item.file_size
            if total > WEB_ARCHIVE_LIMIT:
                raise ValueError("web artifact expands beyond the size limit")
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
        if "release.json" not in seen:
            raise ValueError("web artifact does not contain release.json")


def _extract_verified_spa(wheel: Path, destination: Path) -> None:
    prefix = "qsys/webapp/spa_dist/"
    with zipfile.ZipFile(wheel) as archive:
        members = [
            item for item in archive.infolist()
            if item.filename.startswith(prefix) and not item.is_dir()
        ]
        if not members:
            raise ValueError("verified Web wheel does not contain spa_dist")
        for item in members:
            relative = Path(item.filename[len(prefix):])
            if not relative.parts or relative.is_absolute() or ".." in relative.parts:
                raise ValueError("Web wheel contains an unsafe SPA path")
            mode = (item.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode):
                raise ValueError("Web wheel SPA must not contain symlinks")
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)


def _stage_web_release(
    config: dict[str, object], repo: Path, sha: str, extracted: Path,
) -> Path:
    root = _web_release_root(config)
    release = root / sha
    worktree = extracted.parent / "target"
    _run(["git", "worktree", "add", "--detach", str(worktree), sha], cwd=repo)
    try:
        verifier = [
            sys.executable, "scripts/build_component_release.py", "--repo", str(worktree),
            "verify", "--sha", sha, "--component", "web", "--release",
        ]
        _run([*verifier, str(extracted)], cwd=worktree)
        if release.is_symlink():
            raise ValueError("existing Web release must not be a symlink")
        if release.exists():
            _run([*verifier, str(release)], cwd=worktree)
            return release
        root.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=f".{sha}.", dir=root))
        try:
            for name in ("release.json", "dist", "source"):
                source = extracted / name
                target = temporary / name
                if source.is_dir():
                    shutil.copytree(source, target)
                else:
                    shutil.copy2(source, target)
            manifest = json.loads((temporary / "release.json").read_text(encoding="utf-8"))
            wheel_name = manifest.get("wheel_filename")
            if not isinstance(wheel_name, str) or Path(wheel_name).name != wheel_name:
                raise ValueError("web release wheel filename is invalid")
            _extract_verified_spa(temporary / "dist" / wheel_name, temporary / "spa_dist")
            _run([*verifier, str(temporary)], cwd=worktree)
            _run(["chmod", "-R", "go-w", str(temporary)], cwd=worktree)
            temporary.replace(release)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return release
    finally:
        _run(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo, check=False)


def _activate_web_release(config: dict[str, object], identity: str) -> bool:
    root = _web_release_root(config)
    current = root / "current"
    try:
        if identity == "uninstalled":
            current.unlink(missing_ok=True)
        elif SHA_PATTERN.fullmatch(identity):
            target = root / identity
            if not target.is_dir():
                return False
            root.mkdir(parents=True, exist_ok=True)
            temporary = root / f".current-{os.getpid()}"
            temporary.unlink(missing_ok=True)
            temporary.symlink_to(target)
            temporary.replace(current)
        else:
            return False
        return _current_web_release(config) == identity
    except OSError:
        return False


def deploy(args: argparse.Namespace, config: dict[str, object]) -> int:
    validate_request(args.environment, args.sha, args.components)
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    repo = Path(str(config["test_repo"])).resolve(strict=True)
    before = _head(repo)
    before_web = _current_web_release(config)
    started = datetime.now(UTC).isoformat()
    deployer = _target_deployer(repo, args.sha)
    tree = _run(["git", "rev-parse", f"{args.sha}^{{tree}}"], cwd=repo).stdout.strip()
    completed_returncode = 1
    artifact_ok = False
    activated = False
    activation_attempted = False
    rollback_ok = False
    error = ""
    try:
        with tempfile.TemporaryDirectory(prefix="qsys-web-deploy-") as temporary:
            root = Path(temporary)
            archive = _receive_archive(
                args.artifact_sha256, root / "web.zip",
                limit=WEB_ARCHIVE_LIMIT, label="web",
            )
            extracted = root / "release"
            extracted.mkdir()
            _extract_web_archive(archive, extracted)
            release = _stage_web_release(config, repo, args.sha, extracted)
            artifact_ok = True
            activation_attempted = True
            activated = _activate_web_release(config, args.sha)
            if not activated:
                raise ValueError("failed to activate the verified Web release")
            completed = subprocess.run(
                ["/bin/sh", "-s", "--", args.sha, str(release)], cwd=repo,
                text=True, input=deployer,
            )
            completed_returncode = completed.returncode
    except (
        OSError, ValueError, json.JSONDecodeError, subprocess.CalledProcessError,
        zipfile.BadZipFile,
    ) as exc:
        error = str(exc)[:500]
    if activation_attempted and completed_returncode != 0:
        rollback_ok = _rollback(config, repo, before, before_web)
    after = _head(repo)
    target_health = completed_returncode == 0 and _wait_healthy(config, repo)
    success = (
        completed_returncode == 0 and after == args.sha
        and target_health and _isolated(config, repo)
        and _current_web_release(config) == args.sha
    )
    if activation_attempted and not success and not rollback_ok:
        rollback_ok = _rollback(config, repo, before, before_web)
        after = _head(repo)
    state = "success" if success else ("rolled_back" if rollback_ok else "failure")
    try:
        fingerprints = _fingerprints(config, repo)
    except (OSError, ValueError, subprocess.CalledProcessError):
        fingerprints = {}
    final_health = _healthy(config, repo)
    final_isolation = _isolated(config, repo)
    record = {
        "schema_version": 1,
        "run_id": args.run_id,
        "environment": "test",
        "status": state,
        "actor": args.actor,
        "started_at": started,
        "completed_at": datetime.now(UTC).isoformat(),
        "repository": args.repository,
        "pr_number": args.pr_number,
        "source_sha": args.sha,
        "source_tree": tree,
        "components": args.components,
        "before": {"linux": before, "test-web-release": before_web},
        "after": {"linux": after, "test-web-release": _current_web_release(config)},
        "config_fingerprints": fingerprints,
        "checks": [
            {"name": "deploy-command", "status": "passed" if completed_returncode == 0 else "failed", "detail": f"exit {completed_returncode}"},
            {"name": "web-artifact", "status": "passed" if artifact_ok else "failed", "detail": f"sha256={args.artifact_sha256}" + (f"; {error}" if error else "")},
            {"name": "test-web-health", "status": "passed" if final_health else "failed", "detail": "service active and HTTP 200 required"},
            {"name": "test-storage-isolation", "status": "passed" if final_isolation else "failed", "detail": "candidate SPA, production roots hidden and test-only write path required"},
        ],
        "rollback_targets": {"linux": before, "test-web-release": before_web},
        "migration_summary": "none",
    }
    record_path = _write_record(config, args.run_id, record)
    print(json.dumps({"ok": success, "status": state, "record": str(record_path), "error": error}))
    return 0 if success else 1


def attest(args: argparse.Namespace, config: dict[str, object]) -> int:
    """Record a tested control-plane tree without changing the runtime checkout."""
    if not SHA_PATTERN.fullmatch(args.sha):
        raise ValueError("sha must be a full 40-character lowercase commit SHA")
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    repo = Path(str(config["test_repo"])).resolve(strict=True)
    _run(["git", "fetch", "--no-tags", "origin", "test"], cwd=repo)
    remote = _run(["git", "rev-parse", "origin/test"], cwd=repo).stdout.strip()
    if remote != args.sha:
        raise ValueError(f"origin/test is {remote}, requested {args.sha}")
    node = status(config)
    if node["dirty"] or not node["healthy"] or not node["isolated"]:
        raise ValueError("test node is not healthy and isolated")
    tree = _run(["git", "rev-parse", f"{args.sha}^{{tree}}"], cwd=repo).stdout.strip()
    now = datetime.now(UTC).isoformat()
    record = {
        "schema_version": 1,
        "run_id": args.run_id,
        "environment": "test",
        "status": "success",
        "actor": args.actor,
        "started_at": now,
        "completed_at": now,
        "repository": args.repository,
        "pr_number": args.pr_number,
        "source_sha": args.sha,
        "source_tree": tree,
        "components": [],
        "before": {"linux": str(node["sha"])},
        "after": {"linux": str(node["sha"])},
        "config_fingerprints": _fingerprints(config, repo),
        "checks": [{
            "name": "control-plane-attestation",
            "status": "passed",
            "detail": "trusted planner selected no test runtime component; node remains healthy and isolated",
        }],
        "rollback_targets": {"linux": str(node["sha"])},
        "migration_summary": "none",
    }
    path = _write_record(config, args.run_id, record)
    print(json.dumps({"ok": True, "status": "success", "record": str(path)}))
    return 0


def read_record(config: dict[str, object], run_id: str) -> dict[str, Any]:
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise ValueError("run-id contains unsupported characters")
    path = Path(str(config["test_record_root"])) / run_id / "record.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _receive_research_archive(expected: str, root: Path) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("artifact SHA-256 must be 64 lowercase hexadecimal characters")
    target = root / "research.zip"
    digest = hashlib.sha256()
    size = 0
    with target.open("wb") as output:
        while block := sys.stdin.buffer.read(1024 * 1024):
            size += len(block)
            if size > RESEARCH_ARCHIVE_LIMIT:
                raise ValueError("research artifact exceeds the size limit")
            digest.update(block)
            output.write(block)
    if size == 0 or digest.hexdigest() != expected:
        raise ValueError("research artifact SHA-256 mismatch")
    return target


def _extract_research_archive(archive_path: Path, destination: Path) -> None:
    with zipfile.ZipFile(archive_path) as archive:
        files: dict[str, zipfile.ZipInfo] = {}
        total = 0
        for item in archive.infolist():
            path = Path(item.filename)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError("research artifact contains an unsafe path")
            if stat.S_ISLNK((item.external_attr >> 16) & 0o170000):
                raise ValueError("research artifact must not contain symlinks")
            if item.is_dir():
                continue
            if item.filename in files:
                raise ValueError("research artifact contains duplicate files")
            files[item.filename] = item
            total += item.file_size
        wheels = [
            name for name in files
            if Path(name).parent == Path("dist") and name.endswith(".whl")
        ]
        if set(files) != {"release.json", *wheels} or len(wheels) != 1:
            raise ValueError("research artifact must contain release.json and one wheel")
        if total > RESEARCH_ARCHIVE_LIMIT:
            raise ValueError("research artifact expands beyond the size limit")
        for name, item in files.items():
            target = destination / name
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(item) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)


def _stage_research_release(
    config: dict[str, object], worktree: Path, sha: str, extracted: Path,
) -> Path:
    release = RESEARCH_RELEASE_ROOT / sha
    manifest = json.loads((extracted / "release.json").read_text(encoding="utf-8"))
    wheel_name = manifest.get("wheel_filename")
    if not isinstance(wheel_name, str) or Path(wheel_name).name != wheel_name:
        raise ValueError("research release wheel filename is invalid")
    relative = f"dist/{wheel_name}"
    verifier = [
        sys.executable, "scripts/build_research_release.py", "--repo", str(worktree),
        "verify", "--sha", sha, "--release", str(release),
    ]
    if release.exists():
        _run(verifier, cwd=worktree)
        return release
    _run([
        "sudo", "-n", "install", "-d", "-o", "ubuntu", "-g", "ubuntu",
        "-m", "0755", str(release), str(release / "dist"),
    ], cwd=worktree)
    try:
        for item in ("release.json", relative):
            _run([
                "sudo", "-n", "install", "-o", "ubuntu", "-g", "ubuntu",
                "-m", "0644", str(extracted / item), str(release / item),
            ], cwd=worktree)
        environment = dict(os.environ)
        environment["UV_PROJECT_ENVIRONMENT"] = str(release / "venv")
        environment["UV_LINK_MODE"] = "copy"
        synced = subprocess.run([
            str(config["uv_bin"]), "sync", "--frozen", "--no-dev",
            "--no-install-project",
        ], cwd=worktree, env=environment, check=False, text=True, capture_output=True)
        if synced.returncode != 0:
            detail = (synced.stderr or synced.stdout).strip().replace("\n", " ")
            raise ValueError(f"uv dependency sync failed: {detail[:400]}")
        _run([
            str(config["uv_bin"]), "pip", "install", "--python",
            str(release / "venv/bin/python"), "--no-deps", str(release / relative),
        ], cwd=worktree)
        _run(verifier, cwd=worktree)
        _run(["chmod", "-R", "go-w", str(release)], cwd=worktree)
        return release
    except (OSError, ValueError, subprocess.CalledProcessError):
        _run(["sudo", "-n", "rm", "-rf", "--", str(release)], cwd=worktree, check=False)
        raise


def _ensure_test_snapshot(
    worktree: Path, release: Path, sha: str, complete_through: str,
) -> str:
    try:
        date.fromisoformat(complete_through)
    except ValueError as exc:
        raise ValueError("snapshot complete-through must be an ISO date") from exc
    current = RESEARCH_SNAPSHOT_STORE / "current"
    environment = dict(os.environ)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    if current.is_symlink():
        result = _run([
            str(release / "venv/bin/qsys-warehouse-snapshot"),
            "show-current", "--store", str(RESEARCH_SNAPSHOT_STORE),
        ], cwd=worktree, env=environment)
        value = json.loads(result.stdout)
        snapshot_id = str(value["snapshot_id"])
        _run([
            str(release / "venv/bin/qsys-warehouse-snapshot"), "verify",
            "--snapshot", str(RESEARCH_SNAPSHOT_STORE / "snapshots" / snapshot_id),
        ], cwd=worktree, env=environment)
        return snapshot_id
    _run([
        "sudo", "-n", "install", "-d", "-o", "ubuntu", "-g", "ubuntu",
        "-m", "0755", str(RESEARCH_SNAPSHOT_STORE),
    ], cwd=worktree, env=environment)
    snapshot_id = f"test-{sha[:12]}"
    _run([
        str(release / "venv/bin/qsys-warehouse-snapshot"), "create",
        "--warehouse", "/data/qsys-test/warehouse-current",
        "--store", str(RESEARCH_SNAPSHOT_STORE),
        "--complete-through", complete_through, "--schema-version", "qsys-data-v1",
        "--snapshot-id", snapshot_id, "--publish-current",
    ], cwd=worktree)
    return snapshot_id


def _rollback_test_research(previous: str, repo: Path) -> bool:
    try:
        if SHA_PATTERN.fullmatch(previous):
            target = RESEARCH_RELEASE_ROOT / previous
            if not target.is_dir():
                return False
            temporary = RESEARCH_CURRENT.parent / f".rollback-{previous}"
            _run(["sudo", "-n", "ln", "-sfn", str(target), str(temporary)], cwd=repo)
            _run(["sudo", "-n", "mv", "-Tf", str(temporary), str(RESEARCH_CURRENT)], cwd=repo)
        elif previous == "uninstalled":
            _run(["sudo", "-n", "rm", "-f", "--", str(RESEARCH_CURRENT)], cwd=repo)
        else:
            return False
        return _current_research_sha() == previous
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False


def research_stage(args: argparse.Namespace, config: dict[str, object]) -> int:
    if not SHA_PATTERN.fullmatch(args.sha):
        raise ValueError("sha must be a full 40-character lowercase commit SHA")
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    repo = Path(str(config["test_repo"])).resolve(strict=True)
    node = status(config)
    if node["dirty"] or not node["healthy"] or not node["isolated"]:
        raise ValueError("test node is not healthy and isolated")
    _run(["git", "fetch", "--no-tags", "origin", "test"], cwd=repo)
    if _run(["git", "rev-parse", "origin/test"], cwd=repo).stdout.strip() != args.sha:
        raise ValueError("requested SHA is not the exact test branch head")
    tree = _run(["git", "rev-parse", f"{args.sha}^{{tree}}"], cwd=repo).stdout.strip()
    before = str(node["research_runner_test"])
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "source_tree": tree,
                          "before_research_runner_test": before}))
        return 0
    started = datetime.now(UTC).isoformat()
    checks: list[dict[str, str]] = []
    error = ""
    success = False
    rollback_ok = False
    with tempfile.TemporaryDirectory(prefix="qsys-research-stage-") as temporary:
        root = Path(temporary)
        try:
            archive = _receive_research_archive(args.artifact_sha256, root)
            extracted = root / "release"
            extracted.mkdir()
            _extract_research_archive(archive, extracted)
            worktree = root / "target"
            _run(["git", "worktree", "add", "--detach", str(worktree), args.sha], cwd=repo)
            try:
                release = _stage_research_release(config, worktree, args.sha, extracted)
                snapshot_id = _ensure_test_snapshot(
                    worktree, release, args.sha, args.snapshot_complete_through,
                )
                _run(["chmod", "-R", "go-w", str(release)], cwd=worktree)
                installed = _run(
                    ["/bin/sh", "scripts/install_test_research_runner_isolation.sh", args.sha],
                    cwd=worktree, check=False,
                )
                if installed.returncode != 0:
                    detail = (installed.stderr or installed.stdout).strip().replace("\n", " ")
                    raise ValueError(f"test Runner installer failed: {detail[:400]}")
            finally:
                _run(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo, check=False)
            if _run(["systemctl", "is-active", "qsys-research-runner-test.service"], cwd=repo, check=False).returncode == 0:
                raise ValueError("test Research Runner unexpectedly became active")
            enable_state = _run(
                ["systemctl", "is-enabled", "qsys-research-runner-test.service"],
                cwd=repo, check=False,
            ).stdout.strip()
            if enable_state in {"enabled", "enabled-runtime", "linked", "linked-runtime"}:
                raise ValueError("test Research Runner unexpectedly became enabled")
            if not _healthy(config, repo) or not _isolated(config, repo):
                raise ValueError("test web health or isolation changed during staging")
            checks = [
                {"name": "research-artifact", "status": "passed", "detail": f"sha256={args.artifact_sha256}"},
                {"name": "immutable-snapshot", "status": "passed", "detail": f"snapshot_id={snapshot_id}"},
                {"name": "runner-inactive", "status": "passed", "detail": "unit is neither active nor enabled"},
                {"name": "test-web-continuity", "status": "passed", "detail": "health and storage isolation preserved"},
            ]
            success = True
        except (OSError, ValueError, subprocess.CalledProcessError, json.JSONDecodeError, zipfile.BadZipFile) as exc:
            error = str(exc)[:500]
            rollback_ok = _rollback_test_research(before, repo)
            checks.append({"name": "research-stage", "status": "failed", "detail": error})
    after = status(config)
    fully_rolled_back = rollback_ok and after["research_runner_test"] == before
    try:
        fingerprints = _fingerprints(config, repo)
    except (OSError, ValueError, subprocess.CalledProcessError, json.JSONDecodeError):
        fingerprints = {}
    record = {
        "schema_version": 1, "run_id": args.run_id, "environment": "test",
        "status": "success" if success else ("rolled_back" if fully_rolled_back else "failure"), "actor": args.actor,
        "started_at": started, "completed_at": datetime.now(UTC).isoformat(),
        "repository": args.repository, "pr_number": args.pr_number,
        "source_sha": args.sha, "source_tree": tree,
        "components": ["research-runner-test"],
        "before": {"linux": str(node["sha"]), "research-runner-test": before},
        "after": {"linux": str(after["sha"]), "research-runner-test": str(after["research_runner_test"])},
        "config_fingerprints": fingerprints, "checks": checks,
        "rollback_targets": {"research-runner-test": before},
        "migration_summary": "test-only immutable snapshot and inactive Runner staging",
    }
    path = _write_record(config, args.run_id, record)
    print(json.dumps({"ok": success, "status": record["status"], "record": str(path), "error": error}))
    return 0 if success else 1


def research_drill(args: argparse.Namespace, config: dict[str, object]) -> int:
    if not SHA_PATTERN.fullmatch(args.sha):
        raise ValueError("sha must be a full 40-character lowercase commit SHA")
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    repo = Path(str(config["test_repo"])).resolve(strict=True)
    node = status(config)
    if node["dirty"] or not node["healthy"] or not node["isolated"]:
        raise ValueError("test node is not healthy and isolated")
    _run(["git", "fetch", "--no-tags", "origin", "test"], cwd=repo)
    if _run(["git", "rev-parse", "origin/test"], cwd=repo).stdout.strip() != args.sha:
        raise ValueError("requested SHA is not the exact test branch head")
    if _current_research_sha() != args.sha:
        raise ValueError("test Research Runner is not staged at the requested SHA")
    tree = _run(["git", "rev-parse", f"{args.sha}^{{tree}}"], cwd=repo).stdout.strip()
    if args.dry_run:
        print(json.dumps({"ok": True, "dry_run": True, "source_tree": tree}))
        return 0

    started = datetime.now(UTC).isoformat()
    live_before = _service_identity(repo, "qsys-live-core.service")
    test_before = _service_identity(repo, str(config["test_service"]))
    release = RESEARCH_RELEASE_ROOT / args.sha
    drill = release / "venv/bin/qsys-research-test-drill"
    if not drill.is_file() or drill.is_symlink():
        raise ValueError("staged release lacks a regular test drill entrypoint")
    job_prefix = f"drill-{args.sha[:7]}-{hashlib.sha256(args.run_id.encode()).hexdigest()[:12]}"
    completed = _run([
        "sudo", "-n", str(drill), "--sha", args.sha, "--release", str(release),
        "--snapshots", str(RESEARCH_SNAPSHOT_STORE),
        "--jobs", "/data/qsys-test/research-jobs", "--job-prefix", job_prefix,
        "--live-service", "qsys-live-core.service",
        "--test-service", str(config["test_service"]),
        "--health-url", str(config["test_health_url"]),
    ], cwd=repo, check=False)
    report: dict[str, Any] = {}
    error = ""
    if completed.returncode == 0:
        try:
            report = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            error = f"test drill returned invalid JSON: {exc}"
    else:
        detail = (completed.stderr or completed.stdout).strip().replace("\n", " ")
        error = f"test drill failed with exit {completed.returncode}: {detail[:500]}"
    live_after = _service_identity(
        repo, "qsys-live-core.service", require_active=False,
    )
    test_after = _service_identity(
        repo, str(config["test_service"]), require_active=False,
    )
    active = _run(
        ["systemctl", "is-active", "qsys-research-runner-test.service"],
        cwd=repo, check=False,
    ).returncode == 0
    enabled = _run(
        ["systemctl", "is-enabled", "qsys-research-runner-test.service"],
        cwd=repo, check=False,
    ).stdout.strip()
    success = (
        not error and report.get("ok") is True
        and live_after == live_before and test_after == test_before
        and not active and enabled not in {"enabled", "enabled-runtime", "linked", "linked-runtime"}
        and _healthy(config, repo) and _current_research_sha() == args.sha
    )
    if not success and not error:
        error = "post-drill identity, health, or Runner inactivity gate failed"
    report_bytes = json.dumps(
        report, ensure_ascii=False, indent=2, sort_keys=True,
    ).encode("utf-8") + b"\n"
    checks = [
        {"name": "research-drill", "status": "passed" if success else "failed",
         "detail": f"job_prefix={job_prefix}" if success else error},
        {"name": "live-core-continuity", "status": "passed" if live_after == live_before else "failed",
         "detail": "PID, start time and restart count preserved"},
        {"name": "test-web-continuity", "status": "passed" if test_after == test_before else "failed",
         "detail": "PID, start time and restart count preserved"},
        {"name": "runner-inactive", "status": "passed" if not active else "failed",
         "detail": f"active={active}, enable_state={enabled}"},
        {"name": "drill-evidence", "status": "passed" if report else "failed",
         "detail": f"sha256={hashlib.sha256(report_bytes).hexdigest()}"},
    ]
    try:
        fingerprints = _fingerprints(config, repo)
    except (OSError, ValueError, subprocess.CalledProcessError, json.JSONDecodeError):
        fingerprints = {}
    identity_before = {
        "linux": str(node["sha"]), "research-runner-test": args.sha,
        "live-core": json.dumps(live_before, sort_keys=True),
        "test-web": json.dumps(test_before, sort_keys=True),
    }
    identity_after = {
        "linux": str(status(config)["sha"]), "research-runner-test": _current_research_sha(),
        "live-core": json.dumps(live_after, sort_keys=True),
        "test-web": json.dumps(test_after, sort_keys=True),
    }
    record = {
        "schema_version": 1, "run_id": args.run_id, "environment": "test",
        "status": "success" if success else "failure", "actor": args.actor,
        "started_at": started, "completed_at": datetime.now(UTC).isoformat(),
        "repository": args.repository, "pr_number": args.pr_number,
        "source_sha": args.sha, "source_tree": tree,
        "components": ["research-runner-test-drill"],
        "before": identity_before, "after": identity_after,
        "config_fingerprints": fingerprints, "checks": checks,
        "rollback_targets": {"research-runner-test": args.sha},
        "migration_summary": "test-only negative-permission and bounded resource pressure drill",
    }
    record_path = _write_record(config, args.run_id, record)
    if report:
        evidence = record_path.parent / "drill.json"
        with evidence.open("xb") as stream:
            stream.write(report_bytes)
            stream.flush()
            os.fsync(stream.fileno())
    print(json.dumps({
        "ok": success, "status": record["status"], "record": str(record_path),
        "evidence": str(record_path.parent / "drill.json") if report else None,
        "error": error,
    }))
    return 0 if success else 1


def _raw_symlink_target(path: Path) -> str:
    if not path.is_symlink():
        return "uninstalled"
    try:
        return os.readlink(path)
    except OSError:
        return "broken"


def _restore_symlink(path: Path, target: str) -> bool:
    temporary = path.parent / f".{path.name}-restore-{os.getpid()}-{uuid.uuid4().hex}"
    try:
        if target == "uninstalled":
            path.unlink(missing_ok=True)
            return not path.exists() and not path.is_symlink()
        if target == "broken":
            return False
        temporary.symlink_to(target, target_is_directory=True)
        temporary.replace(path)
        return path.is_symlink() and os.readlink(path) == target
    except OSError:
        return False
    finally:
        temporary.unlink(missing_ok=True)


def _test_web_data_healthy(config: dict[str, object]) -> bool:
    if not _wait_healthy(config, Path(str(config["test_repo"]))):
        return False
    base = str(config["test_health_url"]).removesuffix("/healthz")
    for path in ("/api/app/services", "/api/app/board", "/api/app/alerts"):
        try:
            with urllib.request.urlopen(base + path, timeout=10) as response:
                if response.status != 200:
                    return False
        except OSError:
            return False
    return True


def web_data_refresh(args: argparse.Namespace, config: dict[str, object]) -> int:
    """Refresh test-only read models from an approved production allowlist."""
    if not SHA_PATTERN.fullmatch(args.sha):
        raise ValueError("sha must be a full 40-character lowercase commit SHA")
    if not RUN_ID_PATTERN.fullmatch(args.run_id):
        raise ValueError("run-id contains unsupported characters")
    if not ACTOR_PATTERN.fullmatch(args.actor):
        raise ValueError("actor contains unsupported characters")
    if not REPOSITORY_PATTERN.fullmatch(args.repository):
        raise ValueError("repository must be owner/name")
    complete_through = date.fromisoformat(args.complete_through).isoformat()
    repo = Path(str(config["test_repo"])).resolve(strict=True)
    node = status(config)
    if node["dirty"] or not node["healthy"] or not node["isolated"]:
        raise ValueError("test node is not healthy and isolated")
    _run(["git", "fetch", "--no-tags", "origin", "test"], cwd=repo)
    if _run(["git", "rev-parse", "origin/test"], cwd=repo).stdout.strip() != args.sha:
        raise ValueError("requested SHA is not the exact test branch head")
    if _head(repo) != args.sha:
        raise ValueError("test runtime is not deployed at the requested SHA")
    source_tree = _run(["git", "rev-parse", f"{args.sha}^{{tree}}"], cwd=repo).stdout.strip()
    production_sha = _head(PRODUCTION_REPO.resolve(strict=True))
    sources = (
        PRODUCTION_WAREHOUSE, PRODUCTION_WAREHOUSE_LOCK, PRODUCTION_SERVICE_RUNS,
        PRODUCTION_HEALTH_STATE, PRODUCTION_ALERTS, PRODUCTION_BOARD,
    )
    if not all(path.exists() for path in sources):
        missing = [str(path) for path in sources if not path.exists()]
        raise ValueError(f"approved snapshot source is missing: {missing}")
    before_warehouse_snapshot = _snapshot_pointer(RESEARCH_SNAPSHOT_STORE)
    before_ops_snapshot = _snapshot_pointer(WEB_OPS_SNAPSHOT_STORE)
    warehouse_link = Path("/data/qsys-test/warehouse-current")
    before_warehouse_link = _raw_symlink_target(warehouse_link)
    if args.dry_run:
        print(json.dumps({
            "ok": True, "dry_run": True, "source_tree": source_tree,
            "production_sha": production_sha,
            "before_warehouse_snapshot": before_warehouse_snapshot,
            "before_ops_snapshot": before_ops_snapshot,
            "complete_through": complete_through,
        }))
        return 0

    started = datetime.now(UTC).isoformat()
    snapshot_key = hashlib.sha256(args.run_id.encode()).hexdigest()[:16]
    warehouse_snapshot = f"web-{complete_through.replace('-', '')}-{snapshot_key}"
    ops_snapshot = f"web-{snapshot_key}"
    switched = False
    rollback_ok = False
    error = ""
    warehouse_manifest: dict[str, Any] = {}
    ops_manifest: dict[str, Any] = {}
    try:
        environment = dict(os.environ)
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        python = repo / ".venv/bin/python"
        with PRODUCTION_WAREHOUSE_LOCK.open("rb") as lock:
            deadline = time.monotonic() + 120
            while True:
                try:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("production warehouse write lock remained busy") from None
                    time.sleep(1)
            created = _run([
                str(python), "-m", "qsys.data.snapshot_cli", "create",
                "--warehouse", str(PRODUCTION_WAREHOUSE),
                "--store", str(RESEARCH_SNAPSHOT_STORE),
                "--complete-through", complete_through,
                "--schema-version", "qsys-data-v1",
                "--snapshot-id", warehouse_snapshot,
                "--source-revision", production_sha,
                "--publish-current",
            ], cwd=repo, env=environment)
            warehouse_manifest = json.loads(created.stdout)
        created = _run([
            str(python), "-m", "qsys.ops.test_web_snapshot_cli", "create",
            "--store", str(WEB_OPS_SNAPSHOT_STORE),
            "--service-runs", str(PRODUCTION_SERVICE_RUNS),
            "--health-state", str(PRODUCTION_HEALTH_STATE),
            "--board-root", str(PRODUCTION_BOARD),
            "--alert-root", f"production={PRODUCTION_ALERTS}",
            "--source-revision", production_sha,
            "--retained-days", "35", "--snapshot-id", ops_snapshot,
            "--publish-current",
        ], cwd=repo, env=environment)
        ops_manifest = json.loads(created.stdout)
        if not _activate_test_warehouse(warehouse_snapshot):
            raise ValueError("failed to activate the refreshed test warehouse")
        switched = True
        _run(["sudo", "-n", "systemctl", "restart", str(config["test_service"])], cwd=repo)
        if not _test_web_data_healthy(config):
            raise ValueError("test Web data APIs did not become healthy")
    except (OSError, ValueError, subprocess.CalledProcessError, json.JSONDecodeError) as exc:
        error = _failure_detail(exc)
        warehouse_restored = _activate_snapshot_pointer(
            RESEARCH_SNAPSHOT_STORE, before_warehouse_snapshot,
        )
        ops_restored = _activate_snapshot_pointer(WEB_OPS_SNAPSHOT_STORE, before_ops_snapshot)
        link_restored = _restore_symlink(warehouse_link, before_warehouse_link)
        service_restored = False
        try:
            _run(["sudo", "-n", "systemctl", "restart", str(config["test_service"])], cwd=repo)
            service_restored = _wait_healthy(config, repo)
        except subprocess.CalledProcessError:
            pass
        rollback_ok = warehouse_restored and ops_restored and link_restored and service_restored

    success = (
        not error and _snapshot_pointer(RESEARCH_SNAPSHOT_STORE) == warehouse_snapshot
        and _snapshot_pointer(WEB_OPS_SNAPSHOT_STORE) == ops_snapshot
        and _test_web_data_healthy(config)
    )
    state = "success" if success else ("rolled_back" if rollback_ok else "failure")
    checks = [
        {"name": "production-readonly-sources", "status": "passed" if warehouse_manifest else "failed",
         "detail": f"production_sha={production_sha}"},
        {"name": "warehouse-snapshot", "status": "passed" if warehouse_manifest else "failed",
         "detail": f"snapshot_id={warehouse_snapshot}; complete_through={complete_through}"},
        {"name": "ops-snapshot", "status": "passed" if ops_manifest else "failed",
         "detail": f"snapshot_id={ops_snapshot}; retained_days=35"},
        {"name": "test-web-data-health", "status": "passed" if success else "failed",
         "detail": error or "health, services, board and alerts APIs returned HTTP 200"},
    ]
    record = {
        "schema_version": 1, "run_id": args.run_id, "environment": "test",
        "status": state, "actor": args.actor, "started_at": started,
        "completed_at": datetime.now(UTC).isoformat(), "repository": args.repository,
        "pr_number": args.pr_number, "source_sha": args.sha, "source_tree": source_tree,
        "components": ["test-web-data"],
        "before": {"linux": args.sha, "warehouse-snapshot": before_warehouse_snapshot,
                   "ops-snapshot": before_ops_snapshot},
        "after": {"linux": _head(repo),
                  "warehouse-snapshot": _snapshot_pointer(RESEARCH_SNAPSHOT_STORE),
                  "ops-snapshot": _snapshot_pointer(WEB_OPS_SNAPSHOT_STORE)},
        "config_fingerprints": {}, "checks": checks,
        "rollback_targets": {"warehouse-snapshot": before_warehouse_snapshot,
                             "ops-snapshot": before_ops_snapshot},
        "migration_summary": "read-only production facts to isolated test Web snapshots",
    }
    record_path = _write_record(config, args.run_id, record)
    print(json.dumps({"ok": success, "status": state, "record": str(record_path),
                      "error": error, "switched": switched}))
    return 0 if success else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    status_parser = commands.add_parser("status")
    status_parser.add_argument("--environment", choices=("test",), required=True)
    deploy_parser = commands.add_parser("deploy")
    deploy_parser.add_argument("--environment", choices=("test",), required=True)
    deploy_parser.add_argument("--sha", required=True)
    deploy_parser.add_argument("--component", action="append", dest="components", required=True)
    deploy_parser.add_argument("--run-id", required=True)
    deploy_parser.add_argument("--artifact-sha256", required=True)
    deploy_parser.add_argument("--actor", required=True)
    deploy_parser.add_argument("--repository", required=True)
    deploy_parser.add_argument("--pr-number", type=int)
    attest_parser = commands.add_parser("attest")
    attest_parser.add_argument("--environment", choices=("test",), required=True)
    attest_parser.add_argument("--sha", required=True)
    attest_parser.add_argument("--run-id", required=True)
    attest_parser.add_argument("--actor", required=True)
    attest_parser.add_argument("--repository", required=True)
    attest_parser.add_argument("--pr-number", type=int)
    record_parser = commands.add_parser("record")
    record_parser.add_argument("--environment", choices=("test",), required=True)
    record_parser.add_argument("--run-id", required=True)
    research_parser = commands.add_parser("research-stage")
    research_parser.add_argument("--sha", required=True)
    research_parser.add_argument("--artifact-sha256", default="")
    research_parser.add_argument("--snapshot-complete-through", required=True)
    research_parser.add_argument("--run-id", required=True)
    research_parser.add_argument("--actor", required=True)
    research_parser.add_argument("--repository", required=True)
    research_parser.add_argument("--pr-number", type=int)
    research_parser.add_argument("--dry-run", action="store_true")
    drill_parser = commands.add_parser("research-drill")
    drill_parser.add_argument("--sha", required=True)
    drill_parser.add_argument("--run-id", required=True)
    drill_parser.add_argument("--actor", required=True)
    drill_parser.add_argument("--repository", required=True)
    drill_parser.add_argument("--pr-number", type=int)
    drill_parser.add_argument("--dry-run", action="store_true")
    refresh_parser = commands.add_parser("web-data-refresh")
    refresh_parser.add_argument("--sha", required=True)
    refresh_parser.add_argument("--complete-through", required=True)
    refresh_parser.add_argument("--run-id", required=True)
    refresh_parser.add_argument("--actor", required=True)
    refresh_parser.add_argument("--repository", required=True)
    refresh_parser.add_argument("--pr-number", type=int)
    refresh_parser.add_argument("--dry-run", action="store_true")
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
        if args.command == "attest":
            return attest(args, config)
        if args.command == "research-stage":
            return research_stage(args, config)
        if args.command == "research-drill":
            return research_drill(args, config)
        if args.command == "web-data-refresh":
            return web_data_refresh(args, config)
        return deploy(args, config)
    except (OSError, ValueError, json.JSONDecodeError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
