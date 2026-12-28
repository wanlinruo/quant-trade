import hashlib
import io
import json
import os
from types import SimpleNamespace

import pytest

from scripts import auction_transfer as t

DAY = "2026-12-28"


@pytest.fixture
def packet(tmp_path, monkeypatch):
    monkeypatch.setattr(t.shutil, "disk_usage", lambda _: SimpleNamespace(free=30 * 1024**3))
    monkeypatch.setattr(t.time, "sleep", lambda _: None)
    source = tmp_path.resolve() / "windows"
    folder = source / DAY
    folder.mkdir(parents=True)
    for name in t.names(5):
        (folder / name).write_bytes(b"x" * (t.CHUNK + 3))
    (folder / "manifest.json").write_text(json.dumps(dict(session=DAY, status="pending_review")))
    return source


def output(root, command):
    out = io.BytesIO()
    t.export(root, DAY, command + " " + DAY, out)
    return out.getvalue()


def test_independent_digest_and_bundle(packet, monkeypatch):
    root = packet.parent / "incoming"
    root.mkdir()
    commands = []

    def request(role, command, consume):
        assert role == ("proof" if command.startswith("digest") else "pull")
        commands.append(command)
        stream = io.BytesIO(output(packet, command.split()[0]).replace(b"\n", b"\r\n"))
        result = consume(stream)
        assert stream.read() == b""
        return result

    monkeypatch.setattr(t, "request", request)
    (packet.parent / "proof").mkdir()
    t.proof(packet.parent, DAY)
    t.pull(packet.parent, DAY)
    assert commands == ["digest " + DAY, "bundle " + DAY]
    assert (root / (DAY + ".ready")).read_bytes() == output(packet, "digest").strip()
    assert {p.name: p.read_bytes() for p in (root / DAY).iterdir()} == {
        p.name: p.read_bytes() for p in (packet / DAY).iterdir()}
    with pytest.raises(FileExistsError):
        t.pull(packet.parent, DAY)


@pytest.mark.parametrize("case", ["link", "symlink", "early", "other", "old", "oversize", "partial"])
def test_forced_command_fails_closed(packet, case):
    path = packet / DAY / "coverage.json"
    cmd = "bundle " + DAY
    if case in ("link", "symlink"):
        target = path.rename(packet / "elsewhere")
        (os.link if case == "link" else os.symlink)(target, path)
    elif case == "early":
        (path.parent / "manifest.json").unlink()
    elif case == "other":
        cmd += " && whoami"
    elif case == "old":
        cmd = "bundle 2026-12-25"
    elif case == "oversize":
        path.write_bytes(b"a" * (t.MIB + 1))
    else:
        (path.parent / "failure.json").touch()
    out = io.BytesIO()
    with pytest.raises(ValueError):
        t.export(packet, DAY, cmd, out)
    assert not out.getvalue()


@pytest.mark.parametrize("case", ["changed", "truncated", "corrupt", "size"])
def test_reject_corrupt(packet, case):
    header = output(packet, "digest").strip()
    payload = output(packet, "bundle")
    if case == "changed":
        (packet / DAY / "coverage.json").write_bytes(b"changed")
        payload = output(packet, "bundle")
    elif case == "truncated":
        payload = payload[:-1]
    elif case == "corrupt":
        payload = payload.replace(b"eHh4", b"AAAA", 1)
    else:
        payload = payload.replace(b"49155\n", b"999999999\n", 1)
    with pytest.raises(ValueError):
        t.receive(io.BytesIO(payload), header, DAY, packet)
    assert not (packet / (DAY + ".ready")).exists()


def test_completed_suspension_observation_bound_to_actual_partition(tmp_path):
    root = tmp_path.resolve()
    base = root / "suspend_daily"
    folder = base / "_observations" / DAY
    folder.mkdir(parents=True)
    part = base / "year=2026" / "part.parquet"
    part.parent.mkdir()
    part.write_bytes(b"test")
    token = "a" * 32
    with pytest.raises(ValueError):
        t.observation(root, DAY)
    (folder / (token + ".observed.json")).write_text(json.dumps(dict(
        observation_id=token, day=DAY, entry="premarket", observed_at=DAY + "T09:24:00",
        accepted=True, unresolved_ids=[])))
    with pytest.raises(FileNotFoundError):
        t.observation(root, DAY)
    (folder / (token + ".result.json")).write_text(json.dumps(dict(
        observation_id=token, status="completed", written=True,
        partition_after=dict(sha256=hashlib.sha256(b"test").hexdigest()))))
    assert t.observation(root, DAY) == token
    part.write_bytes(b"other")
    with pytest.raises(ValueError):
        t.observation(root, DAY)


def test_low_space_refuses_before_transfer(packet, monkeypatch):
    monkeypatch.setattr(t.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    with pytest.raises(ValueError):
        t.pull(packet.parent, DAY)
    assert not (packet.parent / DAY).exists()


def test_substituted_incoming_receipt_cannot_replace_proof(packet):
    from datetime import date

    base = packet.parent
    (base / "proof").mkdir()
    (base / "incoming").mkdir()
    (base / "proof" / DAY).write_bytes(output(packet, "digest").strip())
    (packet / DAY / "coverage.json").write_bytes(b"substituted")
    (base / "incoming" / (DAY + ".ready")).write_bytes(output(packet, "digest").strip())
    with pytest.raises(ValueError, match="竞价交接拒绝"):
        t.store(base, base, date.fromisoformat(DAY))
    assert not (base / "archive").exists()


@pytest.mark.parametrize("role,command", [("proof", "bundle"), ("pull", "digest"), ("pull", "whoami")])
def test_ssh_key_command_binding(monkeypatch, role, command):
    monkeypatch.setattr(t.sys, "platform", "win32")
    monkeypatch.setattr(t.sys, "argv", ["auction_transfer.py", role])
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", command + " " + t.datetime.now(t.CST).date().isoformat())
    with pytest.raises(ValueError):
        t.main()


def test_incomplete_proof_is_never_published(packet, monkeypatch):
    def fail(fd):
        raise OSError("sync failed")

    monkeypatch.setattr(t.os, "fsync", fail)
    target = packet / "proof"
    with pytest.raises(OSError, match="sync failed"):
        t.save(target, b"unconfirmed")
    assert not target.exists()
    assert (packet / "proof.partial").read_bytes() == b"unconfirmed"
