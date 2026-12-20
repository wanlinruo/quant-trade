#!/usr/bin/env python3
"""组件旧 release 清理：只保留 current 与最近一次成功生产 record 的回退目标（#126）。

维护者 2026-11-14 裁决保留策略。两步走，删除前必须由维护者确认精确清单：

    sudo python3 prune_component_releases.py plan  --out PLAN.json
    sudo python3 prune_component_releases.py apply --plan PLAN.json \\
        --plan-sha256 <plan 输出的哈希> --run-dir /data/qsys/var-deployments/<新目录>

plan 可重复传 --component 指定白名单组件，apply 只能沿用已确认清单的范围。
只依赖标准库，可在节点上直接运行。路径全部取自节点可信白名单
``/etc/qsys/component-releases.json``（与安装器一致），不硬编码组件布局。

安全约束：
- 没有成功生产 record 的组件整组跳过，不猜回退目标；
- current（解析后的真实路径）与回退目标永不进入清单；
- 有进程（exe/cwd/fd/maps）、systemd unit 或 /etc/qsys 配置、软链接引用的候选，整份清单拒绝；
- apply 时重新生成清单，必须与已确认清单逐项相同；current 指针与服务进程身份前后必须一致。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

WHITELIST = Path("/etc/qsys/component-releases.json")
RECORDS = Path("/data/qsys/var-deployments/github")
CONFIG_ROOTS = (Path("/etc/systemd/system"), Path("/etc/qsys"))
LINK_ROOTS = (Path("/opt/qsys"), Path("/opt/qsys-data"), Path("/etc/qsys"),
              Path("/home/ubuntu/qsys"), Path("/usr/local/bin"))
SHA = re.compile(r"[0-9a-f]{40}")


@dataclass(frozen=True)
class Spec:
    component: str
    release_root: Path
    current: Path


def load_specs(path: Path = WHITELIST) -> list[Spec]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema_version") != 1 \
            or not isinstance(raw.get("components"), dict):
        raise ValueError("组件白名单结构不符（需 schema_version=1 与 components）")
    items = raw["components"]
    specs = []
    for name, spec in sorted(items.items()):
        if not isinstance(spec, dict) or "release_root" not in spec or "current" not in spec:
            continue
        specs.append(Spec(name, Path(spec["release_root"]), Path(spec["current"])))
    return specs


def latest_rollbacks(records: Path = RECORDS) -> dict[str, str]:
    """每个组件最近一次 success 的生产 record 中登记的回退目标。"""
    best: dict[str, tuple[str, str]] = {}
    for path in records.glob("*/record.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if record.get("status") != "success" or record.get("environment") != "production":
            continue
        finished = str(record.get("completed_at") or "")
        for component in record.get("components") or []:
            target = (record.get("rollback_targets") or {}).get(component)
            if target is None:
                continue
            if component not in best or finished > best[component][0]:
                best[component] = (finished, str(target))
    return {component: target for component, (_, target) in best.items()}


def plan(specs: list[Spec], rollbacks: dict[str, str]) -> dict:
    candidates, kept, skipped = [], [], []
    for spec in specs:
        if not spec.release_root.is_dir():
            continue
        if spec.component not in rollbacks:
            skipped.append({"component": spec.component, "reason": "没有成功的生产 record"})
            continue
        current = spec.current.resolve() if spec.current.exists() else None
        rollback = rollbacks[spec.component]
        for release in sorted(spec.release_root.iterdir()):
            if not SHA.fullmatch(release.name) or release.is_symlink() or not release.is_dir():
                continue
            real = release.resolve()
            if real == current:
                kept.append({"component": spec.component, "release": release.name, "role": "current"})
            elif release.name == rollback:
                kept.append({"component": spec.component, "release": release.name, "role": "rollback"})
            else:
                candidates.append({"component": spec.component, "release": release.name,
                                   "path": str(real)})
    return {"candidates": candidates, "kept": kept, "skipped": skipped}


def scoped_plan(specs: list[Spec], rollbacks: dict[str, str], components: list[str]) -> dict:
    """只收窄候选，不收窄引用扫描或服务身份核验。"""
    if not isinstance(components, list) or not components or not all(
        isinstance(name, str) and name for name in components
    ) or len(set(components)) != len(components):
        raise ValueError("组件选择为空、重复或格式错误")
    selected = [spec for spec in specs if spec.component in components]
    if sorted(s.component for s in selected) != sorted(components):
        raise ValueError("组件不在白名单或不唯一")
    for spec in selected:
        root = spec.release_root
        if not root.is_absolute() or root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError("组件 release 根目录不可信")
        if any(other != spec and (root.is_relative_to(other.release_root.resolve())
                                  or other.release_root.resolve().is_relative_to(root)) for other in specs):
            raise ValueError("组件 release 根目录重叠")
        rollback = rollbacks.get(spec.component, "")
        if not SHA.fullmatch(rollback) or not spec.current.is_symlink():
            raise ValueError("缺少有效的当前版本或回退目标")
        current = spec.current.resolve(strict=True)
        if current.parent != root or not SHA.fullmatch(current.name) or not current.is_dir():
            raise ValueError("当前版本不在组件 release 根目录内")
        if (root / rollback).is_symlink() or not (root / rollback).is_dir():
            raise ValueError("回退目录缺失或异常")
    result = plan(selected, rollbacks)
    for item in result["candidates"]:
        path = Path(item["path"])
        if path.name != item["release"] or path.parent != next(
            s.release_root for s in selected if s.component == item["component"]
        ):
            raise ValueError("候选路径不在受管目录")
        st = path.stat()
        item["identity"] = [st.st_dev, st.st_ino, st.st_ctime_ns]
    result["components"] = sorted(components)
    result["bindings"] = [
        {"component": s.component, "root": str(s.release_root),
         "current": str(s.current.resolve(strict=True)), "rollback": rollbacks[s.component]}
        for s in selected
    ]
    return result


def _inside(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root + "/") for root in roots)


def _raise_walk_error(error: OSError) -> None:
    raise error


def references(paths: list[str], proc: Path = Path("/proc"),
               config_roots: tuple[Path, ...] = CONFIG_ROOTS,
               link_roots: tuple[Path, ...] = LINK_ROOTS) -> dict[str, list]:
    found: dict[str, list] = {"process": [], "config": [], "symlink": []}
    if not paths:
        return found
    if not proc.is_dir() and proc == Path("/proc"):
        raise OSError("无法枚举进程")
    for pid in (p for p in proc.iterdir() if p.name.isdigit()) if proc.is_dir() else ():
        seen: list[str] = []
        for link in ("exe", "cwd", "root"):
            try:
                seen.append(os.readlink(pid / link))
            except (FileNotFoundError, ProcessLookupError):
                # 内核线程没有 exe，进程也可能刚好退出。
                continue
        try:
            for fd in (pid / "fd").iterdir():
                try:
                    seen.append(os.readlink(fd))
                except FileNotFoundError:
                    continue  # 单个 fd 已关闭，其余 fd 仍需扫描。
            for line in (pid / "maps").read_text(errors="surrogateescape").splitlines():
                fields = line.split(maxsplit=5)
                if len(fields) == 6 and fields[5].startswith("/"):
                    seen.append(fields[5])
        except (FileNotFoundError, ProcessLookupError):
            if pid.exists():
                raise
        if any(_inside(item, paths) for item in seen):
            found["process"].append(pid.name)
    names = {Path(p).name for p in paths}
    for root in config_roots:
        for directory, _, files in os.walk(root, onerror=_raise_walk_error):
            for name in files:
                file = Path(directory) / name
                if stat.S_ISREG(file.lstat().st_mode):
                    text = file.read_text(encoding="utf-8", errors="ignore")
                    if any(sha in text for sha in names):
                        found["config"].append(str(file))
    for root in link_roots:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_raise_walk_error):
            if _inside(dirpath, paths):
                dirnames[:] = []
                continue
            for name in dirnames + filenames:
                full = os.path.join(dirpath, name)
                if stat.S_ISLNK(os.lstat(full).st_mode) and _inside(os.path.realpath(full), paths):
                    found["symlink"].append(full)
    return found


def inode_estimate(paths: list[str]) -> dict[str, int]:
    inodes: dict[tuple[int, int], list[int]] = {}
    for root in paths:
        for dirpath, _, filenames in os.walk(root, onerror=_raise_walk_error):
            for name in filenames:
                st = os.lstat(os.path.join(dirpath, name))
                entry = inodes.setdefault((st.st_dev, st.st_ino), [st.st_blocks * 512, st.st_nlink, 0])
                entry[2] += 1
    union = sum(v[0] for v in inodes.values())
    external = sum(v[0] for v in inodes.values() if v[1] > v[2])
    return {"inodes": len(inodes), "union_bytes": union, "external_linked_bytes": external,
            "estimated_free_bytes": union - external}


def identity(specs: list[Spec]) -> list[str]:
    lines = [f"{s.component} {s.current.resolve() if s.current.exists() else '-'}" for s in specs]
    units = subprocess.run(
        ["systemctl", "list-units", "qsys-*", "--type=service", "--state=active",
         "--no-legend", "--plain"], capture_output=True, text=True, check=True,
    ).stdout.split()
    for unit in sorted(u for u in units if u.endswith(".service")):
        props = subprocess.run(
            ["systemctl", "show", unit, "-p", "MainPID", "-p",
             "ExecMainStartTimestampMonotonic", "-p", "NRestarts", "--value"],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        if len(props) != 3 or not all(value.isdecimal() for value in props):
            raise ValueError("服务身份信息不完整")
        lines.append(f"{unit} {' '.join(props)}")
    return lines


def _plan_bytes(content: dict) -> bytes:
    return json.dumps(content, ensure_ascii=False, sort_keys=True, indent=1).encode("utf-8")


def cmd_plan(args, specs=None, rollbacks=None) -> int:
    specs = specs if specs is not None else load_specs(args.whitelist)
    targets = rollbacks if rollbacks is not None else latest_rollbacks(args.records)
    components = getattr(args, "component", None)
    result = plan(specs, targets) if components is None else scoped_plan(specs, targets, components)
    paths = [c["path"] for c in result["candidates"]]
    result["references"] = references(paths)
    result["estimate"] = inode_estimate(paths)
    result["generated_at"] = datetime.now().astimezone().isoformat()
    data = _plan_bytes(result)
    Path(args.out).write_bytes(data)
    for item in result["candidates"]:
        print(f"CANDIDATE {item['component']} {item['release'][:12]}")
    for item in result["skipped"]:
        print(f"SKIPPED {item['component']}: {item['reason']}")
    refs = sum(len(v) for v in result["references"].values())
    gib = result["estimate"]["estimated_free_bytes"] / 2**30
    print(f"candidates={len(paths)} references={refs} estimated_free={gib:.2f}GiB")
    print(f"plan_sha256={hashlib.sha256(data).hexdigest()}")
    return 1 if refs else 0


def cmd_apply(args, specs=None, rollbacks=None) -> int:
    data = Path(args.plan).read_bytes()
    if hashlib.sha256(data).hexdigest() != args.plan_sha256:
        print("计划文件哈希与确认值不符，拒绝执行", file=sys.stderr)
        return 2
    confirmed = json.loads(data)
    run = Path(args.run_dir)
    if run.exists():
        print(f"运行目录已存在：{run}", file=sys.stderr)
        return 2
    specs = specs if specs is not None else load_specs(args.whitelist)
    targets = rollbacks if rollbacks is not None else latest_rollbacks(args.records)
    if "components" in confirmed:
        fresh = scoped_plan(specs, targets, confirmed["components"])
        if confirmed.get("references") != {"process": [], "config": [], "symlink": []}:
            print("原计划引用检查未通过，拒绝执行", file=sys.stderr)
            return 2
    else:
        fresh = plan(specs, targets)
    if any(confirmed.get(key) != value for key, value in fresh.items()):
        print("当前状态与已确认清单不一致（发布或指针已变化），拒绝执行", file=sys.stderr)
        return 2
    paths = [c["path"] for c in fresh["candidates"]]
    refs = references(paths)
    if any(refs.values()):
        print(f"候选仍被引用，拒绝执行：{refs}", file=sys.stderr)
        return 2
    run.mkdir(parents=True)
    (run / "plan.json").write_bytes(data)
    (run / "refs-check.json").write_text(json.dumps(refs))
    before = identity(specs)
    (run / "identity-before.txt").write_text("\n".join(before) + "\n")
    disk_before = {p: shutil.disk_usage(p).free for p in paths}
    with (run / "manifest-inodes.tsv").open("w", encoding="utf-8") as manifest:
        for root in paths:
            for dirpath, _, filenames in os.walk(root, onerror=_raise_walk_error):
                for name in filenames:
                    full = os.path.join(dirpath, name)
                    st = os.lstat(full)
                    manifest.write(f"{st.st_ino}\t{st.st_nlink}\t{st.st_size}\t{full}\n")
    if "components" in confirmed:
        latest = scoped_plan(load_specs(args.whitelist) if args.whitelist else specs,
                             latest_rollbacks(args.records) if args.records else targets,
                             confirmed["components"])
        if latest != fresh or any(references(paths).values()) or before != identity(specs):
            print("删除前状态或引用变化，拒绝执行", file=sys.stderr)
            return 2
    for root in paths:
        shutil.rmtree(root)
        print(f"deleted {root}")
    after = identity(specs)
    (run / "identity-after.txt").write_text("\n".join(after) + "\n")
    freed = {p: shutil.disk_usage(Path(p).parent).free - disk_before[p] for p in paths}
    (run / "result.json").write_text(json.dumps({"deleted": paths, "free_delta_by_path": freed,
                                                 "identity_unchanged": before == after}))
    if before != after:
        print("IDENTITY CHANGED：删除前后 current 指针或服务进程不同，请立即核查", file=sys.stderr)
        return 3
    print("identity unchanged")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--whitelist", type=Path, default=WHITELIST)
    parser.add_argument("--records", type=Path, default=RECORDS)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan", help="只读生成清单")
    p.add_argument("--out", required=True)
    p.add_argument("--component", action="append", help="仅选择指定组件，可重复")
    a = sub.add_parser("apply", help="按已确认清单删除")
    a.add_argument("--plan", required=True)
    a.add_argument("--plan-sha256", required=True)
    a.add_argument("--run-dir", required=True)
    args = parser.parse_args(argv)
    try:
        return cmd_plan(args) if args.command == "plan" else cmd_apply(args)
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        print(f"清理中止，核对清单与实际状态后再处理：{exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
