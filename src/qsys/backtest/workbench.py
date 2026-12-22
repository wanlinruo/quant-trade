"""个人回测工作台的持久化与单任务后台队列。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Mapping

from qsys.backtest import research_report
from qsys.backtest.modes import (
    COMPLETED, PREFIX, RESEARCH, decimal_job, decode_config, ordinary, pricing_prefix,
    valid_job_id, valid_pricing,
)
from qsys.backtest.slippage import DecimalRateSlippage, fixed_rate
from qsys.strategy.parameters import ParameterSpec, parameter_specs


def version_id_for(strategy_id: str, source: str) -> str:
    """策略版本号：同一策略同一份源码得到同一个号（回测入队、模拟承袭共用）。"""
    return hashlib.sha256(f"{strategy_id}:".encode() + source.encode()).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class ManagedStrategy:
    id: str
    name: str
    draft: str
    updated_at: str
    parameters: tuple[ParameterSpec, ...]


@dataclass(frozen=True, slots=True)
class BacktestJob:
    id: str
    strategy_id: str
    strategy_name: str
    version_id: str
    status: str
    config: Mapping[str, object]
    progress: int
    total: int
    current_session: str
    error: str
    run_name: str
    created_at: str
    started_at: str
    finished_at: str

    @property
    def percent(self) -> int:
        return round(self.progress / self.total * 100) if self.total else 0


class WorkbenchStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _init(self) -> None:
        with self._connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS strategies (
                    id TEXT PRIMARY KEY, name TEXT NOT NULL, draft TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_versions (
                    id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL, source TEXT NOT NULL,
                    parameters_json TEXT NOT NULL, created_at TEXT NOT NULL,
                    FOREIGN KEY(strategy_id) REFERENCES strategies(id)
                );
                CREATE TABLE IF NOT EXISTS backtest_jobs (
                    id TEXT PRIMARY KEY, strategy_id TEXT NOT NULL,
                    strategy_name TEXT NOT NULL, version_id TEXT NOT NULL,
                    status TEXT NOT NULL, config_json TEXT NOT NULL,
                    progress INTEGER NOT NULL DEFAULT 0, total INTEGER NOT NULL DEFAULT 0,
                    current_session TEXT NOT NULL DEFAULT '', pid INTEGER,
                    error TEXT NOT NULL DEFAULT '', run_name TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL, started_at TEXT NOT NULL DEFAULT '',
                    finished_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS backtest_outputs (
                    job_id TEXT PRIMARY KEY, expected TEXT NOT NULL, digest TEXT
                );
                CREATE INDEX IF NOT EXISTS jobs_status_created
                    ON backtest_jobs(status, created_at);
            """)

    def recover_interrupted(self) -> None:
        """仅由队列宿主启动时调用；子进程打开数据库时不能误伤自己。"""
        with self._connect() as con:
            con.execute(
                "UPDATE backtest_jobs SET status='interrupted', finished_at=? "
                "WHERE status='running'", (_now(),)
            )

    def create_strategy(self, name: str, source: str) -> ManagedStrategy:
        name = name.strip()
        if not name:
            raise ValueError("策略名称不能为空")
        compile(source, "<strategy>", "exec")
        specs = parameter_specs(source)
        ident, now = uuid.uuid4().hex, _now()
        with self._connect() as con:
            con.execute("INSERT INTO strategies VALUES (?, ?, ?, ?)",
                        (ident, name, source, now))
        return ManagedStrategy(ident, name, source, now, specs)

    def save_strategy(self, ident: str, name: str, source: str) -> ManagedStrategy:
        compile(source, "<strategy>", "exec")
        specs = parameter_specs(source)
        name = name.strip()
        if not name:
            raise ValueError("策略名称不能为空")
        now = _now()
        with self._connect() as con:
            cur = con.execute(
                "UPDATE strategies SET name=?, draft=?, updated_at=? WHERE id=?",
                (name, source, now, ident),
            )
            if cur.rowcount != 1:
                raise LookupError("策略不存在")
        return ManagedStrategy(ident, name, source, now, specs)

    def strategies(self) -> list[ManagedStrategy]:
        with self._connect() as con:
            rows = con.execute("SELECT * FROM strategies ORDER BY updated_at DESC").fetchall()
        return [self._strategy(row) for row in rows]

    def strategy(self, ident: str) -> ManagedStrategy | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM strategies WHERE id=?", (ident,)).fetchone()
        return self._strategy(row) if row else None

    def import_file(self, path: Path) -> ManagedStrategy:
        path = Path(path).resolve()
        return self.create_strategy(path.stem, path.read_text(encoding="utf-8"))

    def versions(self, strategy_id: str) -> list[dict]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT id, created_at FROM strategy_versions WHERE strategy_id=? "
                "ORDER BY created_at DESC", (strategy_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def enqueue(self, strategy_id: str, config: Mapping[str, object]) -> BacktestJob:
        strategy = self.strategy(strategy_id)
        if strategy is None:
            raise LookupError("策略不存在")
        version_id = version_id_for(strategy.id, strategy.draft)
        specs_json = json.dumps([asdict(x) for x in strategy.parameters], ensure_ascii=False)
        if "slippage_version" in config or "slippage_rate" in config:
            raise ValueError("工作台滑点版本由服务端决定")
        nonce, now = uuid.uuid4().hex, _now()
        job_id = nonce[:16]
        # 只在提交时读取开关，已入队的任务不受后续开关变化影响。
        if os.environ.get("QSYS_WORKBENCH_DECIMAL_SLIPPAGE") == "1":
            jq = config.get("jq_compat", False)
            if not isinstance(jq, bool):
                raise ValueError("新版滑点的费率档位无效")
            job_id = pricing_prefix(jq) + nonce[-15:]
            config = {**config, "jq_compat": jq, "slippage_version": DecimalRateSlippage.VERSION,
                      "slippage_rate": fixed_rate(jq)}
        if config.get("entry_fill") == RESEARCH:
            job_id = "r32-" + job_id
        with self._connect() as con:
            con.execute(
                "INSERT OR IGNORE INTO strategy_versions VALUES (?, ?, ?, ?, ?)",
                (version_id, strategy.id, strategy.draft, specs_json, now),
            )
            con.execute(
                "INSERT INTO backtest_jobs "
                "(id,strategy_id,strategy_name,version_id,status,config_json,created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (job_id, strategy.id, strategy.name, version_id, "queued",
                 json.dumps(dict(config), ensure_ascii=False), now),
            )
        return self.job(job_id)  # type: ignore[return-value]

    def claim_next(self) -> BacktestJob | None:
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            if con.execute(
                "SELECT 1 FROM backtest_jobs WHERE status='running' LIMIT 1"
            ).fetchone() is not None:
                return None
            row = con.execute(
                "SELECT id FROM backtest_jobs WHERE status='queued' "
                "ORDER BY created_at LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            con.execute(
                "UPDATE backtest_jobs SET status='running', started_at=? "
                "WHERE id=? AND status='queued'", (_now(), row["id"]),
            )
        return self.job(row["id"])

    def jobs(self, limit: int = 100) -> list[BacktestJob]:
        with self._connect() as con:
            rows = con.execute(
                "SELECT * FROM backtest_jobs ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._job(r) for r in rows]

    def job(self, ident: str) -> BacktestJob | None:
        with self._connect() as con:
            row = con.execute("SELECT * FROM backtest_jobs WHERE id=?", (ident,)).fetchone()
        return self._job(row) if row else None

    def source_for_job(self, ident: str) -> str:
        with self._connect() as con:
            row = con.execute(
                "SELECT v.source FROM strategy_versions v JOIN backtest_jobs j "
                "ON j.version_id=v.id WHERE j.id=?", (ident,),
            ).fetchone()
        if row is None:
            raise LookupError("任务或策略版本不存在")
        return str(row["source"])

    def job_log(self, ident: str, *, limit: int = 100_000) -> str:
        path = self.path.parent / "jobs" / ident / "run.log"
        if not path.is_file():
            return ""
        return path.read_bytes()[-limit:].decode("utf-8", errors="replace")

    def set_pid(self, ident: str, pid: int) -> None:
        with self._connect() as con:
            con.execute("UPDATE backtest_jobs SET pid=? WHERE id=?", (pid, ident))

    def progress(self, ident: str, done: int, total: int, session: str) -> None:
        with self._connect() as con:
            con.execute(
                "UPDATE backtest_jobs SET progress=?,total=?,current_session=? "
                "WHERE id=? AND status='running'", (done, total, session, ident),
            )

    def record_output(self, ident: str, files: dict[str, str]) -> None:
        # 一次写入，禁止父进程以暂存目录内容倒推引擎的原始输出。
        with self._connect() as con:
            con.execute("INSERT INTO backtest_outputs(job_id,expected) VALUES (?,?)",
                        (ident, json.dumps(files, sort_keys=True)))

    def finish(self, ident: str, status: str, *, error: str = "", run_name: str = "") -> None:
        with self._connect() as con:
            if status == COMPLETED:
                raise ValueError("研究任务只能由队列核验归档后完成")
            if status == "succeeded":
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT * FROM backtest_jobs WHERE id=?", (ident,)).fetchone()
                if decimal_job(ident) or con.execute(
                        "SELECT 1 FROM backtest_outputs WHERE job_id=?", (ident,)).fetchone():
                    raise ValueError("队列任务只能在核验归档后完成")
                if row is None or not ordinary(ident, decode_config(row["config_json"]), run_name):
                    raise ValueError("研究任务或无效配置不得记为成功")
            con.execute(
                "UPDATE backtest_jobs SET status=?,error=?,run_name=?,finished_at=? "
                "WHERE id=? AND status='running'", (status, error, run_name, _now(), ident),
            )

    def _complete(self, job: BacktestJob, runs: Path, guard) -> None:
        guard()
        research = job.config.get("entry_fill") == RESEARCH
        status = COMPLETED if research else "succeeded"
        run = research_report.pending(runs, job.id) if research else runs / job.id
        research_report.verify_files(run, job)
        source = self.source_for_job(job.id)
        if version_id_for(job.strategy_id, source) != job.version_id:
            raise ValueError("回测任务策略版本不一致")
        if research:
            research_report.verify(run, job, source)
        with self._connect() as con:
            receipt = con.execute("SELECT expected FROM backtest_outputs WHERE job_id=?",
                                  (job.id,)).fetchone()
        if not receipt:
            raise ValueError("缺少回测任务输出摘要")
        digest, _ = research_report.seal(run, job, source, json.loads(receipt["expected"]))
        target = runs / run.name
        with self._connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM backtest_jobs WHERE id=?", (job.id,)).fetchone()
            frozen = con.execute("SELECT source FROM strategy_versions WHERE id=? AND strategy_id=?",
                                 (job.version_id, job.strategy_id)).fetchone()
            guard()
            if (not row or self._job(row) != job or job.status != "running"
                    or not frozen or frozen["source"] != source):
                raise ValueError("回测任务已变化或中止")
            if research:
                if target.exists() or target.is_symlink():
                    raise FileExistsError("研究报告目录已存在")
                run.rename(target)
                run.parent.rmdir()
            # 初验到取得写锁之间目录可能变化。用最终路径复核，未通过则整笔事务撤销。
            if research_report.seal(target, job, source)[0] != digest:
                raise ValueError("发布前回测报告发生变化")
            sealed = con.execute(
                "UPDATE backtest_outputs SET digest=? WHERE job_id=? AND expected=? AND digest IS NULL",
                (digest, job.id, receipt["expected"]))
            if sealed.rowcount != 1:
                raise ValueError("回测任务摘要不匹配")
            cur = con.execute(
                "UPDATE backtest_jobs SET status=?,run_name=?,finished_at=? "
                "WHERE id=? AND status='running'", (status, target.name, _now(), job.id))
            updated = con.execute("SELECT * FROM backtest_jobs WHERE id=?", (job.id,)).fetchone()
            if (cur.rowcount != 1 or not updated or updated["status"] != status
                    or updated["run_name"] != target.name):
                raise ValueError("回测任务未完成")
            # 截止点是 SQLite 事务提交前的最后一次判定。提交本身不可中途取消。
            guard()

    def verified_files(self, job: BacktestJob, runs: Path) -> dict[str, tuple[int, str]] | None:
        with self._connect() as con:
            return self.output_files(con, job, runs)

    @classmethod
    def eligible_success(cls, con, row, runs: Path | None) -> bool:
        """开户事务与工作台复用同一常规资格和归档核验。"""
        return bool(row and row["status"] == "succeeded"
                    and cls.output_files(con, cls._job(row), runs) != {})

    @staticmethod
    def output_files(con, job: BacktestJob, runs: Path | None) -> dict[str, tuple[int, str]] | None:
        """None 只表示没有封存记录的常规旧任务，空字典表示拒绝。"""
        if not valid_pricing(job.id, job.config):
            return {}
        research = job.status == COMPLETED
        if research:
            if job.config.get("entry_fill") != RESEARCH or job.run_name != PREFIX + job.id:
                return {}
        elif job.status != "succeeded" or not ordinary(job.id, job.config, job.run_name):
            return {}
        try:
            row = con.execute(
                "SELECT o.digest,v.source,j.config_json,j.strategy_id,j.version_id FROM backtest_outputs o "
                "JOIN backtest_jobs j ON j.id=o.job_id LEFT JOIN strategy_versions v ON v.id=j.version_id "
                "WHERE j.id=? AND j.status=? AND j.run_name=?",
                (job.id, job.status, job.run_name)).fetchone()
            if not row:
                if research or decimal_job(job.id) or con.execute(
                        "SELECT 1 FROM backtest_outputs WHERE job_id=?", (job.id,)).fetchone():
                    return {}
                return None
            if decimal_job(job.id) and (
                    decode_config(row["config_json"]), row["strategy_id"], row["version_id"]
            ) != (job.config, job.strategy_id, job.version_id):
                return {}
            if (runs is None or runs.is_symlink() or not valid_job_id(job.id)
                    or not research and job.run_name != job.id):
                return {}
            digest, files = research_report.seal(runs / job.run_name, job, row["source"])
            if digest == row["digest"]:
                return files
        except (LookupError, OSError, ValueError, sqlite3.Error):
            return {}
        return {}

    def cancel(self, ident: str) -> bool:
        with self._connect() as con:
            cur = con.execute(
                "UPDATE backtest_jobs SET status='cancelled',finished_at=? "
                "WHERE id=? AND status IN ('queued','running')", (_now(), ident),
            )
        return cur.rowcount == 1

    def _strategy(self, row) -> ManagedStrategy:
        return ManagedStrategy(row["id"], row["name"], row["draft"], row["updated_at"],
                               parameter_specs(row["draft"]))

    @staticmethod
    def _job(row) -> BacktestJob:
        return BacktestJob(
            row["id"], row["strategy_id"], row["strategy_name"], row["version_id"],
            row["status"], decode_config(row["config_json"]), row["progress"], row["total"],
            row["current_session"], row["error"], row["run_name"], row["created_at"],
            row["started_at"], row["finished_at"],
        )


class BacktestQueue:
    def __init__(self, store: WorkbenchStore, warehouse: Path, runs: Path,
                 *, timeout_seconds: int = 21_600) -> None:
        self.store, self.warehouse, self.runs = store, Path(warehouse), Path(runs)
        self.timeout = timeout_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.store.recover_interrupted()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="backtest-queue")
        self._thread.start()

    def serve_forever(self) -> None:
        """Run the queue in the calling process for the dedicated worker unit."""
        self.store.recover_interrupted()
        self._loop()

    def stop(self) -> None:
        # 由同一队列线程负责 terminate、超时升级和回收，避免与 poll 竞态。
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            job = self.store.claim_next()
            if job is None:
                self._stop.wait(0.5)
                continue
            self._run(job)

    def _run(self, job: BacktestJob) -> None:
        deadline = time.monotonic() + self.timeout

        def guard():
            if self._stop.is_set():
                raise InterruptedError("队列停止")
            if time.monotonic() >= deadline:
                raise TimeoutError("回测超过最大运行时间")

        workspace = self.store.path.parent / "jobs" / job.id
        try:
            log_path = workspace / "run.log"
            if not valid_pricing(job.id, job.config):
                raise ValueError("工作台滑点版本不一致")
            if (not valid_job_id(job.id) or workspace.is_symlink() or workspace.parent.is_symlink()
                    or log_path.is_symlink() or self.runs.is_symlink()):
                raise ValueError("任务目录或日志无效")
            workspace.mkdir(parents=True, exist_ok=True)
            with log_path.open("x", encoding="utf-8") as stream:
                code = self._execute(job, stream, guard)
            current = self.store.job(job.id)
            if not current or current.status != "running":
                return
            guard()
            if code:
                raise ValueError(f"回测子进程异常退出（{code}）")
            if (current.config, current.version_id, current.strategy_id) != (
                    job.config, job.version_id, job.strategy_id):
                raise ValueError("任务配置已变化")
            research = job.config.get("entry_fill") == RESEARCH
            run = research_report.pending(self.runs, job.id) if research else self.runs / job.id
            self._publish_log(current, log_path, run=run)
            self.store._complete(current, self.runs, guard)
        except Exception as exc:
            self.store.finish(job.id, "interrupted" if self._stop.is_set() else "failed",
                              error=str(exc))

    def _execute(self, job: BacktestJob, stream, guard) -> int:
        command = [sys.executable, "-m", "qsys.backtest.worker", "--queue", "--db", str(self.store.path),
                   "--job", job.id, "--warehouse", str(self.warehouse),
                   "--runs", str(self.runs)]
        process = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, text=True)
        try:
            self.store.set_pid(job.id, process.pid)
            while True:
                guard()
                if (code := process.poll()) is not None:
                    return code
                current = self.store.job(job.id)
                if not current or current.status == "cancelled":
                    raise InterruptedError("回测已取消")
                self._stop.wait(0.25)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(5)

    def _publish_log(self, job: BacktestJob, log_path: Path, *, run: Path | None = None) -> None:
        if run is None:
            if job.run_name != job.id:
                raise ValueError("运行目录与任务不匹配")
            run = self.runs / job.run_name
        paths = research_report.members(run)
        if log_path.is_symlink() or not log_path.is_file() or log_path.stat().st_nlink != 1:
            raise ValueError("任务日志无效")
        log = run / "run.log"
        log.write_bytes(log_path.read_bytes())
        archive = run / f"{run.name}.zip"
        files = sorted((set(paths) | {log}) - {archive})
        # 与原始报告相同的 umask 和目录 ACL，避免临时文件的 0600 阻断 Web 读取。
        temp = run / f".{uuid.uuid4().hex}.tmp"
        stream = temp.open("xb")
        try:
            with stream:
                self._write_archive(stream, files)
            with zipfile.ZipFile(temp) as zf:
                if zf.testzip() or zf.namelist() != [p.name for p in files]:
                    raise ValueError("ZIP 核验失败")
                trace = run / "continuous_orders.json"
                if trace in files and zf.read(trace.name) != trace.read_bytes():
                    raise ValueError("逐单记录不一致")
            temp.replace(archive)
        finally:
            temp.unlink(missing_ok=True)

    @staticmethod
    def _write_archive(stream, files):
        with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in files:
                data = path.read_bytes()
                if (path.name != "continuous_orders.json"
                        and path.suffix.lower() in {".csv", ".json", ".txt", ".py", ".log"}
                        and not data.startswith(b"\xef\xbb\xbf")):
                    data = b"\xef\xbb\xbf" + data
                zf.writestr(path.name, data)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")
