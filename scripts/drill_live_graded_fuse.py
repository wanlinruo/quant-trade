#!/usr/bin/env python3
"""分级熔断隔离演练（#746 / #747）：用指定 venv 中的 core_cli.main 做故障注入。

隔离：MemoryTransport（不连 Redis）、component-validation: 命名空间、每个场景独立的临时
validation-root；不读取生产状态库、KILL 或私有配置。用法（生产 release venv）::

    PYTHONDONTWRITEBYTECODE=1 timeout 120 /opt/qsys/components/live-core/current/venv/bin/python \
        -I -B scripts/drill_live_graded_fuse.py --out /data/qsys/var-deployments/<新目录>/receipt.json

回执目录必须是不存在的新目录（失败记录保留，重试用新目录）。全部通过返回 0，否则返回 1。
"""
import json
import sys
import tempfile
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import qsys.live.core_cli as core_cli
from qsys.live.config import DeployConfig, SafetyConfig
from qsys.live.kill_switch import KillSwitch
from qsys.live.pricing import QuoteError
from qsys.live.runtime import AccountSnapshotError
from qsys.live.transport import MemoryTransport
from qsys.paper.quotes import QuoteTimeout

PREFIX = "component-validation:drill746"
START = datetime(2026, 11, 27, 11, 25, 1)


class Stop(BaseException):  # 主循环捕获 Exception；结束信号必须越过它
    pass


def stale():
    return QuoteError("STALE_QUOTE", "行情年龄 4.348s")


def account():
    return AccountSnapshotError("券商账户快照已过期: 5.1s")


def bug():
    return AttributeError("'AlertBus' object has no attribute 'info'")


SCENARIOS = {
    "1127_sequence": ([(0, stale()), (2, stale()), (3, stale()), (5, account()), (6, None)], None),
    "quote_timeout_burst": ([(0, QuoteTimeout("QMT 行情请求超时")), (1, stale()), (2, stale()), (3, None)], None),
    "quote_stale_60s": ([(s, stale()) for s in range(0, 61)], "live-core fuse[quote]"),
    "account_stale_15s": ([(s, account()) for s in range(0, 16)], "live-core fuse[account]"),
    "unclassified_3": ([(0, bug()), (1, bug()), (2, bug())], "three consecutive live-core loop failures"),
    "recover_then_stale": ([(s, stale()) for s in range(0, 59)] + [(59, None)]
                           + [(60 + s, stale()) for s in range(0, 30)], None),
}


def run(name, plan, graded, root):
    raw = MemoryTransport()
    clock, calls = {}, {"cancel": 0, "alerts": []}
    plan = list(plan)
    core_cli.load_deploy_config = lambda _: DeployConfig(safety=SafetyConfig(mode="live", orders_enabled=True))
    core_cli.RedisTransport.from_config = staticmethod(lambda _: raw)
    core_cli.load_trading_calendar = lambda _: object()
    core_cli.resolve_strategy = lambda *a: SimpleNamespace(path=root / "strategy.py", params={}, paper_account_id="")
    core_cli.time.sleep = lambda _: None
    core_cli._now = lambda: clock["now"]

    def runtime(*args, **kwargs):
        def tick():
            if not plan:
                raise Stop()
            second, exc = plan.pop(0)
            clock["now"] = START + timedelta(seconds=second)
            if exc is not None:
                raise exc

        def cancel():
            calls["cancel"] += 1

        return SimpleNamespace(
            heartbeats=nullcontext(), tick=tick,
            kill_switch=KillSwitch(args[4], key="control:kill", local_path=kwargs["local_kill_path"]),
            broker=SimpleNamespace(cancel_all=cancel),
            alerts=SimpleNamespace(emit=lambda key, **kw: calls["alerts"].append(key)),
        )

    core_cli.LiveRuntime = runtime
    argv = ["--validation-namespace", PREFIX, "--validation-root", str(root),
            "--workspace", str(root / "workspace"), "--state", str(root / "isolated/state.sqlite3"),
            "--lock", str(root / "isolated/core.lock"), "--kill-switch", str(root / "isolated/KILL"),
            "--journal-warehouse", str(root / "journal"), "--alert-ledger", str(root / "alerts")]
    if graded:
        argv.append("--graded-fuse")
    try:
        core_cli.main(argv)
    except Stop:
        pass
    kill = raw.get_key(PREFIX + ":control:kill")
    return {"scenario": name, "graded_fuse": graded, "kill": kill,
            "local_kill": (root / "isolated/KILL").exists(),
            "cancel_all": calls["cancel"], "alerts": calls["alerts"],
            "production_kill_key_untouched": raw.get_key("control:kill") is None}


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    out = args.out
    if out.parent.exists():
        parser.error(f"回执目录已存在：{out.parent}（重试请使用新目录）")
    out.parent.mkdir(mode=0o750, parents=True)
    results = []
    for graded in (True, False):
        for name, (plan, expect) in SCENARIOS.items():
            with tempfile.TemporaryDirectory() as tmp:
                r = run(name, plan, graded, Path(tmp).resolve())
            if graded:
                r["expected"] = expect
                r["pass"] = (r["kill"] is None and r["cancel_all"] == 0) if expect is None else (
                    r["kill"] is not None and expect in r["kill"] and r["cancel_all"] == 1)
            else:
                r["pass"] = True  # 对照组：记录旧规则行为
            r["pass"] = r["pass"] and r["production_kill_key_untouched"]
            results.append(r)
    receipt = {"drill": "issue746-graded-fuse", "core_cli": core_cli.__file__,
               "results": results, "all_pass": all(r["pass"] for r in results)}
    out.write_text(json.dumps(receipt, ensure_ascii=False, indent=1, default=str) + "\n")
    print(json.dumps({"all_pass": receipt["all_pass"],
                      "summary": [(r["scenario"], r["graded_fuse"], bool(r["kill"]), r["cancel_all"], r["pass"])
                                  for r in results]}, ensure_ascii=False))
    return 0 if receipt["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
