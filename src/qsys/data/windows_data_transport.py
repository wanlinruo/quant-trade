"""Versioned SSH data protocol; remote credentials cannot execute arbitrary commands."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

import structlog

PROTOCOL = 1
MAX_FILE = 256 * 1024 * 1024
NAME = re.compile(r"(?:[A-Za-z0-9_.-]{1,100}\.(?:parquet|json)|(?:done|failed)\.csv)")
# 认证前失败的有限重试间隔（秒）。Windows sshd 被公网扫描占满时约三分之一的新连接在认证前被丢（#723），
# 4 次重试把单次操作失败概率从约 4% 降到约 0.4%；仍受调用方的总超时约束。
PREAUTH_DELAYS = (2, 5, 10, 15)
_KEX_FIRST_LINES = (
    'kex_exchange_identification: read: Connection reset by peer',
    'kex_exchange_identification: Connection closed by remote host',
)
log = structlog.get_logger('windows_data_transport')


def preauthentication_reset(returncode: int, output: bytes | str, *, error: str = '') -> bool:
    """Only the observed SSH key-exchange failure, before authentication/exec.

    Any business output, timeout, authentication or session error forbids replay.
    """
    if returncode != 255 or error:
        return False
    text = output.decode('utf-8', errors='replace') if isinstance(output, bytes) else output
    lines = text.strip().splitlines()
    return bool(lines and lines[0] in _KEX_FIRST_LINES
                and all(re.fullmatch(r'Connection (reset|closed) by [A-Za-z0-9.:_-]+ port [0-9]+', line)
                        for line in lines[1:]))


def silent_rpc_drop(returncode: int, stdout: bytes, stderr: bytes) -> bool:
    """仅供显式允许的管理和读取操作使用。静默 255 无法证明下载器尚未执行。"""
    return returncode == 255 and not stdout and not (stderr or b'').strip()


def _snapshot_failure(exc: subprocess.CalledProcessError) -> str:
    """远端输出不可信，只向运行记录传递固定分类和进程退出码。"""
    stderr = exc.stderr or b""
    reason = "未知远端异常"
    if exc.returncode == 255:
        reason = "SSH 执行状态未知"
    elif exc.returncode == 1 and stderr.startswith(b"data gateway refused: "):
        reason = "数据网关拒绝请求"
    elif b"Traceback (most recent call last):" in stderr:
        last = stderr.rstrip().rsplit(b"\n", 1)[-1]
        for name in ("PermissionError", "FileNotFoundError", "OSError", "MemoryError",
                     "ValueError", "RuntimeError", "ImportError", "ModuleNotFoundError"):
            if last == name.encode() or last.startswith(name.encode() + b":"):
                reason = f"远端异常 {name}"
                break
    return f"{reason}（退出码 {exc.returncode}）"


class WindowsDataTransport:
    def __init__(self, host: str, key: str, *, component: str, known_hosts: str):
        if component not in {"daily-archive", "tushare-sync"}:
            raise ValueError("unsupported data component")
        if not known_hosts:
            raise ValueError("explicit trusted known_hosts required")
        if not re.fullmatch(r"[A-Za-z0-9_.@:-]+", host) or host.startswith("-"):
            raise ValueError("invalid SSH destination")
        self.component = component
        self.ssh = ["ssh", "-F", "/dev/null", "-o", "IdentitiesOnly=yes", "-i", str(Path(key).expanduser()), "-o", "BatchMode=yes",
                    "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15",
                    "-o", "ServerAliveCountMax=2", "-o", "StrictHostKeyChecking=yes",
                    "-o", "UserKnownHostsFile=" + str(known_hosts),
                    "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ControlPersist=no", host]

    def command(self, op: str, **fields) -> list[str]:
        payload = json.dumps({"op": op, **fields}, separators=(",", ":"), ensure_ascii=True)
        encoded = base64.urlsafe_b64encode(payload.encode()).decode()
        # Windows forced-command can retain the first SSH_ORIGINAL_COMMAND across
        # multiplexed channels. Each RPC must authenticate a separate connection.
        return self.ssh + ["qsys-data " + encoded]

    def close(self):
        """No persistent SSH process or socket remains between operations."""

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _json(self, op: str, *, data: bytes | None = None, **fields) -> dict:
        completed = self._run_ssh(self.command(op, **fields), input=data,
                                  allow_silent_retry=op in {"probe", "prepare", "put", "list"},
                                  capture_output=True, timeout=120, check=True)
        value = json.loads(completed.stdout)
        if not isinstance(value, dict):
            raise ValueError("invalid data gateway response")
        required = {"probe": {"protocol", "component"}, "prepare": {"prepared"},
                    "put": {"uploaded"}, "list": {"files"}}.get(op)
        if required is not None and not required <= value.keys():
            raise ValueError(f"data gateway response does not match {op}")
        return value

    def _run_ssh(self, command, *, allow_silent_retry: bool = False, **kwargs):
        stream = kwargs.get('stdout')
        start_position = stream.tell() if stream is not None else None
        deadline = time.monotonic() + kwargs['timeout']
        for attempt in range(len(PREAUTH_DELAYS) + 1):
            try:
                return subprocess.run(command, **{**kwargs, 'timeout': max(1, math.ceil(deadline-time.monotonic()))})
            except subprocess.CalledProcessError as exc:
                no_output = not exc.stdout and (stream is None or stream.tell() == start_position)
                retryable = preauthentication_reset(exc.returncode, exc.stderr or b'') or (
                    allow_silent_retry and silent_rpc_drop(exc.returncode, exc.stdout or b'', exc.stderr or b'')
                )
                if (not no_output or not retryable
                        or attempt == len(PREAUTH_DELAYS) or deadline-time.monotonic() <= PREAUTH_DELAYS[attempt]):
                    raise
                delay = PREAUTH_DELAYS[attempt]
                log.warning('ssh.preauth_retry', component=self.component, attempt=attempt+1, delay_seconds=delay)
                time.sleep(delay)

    def run_download(self, command, *, runner, **kwargs):
        deadline = time.monotonic() + kwargs['timeout']
        for attempt in range(len(PREAUTH_DELAYS) + 1):
            result = runner(command, **{**kwargs, 'timeout': max(1, math.ceil(deadline-time.monotonic()))})
            if (not preauthentication_reset(result.returncode, result.output, error=result.error)
                    or attempt == len(PREAUTH_DELAYS) or deadline-time.monotonic() <= PREAUTH_DELAYS[attempt]):
                return result
            delay = PREAUTH_DELAYS[attempt]
            log.warning('ssh.preauth_retry', component=self.component, attempt=attempt+1, delay_seconds=delay)
            time.sleep(delay)

    def probe(self) -> dict:
        value = self._json("probe")
        if (type(value.get("protocol")) is not int or value.get("protocol") != PROTOCOL
                or value.get("component") != self.component):
            raise ValueError("data gateway protocol/component mismatch")
        return value

    def prepare(self, job: str, manifest: Path) -> None:
        self._json("prepare", job=job)
        data = manifest.read_bytes()
        result = self._json("put", data=data, job=job, size=len(data),
                            sha256=hashlib.sha256(data).hexdigest())
        if result.get("uploaded") != len(data):
            raise ValueError("manifest upload not acknowledged")

    def download_command(self, job: str, script: Path, run_id: str,
                         start, end) -> list[str]:
        digest = hashlib.sha256(script.read_bytes()).hexdigest()
        return self.command("run", job=job, sha256=digest, run_id=run_id,
                            start=start.isoformat(), end=end.isoformat())

    def run_snapshot(self, job: str, script: Path, run_id: str, start, end,
                     *, timeout: int) -> None:
        try:
            self._run_ssh(self.download_command(job, script, run_id, start, end),
                          capture_output=True, timeout=timeout, check=True)
            return
        except subprocess.CalledProcessError as exc:
            reason = _snapshot_failure(exc)
        except subprocess.TimeoutExpired:
            reason = "执行超时"
        except (OSError, ValueError):
            reason = "本地调用失败"
        # 离开 except 再抛出，避免原命令、路径和远端输出随异常链进入日志。
        raise RuntimeError(f"QMT 送配快照执行失败：{reason}")

    def receive(self, job: str, destination: Path) -> int:
        files = self._json("list", job=job).get("files")
        if not isinstance(files, list) or len(files) > 20000:
            raise ValueError("invalid output inventory")
        if any(p.is_symlink() for p in [destination, *destination.parents]):
            raise ValueError("refusing output directory symlink")
        destination.mkdir(parents=True, exist_ok=True)
        seen = set()
        for item in files:
            if not isinstance(item, dict) or set(item) != {"name", "size", "sha256"}:
                raise ValueError("invalid output inventory entry")
            name, size, digest = item["name"], item["size"], item["sha256"]
            if (not isinstance(name, str) or not NAME.fullmatch(name) or ".." in name
                    or name in seen or type(size) is not int or not 0 <= size <= MAX_FILE
                    or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
                raise ValueError("unsafe output inventory entry")
            seen.add(name)
            target = destination / name
            if target.is_symlink():
                raise ValueError("refusing output symlink")
            # Parquet is immutable resume evidence; mutable progress keeps its previous bytes.
            previous_digest = None
            if target.exists():
                with target.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
                if target.stat().st_size == size and actual == digest:
                    continue
                if name not in {"progress.json", "result.json", "done.csv", "failed.csv"}:
                    raise ValueError(f"existing download differs: {name}")
                previous_digest = actual
            with tempfile.NamedTemporaryFile(dir=destination, prefix=".download-", delete=False) as stream:
                temporary = Path(stream.name)
                try:
                    self._run_ssh(self.command("get", job=job, file=name), stdout=stream,
                                  allow_silent_retry=True, stderr=subprocess.PIPE, timeout=120, check=True)
                    stream.flush()
                    with temporary.open("rb") as downloaded:
                        actual = hashlib.file_digest(downloaded, "sha256").hexdigest()
                    if temporary.stat().st_size != size or actual != digest:
                        raise ValueError(f"output size/hash mismatch: {name}")
                    # No replace: another writer must not change a verified existing result.
                    if previous_digest is not None:
                        backup = destination / (".previous-" + name + "-" + previous_digest)
                        if not backup.exists():
                            os.link(target, backup)
                        if backup.is_symlink():
                            raise ValueError("refusing metadata backup symlink")
                        with backup.open("rb") as saved:
                            if hashlib.file_digest(saved, "sha256").hexdigest() != previous_digest:
                                raise ValueError("metadata backup mismatch")
                        os.replace(temporary, target)
                    else:
                        os.link(temporary, target)
                finally:
                    temporary.unlink(missing_ok=True)
        return len(files)
