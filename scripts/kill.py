"""独立 kill switch —— 不依赖 Web、不依赖核心进程。

即使 Web 服务挂了、核心进程崩了，只要能运行这个脚本就能停机。
连 Redis 都连不上时，它仍会写下本地停机标记。

**实盘核心与影子核心用的是两套开关**（Redis 键与本地文件都不同），所以：

- ``status`` 两个都报——查了却查错对象，比没查更危险；
- ``stop`` 默认两个都停——紧急时要的是全停，停掉没在跑的那个也无害；
- ``resume`` 必须指名——解除停机是危险方向，不接受"顺手全开"。

用法：
  uv run python scripts/kill.py stop "原因"          # 两个都停
  uv run python scripts/kill.py stop "原因" shadow   # 只停影子
  uv run python scripts/kill.py status
  uv run python scripts/kill.py resume live
  uv run python scripts/kill.py resume live --review-record PATH
  uv run python scripts/kill.py resume shadow
  uv run python scripts/kill.py review live [--json] [--confirmed-by 维护者] [--record PATH] [--state PATH]

``review`` 只读：逐项核对实盘停机闸能否解除并输出机器可读结果（#662 计划 05），
不改任何状态。退出码 0=ready、1=blocked、3=needs_confirmation。``resume`` 的行为不受影响。
"""

from __future__ import annotations

import sys
import os
from pathlib import Path

# 名称 -> (Redis 键, 本地标记)。取值与 runtime.py、run_shadow.py 必须一致，
# 由 tests/scripts/test_kill_cli.py 直接对着那两处校验，改一边忘另一边会红。
TARGETS: dict[str, tuple[str, Path]] = {
    "live": ("control:kill", Path("var/KILL")),
    "shadow": ("shadow:control:kill", Path("var/SHADOW_KILL")),
}

# 固定 installer 在首次激活时写入该 drop-in；存在时使用独立组件的本地急停路径。
SHADOW_COMPONENT_DROPIN = Path(
    "/etc/systemd/system/qsys-shadow-core.service.d/zz-isolated-release.conf"
)
SHADOW_COMPONENT_KILL = Path("/home/ubuntu/qsys/var/shadow-core/SHADOW_KILL")


def _transport():
    """拿到 Redis；连不上也要能继续，本地标记才是保底的那条路。"""
    from qsys.live.transport import MemoryTransport

    try:
        from qsys.live.config import load_deploy_config
        from qsys.live.redis_transport import RedisTransport

        cfg = load_deploy_config()
        transport = RedisTransport.from_config(cfg)
        transport.get_key("control:kill")  # 探活
        return transport, cfg
    except Exception as exc:  # Redis 不可达也必须能停机
        print(f"[warn] Redis 不可用（{exc}），仅使用本地停机标记", file=sys.stderr)
        return MemoryTransport(), None


def _switch(name: str, transport, *, require_local_write: bool = False):
    from qsys.live.kill_switch import KillSwitch

    key, path = TARGETS[name]
    if name == "live":
        from qsys.live.state_binding import local_kill_path
        path = local_kill_path(path)
    if name == "shadow" and SHADOW_COMPONENT_DROPIN.is_file():
        path = SHADOW_COMPONENT_KILL
    if require_local_write and (not path.parent.is_dir() or not os.access(path.parent, os.R_OK | os.W_OK | os.X_OK)):
        raise PermissionError("本地停机目录不可读写，拒绝解除")
    return KillSwitch(transport, key=key, local_path=path)


def _announce(transport, cfg, action: str, reason: str) -> None:
    """同时给执行代理发一条控制指令；Redis 不可用时跳过（本地标记已生效）。"""
    if cfg is None:
        return
    from datetime import datetime

    from qsys.live.messages import ControlCommand

    transport.append(
        cfg.streams.control,
        ControlCommand(action=action, at=datetime.now(), reason=reason).to_payload(),
    )


def _review(argv: list[str]) -> int:
    import argparse
    import json
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not argv or argv[0] != "live":
        print("review 只支持 live", file=sys.stderr)
        return 2
    parser = argparse.ArgumentParser(prog="kill.py review live")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--confirmed-by", default=None)
    parser.add_argument("--confirm-trigger-cleared", action="store_true")
    parser.add_argument("--confirm-external-orders", action="store_true")
    parser.add_argument("--record", type=Path, default=None)
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--state", type=Path, default=Path("var/live-state.sqlite3"))
    args = parser.parse_args(argv[1:])

    from qsys.live.kill_review import gather, render, review
    from qsys.live.state_binding import local_kill_path, state_path

    transport, cfg = _transport()
    key, local = TARGETS["live"]
    try:
        local = local_kill_path(local)
        state = state_path(args.state)
    except (OSError, ValueError):
        print("状态绑定异常，无法核对", file=sys.stderr)
        return 1
    inputs = gather(
        transport, redis_ok=cfg is not None,
        heartbeat_prefix=cfg.streams.heartbeat if cfg else "state:heartbeat",
        account_key=cfg.streams.account if cfg else "state:account",
        kill_key=key, local_kill=local, state=state)
    result = review(
        inputs, confirmed_by=args.confirmed_by,
        now=datetime.now(ZoneInfo("Asia/Shanghai")), run_id=args.run_id,
        trigger_cleared_confirmed=args.confirm_trigger_cleared,
        external_orders_confirmed=args.confirm_external_orders,
    )
    text = json.dumps(result.model_dump(mode="json"), ensure_ascii=False, indent=2)
    if args.record is not None:
        tmp = args.record.with_name(args.record.name + ".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        os.replace(tmp, args.record)
    print(text if args.json else render(result))
    return {"ready": 0, "blocked": 1, "needs_confirmation": 3}[result.overall]


def main() -> int:
    argv = sys.argv[1:]
    if not argv or argv[0] not in {"stop", "resume", "status", "review"}:
        print(__doc__)
        return 2
    action = argv[0]

    if action == "review":
        return _review(argv[1:])

    if action == "status":
        transport, _ = _transport()
        unknown = False
        for name in TARGETS:
            try:
                switch = _switch(name, transport)
            except (OSError, ValueError):
                print(f"{name:7} 状态未知（本地状态绑定异常）", file=sys.stderr)
                unknown = True
                continue
            engaged = switch.is_engaged()
            print(f"{name:7} {'已停机' if engaged else '运行中'}"
                  + (f"  原因: {switch.reason()}" if engaged else ""))
        return 1 if unknown else 0

    if action == "resume":
        # 恢复必须指名，不接受默认值：解除停机是危险方向
        name = argv[1] if len(argv) > 1 else ""
        if name not in TARGETS:
            print(f"resume 必须指明恢复哪一个：{' / '.join(TARGETS)}", file=sys.stderr)
            return 2
        if name == "live":
            # 实盘解除停机必须绑定刚刚完成的只读复核回执，防止仅凭服务在线或
            # 人工口述绕过账户、委托和三方闸核对。shadow 保持原有紧急恢复语义。
            import argparse
            import json
            from datetime import datetime, timezone
            from qsys.live.kill_review import KillReview

            parser = argparse.ArgumentParser(prog="kill.py resume live")
            parser.add_argument("--review-record", type=Path)
            try:
                args = parser.parse_args(argv[2:])
                if args.review_record is None:
                    raise ValueError("必须提供 --review-record")
                record = args.review_record
                review = KillReview.model_validate(json.loads(record.read_text(encoding="utf-8")))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
                print(f"缺少或无效的实盘复核回执：{exc}", file=sys.stderr)
                return 1
            if review.overall != "ready":
                print(f"实盘复核结论为 {review.overall}，拒绝解除停机", file=sys.stderr)
                return 1
            reviewed_at = review.reviewed_at
            age = (datetime.now(timezone.utc) - reviewed_at.astimezone(timezone.utc)).total_seconds()
            if age < -5 or age > 300:
                print(f"实盘复核回执已过期或来自未来（{age:.1f}s），拒绝解除停机", file=sys.stderr)
                return 1
        transport, cfg = _transport()
        try:
            switch = _switch(name, transport, require_local_write=True)
        except (OSError, ValueError):
            print("状态绑定或本地目录权限异常，拒绝解除停机", file=sys.stderr)
            return 1
        switch.release()
        _announce(transport, cfg, "resume", "manual")
        print(f"已恢复: {name}")
        return 0

    # stop：默认全停
    reason = argv[1] if len(argv) > 1 else "manual"
    names = [argv[2]] if len(argv) > 2 and argv[2] in TARGETS else list(TARGETS)
    transport, cfg = _transport()
    failed = False
    for name in names:
        try:
            _switch(name, transport).engage(reason)
        except (OSError, ValueError):
            # 无法确认绑定时仍执行所有已定义本地路径与Redis急停，拒绝报告完整成功。
            from qsys.live.kill_switch import KillSwitch
            from qsys.live.state_binding import LiveStateBinding, STATE_ROOT
            paths = [TARGETS[name][1]]
            if name == "live":
                paths.append(LiveStateBinding(STATE_ROOT).kill)
            elif SHADOW_COMPONENT_DROPIN.is_file():
                paths.append(SHADOW_COMPONENT_KILL)
            for path in paths:
                try:
                    KillSwitch(transport, key=TARGETS[name][0], local_path=path).engage(reason)
                except OSError:
                    pass
            KillSwitch(transport, key=TARGETS[name][0]).engage(reason)
            print(f"{name}: 状态绑定或本地写入异常，已尝试急停，须核验", file=sys.stderr)
            failed = True
    _announce(transport, cfg, "kill", reason)
    if not failed:
        print(f"已停机: {'、'.join(names)}（{reason}）")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
