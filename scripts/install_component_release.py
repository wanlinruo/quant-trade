#!/usr/bin/env python3
"""Atomically activate one immutable component release from the trusted whitelist."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path

if __package__:
    from scripts.build_component_release import verify
    from scripts.component_release_config import (
        load_component_releases, load_component_releases_file,
    )
else:
    from build_component_release import verify
    from component_release_config import (
        load_component_releases, load_component_releases_file,
    )

SWITCH_PROTOCOL = "component-pair-v1"
SHA = re.compile(r"^[0-9a-f]{40}$")


def _run(command: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=check, text=True, capture_output=True)


def _sudo(*command: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return _run(["sudo", "-n", *command], check=check)


def _writable_by_group_or_other(root: Path) -> Path | None:
    for path in (root, *root.rglob("*")):
        if path.is_symlink():
            continue
        if path.stat().st_mode & 0o022:
            return path
    return None


def _identity(path: Path) -> tuple | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        content = path.readlink()
    elif stat.S_ISREG(info.st_mode):
        content = path.read_bytes()
    else:
        raise ValueError(f"unexpected component object: {path}")
    acl = None
    if hasattr(os, "listxattr") and "system.posix_acl_access" in os.listxattr(path, follow_symlinks=False):
        acl = os.getxattr(path, "system.posix_acl_access", follow_symlinks=False)
    return (info.st_dev, info.st_ino, info.st_mode, info.st_uid, info.st_gid, info.st_mtime_ns, content, acl)


def _standalone_idle(unit: str) -> None:
    triggers = _run(["systemctl", "show", unit, "--all", "--property=TriggeredBy"])
    if triggers.returncode or not triggers.stdout.startswith("TriggeredBy="):
        raise ValueError("component triggers unknown")
    for name in (unit, *triggers.stdout.partition("=")[2].split()):
        state = _run(["systemctl", "is-active", name], check=False)
        jobs = _run(["systemctl", "list-jobs", "--no-legend", "--no-pager", name])
        allowed = {"inactive", "failed"} if name == unit else {"inactive"}
        if state.returncode != 3 or state.stdout.strip() not in allowed or jobs.returncode or jobs.stdout.strip():
            raise ValueError(f"component or trigger is not idle: {name}")


def _standalone_switch(spec: dict, release: Path, current: Path, dropin: Path) -> None:
    """Preserve both original inodes. Never overwrite a destination during recovery."""
    prefix = f".component-{uuid.uuid4().hex}"
    old_link, old_file = (path.with_name(prefix + ".original") for path in (current, dropin))
    link, config = (path.with_name(prefix + ".pending") for path in (current, dropin))
    expected = {path: _identity(path) for path in (current, dropin, old_link, old_file, link, config)}
    if any(expected[path] for path in (old_link, old_file, link, config)):
        raise ValueError("component temporary path already exists")
    history = []

    def check() -> None:
        _standalone_idle(spec["unit"])
        if any(_identity(path) != identity for path, identity in expected.items()):
            raise ValueError("unrecognized state during pointer recovery or activation")

    def move(source: Path, target: Path, *, undo: bool = False) -> None:
        check()
        if not expected[source] or expected[target]:
            raise ValueError("invalid component move")
        after = {**expected, source: None, target: expected[source]}
        try:
            _sudo("mv", "-Tn", "--", str(source), str(target))
        finally:
            if _identity(target) == after[target] and _identity(source) is None:
                expected.update(after)
                if not undo:
                    history.append((source, target))
        check()
        if expected != after:
            raise ValueError("incomplete component move")

    payload = ("\n".join(spec["dropin_lines"]) + "\n").encode()
    with tempfile.NamedTemporaryFile() as stream:
        stream.write(payload)
        stream.flush()
        _sudo("install", "-o", "root", "-g", "root", "-m", "0644", stream.name, str(config))
    _sudo("ln", "-sT", "--", str(release), str(link))
    expected[config], expected[link] = _identity(config), _identity(link)
    if config.read_bytes() != payload or link.readlink() != release:
        raise ValueError("invalid staged component pair")
    try:
        if expected[current]:
            move(current, old_link)
            move(dropin, old_file)
        move(link, current)
        move(config, dropin)
        _sudo("systemctl", "daemon-reload")
        check()
    except (OSError, ValueError, subprocess.CalledProcessError):
        if spec["unit"] == "qsys-reboot-drill.service":
            _require_idle_reboot_drill(spec["unit"])
        for source, target in reversed(history):
            move(target, source, undo=True)
        _sudo("systemctl", "daemon-reload")
        check()
        raise


# Only the separately fenced premarket installer uses this legacy inner step.
def _install_file(source: Path, target: Path, mode: str = "0644") -> None:
    temporary = target.parent / f".{target.name}.new-{uuid.uuid4().hex}"
    try:
        _sudo(
            "install", "-o", "root", "-g", "root", "-m", mode,
            str(source), str(temporary),
        )
        _sudo("mv", "-Tf", str(temporary), str(target))
    finally:
        _sudo("rm", "-f", "--", str(temporary))


def _switch_current(current: Path, target: Path, label: str) -> None:
    temporary = current.parent / f".{current.name}.{label}-{uuid.uuid4().hex}"
    try:
        _sudo("ln", "-sfn", str(target), str(temporary))
        _sudo("mv", "-Tf", str(temporary), str(current))
    finally:
        _sudo("rm", "-f", "--", str(temporary))


def _restore(
    current: Path, previous: str | None, dropin: Path,
    previous_dropin: bytes | None,
) -> None:
    if previous is None:
        _sudo("rm", "-f", "--", str(current))
    else:
        _switch_current(current, Path(previous), "rollback")
    if previous_dropin is None:
        _sudo("rm", "-f", "--", str(dropin))
    else:
        with tempfile.NamedTemporaryFile() as stream:
            stream.write(previous_dropin)
            stream.flush()
            _install_file(Path(stream.name), dropin)
    _sudo("systemctl", "daemon-reload")


def _require_idle_reboot_drill(service: str) -> None:
    for unit in (service, "qsys-reboot-drill.timer"):
        state = _run(["systemctl", "show", unit, "--property=ActiveState", "--value"])
        if state.stdout.strip() not in {"inactive", "failed"}:
            raise ValueError(f"refusing to switch reboot-drill while running or unknown: {unit}")


def _require_no_later_component_override(spec: dict) -> None:
    owned = Path(str(spec["dropin"]))
    protected = {"ExecStart", "ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost", "ExecCondition", "ExecReload",
                 "User", "Group", "SupplementaryGroups", "WorkingDirectory", "ReadWritePaths",
                 "UMask", "RootDirectory", "RootImage"}
    protected.update(line.split("=", 1)[0] for line in spec["dropin_lines"] if "=" in line)
    for path in owned.parent.glob("*.conf"):
        if path.name <= owned.name:
            continue
        section = ""
        for raw in path.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if line.startswith(("#", ";")):
                continue
            if line.startswith("[") and line.endswith("]"):
                section = line
            elif section == "[Service]" and "=" in line:
                if line.split("=", 1)[0].strip() in protected:
                    raise ValueError("later platform drop-in overrides component runtime; "
                                     "migrate conflicting drop-in before activation")


def _check_paths(spec: dict, release: Path, current: Path, dropin: Path, *, trusted: bool) -> None:
    for directory in (release, current.parent, dropin.parent):
        for path in (*reversed(directory.parents), directory):
            try:
                info = path.lstat()
            except FileNotFoundError:
                break
            if (not stat.S_ISDIR(info.st_mode) or (trusted and path != release
                    and (info.st_uid != 0 or info.st_mode & 0o022))):
                raise ValueError(f"unsafe component directory: {path}")
    if not os.path.lexists(current) and not os.path.lexists(dropin):
        return
    if not current.is_symlink() or not os.path.lexists(dropin):
        raise ValueError("incomplete current/drop-in pair")
    previous = current.readlink()
    if (previous.parent != Path(spec["release_root"]) or not SHA.fullmatch(previous.name)
            or not stat.S_ISDIR(previous.lstat().st_mode)):
        raise ValueError("invalid previous release")
    if trusted and (current.lstat().st_uid or previous.lstat().st_uid or previous.lstat().st_mode & 0o022):
        raise ValueError("untrusted previous release")
    info = dropin.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_size or info.st_nlink != 1
            or info.st_mode & 0o7022 or (trusted and (info.st_uid or info.st_gid))):
        raise ValueError("unsafe component drop-in")


def activate(
    repo: Path, sha: str, component: str, *, trusted_spec: Path | None = None, prepare_only: bool = False,
) -> Path:
    repo = repo.resolve(strict=True)
    if not SHA.fullmatch(sha):
        raise ValueError("code SHA must contain exactly 40 lowercase hexadecimal characters")
    components = load_component_releases(repo)
    if component not in components:
        raise ValueError(f"unsupported component: {component}")
    spec = components[component]
    if trusted_spec is not None:
        trusted = load_component_releases_file(trusted_spec)
        if trusted.get(component) != spec:
            raise ValueError("target component specification differs from installed whitelist")
    release_root = Path(str(spec["release_root"])) / sha
    current = Path(str(spec["current"]))
    executable = release_root / str(spec["executable"])
    dropin = Path(str(spec["dropin"]))
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f"versioned component release is incomplete: {release_root}")
    seed = spec["seed"]
    if (component == "catalog-verify" and seed and current.is_symlink()
            and not Path(seed["target"]).is_file()):
        raise ValueError("refusing to recreate missing frozen baseline during catalog upgrade")
    _check_paths(spec, release_root, current, dropin, trusted=trusted_spec is not None)
    if not (release_root / "release.json").is_file():
        raise ValueError(f"versioned component release is incomplete: {release_root}")
    verify(repo, sha, component, release_root)
    writable = _writable_by_group_or_other(release_root)
    if writable is not None:
        raise ValueError(f"component release must not be writable by group or other: {writable}")
    active = _run(
        ["systemctl", "is-active", str(spec["unit"])], check=False,
    )
    if active.returncode == 0:
        raise ValueError(f"refusing to switch component while its unit is active: {spec['unit']}")

    if active.returncode != 3 or (active.stdout or "").strip() not in {"inactive", "failed"}:
        raise ValueError("component unit running or unknown")
    if component == "reboot-drill":
        _require_idle_reboot_drill(str(spec["unit"]))

    if not prepare_only and component != "premarket-limits":
        _standalone_idle(spec["unit"])
    _require_no_later_component_override(spec)
    _sudo("chown", "-R", "root:root", str(release_root))
    for path in {release_root.parent, current.parent, dropin.parent}:
        _sudo("install", "-d", "-o", "root", "-g", "root", "-m", "0755", str(path))
    for directory in spec["state_directories"]:
        _sudo(
            "install", "-d", "-o", str(directory["owner"]),
            "-g", str(directory["group"]), "-m", str(directory["mode"]),
            str(directory["path"]),
        )
    if seed is not None and not Path(str(seed["target"])).is_file():
        if component == "catalog-verify" and current.is_symlink():
            raise ValueError("refusing to recreate missing frozen baseline during catalog upgrade")
        source = Path(
            os.environ.get(str(seed["source_environment"]), str(repo / str(seed["source"])))
        )
        if not source.is_file():
            raise ValueError(f"refusing to initialize component state without seed: {source}")
        _sudo(
            "install", "-o", str(seed["owner"]), "-g", str(seed["group"]),
            "-m", str(seed["mode"]), str(source), str(seed["target"]),
        )

    _check_paths(spec, release_root, current, dropin, trusted=trusted_spec is not None)
    if prepare_only:
        return release_root

    if component != "premarket-limits":
        _standalone_switch(spec, release_root, current, dropin)
        return release_root

    previous = os.readlink(current) if current.is_symlink() else None
    previous_dropin = dropin.read_bytes() if dropin.is_file() else None
    activated = False
    try:
        _switch_current(current, release_root, sha)
        activated = True
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as stream:
            stream.write("\n".join(str(line) for line in spec["dropin_lines"]) + "\n")
            stream.flush()
            _install_file(Path(stream.name), dropin)
        _sudo("systemctl", "daemon-reload")
        if current.resolve(strict=True) != release_root.resolve(strict=True):
            raise ValueError("component current pointer does not match the target release")
    except (OSError, ValueError, subprocess.CalledProcessError):
        if activated:
            _restore(current, previous, dropin, previous_dropin)
        raise
    return release_root


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--sha", required=True)
    parser.add_argument("--component", required=True)
    parser.add_argument(
        "--trusted-spec", type=Path,
        default=Path("/etc/qsys/component-releases.json"),
    )
    parser.add_argument("--prepare-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        # Managed preparation and the fenced premarket installer run under
        # the gateway lock. A standalone activation must acquire it itself.
        lock = None
        try:
            if not args.prepare_only and args.component != "premarket-limits":
                import fcntl
                lock = os.open("/etc/systemd/system", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            release = activate(
                args.repo, args.sha, args.component, trusted_spec=args.trusted_spec,
                prepare_only=args.prepare_only,
            )
        finally:
            if lock is not None:
                os.close(lock)
        action = "prepared" if args.prepare_only else "activated"
        print(f"{action} isolated {args.component} release: {release.name}")
        return 0
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=os.sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
