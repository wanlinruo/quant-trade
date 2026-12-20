"""基础设施实时看护：磁盘、证书、失败单元、急停、Redis。

这些以前**只有每晚 20:00 那一次机会**，或者根本没人看。证书续期失效躺了一整天
（2026-09-26）、fwupd 单元长期 failed 污染 `systemctl --failed`（2026-09-30），
两次都是偶然翻出来的，不是系统告诉我的。

两条自律：

**边沿触发**。出事报一次、恢复报一次。国庆七天 Windows 节点不开机，应该是
一条告警，不是两千条——连续报警和不报警一样没用，因为人会开始无视它。

**纯函数判定**。`survey()` 只吃已经采好的读数，不碰网络、不碰磁盘，所以每条
阈值与措辞都测得动；采集在调用方。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re

from qsys.ops.alert_events import Severity
from qsys.ops.storage import FREE_FAIL_BYTES, FREE_WARN_BYTES, GIB
from qsys.ops.services import SERVICES

CERT_WARN_DAYS, CERT_FAIL_DAYS = 21, 10


@dataclass(frozen=True, slots=True)
class Finding:
    key: str            # 去重键：同一件事每次要给同一个 key
    severity: Severity
    title: str
    detail: str = ""


def survey(reading: dict) -> list[Finding]:
    """从一次采集读数里挑出「现在有问题的事」。

    读数里取不到的项一律跳过，不臆断——「问不出来」在这里保持沉默，由每晚质检
    和日报去说。实时通道只报确凿的坏消息，否则很快就没人看了。
    """
    out: list[Finding] = []

    free = reading.get("disk_free_bytes")
    if free is not None:
        if free < FREE_FAIL_BYTES:
            out.append(Finding("disk", Severity.CRITICAL, "磁盘即将写满",
                               f"剩余 {free / GIB:.1f} GiB，低于 {FREE_FAIL_BYTES // GIB} GiB"))
        elif free < FREE_WARN_BYTES:
            out.append(Finding("disk", Severity.WARNING, "磁盘余量偏低",
                               f"剩余 {free / GIB:.1f} GiB，低于 {FREE_WARN_BYTES // GIB} GiB"))

    system_free = reading.get("system_disk_free_bytes")
    if system_free is not None and system_free < FREE_WARN_BYTES:
        critical = system_free < FREE_FAIL_BYTES
        out.append(Finding(
            "disk:system", Severity.CRITICAL if critical else Severity.WARNING,
            "系统盘即将写满" if critical else "系统盘余量偏低",
            f"/ 剩余 {system_free / GIB:.1f} GiB，低于 "
            f"{(FREE_FAIL_BYTES if critical else FREE_WARN_BYTES) // GIB} GiB",
        ))

    extra = reading.get("extra_disk_free_bytes")
    if reading.get("extra_disk_error"):
        out.append(Finding("disk:extra_mount", Severity.CRITICAL, "研究盘挂载核验失败",
                           reading["extra_disk_error"]))
    elif extra is not None and extra < FREE_WARN_BYTES:
        critical = extra < FREE_FAIL_BYTES
        out.append(Finding("disk:extra", Severity.CRITICAL if critical else Severity.WARNING,
                           "研究盘即将写满" if critical else "研究盘余量偏低",
                           f"/data/qsys-extra 剩余 {extra / GIB:.1f} GiB"))

    days = reading.get("cert_days")
    if days is not None:
        if days < CERT_FAIL_DAYS:
            out.append(Finding("cert", Severity.CRITICAL, "站点证书即将过期",
                               f"剩余 {days} 天。先看 systemctl status certbot.service"))
        elif days < CERT_WARN_DAYS:
            out.append(Finding("cert", Severity.WARNING, "站点证书进入续期窗口",
                               f"剩余 {days} 天"))

    # 一个单元一条：两个单元先后坏掉时，不能因为「已经报过了」而漏掉第二个
    for unit in reading.get("failed_units") or ():
        spec = next((s for s in SERVICES if s.unit and unit == f"{s.unit}.service"), None)
        if re.fullmatch(r"qsys-issue[0-9]+(?:-[a-zA-Z0-9_-]+)?\.service", unit):
            title = "临时维护或验收任务失败"
        elif spec is not None and spec.kind == "timer":
            title = "定时任务执行失败"
        else:
            title = "系统单元失败"
        out.append(Finding(f"unit:{unit}", Severity.CRITICAL, f"{title}：{unit}", unit))

    kill = reading.get("kill_switch")
    if kill:
        out.append(Finding("kill", Severity.CRITICAL, "急停开关已触发", str(kill)))
    elif reading.get("gateway_local_kill") is True:
        # 远程闸未落而网关本地闸锁存：Linux 侧 kill.py status 显示运行中，委托却会被网关
        # 拒绝（11-18 09:42 无人知晓约 10 分钟，#677）。两闸都落时由上一条覆盖。
        out.append(Finding(
            "gateway_kill", Severity.CRITICAL, "Windows 网关本地闸已落",
            "Linux 急停未触发，但网关会拒绝实盘委托；原因见 Windows run\\AGENT_KILL，"
            "复核后 kill.py resume live 解除（#677）",
        ))

    if reading.get("order_book_low") is True:
        out.append(Finding(
            "order_book", Severity.CRITICAL, "行情全推无盘口",
            f"{reading.get('order_book_detail', '')}。实盘委托会因无对手价被拒；"
            "检查 QMT「行情源 → 全推行情」是否为一档/五档（#651）",
        ))

    if reading.get("redis_error"):
        out.append(Finding("redis", Severity.CRITICAL, "Redis 不可达",
                           str(reading["redis_error"])))

    return out


@dataclass(frozen=True, slots=True)
class Notice:
    severity: Severity
    title: str
    detail: str
    key: str = ""          # 来源 Finding.key（事件键由 event_key 映射）
    resolved: bool = False


# Finding.key（或其冒号前缀）→ 受管事件键（qsys.ops.alert_keys）
_EVENT_KEYS = {
    "disk:extra": "infra.disk.extra", "disk:extra_mount": "infra.disk.extra_mount",
    "disk": "infra.disk.data", "disk:system": "infra.disk.system", "cert": "infra.cert.expiry",
    "unit": "infra.unit.failed", "kill": "infra.kill.engaged", "gateway_kill": "infra.gateway_kill.engaged",
    "order_book": "infra.order_book.empty", "redis": "infra.redis.unreachable",
}


def event_key(finding_key: str) -> tuple[str, str]:
    """返回 (事件键, subject)。未映射的键原样加前缀，由告警总线按未登记处理（不丢告警）。"""
    if finding_key in _EVENT_KEYS:
        return _EVENT_KEYS[finding_key], ""
    prefix, _, rest = finding_key.partition(":")
    return _EVENT_KEYS.get(prefix, f"infra.{prefix}.unmapped"), rest


# 受管事件键 → Finding.key 反向映射（不含带 subject 的 unit:*）
_EVENT_TO_FINDING = {
    event_k: finding_k for finding_k, event_k in _EVENT_KEYS.items() if finding_k != "unit"
}
# 允许 WARNING 与 CRITICAL 两级 firing 的 finding_key；其余 5 类仅允许 CRITICAL firing
_TWO_LEVEL_FINDINGS = frozenset({"disk:extra", "disk", "disk:system", "cert"})
_SAFE_UNIT_SUBJECT_RE = re.compile(r"^[A-Za-z0-9@._:-]+$")


def finding_key_from_event(key: str, subject: str = "") -> str | None:
    """以受管基础设施事件键与合法 subject 为唯一真值还原 ``Finding.key``（#717）。

    不信任任意 ``evidence["finding"]``，防止非 ``infra.*`` 事件或畸形字段伪造/覆盖身份。
    """
    if key == "infra.unit.failed":
        return f"unit:{subject}" if (subject and _SAFE_UNIT_SUBJECT_RE.fullmatch(subject)) else None
    if subject:
        return None
    return _EVENT_TO_FINDING.get(key)


def is_valid_infra_event_severity(finding_key: str, state: str, severity: Severity) -> bool:
    """校验告警账本中基础设施事件的 (finding_key, state, severity) 合法组合（#717）。"""
    if not isinstance(severity, Severity):
        return False
    if finding_key not in _EVENT_KEYS and not finding_key.startswith("unit:"):
        return False
    if state == "resolved":
        return severity is Severity.INFO
    if state == "firing":
        if finding_key in _TWO_LEVEL_FINDINGS:
            return severity in (Severity.WARNING, Severity.CRITICAL)
        return severity is Severity.CRITICAL
    return False


def unobserved_keys(reading: Mapping) -> set[str]:
    """返回本轮读数缺失/不可观测的 finding 键集合（``unit:`` 表示所有 unit:* 均未观测）。"""
    unobs: set[str] = set()
    if reading.get("disk_free_bytes") is None:
        unobs.add("disk")
    if reading.get("system_disk_free_bytes") is None:
        unobs.add("disk:system")
    if reading.get("extra_disk_free_bytes") is None:
        unobs.add("disk:extra")
        if not reading.get("extra_disk_error"):
            unobs.add("disk:extra_mount")
    if reading.get("cert_days") is None:
        unobs.add("cert")
    if reading.get("failed_units") is None:
        unobs.add("unit:")
    if reading.get("redis_error") or "kill_switch" not in reading:
        unobs.add("kill")
    if "kill_switch" not in reading and "redis_error" not in reading:
        unobs.add("redis")
    if reading.get("gateway_local_kill") is None:
        unobs.add("gateway_kill")
    if reading.get("order_book_low") is None or reading.get("order_book_observed") is False:
        unobs.add("order_book")
    return unobs


def _is_unobserved(key: str, unobs: set[str]) -> bool:
    return key in unobs or (key.startswith("unit:") and "unit:" in unobs)


class EdgeTracker:
    """只在状态变化时出声。

    `update` 吃「此刻仍然存在的问题」，吐「这一轮需要发出去的消息」：
    新出现的报一次，升级为CRITICAL再报一次，消失时报恢复；相同级别不重复。
    对于本轮明确未观测（``unobserved``）的键，保留既有 ``_open`` 边沿而不误发恢复。
    """

    def __init__(self) -> None:
        self._open: dict[str, Finding] = {}

    def restore(self, findings: Iterable[Finding]) -> None:
        """从告警账本恢复重启前尚未解决的边沿，避免重启重报冲掉人工确认（#717）。"""
        for finding in findings:
            self._open[finding.key] = finding

    def update(
        self, findings: Iterable[Finding], *, unobserved: Iterable[str] = (),
    ) -> list[Notice]:
        current = {f.key: f for f in findings}
        unobs = set(unobserved)
        notices = [
            Notice(f.severity, f.title, f.detail, f.key)
            for key, f in current.items()
            if key not in self._open or (
                f.severity is Severity.CRITICAL
                and self._open[key].severity is not Severity.CRITICAL
            )
        ]
        keep_open = {
            key: f for key, f in self._open.items()
            if key not in current and _is_unobserved(key, unobs)
        }
        notices += [
            Notice(Severity.INFO,
                   f"{f.title}：已离开 failed 状态（业务结果待核对）"
                   if f.key.startswith("unit:") else f"{f.title}：已恢复", f.detail, f.key, True)
            for key, f in self._open.items()
            if key not in current and key not in keep_open
        ]
        self._open = {**keep_open, **current}
        return notices

    @property
    def open_keys(self) -> set[str]:
        return set(self._open)
