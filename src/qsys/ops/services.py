"""服务清单与运行记录：每天跑了哪些任务、访问了哪些接口、写了哪些表、结果如何。

- 基础服务由 `SERVICES` 声明，可选赛马场按 Web 配置启用。服务记录统一查 `SERVICE_BY_ID`。
- `ServiceRun` 由定时任务在执行时写运行记录：一次执行一个 JSON 文件，
  `<root>/YYYY/MM/DD/<服务>-<HHMMSS>-<pid>.json`，每步结束就原子落盘一次，
  进程中途被杀也能看到停在哪一步。
- **记录失败绝不影响任务本身**：写文件出错只打日志。

取代原先空转的 `ingest_log`（Tushare 同步从不写它，D-18）。
"""

from __future__ import annotations

import json
import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import structlog

log = structlog.get_logger(__name__)

SUCCEEDED, FAILED, WARNING, SKIPPED, RUNNING = "succeeded", "failed", "warning", "skipped", "running"
# 质检专用：同一交易日早先的质检未通过，修复后重跑质检通过
REPAIRED = "repaired"


@dataclass(frozen=True, slots=True)
class ServiceSpec:
    id: str
    name: str
    kind: str  # timer（每日定时任务）、resident（常驻服务）或 supervisor（周期守护任务）
    host: str
    unit: str | None
    schedule: str
    interfaces: tuple[str, ...]
    writes: tuple[str, ...]
    purpose: str
    # 定时任务：交易日几点前应当已有运行记录（宽限后仍无记录判「未运行」）
    due: str | None = None
    # 执行周期：daily＝每个交易日；everyday＝含休市日的每一天；
    # monthly＝每月 run_day 号；monthly_closed＝每月最后一个休市日（由日历算，
    # 不是固定号数）。非执行日不应被判「未运行」，否则看板天天红。
    cadence: str = "daily"
    run_day: int | None = None
    # 超过这么久仍是 running，视为进程已中断
    max_runtime: timedelta = timedelta(hours=3)
    heartbeat: str | None = None
    windows_task: str | None = None


SERVICES: tuple[ServiceSpec, ...] = (
    ServiceSpec(
        "premarket-limits", "盘前交易事实", "timer", "Linux", "qsys-premarket-limits",
        "交易日 08:58、09:15、09:24；涨跌停价重试到 09:25",
        ("Tushare trade_cal", "Tushare stk_limit", "Tushare suspend_d",
         "Redis 发布给盘中进程"),
        ("price_limits_daily", "suspend_daily"),
        "开盘前取当日涨跌停价与停复牌事实，供模拟盘、影子盘和行情页使用",
        # 截止必须早于竞价决策：策略拿涨跌停价给保护价封顶，09:25:05 起就可能用到
        # （auction_at 的合法下限）。原本写 09:30，等于允许它比使用方还晚。
        due="09:25", max_runtime=timedelta(hours=1),
    ),
    ServiceSpec(
        "daily-archive", "每日归档（QMT）", "timer", "Linux → Windows QMT", "qsys-daily-archive",
        "交易日 15:40",
        ("Tushare trade_cal", "Tushare suspend_d", "QMT 竞价逐笔", "QMT 1 分钟线"),
        ("suspend_daily", "auction_ticks", "minute_bars", "bar_minute_1m"),
        "收盘后采集 QMT 独有、会滚动过期的数据：首板次日候选的竞价逐笔与全市场分钟线",
        due="17:00", max_runtime=timedelta(hours=2),
    ),
    ServiceSpec(
        "tushare-sync", "Tushare 收盘同步", "timer", "Linux", "qsys-tushare-sync",
        "交易日 17:00，19:00 补跑",
        ("Tushare trade_cal", "Tushare daily", "Tushare daily_basic", "Tushare adj_factor",
         "Tushare stk_limit", "Tushare suspend_d", "Tushare stock_st", "Tushare index_daily",
         "Tushare stock_basic", "Tushare namechange", "Tushare limit_list_d"),
        ("tushare_daily", "price_limits_daily", "suspend_daily", "stock_st_daily",
         "index_bars", "instruments", "name_history", "limit_list_daily",
         "adj_factors", "daily_flags", "market_regime", "valuation_snapshot", "delisting_pool",
         "metric_checks"),
        "收盘后同步日线、涨跌停价、停牌、ST、指数、标的与改名记录、涨停列表，再计算派生表（含退市整理期池）并跑增量质检",
        due="19:30", max_runtime=timedelta(hours=2),
    ),
    ServiceSpec(
        "catalog-verify", "指标字典验证", "timer", "Linux", "qsys-catalog-verify",
        "交易日 19:40",
        ("业务表只读", "全局运行记录只读", "冻结表基线只读"),
        ("metric_checks", "dataset_checks", "relation_checks", "规则样本", "自身运行记录"),
        "按指标字典的规则验证当日数据：当日增量规则 + 当年至今的全量规则，"
        "结果写三类质检表，供指标字典页与当晚服务质检读取",
        due="20:00", max_runtime=timedelta(minutes=30),
    ),
    ServiceSpec(
        "auction-study", "竞价挂单时点研究（月度）", "timer", "Linux", "qsys-auction-study",
        "每月 1 日 20:30",
        ("仓库只读（auction_ticks、bar_minute_1m、日线）",),
        ("/data/qsys/research/auction-timing/<年月>/report.json（只写研究产物）",),
        "按累积的竞价快照重跑入场时点研究：各决策时点的信号一致性、成交率与相对"
        "开盘价的成本，供 docs/reference/auction-order-timing-study.md 按月校准参数",
        due="21:30", max_runtime=timedelta(minutes=30), cadence="monthly", run_day=1,
    ),
    ServiceSpec(
        "gate-study", "生态闸门研究（月度）", "timer", "Linux", "qsys-gate-study",
        "每月 1 日 21:00",
        ("仓库只读", "当月回测的判定留痕"),
        ("var/runs/研究-月度-gate-<年月>（网页可见）",
         "/data/qsys/research/gate/<年月>/gate_study.json（只写研究产物）"),
        "按当年至今的数据重跑一次开闸门回测，并对每条 S7 判定做逐笔反事实："
        "被闸门拒掉的交易如果买了是赚是亏，供 docs/reference/gate-study.md 按月校准",
        due="23:30", max_runtime=timedelta(hours=1), cadence="monthly", run_day=1,
    ),
    ServiceSpec(
        "reboot-drill", "重启演练（月度）", "timer", "Linux → Windows", "qsys-reboot-drill",
        "每月最后一个休市日 10:00",
        ("交易日历", "SSH Windows", "Redis 心跳"), (),
        "把 Windows 执行节点真的重启一次，确认它能无人值守地自己回来："
        "自动登录、QMT 自动登录、代理心跳，缺一判失败。"
        "无人值守恢复依赖四层设置，任何一层被改掉都没有提示——定期演练是让它"
        "坏在我们看着的时候",
        due="11:00", max_runtime=timedelta(minutes=30), cadence="monthly_closed",
    ),
    ServiceSpec(
        "service-checks", "每日服务质检", "timer", "Linux", "qsys-service-checks",
        "交易日 20:00",
        ("仓库只读", "运行记录"),
        ("var/service-runs/service-checks（只写质检结果）",),
        "检查上面每个任务当天该写的表是否到齐、数量是否正确，结果挂回各任务的看板格子",
        due="21:00", max_runtime=timedelta(minutes=30),
    ),
    ServiceSpec(
        "daily-digest", "每日汇报（邮件）", "timer", "Linux", "qsys-daily-digest",
        "每天 20:30（含休市日）",
        ("服务运行记录", "影子盘状态库", "模拟盘工作台", "指标字典", "节点", "SMTP"),
        ("var/service-runs/daily-digest（只写日报运行记录）",),
        "把当日策略、账户、数据质量、服务、节点、通知与实盘就绪发一封邮件；"
        "休市日只报基础设施——机器照跑、磁盘照涨、证书照倒计时",
        due="21:00", max_runtime=timedelta(minutes=10), cadence="everyday",
    ),
    ServiceSpec(
        "paper", "模拟交易", "resident", "Linux", "qsys-paper", "常驻",
        ("Redis 行情", "price_limits_daily"), ("workbench.sqlite3",),
        "按实时行情运行模拟账户", heartbeat="paper",
    ),
    ServiceSpec(
        "shadow-core", "影子盘策略核心", "resident", "Linux", "qsys-shadow-core", "常驻",
        ("Redis 行情与事件",), ("live_*",),
        "按实盘口径运行策略但从不下单", heartbeat="core",
    ),
    ServiceSpec(
        "live-core", "实盘策略核心", "resident", "Linux", "qsys-live-core", "按模式启用",
        ("Redis 行情、账户与订单事件",), ("live_*",),
        "按实盘口径运行策略并通过风控向执行代理发送订单", heartbeat="core",
    ),
    ServiceSpec(
        "monitor", "监控网页", "resident", "Linux", "qsys-monitor", "常驻",
        ("仓库只读", "Redis 只读"), (), "本页面（8443 经 nginx 反代）",
    ),
    ServiceSpec(
        "backtest-worker", "回测工作进程", "resident", "Linux", "qsys-backtest-worker", "常驻",
        ("Workbench 任务队列", "仓库只读"), ("workbench.sqlite3", "var/runs"),
        "单独领取并执行回测任务，与 Web 分离运行和发布",
    ),
    ServiceSpec(
        "health-observer", "服务健康采样器", "resident", "Linux",
        "qsys-health-observer", "常驻（关键时段 5 秒、盘外 30 秒）",
        ("systemd 只读", "Redis 心跳只读", "Windows 计划任务只读"),
        ("var/health-observer/service-health.sqlite3", "var/alerts/health-observer"),
        "独立采样服务状态并留存变更/检查点；故障不影响交易进程",
    ),
    ServiceSpec(
        "redis-tunnel", "Redis 加密隧道", "resident", "Linux → Windows", "qsys-redis-tunnel",
        "常驻", ("SSH 隧道",), (), "Linux 与 Windows 之间行情与事件的通道",
    ),
    ServiceSpec(
        "market-gateway", "QMT 行情网关", "resident", "Windows", None, "常驻（计划任务）",
        ("QMT 行情", "Redis 发布"), (), "把 QMT 实时行情推给 Linux 各进程",
        heartbeat="market",
    ),
    ServiceSpec(
        # 稳定 ID 保留（#592）；同一执行端按部署模式影子不下单、实盘经大 QMT 执行器下单（#601）。
        "shadow-agent", "QMT 执行代理", "resident", "Windows", None, "常驻",
        ("QMT 交易接口（影子模式不下单，实盘模式下单）",), (), "执行端代理", heartbeat="agent",
    ),
    ServiceSpec(
        "watchdog", "Windows 进程看门狗", "supervisor", "Windows", None, "每 5 分钟",
        ("Windows 计划任务",), (),
        "检查 QMT 执行代理与 QMT 行情网关进程；进程缺失时触发对应计划任务",
        windows_task="qsys-watchdog",
    ),
)

ARENA_SCORING_SERVICE = ServiceSpec(
    "limit-up-arena", "涨停赛马场评分", "timer", "Linux",
    "qsys-limit-up-arena", "交易日 19:35（等待当日涨停数据）",
    ("仓库与登记模型只读",),
    ("limit-up-arena.sqlite3", "var/service-runs"),
    "按已登记模型生成下一交易日的隔夜简报与赛马场评分",
    due="20:00", max_runtime=timedelta(minutes=25),
)

ARENA_AUCTION_SERVICE = ServiceSpec(
    "limit-up-arena-auction", "涨停赛马场 09:25 竞价评分", "timer", "Linux",
    "qsys-limit-up-arena-auction", "交易日 09:25:15（等待 09:25 全市场竞价快照）",
    ("仓库、board raw SQLite 与登记模型只读",),
    ("limit-up-arena.sqlite3", "var/service-runs"),
    "在 09:25 集合竞价后按已登记路线 B 模型生成当日盘中分歧回封候选",
    due="09:30", max_runtime=timedelta(minutes=5),
)

KPL_SHADOW_PREPARE_SERVICE = ServiceSpec(
    "kpl-shadow-prepare", "AI 涨停盘前 09:00 快照冻结", "timer", "Linux",
    "qsys-kpl-shadow-prepare", "交易日 09:00（盘前冻结情绪与监控池）",
    ("仓库与开盘啦概念只读",),
    ("kpl-shadow/snapshots", "kpl-shadow/premarket_chain.jsonl"),
    "计算 T-1 情绪档位、人气 P80 与扩大监控池并追加零前视哈希链",
    due="09:20", max_runtime=timedelta(minutes=10),
)

KPL_SHADOW_SETTLE_SERVICE = ServiceSpec(
    "kpl-shadow-settle", "AI 涨停盘后 20:10 盲测结算", "timer", "Linux",
    "qsys-kpl-shadow-settle", "交易日 20:10（盘后双账本结算与对账）",
    ("仓库与盘前快照链只读",),
    ("kpl-shadow/radar", "kpl-shadow/ledger", "kpl-shadow/equity"),
    "验证盘前哈希链，按 E3 移动止盈与严格 T+1 结算双账本并产出静态轨迹",
    due="20:30", max_runtime=timedelta(minutes=15),
)

RETIRED_SERVICES: tuple[ServiceSpec, ...] = (
    ServiceSpec(
        "limit-up-shadow", "AI 涨停概率影子榜单（已退役）", "timer", "Linux",
        "qsys-limit-up-shadow", "已退役（由新版 AI 涨停取代）",
        ("仓库只读", "#210 晋级模型与 PSI 基线只读"),
        ("limit-up-shadow.sqlite3", "var/service-runs"),
        "已退役的旧版影子榜单，仅保留历史运行记录只读枚举",
        due="21:00", max_runtime=timedelta(hours=2),
    ),
)

SERVICE_BY_ID = {
    spec.id: spec
    for spec in (
        *SERVICES,
        KPL_SHADOW_PREPARE_SERVICE,
        KPL_SHADOW_SETTLE_SERVICE,
        ARENA_SCORING_SERVICE,
        ARENA_AUCTION_SERVICE,
        *RETIRED_SERVICES,
    )
}
CORE_SERVICE_IDS = ("shadow-core", "live-core")


def active_core_service(mode: str) -> str | None:
    """Return the only strategy core expected to run in the deployment mode."""
    return {"shadow": "shadow-core", "live": "live-core"}.get(mode)


def _now() -> datetime:
    return datetime.now()


def _stamp(moment: datetime | None) -> str | None:
    return moment.isoformat(timespec="seconds") if moment else None


@dataclass(slots=True)
class Step:
    name: str
    interface: str | None = None
    table: str | None = None
    started_at: datetime = field(default_factory=_now)
    finished_at: datetime | None = None
    status: str = RUNNING
    rows: int | None = None
    detail: str = ""
    error: str = ""
    # 长步骤的结构化进度。保持为可扩展字典，运行详情在任务结束前就能读取；
    # detail 仍保存给人看的摘要，日报和旧页面无需理解每个任务的专有字段。
    progress: dict[str, object] = field(default_factory=dict)
    # Some checks belong to another health domain. Keep their own status for
    # drill-down dashboards without contaminating this run's aggregate status.
    affects_run: bool = True

    def fail(self, detail: str) -> None:
        """不抛异常地把这一步记为失败（任务按原逻辑继续）。"""
        self.status, self.detail = FAILED, detail

    def warn(self, detail: str) -> None:
        self.status, self.detail = WARNING, detail

    def skip(self, detail: str) -> None:
        self.status, self.detail = SKIPPED, detail

    def as_dict(self) -> dict:
        return {
            "name": self.name, "interface": self.interface, "table": self.table,
            "started_at": _stamp(self.started_at), "finished_at": _stamp(self.finished_at),
            "status": self.status, "rows": self.rows, "detail": self.detail, "error": self.error,
            "progress": self.progress,
            "affects_run": self.affects_run,
        }


class ServiceRun:
    """一次任务执行的运行记录。用 `ServiceRun.open(...)` 作为上下文管理器。"""

    def __init__(self, root: Path | None, service: str) -> None:
        if service not in SERVICE_BY_ID:
            raise ValueError(f"未登记的服务：{service}")
        self.root = Path(root) if root is not None else None
        self.service = service
        self.started_at = _now()
        self.finished_at: datetime | None = None
        self.session: date | None = None
        self.status = RUNNING
        self.note = ""
        self.error = ""
        self.steps: list[Step] = []
        self.run_id = f"{service}-{self.started_at:%H%M%S}-{os.getpid()}"

    @classmethod
    @contextmanager
    def open(cls, root: Path | None, service: str) -> Iterator[ServiceRun]:
        run = cls(root, service)
        run._save()
        try:
            yield run
        except BaseException as exc:
            run.error = f"{type(exc).__name__}: {exc}"
            run._finish(FAILED)
            raise
        else:
            run._finish(None)

    @contextmanager
    def step(self, name: str, *, interface: str | None = None,
             table: str | None = None, affects_run: bool = True) -> Iterator[Step]:
        current = Step(name, interface, table, affects_run=affects_run)
        self.steps.append(current)
        self._save()
        try:
            yield current
        except BaseException as exc:
            current.status, current.error = FAILED, f"{type(exc).__name__}: {exc}"
            raise
        else:
            if current.status == RUNNING:
                current.status = SUCCEEDED
        finally:
            current.finished_at = _now()
            self._save()

    def add_step(self, name: str, *, status: str, interface: str | None = None,
                 table: str | None = None, rows: int | None = None, detail: str = "",
                 started_at: datetime | None = None) -> Step:
        """补记一个已经结束的步骤（线性脚本里不便包 with 的地方）。"""
        done = Step(name, interface, table, started_at=started_at or _now(),
                    finished_at=_now(), status=status, rows=rows, detail=detail)
        self.steps.append(done)
        self._save()
        return done

    def update_step(
        self,
        step: Step,
        *,
        rows: int | None = None,
        detail: str | None = None,
        progress: dict[str, object] | None = None,
    ) -> None:
        """原子持久化一个仍在运行的步骤。

        调用方先取得 ``with run.step(...) as step``，长循环中再用本方法更新。
        不允许写入不属于本次运行的 Step，避免误把并行任务状态串到别的记录。
        """
        if not any(item is step for item in self.steps):
            raise ValueError("step does not belong to this service run")
        if rows is not None:
            step.rows = rows
        if detail is not None:
            step.detail = detail
        if progress is not None:
            step.progress = dict(progress)
        self._save()

    def skip(self, note: str) -> None:
        """整次执行无事可做（例如非交易日）。"""
        self.status, self.note = SKIPPED, note

    @property
    def path(self) -> Path | None:
        if self.root is None:
            return None
        day = self.started_at
        return self.root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}" / f"{self.run_id}.json"

    def _finish(self, forced: str | None) -> None:
        self.finished_at = _now()
        if forced:
            self.status = forced
        elif self.status != SKIPPED:
            statuses = {s.status for s in self.steps if s.affects_run}
            self.status = (FAILED if FAILED in statuses
                           else WARNING if WARNING in statuses
                           else REPAIRED if REPAIRED in statuses else SUCCEEDED)
        self._save()

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id, "service": self.service, "host": socket.gethostname(),
            "pid": os.getpid(), "started_at": _stamp(self.started_at),
            "finished_at": _stamp(self.finished_at),
            "session": self.session.isoformat() if self.session else None,
            "status": self.status, "note": self.note, "error": self.error,
            "steps": [s.as_dict() for s in self.steps],
        }

    def _save(self) -> None:
        path = self.path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.as_dict(), ensure_ascii=False, indent=1),
                           encoding="utf-8")
            tmp.replace(path)
        except OSError as exc:
            log.warning("service_run.save_failed", service=self.service, error=str(exc))


@contextmanager
def record_step(run: ServiceRun | None, name: str, *, interface: str | None = None,
                table: str | None = None) -> Iterator[Step]:
    """有运行记录就记一步；没有（测试、手工调用）就给一个不落盘的 Step。"""
    if run is None:
        yield Step(name, interface, table)
        return
    with run.step(name, interface=interface, table=table) as step:
        yield step


def run_session(run: dict) -> str:
    """这次执行算在哪个交易日：任务自己记的 `session`。

    没记 session 的（非交易日跳过、刚起步就崩）退回启动日期——次日补跑的活
    属于它检查的那个交易日，不属于启动那天。反过来也一样：在 10-01 复查
    09-30，那次执行属于 09-30，不该出现在 10-01 的日报里（2026-10-01 踩到）。
    """
    return run.get("session") or (run.get("started_at") or "")[:10]


def load_runs(root: Path, start: date, end: date) -> list[dict]:
    """读新旧运行记录布局并按 ``run_id`` 与开始时间组成的 identity 去重。

    旧任务直接写 ``<root>/<YYYY>/<MM>/<DD>``。独立组件只拥有自己的
    ``<root>/<service>/<YYYY>/<MM>/<DD>`` 子树；读者在迁移窗口同时读取两种
    布局，复制历史记录也不会让看板重复计数。
    """
    runs: list[dict] = []
    seen: set[tuple[str, str]] = set()
    roots = (Path(root), *(
        Path(root) / service for service in SERVICE_BY_ID
        if (Path(root) / service).is_dir()
    ))
    day = start
    while day <= end:
        for current_root in roots:
            folder = current_root / f"{day:%Y}" / f"{day:%m}" / f"{day:%d}"
            for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
                try:
                    run = json.loads(path.read_text(encoding="utf-8"))
                    identity = (
                        str(run.get("run_id") or path.resolve()),
                        str(run.get("started_at") or ""),
                    )
                    if identity not in seen:
                        seen.add(identity)
                        runs.append(run)
                except (OSError, ValueError) as exc:
                    log.warning("service_run.unreadable", path=str(path), error=str(exc))
        day += timedelta(days=1)
    return sorted(runs, key=lambda r: r.get("started_at") or "")


def effective_status(run: dict, *, now: datetime) -> str:
    """running 超过该服务的最长运行时间，视为中断（进程被杀或机器重启）。"""
    if run.get("status") != RUNNING:
        return run.get("status") or FAILED
    spec = SERVICE_BY_ID.get(run.get("service", ""))
    started = datetime.fromisoformat(run["started_at"])
    limit = spec.max_runtime if spec else timedelta(hours=3)
    return "interrupted" if now - started > limit else RUNNING
