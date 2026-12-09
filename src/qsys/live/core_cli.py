"""Linux 实盘核心入口；默认配置为 disabled，不能仅靠启动脚本开启下单。"""

from __future__ import annotations

import argparse
import sys
import time
import uuid
from contextlib import ExitStack, closing
from datetime import datetime
from pathlib import Path

import structlog

from qsys.live.config import load_deploy_config
from qsys.live.degradation import UNCLASSIFIED_REASON, Degradation, FailureClass
from qsys.ops.alert_events import Severity
from qsys.live.redis_transport import RedisTransport
from qsys.live.runtime import LiveRuntime
from qsys.live.store import LiveStore
from qsys.agent.locking import single_instance
from qsys.live.lineage import (
    StrategySource,
    live_runtime_code_fingerprint,
    read_live_core_release_manifest,
    resolve_strategy,
    sanitize_lineage_params,
    serialize_risk_config,
    structural_code_fingerprint,
)
from qsys.paper.quotes import DECISION_TIMEOUT, QuoteClient
from qsys.ops.alerts import AlertBus, ledger, strategy_sinks
from qsys.paper.calendar import load_trading_calendar
from qsys.data.cutover import add_facade_argument, apply_facade_argument

log = structlog.get_logger("live-core")


def _validate_isolated_paths(args, config, parser) -> None:
    if args.validation_namespace is None:
        if args.validation_root is not None:
            parser.error("--validation-root须与--validation-namespace一起使用")
        return
    if args.validation_root is None or not args.validation_root.is_absolute():
        parser.error("隔离预生产须显式指定绝对--validation-root")
    root = args.validation_root.resolve()
    if root == Path(root.anchor):
        parser.error("隔离预生产根目录不能为文件系统根")
    if config.alerts.strategy_url(shadow=False) or config.alerts.ops_url:
        parser.error("隔离预生产通知目标必须为空")
    for name in ("workspace", "state", "lock", "kill_switch", "journal_warehouse", "alert_ledger"):
        value = getattr(args, name)
        if value is None or not Path(value).is_absolute() or root not in Path(value).resolve().parents:
            parser.error(f"隔离预生产--{name.replace('_', '-')}须显式位于validation-root内")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="qsys 实盘策略核心")
    parser.add_argument("--strategy", default=None,
                        help="不给则按配置 [strategy]（可承袭模拟账户）确定")
    parser.add_argument("--workspace", default="var/live",
                        help="承袭模拟账户时，策略源码快照写在这里")
    parser.add_argument("--warehouse", default="warehouse")
    parser.add_argument("--state", default="var/live-state.sqlite3")
    parser.add_argument("--journal-warehouse", default=None,
                        help="独立运行台账目录；默认兼容主warehouse")
    parser.add_argument("--alert-ledger", default=None,
                        help="独立告警流水；默认兼容var/alerts")
    parser.add_argument("--kill-switch", default="var/KILL",
                        help="本地急停文件；默认保持旧路径")
    parser.add_argument("--validation-namespace", default=None,
                        help="仅隔离预生产使用，统一隔离全部Redis地址")
    parser.add_argument("--validation-root", type=Path, default=None,
                        help="隔离预生产专属根目录；全部可写路径须位于其内")
    parser.add_argument("--config", default=None)
    parser.add_argument("--poll", type=float, default=1.0)
    parser.add_argument("--lock", default="var/live-core.lock")
    parser.add_argument("--graded-fuse", action="store_true",
                        help="分级熔断（#746）：按故障类别与持续时间落闸；缺省关闭，"
                             "生产启用须维护者授权")
    add_facade_argument(parser)
    args = parser.parse_args(argv)
    apply_facade_argument(args.market_data_facade)

    config = load_deploy_config(args.config)
    if config.safety.mode != "live" or not config.safety.orders_enabled:
        raise RuntimeError("实盘核心只在 [safety] mode='live' 且 orders_enabled=true 时启动")
    _validate_isolated_paths(args, config, parser)
    from qsys.live.state_binding import apply_entry_binding
    apply_entry_binding(args)
    with single_instance(args.lock), ExitStack() as resources:
        transport = RedisTransport.from_config(config)
        if args.validation_namespace is not None:
            from qsys.live.validation_transport import ValidationTransport

            transport = ValidationTransport(transport, args.validation_namespace)
        # CRITICAL 同时进运维群——实盘停机既是交易事件也是运维事故
        sinks = strategy_sinks(
            config.alerts.strategy_url(shadow=False), config.alerts.ops_url,
            timeout=config.alerts.timeout_seconds,
        )
        source = (StrategySource(Path(args.strategy)) if args.strategy
                  else resolve_strategy(config.strategy, Path(args.workspace)))
        store = resources.enter_context(closing(LiveStore(args.state)))
        store.pin_reader_sidecars()
        runtime = LiveRuntime(
            source.path, Path(args.warehouse), load_trading_calendar(args.config),
            QuoteClient(transport, config.streams, consumer="live-core",
                        timeout=DECISION_TIMEOUT),
            transport, config.streams, store,
            local_kill_path=Path(args.kill_switch),
            journal_warehouse=Path(args.journal_warehouse) if args.journal_warehouse else None,
            alerts=AlertBus(sinks, ledger(args.alert_ledger), source="live-core"),
            shadow=False, dispatch_tracking=config.safety.dispatch_tracking,
            graded_fuse=args.graded_fuse,
            risk=config.risk, params=dict(source.params),
        )
        _record_startup_lineage(
            store, runtime, source, config, graded_fuse=bool(args.graded_fuse),
        )
        with runtime.heartbeats:
            log.info("live_core.started", strategy=str(source.path),
                     follows=source.paper_account_id or None)
            consecutive_errors = 0
            cancel_retry_at: float | None = None
            # 分级熔断（#746）：开启后由状态机按故障类别与持续时间决定落闸；
            # 关闭时保持“连续 3 次即落闸”。
            degradation = Degradation() if args.graded_fuse else None
            degraded_alert: str | None = None  # 已发出 firing 的降级类别
            while True:
                try:
                    runtime.tick()
                    consecutive_errors = 0
                    if degradation is not None:
                        if degradation.state != "trading":
                            log.info("live_core.degradation_recovered",
                                     previous=degradation.state)
                        if degraded_alert is not None and not degradation.fused:
                            _alert(runtime, "live.core.degraded", "已恢复正常 tick，未落闸",
                                   subject=degraded_alert, params={"subject": degraded_alert},
                                   state="resolved", severity=Severity.INFO)
                        degraded_alert = None
                        now = _now()
                        if degradation.streak_started_at is not None and not degradation.fused:
                            _record_degradation(store, degradation, now, "recovered", "")
                        degradation.record_success(now)
                except Exception as exc:
                    consecutive_errors += 1
                    log.error("live_core.tick_failed", error=str(exc),
                              consecutive_errors=consecutive_errors)
                    if degradation is None:
                        if consecutive_errors == 3:
                            cancel_retry_at = _fuse(runtime, exc)
                    else:
                        now = _now()
                        decision = degradation.record_failure(exc, now)
                        log.warning("live_core.degraded", state=degradation.state,
                                    consecutive_errors=consecutive_errors)
                        if decision is not None:
                            cancel_retry_at = _fuse(runtime, exc, reason=decision.reason)
                            _record_degradation(store, degradation, now, "fused",
                                                decision.reason, exc)
                        else:
                            degraded_alert = _degraded_alert(
                                runtime, degradation, exc, now, degraded_alert)
                if cancel_retry_at is not None and time.monotonic() >= cancel_retry_at:
                    if _cancel_all(runtime):
                        cancel_retry_at = None
                        _alert(runtime, "live.fuse.cancel_resent", "Redis 恢复后已重新投递 cancel_all")
                    else:
                        cancel_retry_at = time.monotonic() + CANCEL_RETRY_SECONDS
                time.sleep(max(0.2, args.poll))


CANCEL_RETRY_SECONDS = 30.0


def _cancel_all(runtime) -> bool:
    """投递 cancel_all；失败（多为 Redis 超时）只记录，结果按未确认处理（#535）。"""
    try:
        runtime.broker.cancel_all()
        return True
    except Exception as exc:
        log.error("live_core.fuse_cancel_failed", error=str(exc))
        return False


DEGRADED_ALERT_AFTER_SECONDS = 10.0


def _record_degradation(store, degradation, now, outcome, reason, exc=None) -> None:
    """一段故障流的稳定性记录（#747）；写入失败只记日志，不影响主循环。"""
    try:
        kind = degradation.current_class
        store.record_degradation(
            started_at=degradation.streak_started_at, ended_at=now,
            failure_class=kind.value if kind is not None else "unclassified",
            failures=degradation.failures, outcome=outcome, reason=reason,
            last_error=str(exc) if exc is not None else "",
        )
    except Exception as record_exc:
        log.error("live_core.degradation_record_failed", error=str(record_exc))


def _degraded_alert(runtime, degradation, exc, now, sent: str | None) -> str | None:
    """降级持续满 10s 且尚未落闸时发一次 WARNING（#745）；类别变化（如转为账户类）再发一次。

    1～3 秒的单次抖动只写日志，不打扰维护者；落闸由 live.core.fuse 告警。
    """
    kind = degradation.current_class
    if kind is None or kind is FailureClass.UNCLASSIFIED or degradation.fused:
        return sent
    held = degradation.held_seconds(now)
    if held < DEGRADED_ALERT_AFTER_SECONDS or sent == kind.value:
        return sent
    limit = degradation.account_escalate if kind is FailureClass.ACCOUNT else degradation.quote_escalate
    _alert(runtime, "live.core.degraded",
           f"{kind.value} 类故障已持续 {held:.0f}s，未落闸；持续 {limit:.0f}s 将落闸：{exc}",
           subject=kind.value, params={"subject": kind.value}, state="firing",
           severity=Severity.WARNING,
           evidence=dict(getattr(exc, "evidence", {}) or {}, held_s=round(held, 1)))
    return kind.value


def _alert(runtime, key: str, detail: str, **kw) -> None:
    try:
        runtime.alerts.emit(key, detail=detail, **kw)
    except Exception as exc:  # 告警失败不能让熔断后的进程退出
        log.error("live_core.fuse_alert_failed", key=key, error=str(exc))


def _record_startup_lineage(
    store: LiveStore,
    runtime: LiveRuntime,
    source: StrategySource,
    config,
    *,
    graded_fuse: bool,
) -> str | None:
    """启动谱系采证：LiveRuntime 构造完成后、首个 tick 前写一行；失败隔离告警不阻断启动。"""
    if not hasattr(runtime, "strategy_sha256") or not callable(
        getattr(runtime, "attach_run_instance", None)
    ):
        return None
    try:
        run_instance_id = uuid.uuid4().hex
        now_sh = _now()
        wheel_sha, source_sha = read_live_core_release_manifest()
        store.record_strategy_lineage(
            run_instance_id=run_instance_id,
            recorded_at=now_sh,
            session=now_sh.date(),
            strategy_sha256=runtime.strategy_sha256,
            structural_code_sha256=structural_code_fingerprint(),
            runtime_code_sha256=live_runtime_code_fingerprint(),
            release_wheel_sha256=wheel_sha,
            release_source_sha=source_sha,
            strategy_id=source.strategy_id,
            strategy_name=source.strategy_name,
            version_id=source.version_id,
            paper_account_id=source.paper_account_id,
            backtest_id=source.backtest_id,
            inherited_entry_fill=source.entry_fill,
            params=sanitize_lineage_params(source.params),
            risk_config=serialize_risk_config(config.risk),
            graded_fuse=graded_fuse,
            dispatch_tracking=bool(config.safety.dispatch_tracking),
        )
        runtime.attach_run_instance(run_instance_id)
        return run_instance_id
    except Exception as exc:  # noqa: BLE001 — 采证失败绝不阻断实盘核心启动
        log.error("live_core.startup_lineage_failed", error=str(exc))
        _alert(
            runtime,
            "live.lineage.record_failed",
            f"启动谱系采证失败（不影响交易主循环，下游 lineage_verified 将保持 False）：{exc}",
            subject="startup_lineage",
            severity=Severity.WARNING,
        )
        return None


def _now() -> datetime:
    return datetime.now()


def _fuse(runtime, exc: Exception, *, reason: str = UNCLASSIFIED_REASON) -> float | None:
    """连续故障熔断：先落 KILL，再撤单，再告警；任何一步失败都不让进程退出。

    10-24 现场：熔断分支里 cancel_all 再次 Redis 超时，异常冲出主循环，进程退出后
    systemd 反复重启、启动前检查反复拒绝。现在进程保持存活、不再新开仓（KILL 已落），
    撤单未确认时按 CANCEL_RETRY_SECONDS 重试，直到投递成功；撤单本身可重复，无副作用。
    返回下一次撤单重试的单调时钟时刻，已投递则返回 None。
    """
    notes = []
    try:
        runtime.kill_switch.engage(reason)
    except Exception as kill_exc:
        log.error("live_core.fuse_kill_failed", error=str(kill_exc))
        notes.append(f"KILL 写入失败：{kill_exc}")
    cancelled = _cancel_all(runtime)
    if not cancelled:
        notes.append(f"撤单未确认，将每 {CANCEL_RETRY_SECONDS:.0f} 秒重试")
    head = f"{reason}: {exc}" if reason == UNCLASSIFIED_REASON else reason
    _alert(runtime, "live.core.fuse", "；".join([head, *notes]))
    return None if cancelled else time.monotonic() + CANCEL_RETRY_SECONDS


if __name__ == "__main__":
    sys.exit(main())
