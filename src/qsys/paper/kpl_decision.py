"""KPL 模拟盘竞价输入。只旁录已有请求，在事件提交之后独占发布。"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

import structlog

from qsys.backtest.workbench import version_id_for
from qsys.ops.trading_chain import _KPL_STRATEGY_ID, _KPL_VERSION_ID
from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ, compute_payload_sha256, validate_managed_path, verify_premarket_chain,
)
from qsys.strategy.kpl_auction_resonance import (
    AUCTION_DECIDE_TIME, AUCTION_SAMPLE_TIMES, KplAuctionResonanceStrategy,
)

ROOT = Path("/data/qsys/kpl-shadow")
ACCOUNT_DIGEST = "057f22bc4569e3153bd6015092fdcc2f1bdef2b0787633ece98c012252bdf232"
POINTS = (*AUCTION_SAMPLE_TIMES, AUCTION_DECIDE_TIME)
log = structlog.get_logger(__name__)


def account_digest(ident):
    return hashlib.sha256(("kpl-paper:" + ident).encode()).hexdigest()


def recorder_for(account, strategy, source):
    if (account.strategy_id != _KPL_STRATEGY_ID or account.version_id != _KPL_VERSION_ID
            or account_digest(account.id) != ACCOUNT_DIGEST
            or type(strategy) is not KplAuctionResonanceStrategy
            or strategy._book != "expanded" or strategy._shadow_root != ROOT
            or version_id_for(account.strategy_id, source) != account.version_id):
        return None
    return Recorder(ROOT)


def _publish(root, day, payload):
    if root.resolve(strict=True) != root:
        raise ValueError("决策目录不规范")
    path = validate_managed_path(root, f"live/decision_{day:%Y%m%d}.json")
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > 16 * 1024**2:
        raise ValueError("决策快照过大")
    # 逐级固定目录，所有写操作仅相对于已打开的 live 目录。
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open("/", flags)
        stack.callback(os.close, directory)
        for part in path.parent.parts[1:]:
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        pending = f".decision-{day:%Y%m%d}.pending"
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as tmp:
                tmp.write(encoded)
                tmp.flush()
                os.fsync(tmp.fileno())
                identity = os.fstat(tmp.fileno())
                if not os.path.samestat(identity, os.stat(pending, dir_fd=directory, follow_symlinks=False)):
                    raise ValueError("临时文件已替换")
            os.link(pending, path.name, src_dir_fd=directory, dst_dir_fd=directory,
                    follow_symlinks=False)
        except Exception:
            os.unlink(pending, dir_fd=directory)
            raise
        # 链接后若目录同步失败，保留同 inode 的 pending，禁止复核和自动重试。
        os.fsync(directory)
        os.unlink(pending, dir_fd=directory)
    log.info("kpl.decision_saved", session=str(day), bytes=len(encoded),
             sha256=hashlib.sha256(encoded).hexdigest())


class Recorder:
    def __init__(self, root):
        self.root = root
        self.day = None
        self.events = []
        self.active = None

    def start(self, moment):
        self.active = None
        if moment.time() not in POINTS:
            return
        if self.day != moment.date():
            self.events.clear()
            self.day = moment.date()
        self.active = {"point": moment.time().isoformat(), "calls": []}

    def read(self, kind, fn, *args):
        event = self.active
        if event is None:
            return fn(*args)
        start = datetime.now(BJ_TZ)
        value = None
        failed = True
        try:
            value = fn(*args)
            failed = False
            return value
        finally:
            # 仅留本次结果的引用，避免在两次取价之间序列化或重复获取行情。
            event["calls"].append((kind, start, datetime.now(BJ_TZ), value, failed, args))

    @staticmethod
    def _call(kind, start, end, value, failed, args):
        data = None
        if value is not None:
            if kind == "pool":
                data = [[s, q.model_dump(mode="json")] for s, q in value.items()]
            elif kind == "themes":
                data = {"published_at": value.published_at.isoformat(),
                        "quotes": [[s, q.model_dump(mode="json")] for s, q in value.quotes.items()]}
            else:
                data = list(value.items())
        return dict(kind=kind, started=start.isoformat(), returned=end.isoformat(),
                    failed=failed, data=data, symbols=list(args[0]) if args else None,
                    day=str(args[1]) if kind == "limits" else None)

    def committed(self, key, strategy):
        event, self.active = self.active, None
        if event is None:
            return
        event["event_key"] = key
        self.events.append(event)
        if event["point"] != AUCTION_DECIDE_TIME.isoformat():
            return
        events, self.events = self.events, []
        if [e["event_key"] for e in events] != [f"{self.day}:checkpoint:{t}" for t in POINTS]:
            raise ValueError("缺少已提交的采样事件")
        snapshot = strategy._snapshot
        output = strategy._today_live_payload
        if not snapshot or not output or output["session"] != self.day.isoformat():
            raise ValueError("没有当日决策")
        ok, _, entry = verify_premarket_chain(self.root, session=self.day)
        if not ok or not entry or entry["snapshot_sha256"] != compute_payload_sha256(snapshot):
            raise ValueError("实际盘前输入与冻结链不一致")
        for item in events:
            item["calls"] = [self._call(*call) for call in item["calls"]]
        data = dict(schema=1, account_digest=ACCOUNT_DIGEST, session=str(self.day), strategy_id=_KPL_STRATEGY_ID,
                    version_id=_KPL_VERSION_ID, chain_hash=entry["chain_hash"],
                    events=events, decision=output)
        _publish(self.root, self.day, {"payload": data, "sha256": compute_payload_sha256(data)})
