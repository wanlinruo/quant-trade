"""单交易日收盘输入的隔离联调。仅供测试，不能据此授予正式榜资格。

调用者保证目录私有稳定、所有写入经同一入口、同步回调和原始记录清单可信完整。
恢复前须确认旧进程与子任务均已终止，新批次完整重写，不接续中断的写入。
"""

import fcntl
import hashlib
import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from uuid import uuid4

from qsys.data.board.collector_cli import Collector
from qsys.data.board.reconcile_evidence import check_close_inputs
from qsys.data.board.sector_generation import Generation, Unavailable, _transaction
from qsys.data.board.store import BoardStore
from qsys.data.pipeline.sync_attempts import check_attempts
from qsys.data.query import WarehouseQuery
from qsys.data.storage import Warehouse


def _require(ok: bool) -> None:
    if not ok:
        raise Unavailable("同步代次、路径或收盘证据不符")


def _private(path: Path, mode: int) -> None:
    info = path.lstat()
    _require(path.is_absolute() and path.resolve(strict=True) == path
             and info.st_uid == os.geteuid() and info.st_mode == mode
             and (stat.S_ISDIR(mode) or info.st_nlink == 1))


@dataclass(frozen=True)
class SyncGate:
    root: Path
    session: date

    @property
    def directory(self) -> Path:
        return self.root / "sync-gate"

    @property
    def database(self) -> Path:
        return self.directory / "gate.sqlite3"

    def initialize(self) -> None:
        _private(self.root, stat.S_IFDIR | 0o700)
        self.directory.mkdir(mode=0o700)
        for path in (self.directory / "writer.lock", self.database):
            path.touch(mode=0o600, exist_ok=False)
        with self._exclusive(), _transaction(self.database, write=True) as con:
            con.execute("CREATE TABLE scope(day TEXT NOT NULL)")
            con.execute("INSERT INTO scope VALUES(?)", (self.session.isoformat(),))
            con.execute("""CREATE TABLE batches(
                n INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE, run TEXT NOT NULL UNIQUE,
                started TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('writing','pending','checked')),
                finished TEXT, source TEXT UNIQUE, digest TEXT, recorded TEXT, version TEXT
            )""")

    @contextmanager
    def _exclusive(self):
        _private(self.root, stat.S_IFDIR | 0o700)
        _private(self.directory, stat.S_IFDIR | 0o700)
        lock = self.directory / "writer.lock"
        for path in (lock, self.database):
            _private(path, stat.S_IFREG | 0o600)
        for extra in self.directory.iterdir():
            if extra not in (lock, self.database):
                _require(extra.name == "gate.sqlite3-journal")
                _private(extra, stat.S_IFREG | 0o600)
        with lock.open("rb") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield

    def _latest(self, con):
        _require(con.execute("SELECT day FROM scope").fetchall() == [(self.session.isoformat(),)])
        # 不因最后一行意外丢失而重新认领旧代次。
        count, highest = con.execute("SELECT count(*),coalesce(max(n),0) FROM batches").fetchone()
        sequence = con.execute("SELECT seq FROM sqlite_sequence WHERE name='batches'").fetchall()
        _require(count == highest and sequence == ([(highest,)] if highest else []))
        return con.execute("SELECT n,token,phase FROM batches ORDER BY n DESC LIMIT 1").fetchone()

    def current(self) -> tuple[Generation, str]:
        with self._exclusive(), _transaction(self.database, write=False) as con:
            row = self._latest(con)
            _require(row is not None)
            return Generation(*row[:2]), row[2]

    def sync(self, run: str, started: datetime, write: Callable[[Warehouse], tuple[str, bytes]],
             *, recover: Generation | None = None) -> Generation:
        """先提交失效，再调用同步。失败保留 writing，恢复必须显式匹配且另起批次。"""
        _require(started.tzinfo is None and started.date() == self.session and not started.microsecond
                 and re.fullmatch(f"tushare-sync-{started:%H%M%S}-[1-9][0-9]{{0,11}}", run) is not None)
        with self._exclusive():
            with _transaction(self.database, write=True) as con:
                old = self._latest(con)
                if old and old[2] == "writing":
                    _require(recover == Generation(*old[:2]))
                else:
                    _require(recover is None and (not old or old[2] in ("pending", "checked")))
                for s, f, r in con.execute("SELECT started,finished,recorded FROM batches"):
                    _require(all(started > datetime.fromisoformat(t) for t in (s, f, r) if t is not None))
                gen = Generation(old[0] + 1 if old else 1, uuid4().hex)
                con.execute("INSERT INTO batches(n,token,run,started,phase) VALUES(?,?,?,?,'writing')",
                            (gen.number, gen.token, run, started.isoformat()))
                _require(self._latest(con) == (gen.number, gen.token, "writing"))

            source, raw = write(Warehouse(self.root / "warehouse"))
            attempt = check_attempts(self.session, first_day=self.session,
                                     cutoff=datetime.combine(self.session, time.max),
                                     inventory=(source,), records={source: raw})
            _require(attempt.status == "candidate_consistent" and attempt.run_id == run
                     and attempt.started_at == started.isoformat() and attempt.finished_at is not None)
            with _transaction(self.database, write=True) as con:
                _require(self._latest(con) == (gen.number, gen.token, "writing"))
                con.execute("""UPDATE batches SET phase='pending',finished=?,source=?,digest=?
                               WHERE n=?""", (attempt.finished_at.isoformat(), source,
                                               hashlib.sha256(raw).hexdigest(), gen.number))
                _require(self._latest(con) == (gen.number, gen.token, "pending"))
            return gen

    def reconcile(self, gen: Generation, records: Mapping[str, bytes], now: datetime) -> str:
        """同一锁内重做对账并回读收盘投影。任一环节失败，仍须从 pending 重新对账。"""
        with self._exclusive():
            with _transaction(self.database, write=False) as con:
                _require(self._latest(con) == (gen.number, gen.token, "pending"))
                run, started, finished, source = con.execute(
                    "SELECT run,started,finished,source FROM batches WHERE n=?", (gen.number,)
                ).fetchone()
                receipts = con.execute("SELECT source,digest FROM batches WHERE digest IS NOT NULL").fetchall()
            _require(source in dict(receipts))
            raw = dict(records)
            _require(all(type(v) is bytes for v in raw.values()))
            _require(all(p in raw and hashlib.sha256(raw[p]).hexdigest() == h for p, h in receipts))
            inputs = dict(first_day=self.session, cutoff=now, inventory=tuple(raw), records=raw)
            attempt = check_attempts(self.session, **inputs)
            _require(attempt.status == "candidate_consistent" and attempt.run_id == run
                     and attempt.started_at == started and attempt.sources == (source,)
                     and attempt.finished_at == datetime.fromisoformat(finished)
                     and now.date() == self.session and now.replace(microsecond=0) > attempt.finished_at)
            warehouse = Warehouse(self.root / "warehouse")
            store = BoardStore(self.root)
            lock = self.root / "warehouse.lock"
            for path in (store.path, lock):
                info = path.lstat()
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            query = WarehouseQuery(warehouse, allow_temp=False)
            with closing(query._con):
                collector = Collector(store, query, None, None, "unused", lock=lock, lock_timeout_s=0)
                _require(collector.reconcile_day(self.session, now) is True)
            result = check_close_inputs(self.session, warehouse=warehouse, board_path=store.path,
                                        lock=lock, **inputs)
            _require(result.status == "consistent" and result.close_checked
                     and result.attempt == attempt and result.reconciled_at == now)
            payload = [self.session.isoformat(), gen.number, gen.token, run, started, finished,
                       now.isoformat(), result.differences,
                       sorted((p, hashlib.sha256(v).hexdigest()) for p, v in raw.items())]
            version = hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()
            with _transaction(self.database, write=True) as con:
                _require(self._latest(con) == (gen.number, gen.token, "pending"))
                con.execute("UPDATE batches SET phase='checked',recorded=?,version=? WHERE n=?",
                            (now.isoformat(), version, gen.number))
                _require(self._latest(con) == (gen.number, gen.token, "checked"))
            return version

    def verify(self, gen: Generation, version: str) -> None:
        """仅验证本实验的最新收盘核验身份，不提供业务数据读取租约。"""
        with self._exclusive(), _transaction(self.database, write=False) as con:
            _require(self._latest(con) == (gen.number, gen.token, "checked"))
            _require(re.fullmatch("[0-9a-f]{64}", version) is not None and con.execute(
                "SELECT version FROM batches WHERE n=?", (gen.number,)
            ).fetchone() == (version,))
