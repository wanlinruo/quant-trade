"""节点存储的保留策略与容量告警。

生产节点 ``/data/qsys`` 下除了 warehouse，还有切源回滚副本、隔离构建仓库、暂存区、
测试快照和 ``~/scratch`` 临时工作区。这里给每一类登记保留策略，盘点时逐项给出：

- **占用**：目录内文件去重后的磁盘块（硬链接只算一次）；
- **可释放**：只被该目录引用的 inode——所有硬链接都在目录内——删除后真正腾出的
  空间。测试快照与 ``*.pre-*`` 副本大量硬链接到 warehouse，占用远大于可释放；
- **判定**：``permanent`` 永久保留、``keep`` 未到期、``protected`` 被当前环境引用、
  ``eligible`` 已到期**可申请删除**。

本模块只读，不删除任何东西：到期项需要维护者逐项批准后再手工处理，批准与删除记录
写进部署记录目录。``/data/qsys`` 顶层出现未登记的条目同样报出，逼着新目录先定策略。
"""

from __future__ import annotations

import os
import re
import shutil
import stat
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

GIB = 1 << 30
# 回填等长任务的空间守卫是 10 GiB（canonical_backfill.ManifestStore），低于它直接失败；
# 20 GiB 以下提前告警，留出一次整年分钟回填的余量。
FREE_FAIL_BYTES = 10 * GIB
FREE_WARN_BYTES = 20 * GIB

PERMANENT, DAYS, LATEST, CONTAINER = "permanent", "days", "latest", "container"
KEEP, ELIGIBLE, PROTECTED = "keep", "eligible", "protected"


@dataclass(frozen=True, slots=True)
class RetentionRule:
    root: str        # "base"（/data/qsys）或 "scratch"（~/scratch）
    pattern: str     # 相对 root 的 glob
    category: str
    policy: str      # permanent / days / latest / container
    keep: int = 0    # days：保留天数；latest：保留最新几份
    note: str = ""


RULES: tuple[RetentionRule, ...] = (
    RetentionRule("base", "warehouse", "生产仓库", CONTAINER,
                  note="数据集由指标字典与质量规则管理，不在本策略内"),
    RetentionRule("base", "warehouse/backups/*", "操作回滚副本", DAYS, 30,
                  "切源、修复前的原样副本；变更验证通过 30 天后可申请删除"),
    RetentionRule("base", "warehouse/*.pre-*", "操作回滚副本", DAYS, 30,
                  "整表重建前的原样副本；同上"),
    RetentionRule("base", "backups/*", "操作回滚副本", DAYS, 30, "仓库外的回滚副本；同上"),
    RetentionRule("base", "backups", "操作回滚副本", CONTAINER),
    RetentionRule("base", "baidupan", "付费源下载区", PERMANENT,
                  note="下载清单与日志；原始数据文件入库并核验无损后删除，远端可重下"),
    # 月度研究产物（竞价挂单、生态闸门）：每份几十 KB 的 JSON，按年月累积，
    # 是研究结论的凭据，永久保留。
    RetentionRule("base", "research", "研究产物", PERMANENT,
                  note="月度定时任务写入，按年月分目录；对应文档见 docs/reference"),
    RetentionRule("base", "minute-rebuild", "重建暂存区", CONTAINER),
    RetentionRule("base", "minute-rebuild/warehouse", "重建暂存区", CONTAINER),
    # 2026-09-22 起原始 CSV 核验后删除：暂存区（逐日记有源 CSV SHA256）与隔离区（被隔离行的
    # 原样字符串与物理行号）合起来是 2026 付费分钟的无损原始等价物，永久保留。
    RetentionRule("base", "minute-rebuild/warehouse/paid_minute_bars_staging",
                  "付费分钟原始等价物", PERMANENT,
                  note="2026 付费分钟：原始 CSV 已删，逐日源 SHA256 在 manifest，远端可重下"),
    RetentionRule("base", "minute-rebuild/warehouse/paid_minute_quarantine",
                  "付费分钟原始等价物", PERMANENT, note="原始 CSV 被隔离行的原样字符串与行号"),
    RetentionRule("base", "minute-rebuild/warehouse/paid_minute_quality",
                  "付费分钟原始等价物", PERMANENT, note="2026 付费分钟质量摘要"),
    RetentionRule("base", "minute-rebuild/warehouse/*", "重建暂存区", DAYS, 30,
                  "其他重建中间产物"),
    RetentionRule("base", "qmt-minute-2026", "隔离构建仓库", DAYS, 30,
                  "QMT 全市场分钟隔离仓库，已发布进生产"),
    RetentionRule("base", "repair-cache", "修复缓存", DAYS, 30, "补取数据的中间缓存"),
    RetentionRule("base", "test-env", "测试环境", CONTAINER),
    RetentionRule("base", "test-env/var", "测试环境运行状态", PERMANENT),
    RetentionRule("base", "test-env/research-jobs", "测试研究作业与证据", PERMANENT,
                  note="作业请求、状态、日志和产物；未制定独立清理协议前保留，见 #465"),
    RetentionRule("base", "test-env/warehouse-snapshot-store", "测试研究不可变快照", PERMANENT,
                  note="current 与历史作业引用快照；不得套用旧测试快照最新两份规则，见 #465"),
    RetentionRule("base", "test-env/warehouse-current", "测试环境当前快照指针", PERMANENT),
    RetentionRule("base", "test-env/warehouse-snapshots", "测试仓库快照", CONTAINER),
    RetentionRule("base", "test-env/snapshots", "测试数据快照", CONTAINER),
    RetentionRule("base", "test-env/warehouse-snapshots/*", "测试仓库快照", LATEST, 2,
                  "保留最新 2 份；当前指针指向的快照始终保留"),
    RetentionRule("base", "test-env/snapshots/*", "测试数据快照", LATEST, 2, "保留最新 2 份"),
    RetentionRule("base", "var-deployments", "部署与操作记录", PERMANENT),
    RetentionRule("base", "var-prod", "生产运行状态", PERMANENT),
    RetentionRule("base", "archives", "历史退役归档", PERMANENT,
                  note="已退役组件的只读历史归档，如 #785 limit-up-shadow"),
    RetentionRule("base", "kpl-shadow", "KPL 模拟盘状态", PERMANENT,
                  note="KPL 主线竞价盘前快照、盘中采样、决策与结算留证"),
    RetentionRule("base", "catalog-verify-state", "指标验证基线", PERMANENT,
                  note="冻结源校验基线；删除将丢失验证依据，见 #465"),
    RetentionRule("base", "lost+found", "文件系统", PERMANENT),
    RetentionRule("base", "storage-migration-*.json", "迁移记录", PERMANENT),
    RetentionRule("scratch", "*", "临时工作区", DAYS, 14, "排查脚本与临时工作树"),
)

# 这些软链接指向的目标被当前环境使用，即使按策略到期也不能删。
PROTECTING_LINKS = ("test-env/warehouse-current",)


@dataclass(frozen=True, slots=True)
class StorageItem:
    path: Path
    category: str
    policy: str
    apparent_bytes: int
    exclusive_bytes: int
    newest: datetime | None
    verdict: str
    reason: str


@dataclass(frozen=True, slots=True)
class DiskStatus:
    total: int
    used: int
    free: int

    @property
    def level(self) -> str:
        if self.free < FREE_FAIL_BYTES:
            return "fail"
        return "warn" if self.free < FREE_WARN_BYTES else "ok"


def disk_status(path: Path) -> DiskStatus:
    usage = shutil.disk_usage(path)
    return DiskStatus(usage.total, usage.used, usage.free)


EXTRA_MOUNT = Path("/data/qsys-extra")


def _extra_identity() -> tuple[int, str]:
    """从受管 fstab 取得预期 UUID，以宿主挂载视图判断 rw，忽略 unit 的只读重挂。"""
    entries = [line.partition("#")[0].split() for line in Path("/etc/fstab").read_text().splitlines()]
    sources = [row[0] for row in entries if len(row) >= 2 and row[1] == str(EXTRA_MOUNT)]
    if len(sources) != 1 or not re.fullmatch(r"UUID=[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", sources[0]):
        raise OSError("研究盘 UUID 配置缺失或不唯一")
    device = (Path("/dev/disk/by-uuid") / sources[0][5:]).stat()
    if not stat.S_ISBLK(device.st_mode):
        raise OSError("研究盘 UUID 未指向块设备")
    dev = device.st_rdev
    if dev in (Path("/").stat().st_dev, Path("/data/qsys").stat().st_dev):
        raise OSError("研究盘与已有磁盘重合")
    rows = [line.split() for line in Path("/proc/1/mountinfo").read_text().splitlines()]
    matches = [row for row in rows if len(row) >= 6 and row[4] == str(EXTRA_MOUNT)]
    if len(matches) != 1:
        raise OSError("研究盘未挂载或存在重复挂载")
    row = matches[0]
    if row[2:4] != [f"{os.major(dev)}:{os.minor(dev)}", "/"] or row[-4:-2] != ["-", "ext4"]:
        raise OSError("研究盘挂载设备或文件系统不符")
    if any("rw" not in options.split(",") for options in (row[5], row[-1])):
        raise OSError("宿主研究盘只读或挂载状态未知")
    return dev, row[0]


def extra_disk_status() -> DiskStatus:
    try:
        dev, mount_id = _extra_identity()
        if EXTRA_MOUNT.resolve(strict=True) != EXTRA_MOUNT or EXTRA_MOUNT.stat().st_dev != dev:
            raise OSError("研究盘采集路径与宿主挂载不符")
        usage = disk_status(EXTRA_MOUNT)
        if EXTRA_MOUNT.stat().st_dev != dev or _extra_identity() != (dev, mount_id):
            raise OSError("研究盘采样期间挂载发生变化")
        return usage
    except (UnicodeError, RuntimeError) as exc:
        raise OSError("研究盘挂载信息不可读") from exc


def _walk(path: Path) -> Iterable[os.stat_result]:
    """目录内每个条目（不跟随软链接）的 lstat；单个文件或软链接也可。"""
    yield path.lstat()
    if path.is_dir() and not path.is_symlink():
        for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
            for name in (*dirnames, *filenames):
                try:
                    yield os.lstat(os.path.join(dirpath, name))
                except FileNotFoundError:
                    continue


def measure(path: Path) -> tuple[int, int, datetime | None]:
    """返回（去重占用字节，独占可释放字节，最新修改时间）。"""
    seen: dict[tuple[int, int], list[int]] = {}
    newest = 0.0
    for stat in _walk(path):
        newest = max(newest, stat.st_mtime)
        key = (stat.st_dev, stat.st_ino)
        if key in seen:
            seen[key][0] += 1
        else:
            seen[key] = [1, stat.st_nlink, stat.st_blocks * 512]
    apparent = sum(blocks for _count, _links, blocks in seen.values())
    exclusive = sum(blocks for count, links, blocks in seen.values() if count >= links)
    return apparent, exclusive, datetime.fromtimestamp(newest) if newest else None


def _protected_targets(base: Path) -> set[Path]:
    targets = set()
    for link in PROTECTING_LINKS:
        candidate = base / link
        if candidate.is_symlink():
            targets.add(candidate.resolve())
    return targets


def inventory(
    base: Path, scratch: Path | None, now: datetime,
    rules: Sequence[RetentionRule] = RULES,
) -> list[StorageItem]:
    roots = {"base": base, "scratch": scratch}
    protected = _protected_targets(base)
    items: list[StorageItem] = []
    claimed: set[Path] = set()  # 先登记的具体规则优先，后面的通用规则不再重复认领
    for rule in rules:
        root = roots[rule.root]
        if root is None or rule.policy == CONTAINER:
            continue
        matches = sorted(p for p in root.glob(rule.pattern) if p not in claimed)
        claimed.update(matches)
        measured = [(p, *measure(p)) for p in matches]
        ranked = sorted(measured, key=lambda m: m[3] or datetime.min, reverse=True)
        latest_kept = {m[0] for m in ranked[: rule.keep]} if rule.policy == LATEST else set()
        for path, apparent, exclusive, newest in measured:
            age = (now - newest).days if newest else None
            if rule.policy == PERMANENT:
                verdict, reason = PERMANENT, rule.note or "永久保留"
            elif path.resolve() in protected:
                verdict, reason = PROTECTED, "被当前环境的软链接引用"
            elif rule.policy == LATEST:
                verdict, reason = (
                    (KEEP, f"最新 {rule.keep} 份之一") if path in latest_kept
                    else (ELIGIBLE, f"超出最新 {rule.keep} 份")
                )
            elif age is not None and age > rule.keep:
                verdict, reason = ELIGIBLE, f"最近修改于 {age} 天前，超过 {rule.keep} 天"
            else:
                verdict, reason = KEEP, f"最近修改于 {age} 天前，未满 {rule.keep} 天"
            items.append(StorageItem(path, rule.category, rule.policy, apparent, exclusive,
                                     newest, verdict, reason))
    return items


def unregistered(base: Path, rules: Sequence[RetentionRule] = RULES) -> list[Path]:
    """``/data/qsys`` 顶层与容器目录下没有任何规则认领的条目。"""
    patterns = [rule.pattern for rule in rules if rule.root == "base"]
    containers = [rule.pattern for rule in rules if rule.root == "base"
                  and rule.policy == CONTAINER and rule.pattern != "warehouse"]
    candidates = [*base.iterdir()]
    for container in containers:
        folder = base / container
        if folder.is_dir():
            candidates.extend(folder.iterdir())
    claimed = {p for pattern in patterns for p in base.glob(pattern)}
    return sorted(p for p in candidates if p not in claimed)
