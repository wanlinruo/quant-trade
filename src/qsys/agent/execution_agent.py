"""Windows 执行代理。

**这里不放任何策略逻辑。** 只做三件事：
  1. 把标准化指令翻译成券商调用
  2. 把回报翻译回标准化事件
  3. 定期发布账户快照与心跳

代码量应小到可一眼读完——它跑在难调试的 Windows 上。
"""

from __future__ import annotations

from collections.abc import Callable

from datetime import datetime
import json
import os
from pathlib import Path

import structlog

from qsys.agent.adapter import BrokerAdapter
from qsys.agent.dispatch_store import DispatchConflictError
from qsys.agent.async_dispatch import AsyncOrderDispatcher, PreDispatchRejection
from qsys.agent.fill_tracker import FillTracker
from qsys.agent.report_ledger import MemoryReportLedger, ReportLedger
from qsys.backtest.fees import AShareFeeModel, FeeModel
from qsys.live.config import StreamConfig
from qsys.live.commissioning import (
    commissioning_qty_allowed,
    is_commissioning_order_id,
    read_commissioning_lease,
)
from qsys.live.idempotency import IdempotencyGuard
from qsys.live.messages import (
    AccountSnapshot,
    ControlCommand,
    FillEvent,
    Heartbeat,
    OrderCommand,
    RejectEvent,
)
from qsys.live.safety import SafetyPolicy, check_order_market
from qsys.live.safety import TradingMode
from qsys.live.transport import Transport

log = structlog.get_logger(__name__)

# 核心心跳空窗超过此值才撤单落闸（#677，维护者 2026-11-18 定 30 秒）。原 10 秒时，
# 隧道单次读超时（核心 1 秒一跳）就会锁存网关本地闸，而 Linux 侧同一故障只算 1 次失败。
CORE_HEARTBEAT_MAX_AGE_SECONDS = 30.0


class ExecutionAgent:
    def __init__(
        self,
        transport: Transport,
        adapter: BrokerAdapter,
        streams: StreamConfig,
        *,
        group: str = "agent",
        consumer: str = "agent-1",
        guard: IdempotencyGuard | None = None,
        ledger: ReportLedger | None = None,
        fee_model: FeeModel | None = None,
        safety: SafetyPolicy | None = None,
        async_dispatcher: AsyncOrderDispatcher | None = None,
        cycle_hook: Callable[[bool], None] | None = None,
        conflict_quarantine: Path | None = None,
        host_status: Callable[[], object] | None = None,
    ) -> None:
        self._t = transport
        self._adapter = adapter
        self._s = streams
        self._group = group
        self._consumer = consumer
        self._guard = guard or IdempotencyGuard(transport)
        self._ledger = ledger or MemoryReportLedger()
        self._tracker = FillTracker(fee_model or AShareFeeModel())
        self._safety = safety
        self._async_dispatcher = async_dispatcher
        self._cycle_hook = cycle_hook
        self._quarantine = conflict_quarantine
        self._host_status = host_status   # 主机资源观测（#697）：只读缓存，读不到为 None
        self._foreign_logged: set[str] = set()
        if async_dispatcher is not None and not async_dispatcher.matches(transport, streams):
            raise ValueError("async dispatcher transport/streams must match the agent")
        self._remote_kill_seen = False
        self._core_timeout_event_seen: str | None = None
        self._started_at = datetime.now()
        self._core_grace_from: datetime | None = None
        for stream in (streams.orders, streams.control):
            # 首次部署时不能跳过进程启动前已经进入 Stream 的控制与订单指令。
            self._t.ensure_group(stream, group, start_id="0-0")

    def run_once(self) -> int:
        """处理一批指令，返回处理条数。"""
        self._sync_remote_kill()
        if self._cycle_hook is not None:
            self._cycle_hook(self.kill_engaged())
        # 停机指令必须先于同一轮的订单处理，避免已经要求停机却又多发一批单。
        handled = self._drain_control() + self._drain_orders()
        self.poll_reports()
        return handled

    def kill_engaged(self) -> bool:
        """远程 KILL 键或 Windows 本地停机闸任一生效。"""
        local = self._safety.local_kill_path if self._safety is not None else None
        return self._t.get_key("control:kill") is not None or bool(local and local.exists())

    def _sync_remote_kill(self) -> None:
        reason = self._t.get_key("control:kill")
        if reason is None or self._remote_kill_seen:
            return
        self._remote_kill_seen = True
        self._adapter.cancel_all()
        if self._safety is not None:
            self._safety.engage_local_kill(f"remote kill: {reason}")
        log.warning("agent.remote_kill", reason=reason)

    def enforce_core_heartbeat(
        self, *, max_age_seconds: float = CORE_HEARTBEAT_MAX_AGE_SECONDS,
        startup_grace_seconds: float = 30.0,
    ) -> bool:
        """LIVE 模式下核心失联即撤单并在 Windows 本地落闸。"""
        if self._safety is None or self._safety.mode is not TradingMode.LIVE:
            return True
        # The first real round-trip is intentionally executed with the core
        # stopped so it cannot reconcile against a position it did not create.
        # Only a bounded, Redis-visible commissioning lease permits that gap.
        if read_commissioning_lease(self._t) is not None:
            return True
        raw = self._t.get_key(f"{self._s.heartbeat}:core")
        alive = False
        event_timed_out = False
        if raw is not None:
            try:
                beat = Heartbeat.model_validate_json(raw)
                alive = (datetime.now() - beat.at).total_seconds() <= max_age_seconds
                event_timed_out = beat.event_timed_out
            except Exception:
                alive = False
        if alive and not event_timed_out:
            return True
        if event_timed_out:
            reason = "core strategy event timeout"
            event_key = beat.event_key or "unknown"
            if event_key != self._core_timeout_event_seen:
                self._core_timeout_event_seen = event_key
                self._adapter.cancel_all()
                self._safety.engage_local_kill(reason)
                log.error("agent.core_event_timeout", event_key=event_key)
            return False
        grace_from = max(self._started_at, self._core_grace_from or self._started_at)
        if (datetime.now() - grace_from).total_seconds() <= startup_grace_seconds:
            return False
        reason = "core heartbeat timeout"
        self._adapter.cancel_all()
        self._safety.engage_local_kill(reason)
        log.error("agent.core_heartbeat_timeout")
        return False

    def _drain_orders(self) -> int:
        handled = 0
        messages = self._t.pending(self._s.orders, self._group)
        messages += self._t.read_group(
            self._s.orders, self._group, self._consumer, count=50
        )
        for msg in {item.id: item for item in messages}.values():
            handled += 1
            try:
                command = OrderCommand.from_payload(msg.payload)
            except Exception as exc:  # 畸形消息不应让代理崩溃
                log.error("agent.malformed_order", error=str(exc), payload=msg.payload)
                self._t.ack(self._s.orders, self._group, msg.id)
                continue
            try:
                self._execute(command)
            except DispatchConflictError:
                if self._quarantine is None:
                    raise
                # 已落本地闸；原消息完整落盘取证后确认，避免守护重启后反复读到它
                # 形成重启风暴，同时保住落闸下的卖出与撤单能力（#601 F5）。
                self._quarantine_conflict(msg.id, msg.payload, command.client_order_id)
            # 只有券商调用结果或拒单已经持久化/发布后才确认消息。
            self._t.ack(self._s.orders, self._group, msg.id)
        return handled

    def _quarantine_conflict(self, message_id: str, payload: dict, client_order_id: str) -> None:
        record = {"at": datetime.now().isoformat(), "message_id": message_id,
                  "client_order_id": client_order_id, "payload": payload}
        with self._quarantine.open("a", encoding="utf-8") as out:
            out.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            out.flush()
            os.fsync(out.fileno())
        log.error("agent.dispatch_conflict_quarantined", client_order_id=client_order_id,
                  message_id=message_id)

    def _owned(self, client_order_id: str) -> bool:
        """异步通道只转发本网关账本里的委托回报；授权探针等其他委托不进 Core（#601 F5）。"""
        if self._async_dispatcher is None:
            return True
        if self._async_dispatcher.owns(client_order_id):
            return True
        if client_order_id not in self._foreign_logged:
            self._foreign_logged.add(client_order_id)
            log.warning("agent.foreign_order_report_ignored", client_order_id=client_order_id)
        return False

    def _execute(self, command: OrderCommand) -> None:
        # 历史尝试先于新单门禁：到期/急停不能把已发送未知结果伪装成拒单。
        try:
            if self._async_dispatcher is not None and self._async_dispatcher.replay_existing(command):
                return
        except DispatchConflictError:
            # 同一委托号出现不同内容说明 Core 与网关账本不一致：立即本地落闸停开仓，
            # 消息保留不确认以便取证（#601 F4 现场发现）。
            self.engage_local_kill(f"dispatch intent conflict: {command.client_order_id}")
            raise
        market = check_order_market(command.symbol, command.side)
        if not market.allowed:
            # 已受理历史命令的重传不是新开仓，不能改写成拒单或重播券商调用。
            if self._guard.seen(command.client_order_id) \
                    or self._ledger.broker_order_id(command.client_order_id) is not None \
                    or command.client_order_id in self._ledger.closed_order_ids():
                log.info("agent.market_restricted_history_ignored",
                         client_order_id=command.client_order_id)
                return
            self._reject(command, market.reason)
            return
        if self._async_dispatcher is not None and command.strategy_id == "commissioning":
            # 异步通道没有同步 find_order/活动委托检查，首单验证改由授权小额窗口承担（#601）。
            self._reject(command, "commissioning_disabled_in_async_mode")
            return
        lease = read_commissioning_lease(self._t)
        if command.strategy_id == "commissioning":
            if lease is None:
                self._reject(command, "commissioning lease is absent or expired")
                return
            notional = command.qty * float(command.limit_price or 0.0)
            if (
                not is_commissioning_order_id(command.client_order_id)
                or command.symbol != lease.symbol
                or not commissioning_qty_allowed(command.side, command.qty)
                or command.order_type != "limit"
                or notional <= 0
                or notional > lease.max_notional
            ):
                self._reject(command, "commissioning order exceeds the armed lease")
                return
        elif lease is not None:
            self._reject(command, "regular strategy orders are blocked during commissioning")
            return
        reducing = command.side == "sell"
        if self._t.get_key("control:kill") is not None and not reducing:
            self._reject(command, "safety: remote kill switch is engaged")
            return
        if command.expires_at is not None and datetime.now() > command.expires_at:
            self._reject(command, "order command expired")
            return
        if self._safety is not None:
            verdict = self._safety.check(reducing=reducing)
            if not verdict.allowed:
                self._reject(command, f"safety: {verdict.reason}")
                return

        if self._async_dispatcher is not None:
            try:
                self._async_dispatcher.dispatch(command)
            except PreDispatchRejection as exc:
                self._reject(command, str(exc))
            return

        def place() -> str:
            existing = self._adapter.find_order(command.client_order_id)
            if existing is not None:
                return existing
            # 首单验证不允许与人工或其他系统的活动委托并存。检查必须发生在
            # Windows 最后一跳，Linux 快照检查只能缩小风险窗口，不能替代它。
            if command.strategy_id == "commissioning":
                active = self._adapter.query_active_order_count()
                if active != 0:
                    raise RuntimeError(
                        f"account has {active} active broker order(s)"
                    )
            return self._adapter.place_order(
                command.symbol, command.side, command.qty,
                command.order_type, command.limit_price, command.client_order_id,
            )

        try:
            broker_order_id, replayed = self._guard.process_once(
                command.client_order_id, place
            )
        except Exception as exc:
            # 失败不记入已处理集合，允许重试
            log.error("agent.place_failed", client_order_id=command.client_order_id,
                      error=str(exc))
            self._reject(command, str(exc))
            return

        if replayed:
            log.info("agent.duplicate_ignored", client_order_id=command.client_order_id)
            return
        self._ledger.remember_order(command.client_order_id, broker_order_id)
        log.info("agent.placed", client_order_id=command.client_order_id,
                 broker_order_id=broker_order_id)

    def _reject(self, command: OrderCommand, reason: str) -> None:
        if self._async_dispatcher is not None:
            self._async_dispatcher.reject_before_send(command, reason)
            return
        self._t.append(
            self._s.rejects,
            RejectEvent(
                client_order_id=command.client_order_id,
                symbol=command.symbol,
                reason=reason,
                at=datetime.now(),
                side=command.side,
                unfilled_qty=command.qty,
            ).to_payload(),
        )

    def poll_reports(self) -> int:
        """发布券商真实回报；重复轮询和重启均不会重复记账。"""
        orders = [o for o in self._adapter.query_orders() if self._owned(o.client_order_id)]
        if self._async_dispatcher is not None:
            # 柜台已有本系统委托：派发尝试结算为 resolved_present，网关重启不再把它降为 unknown（#718）
            for order in orders:
                if order.broker_order_id:
                    self._async_dispatcher.settle_broker_reported(order.client_order_id, order.broker_order_id)
        output = self._tracker.observe(
            [t for t in self._adapter.query_trades() if self._owned(t.client_order_id)],
            orders,
            seen_trade_ids=self._ledger.seen_trade_ids(),
            closed_order_ids=self._ledger.closed_order_ids(), now=datetime.now(),
        )
        published = 0
        for event in output.fills:
            self._t.append(self._s.fills, event.to_payload())
            if event.broker_trade_id:
                self._ledger.remember_trade(event.broker_trade_id)
            published += 1
        for event in output.rejects:
            self._t.append(self._s.rejects, event.to_payload())
            published += 1
        for event in output.statuses:
            signature = f"{event.status}:{event.filled_qty}:{event.remaining_qty}:{event.reason}"
            if self._ledger.last_status(event.client_order_id) == signature:
                continue
            self._t.append(self._s.order_status, event.to_payload())
            self._ledger.remember_status(event.client_order_id, signature)
            published += 1
        for client_order_id in output.closed_order_ids:
            self._ledger.remember_closed(client_order_id)
        return published

    def _drain_control(self) -> int:
        handled = 0
        messages = self._t.pending(self._s.control, self._group)
        messages += self._t.read_group(
            self._s.control, self._group, self._consumer, count=50
        )
        for msg in {item.id: item for item in messages}.values():
            handled += 1
            try:
                command = ControlCommand.from_payload(msg.payload)
            except Exception as exc:
                log.error("agent.malformed_control", error=str(exc))
                self._t.ack(self._s.control, self._group, msg.id)
                continue
            if command.action == "cancel_all":
                self._adapter.cancel_all()
                log.warning("agent.cancelled_all", reason=command.reason)
            elif command.action == "kill":
                self._adapter.cancel_all()
                if self._safety is not None:
                    self._safety.engage_local_kill(command.reason or "remote kill")
                log.warning("agent.killed", reason=command.reason)
            elif command.action == "resume":
                # 恢复前先发布未完成委托/成交与最新账户；若任一步失败，本地闸
                # 仍保持闭合，不能出现“先放行、后发现账户异常”的窗口。
                self.poll_reports()
                self.publish_account()
                if self._safety is not None:
                    self._safety.release_local_kill()
                # 停止的核心要在闸解除后才能通过启动复核：resume 后按启动宽限等它
                # 接管，超时照旧撤单落闸；宽限只推迟落闸，不放行任何委托（#670）。
                self._core_grace_from = datetime.now()
                log.warning("agent.resumed", reason=command.reason)
            elif command.action == "query":
                self.publish_account()
            self._t.ack(self._s.control, self._group, msg.id)
        return handled

    def publish_account(self) -> None:
        account = self._adapter.query_account_details()
        snapshot = AccountSnapshot(
            at=datetime.now(), cash=account.cash, positions=account.positions,
            frozen_cash=account.frozen_cash, market_value=account.market_value,
            total_asset=account.total_asset,
            active_order_count=account.active_order_count,
        )
        self._t.set_key(self._s.account, snapshot.model_dump_json())

    def _executor_fields(self) -> dict:
        """执行器状态是适配器的可选能力；读不到（不支持或异常）一律为 None，绝不影响心跳。"""
        probe = getattr(self._adapter, "executor_status", None)
        if probe is None:
            return {}
        try:
            status = probe()
        except Exception as exc:  # noqa: BLE001
            log.warning("agent.executor_status_unavailable", error_type=type(exc).__name__)
            return {}
        if status is None:
            return {}
        return {"executor_epoch": status.epoch, "executor_heartbeat_at": status.heartbeat_at,
                "executor_started_at": status.started_at, "executor_latest_seq": status.latest_seq,
                "executor_ring_full": status.ring_full}

    def _host_fields(self) -> dict:
        if self._host_status is None:
            return {}
        try:
            value = self._host_status()
        except Exception as exc:  # noqa: BLE001 —— 主机观测失败绝不影响心跳
            log.warning("agent.host_status_unavailable", error_type=type(exc).__name__)
            return {}
        return {} if value is None else {"host": value}

    def beat(self) -> None:
        safety = self._safety
        self._t.set_key(
            f"{self._s.heartbeat}:agent",
            Heartbeat(
                source="agent",
                at=datetime.now(),
                trading_mode=safety.mode.value if safety is not None else None,
                orders_enabled=safety.orders_enabled if safety is not None else None,
                account_protected=(
                    safety.account_id in safety.protected if safety is not None else None
                ),
                local_kill_engaged=(
                    safety.local_kill_path.exists()
                    if safety is not None and safety.local_kill_path is not None else False
                ),
                commissioning_lease_active=(
                    read_commissioning_lease(self._t) is not None
                ),
                **self._executor_fields(),
                **self._host_fields(),
            ).model_dump_json(),
        )

    def engage_local_kill(self, reason: str) -> None:
        if self._safety is not None:
            self._safety.engage_local_kill(reason)
