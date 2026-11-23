"""Linux 节点安全核验结论（#697，设计文档 §8.15 / §13.3）。

由 root 定时任务每小时运行一次：``sshd -T`` 与认证日志只有 root 能读。输出只有结论、
不一致项名称与计数，不含 key、指纹、地址、用户名或配置原文；运维快照（非特权）只读这份结果。

- sshd 生效配置：与受管期望逐项比对（#122 加固项）；密码与公钥登录按维护者要求保持不变，不在此判定。
- 受管部署 key：``authorized_keys`` 中带受管强制命令的条目都必须带 ``restrict``；个人 key 不检查、不展示。
- 近 24 小时：失败登录次数、认证前被断开的连接次数（只计数）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

# 受管期望（#122，2026-11-15 加固）。改期望须走代码评审。
SSHD_EXPECTED = {
    "permitrootlogin": "no",
    "maxauthtries": "3",
    "x11forwarding": "no",
    "pubkeyauthentication": "yes",
}
MANAGED_COMMAND = re.compile(r'command="/usr/local/libexec/qsys-[^"]*"')
FAILED_LOGIN = re.compile(r"Failed (password|publickey|keyboard-interactive)|Invalid user")
PREAUTH_DROP = re.compile(r"\[preauth\]")


def _run(argv: list[str]) -> str:
    return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=True).stdout


def sshd_check(read: Callable[[], str]) -> dict:
    row = {"id": "sshd", "label": "sshd 生效配置与受管期望", "state": "unknown", "mismatches": [],
           "failed_logins_24h": None, "rejected_unauthenticated_24h": None}
    try:
        effective = {}
        for line in read().splitlines():
            key, _, value = line.strip().partition(" ")
            effective[key.lower()] = value.strip().lower()
    except (OSError, subprocess.SubprocessError) as exc:
        row["mismatches"] = [f"读取失败：{type(exc).__name__}"]
        return row
    row["mismatches"] = [f"{k} 为 {effective.get(k, '缺失')}（期望 {v}）"
                         for k, v in SSHD_EXPECTED.items() if effective.get(k) != v]
    row["state"] = "warning" if row["mismatches"] else "ok"
    return row


def deploy_key_check(path: Path) -> dict:
    row = {"id": "deploy-keys", "label": "受管部署 key 限制", "state": "unknown", "mismatches": [],
           "failed_logins_24h": None, "rejected_unauthenticated_24h": None}
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")]
    except OSError as exc:
        row["mismatches"] = [f"读取失败：{type(exc).__name__}"]
        return row
    managed = [(i, ln) for i, ln in enumerate(lines, 1) if MANAGED_COMMAND.search(ln)]
    if not managed:
        row["state"], row["mismatches"] = "warning", ["没有找到带受管强制命令的部署 key"]
        return row
    for index, line in managed:
        options = line.split(" ssh-", 1)[0]
        if "restrict" not in options.split(","):
            row["mismatches"].append(f"第 {index} 条受管部署 key 未带 restrict")
    row["state"] = "warning" if row["mismatches"] else "ok"
    return row


def auth_counts(read: Callable[[], str]) -> dict:
    row = {"id": "auth-24h", "label": "近 24 小时 SSH 认证", "state": "unknown", "mismatches": [],
           "failed_logins_24h": None, "rejected_unauthenticated_24h": None}
    try:
        text = read()
    except (OSError, subprocess.SubprocessError) as exc:
        row["mismatches"] = [f"读取失败：{type(exc).__name__}"]
        return row
    lines = text.splitlines()
    row["failed_logins_24h"] = sum(1 for ln in lines if FAILED_LOGIN.search(ln))
    row["rejected_unauthenticated_24h"] = sum(1 for ln in lines if PREAUTH_DROP.search(ln)
                                              and not FAILED_LOGIN.search(ln))
    row["state"] = "ok"   # 只给计数：公网扫描常态存在，计数本身不判失败
    return row


def build(*, sshd: Callable[[], str], journal: Callable[[], str], authorized_keys: Path,
          now: datetime | None = None) -> dict:
    return {"schema_version": 1, "captured_at": (now or datetime.now(timezone.utc)).isoformat(),
            "checks": [sshd_check(sshd), deploy_key_check(authorized_keys), auth_counts(journal)]}


def write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.",
                                     delete=False) as out:
        json.dump(payload, out, ensure_ascii=False)
        temp = Path(out.name)
    os.chmod(temp, 0o640)
    os.chown(temp, -1, path.parent.stat().st_gid)   # 目录属组 qsys-observers：快照账号只读
    os.replace(temp, path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Linux 节点安全核验结论（#697）")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--authorized-keys", type=Path, default=Path("/home/ubuntu/.ssh/authorized_keys"))
    parser.add_argument("--ssh-unit", default="ssh.service")
    args = parser.parse_args(argv)
    payload = build(
        sshd=lambda: _run(["sshd", "-T"]),
        journal=lambda: _run(["journalctl", "-u", args.ssh_unit, "--since", "-24h", "--no-pager", "-q", "-o", "cat"]),
        authorized_keys=args.authorized_keys)
    write(args.output / "security.json", payload)
    return 0


if __name__ == "__main__":
    sys.exit(main())
