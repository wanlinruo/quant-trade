"""#250 固定当日竞价交接。Windows 仅导出，两次独立 SSH 读取只证明传输一致性。"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = Path(r"C:\qsys\research\auction250\data")
BASE = Path("/data/qsys/research/auction250")
KEYS = Path("/etc/qsys/auction250")
WH = Path("/data/qsys/warehouse")
CST = timezone(timedelta(hours=8))
META = {"manifest.json", "universe.json", "coverage.json", "started.json"}
MIB = 1024**2
CHUNK = 48 * 1024


def check(ok):
    if not ok:
        raise ValueError("竞价交接拒绝")


def plain(path):
    for node in (*reversed(path.parents), path):
        st = node.lstat()
        check(not (getattr(st, "st_file_attributes", 0) & 0x400) and not stat.S_ISLNK(st.st_mode))
    return st


def read_file(path, limit):
    before = plain(path)
    check(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and 0 < before.st_size <= limit)
    with path.open("rb") as f:
        current = os.fstat(f.fileno())
        check(os.path.samestat(before, current) and current.st_nlink == 1)
        data = f.read(limit + 1)
        after = plain(path)
        check(os.path.samestat(after, current) and after.st_nlink == 1 and
              len(data) == before.st_size and before.st_mtime_ns == after.st_mtime_ns)
    return data


def names(count):
    check(5 <= count <= 204)
    return sorted(META | {f"part-{i:04d}.jsonl.gz" for i in range(count - 4)})


def limit(name):
    return MIB if name in META else 16 * MIB


def add_hash(h, name, payload):
    h.update(f"{hashlib.sha256(payload).hexdigest()}  {name}\n".encode())


def export(root, day, command, out):
    check(command in (f"digest {day}", f"bundle {day}"))
    folder = root / day
    plain(folder)
    found = sorted(p.name for p in folder.iterdir())
    check(found == names(len(found)))
    h = hashlib.sha256()
    total = 0
    contents = {}
    for name in found:
        data = read_file(folder / name, limit(name))
        total += len(data)
        check(total <= 128 * MIB)
        add_hash(h, name, data)
        contents[name] = data
    m = json.loads(contents["manifest.json"])
    check(m["session"] == day and m["status"] == "pending_review")
    check(sorted(p.name for p in folder.iterdir()) == found)
    out.write(f"Q250v1 {day} {len(found)} {total} {h.hexdigest()}\n".encode())
    if command == f"bundle {day}":
        for data in contents.values():
            out.write(f"{len(data)}\n".encode())
            for i in range(0, len(data), CHUNK):
                out.write(base64.b64encode(data[i:i + CHUNK]) + b"\n")
                time.sleep(0.024)


def line(stream, cap=160):
    value = stream.readline(cap + 2)
    check(value.endswith(b"\n") and len(value) <= cap + 2)
    return value.removesuffix(b"\n").removesuffix(b"\r")


def parse(header, day):
    version, session, count, total, digest = header.decode("ascii").split(" ")
    check(version == "Q250v1" and session == day and re.fullmatch("[0-9a-f]{64}", digest))
    check(total.isdigit() and 0 < int(total) <= 128 * MIB and count.isdigit())
    return names(int(count)), int(total), digest


def save(path, data):
    check(shutil.disk_usage(path.parent).free >= 21 * 1024**3 + len(data))
    tmp = path.with_name(path.name + ".partial")
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    # 双链接期间读端拒收。失败保留现场，不覆盖或重放。
    os.link(tmp, path)
    tmp.unlink()
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def receive(stream, header, day, folder):
    check(line(stream) == header)
    files, remaining, digest = parse(header, day)
    h = hashlib.sha256()
    for name in files:
        size = line(stream)
        check(size.isdigit() and 0 < int(size) <= min(limit(name), remaining))
        size = int(size)
        remaining -= size
        data = bytearray()
        while len(data) < size:
            chunk = base64.b64decode(line(stream, 65536), validate=True)
            check(len(chunk) == min(CHUNK, size - len(data)))
            data.extend(chunk)
        add_hash(h, name, data)
        save(folder / name, data)
    check(remaining == 0 and h.hexdigest() == digest)


def request(role, command, consume):
    check(role in ("proof", "pull"))
    args = ["/usr/bin/ssh", "-F", "/dev/null", "-T", "-n", "-S", "none",
            "-i", str(KEYS / role), "-oBatchMode=yes", "-oIdentitiesOnly=yes",
            "-oStrictHostKeyChecking=yes", "-oGlobalKnownHostsFile=/dev/null",
            f"-oUserKnownHostsFile={KEYS}/known_hosts", "-oConnectTimeout=8",
            "-oServerAliveInterval=10", "-oServerAliveCountMax=2", "q250native@10.0.4.9", command]
    with subprocess.Popen(args, stdout=subprocess.PIPE) as child:
        try:
            result = consume(child.stdout)
            check(not child.stdout.read(1) and child.wait(timeout=10) == 0)
            return result
        except BaseException:
            child.kill()
            raise


def proof(root, day):
    header = request("proof", f"digest {day}", line)
    parse(header, day)
    save(root / "proof" / day, header)
    print(header.decode())


def pull(base, day):
    root = base / "incoming"
    # 整个 oneshot 另由 systemd 限定执行时长。任何阶段失败均不自动重放。
    check(shutil.disk_usage(root).free >= 21 * 1024**3 + 128 * MIB)
    header = read_file(base / "proof" / day, 160)
    parse(header, day)
    folder = root / day
    folder.mkdir()
    request("pull", f"bundle {day}", lambda stream: receive(stream, header, day, folder))
    save(root / (day + ".ready"), header)
    print(header.decode())


def observation(warehouse, day):
    base = warehouse / "suspend_daily"
    folder = base / "_observations" / day
    plain(folder)
    records = []
    for path in folder.glob("*.observed.json"):
        obs = json.loads(read_file(path, MIB))
        token = obs["observation_id"]
        check(re.fullmatch("[0-9a-f]{32}", token) and path.name == token + ".observed.json")
        check(obs["entry"] == "premarket" and datetime.fromisoformat(obs["observed_at"]).date().isoformat() == day)
        check(obs["day"] == day and obs["accepted"] is True and obs["unresolved_ids"] == [])
        result = json.loads(read_file(folder / (token + ".result.json"), MIB))
        check(result["observation_id"] == token and result["status"] == "completed" and result["written"] is True)
        records.append((obs["observed_at"], token, result["partition_after"]["sha256"]))
    check(records)
    _, token, expected = max(records)
    partition = base / ("year=" + day[:4]) / "part.parquet"
    check(hashlib.sha256(read_file(partition, 16 * MIB)).hexdigest() == expected)
    return token


def store(root, warehouse, session):
    from qsys.data.pipeline.auction_native import archive

    day = session.isoformat()
    incoming = root / "incoming"
    header = read_file(root / "proof" / day, 160)
    check(read_file(incoming / (day + ".ready"), 160) == header)
    _, _, digest = parse(header, day)
    token = observation(warehouse, day)
    dest = root / "archive"

    def verify_observation():
        check(token == observation(warehouse, day))
        check(read_file(root / "proof" / day, 160) == header)
        check(read_file(incoming / (day + ".ready"), 160) == header)

    report = archive(incoming / day, dest, warehouse, session, digest, before_publish=verify_observation)
    try:
        check(token == observation(warehouse, day))
        check(json.loads(read_file(dest / day / "receipt.json", 8 * MIB)) == report)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError("已发布，观测或收据待核，禁止重放") from exc
    print(day, token, digest, report["parquet_sha256"], report["rows"], report["status"])


def main():
    session = datetime.now(CST).date()
    day = session.isoformat()
    if sys.platform == "win32":
        command = os.environ.get("SSH_ORIGINAL_COMMAND")
        check((sys.argv[1:] == ["proof"] and command == f"digest {day}") or
              (sys.argv[1:] == ["pull"] and command == f"bundle {day}"))
        export(SOURCE, day, command, sys.stdout.buffer)
    elif sys.argv[1:] == ["calendar"]:
        import polars as pl

        path = WH / "trading_calendar" / f"year={session.year}" / "part.parquet"
        plain(path)
        flags = pl.read_parquet(path).filter(pl.col("dt") == session)["is_open"].to_list()
        if flags == [False]:
            raise SystemExit(42)
        if flags != [True]:
            raise SystemExit(255)
    elif sys.argv[1:] == ["pull"]:
        pull(BASE, day)
    elif sys.argv[1:] == ["proof"]:
        proof(BASE, day)
    elif sys.argv[1:] == ["store"]:
        store(BASE, WH, session)
    else:
        raise SystemExit(2)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        if sys.argv[1:] == ["calendar"]:
            raise SystemExit(255)
        raise
