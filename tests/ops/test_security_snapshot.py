"""#697：安全核验只输出结论与计数，不外泄 key、地址或配置原文。"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

from qsys.ops import security_snapshot as sec
from qsys.webapp.contracts.operations import SecurityCheck

SSHD_OK = "permitrootlogin no\nmaxauthtries 3\nx11forwarding no\npubkeyauthentication yes\npasswordauthentication yes\n"
KEYS = ('restrict,command="/usr/local/libexec/qsys-production-deploy-ssh" ssh-ed25519 AAAASECRETKEY deploy@ci\n'
        'command="/usr/local/libexec/qsys-deploy-ssh" ssh-ed25519 AAAAOTHER test@ci\n'
        'ssh-ed25519 AAAAPERSONAL me@laptop\n')
JOURNAL = ("Failed password for invalid user admin from 203.0.113.9 port 1 ssh2\n"
           "Invalid user oracle from 203.0.113.9 port 2\n"
           "Connection closed by 198.51.100.7 port 3 [preauth]\n"
           "Accepted publickey for ubuntu from 192.0.2.1\n")


def test_verdicts_validate_and_leak_nothing(tmp_path):
    keys = tmp_path / "authorized_keys"
    keys.write_text(KEYS)
    out = sec.build(sshd=lambda: SSHD_OK.replace("maxauthtries 3", "maxauthtries 6"), journal=lambda: JOURNAL,
                    authorized_keys=keys, now=datetime(2026, 11, 23, tzinfo=timezone.utc))
    rows = {r["id"]: SecurityCheck.model_validate(r) for r in out["checks"]}
    assert rows["sshd"].state == "warning" and rows["sshd"].mismatches == ["maxauthtries 为 6（期望 3）"]
    assert rows["deploy-keys"].state == "warning" and rows["deploy-keys"].mismatches == ["第 2 条受管部署 key 未带 restrict"]
    assert (rows["auth-24h"].failed_logins_24h, rows["auth-24h"].rejected_unauthenticated_24h) == (2, 1)
    text = json.dumps(out)
    for secret in ("AAAA", "203.0.113", "198.51.100", "admin", "oracle", "me@laptop", "deploy@ci"):
        assert secret not in text


def test_read_failures_are_unknown_not_ok(tmp_path):
    def boom():
        raise subprocess.CalledProcessError(1, ["sshd"])
    out = sec.build(sshd=boom, journal=boom, authorized_keys=tmp_path / "missing")
    assert {r["state"] for r in out["checks"]} == {"unknown"}
    assert out["checks"][2]["failed_logins_24h"] is None


def test_expected_config_is_ok(tmp_path):
    keys = tmp_path / "k"
    keys.write_text(KEYS.splitlines()[0] + "\n")
    out = sec.build(sshd=lambda: SSHD_OK, journal=lambda: "", authorized_keys=keys)
    assert [r["state"] for r in out["checks"]] == ["ok", "ok", "ok"]
