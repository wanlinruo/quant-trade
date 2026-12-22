"""工作台 09:31 独立连续竞价与 09:32 近似研究证据（#924）。"""

from __future__ import annotations

import hashlib
import io
import json
import stat
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, time
from math import isfinite
from pathlib import Path

import polars as pl

from qsys.backtest.entry_fill import MinuteBar
from qsys.backtest.modes import MINUTES, MODEL_0932, RESEARCH
from qsys.core.types import Symbol
from qsys.data.query import WarehouseQuery, minute_partition_files

MODEL = "continuous-qmt-0931-v1"
# 2025 年度修复前 11928 股日，按 #108 去填充后剩 11886。
# 其中两日无下载原件。另 80 个坏日首两根即不合法，38 个聚宽覆盖日单独排除。
_QMT = "00a6b38b7f251f6cec3e4d27a3e849565e2447905071c6049e7b7795fef657c9"
_UNVERIFIED = {(date(2025, 9, 10), s) for s in ("000017.SZ", "000659.SZ")}
# 各目录内按路径排序，对相对路径、冒号、内容 SHA256 和换行做摘要。
# 已核定隔离表与 QMT 无交集，Tushare 无分区。变更后须重新验证。
_COVERAGE = {
    "joinquant_minute_bars": "07c01b8271d49985bffcbf94eff5bc0d2f77fa1d402363e4cbfa87658477ef63",
    "tushare_minute_bars": hashlib.sha256(b"").hexdigest(),
    "paid_minute_quarantine": "d80af5c450bdaa99e0594a5a4bb0333b150f9deb56f8ae342a37820a4aa72138",
}
_FIELDS = ("open", "high", "low", "close", "volume", "amount")


def is_target_stock(symbol: str) -> bool:
    """仅沪深 A 股代码段，排除基金、逆回购、B 股和北交所。"""
    return (
        (symbol.endswith(".SH") and symbol.startswith(("60", "68")))
        or (symbol.endswith(".SZ") and symbol.startswith(("00", "30")))
    )


def _parts(folder: Path, *, optional: bool = False) -> Iterator[Path]:
    # glob 会忽略部分 I/O 错误。仅允许整年无分区，拒绝链接和遍历中途消失的文件。
    try:
        mode = folder.lstat().st_mode
    except FileNotFoundError:
        if optional:
            return
        raise
    if not stat.S_ISDIR(mode):
        raise ValueError(f"无效分区目录 {folder.name}")
    for child in folder.iterdir():
        mode = child.lstat().st_mode
        if stat.S_ISDIR(mode):
            yield from _parts(child)
        elif not stat.S_ISREG(mode):
            raise ValueError(f"无效分区项 {child.name}")
        elif child.suffix == ".parquet":
            yield child


def _snapshot(root: Path) -> pl.DataFrame:
    base = root / "minute_bars"
    path = base / "year=2025" / "part.parquet"
    if (list(_parts(path.parent)) != [path]
            or minute_partition_files(base, date(2025, 1, 1), date(2025, 12, 31)) != [str(path)]):
        raise ValueError("QMT 有效分区不符")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != _QMT:
        raise ValueError("QMT 分区指纹不符")
    excluded = set(_UNVERIFIED)
    for dataset, expected in _COVERAGE.items():
        digest = hashlib.sha256()
        for part in sorted(_parts(root / dataset / "year=2025", optional=True)):
            data = part.read_bytes()
            digest.update(f"{part.relative_to(root)}:{hashlib.sha256(data).hexdigest()}\n".encode())
            if dataset == "joinquant_minute_bars":
                keys = pl.read_parquet(io.BytesIO(data), columns=["dt", "symbol"])
                excluded.update(keys.select(pl.col("dt").dt.date(), "symbol").unique().iter_rows())
        if digest.hexdigest() != expected:
            raise ValueError(f"{dataset} 覆盖或隔离指纹不符")
    # 不重新按路径打开文件。只使用收盘时刻 <= 09:31 的两根，不看后续行情。
    bars = pl.scan_parquet(io.BytesIO(raw)).filter(
        pl.col("dt").dt.time().is_in([time(9, 30), time(9, 31)])
    ).collect()
    if excluded:
        blocked = pl.DataFrame(sorted(excluded), schema=["day", "symbol"], orient="row")
        bars = bars.with_columns(pl.col("dt").dt.date().alias("day")).join(
            blocked, on=["day", "symbol"], how="anti"
        )
    return bars


def _validate(row: dict, *, auction: bool = False) -> None:
    o, h, low, c, lots, amount = (row[k] for k in _FIELDS)
    if not all(x is not None and isfinite(x) for x in (o, h, low, c, lots, amount)):
        raise ValueError("价量缺失或非有限")
    if not 0 < low <= min(o, c) <= max(o, c) <= h:
        raise ValueError("OHLC 非法")
    if auction and (low != h or lots <= 0):
        raise ValueError("09:30 竞价证据无效")
    if lots < 0 or amount < 0 or (lots == 0) != (amount == 0):
        raise ValueError("成交量额非法")


def _pair(frame: pl.DataFrame, moment: datetime, symbol: str) -> tuple[dict, dict]:
    opening = moment.replace(minute=30)
    pair = frame.filter(
        (pl.col("symbol") == symbol) & pl.col("dt").is_in([opening, moment])
    ).sort("dt")
    if pair.height != 2 or pair["dt"].to_list() != [opening, moment]:
        raise ValueError("独立 QMT 分钟缺失、重复或未核准")
    auction, bar = pair.select(*_FIELDS).to_dicts()
    for i, row in enumerate((auction, bar)):
        _validate(row, auction=i == 0)
        lots = row["volume"]
        # 集合成交金额含零股，手数取整的差值须不足一手。连续根按原始整手核算。
        shares = lots * 100
        tolerance = 99 if i == 0 else 0
        if not isinstance(lots, int) or not (
            row["low"] * (shares - tolerance) - 1e-6
            <= row["amount"] <= row["high"] * (shares + tolerance) + 1e-6
        ):
            raise ValueError("QMT 手数与成交额不符")
    return auction, bar


class ContinuousEvidence:
    """每次回测独享。保留原始行，成交和拒单通过 order_id 关联。"""

    def __init__(self, root: Path):
        self.root = root
        self._bars: pl.DataFrame | None = None
        self.inputs: dict[tuple[datetime, str], dict] = {}
        self.orders: list[dict] = []

    def resolve(self, moment: datetime, row: dict) -> MinuteBar:
        symbol = row["symbol"]
        # 原生行情的非撮合字段可能有 NaN。保留其字面值，避免归档时生成非法 JSON。
        record = {"canonical": {
            k: str(v) if isinstance(v, float) and not isfinite(v) else v
            for k, v in row.items()
        }}
        self.inputs[moment, symbol] = record
        source = row["source"]
        if source == "paid" and is_target_stock(symbol):
            try:
                if (moment.time() != time(9, 31) or row["ts"] != moment.replace(minute=30)
                        or row["visible_at"] != moment):
                    raise ValueError("付费首根时间不符")
                _validate(row)
                if moment.year != 2025:
                    raise ValueError("未核准该年度 QMT 分区")
                if self._bars is None:
                    self._bars = _snapshot(self.root)
                auction, row = _pair(self._bars, moment, symbol)
            except (ValueError, OSError, pl.exceptions.PolarsError) as exc:
                raise ValueError(f"{moment} {symbol} paid → QMT 连续竞价证据不足：{exc}") from exc
            record.update(qmt_0930=auction, qmt_0931=row)
            source = "qmt"
        return MinuteBar(row["open"], row["low"], row["volume"], source)

    def identity(self) -> dict:
        identity = {"model": MODEL}
        if self._bars is not None:
            identity.update(qmt_sha256=_QMT, **_COVERAGE)
        encoded = json.dumps([self.inputs[k] for k in sorted(self.inputs)], default=str, sort_keys=True, allow_nan=False)
        identity["inputs_sha256"] = hashlib.sha256(encoded.encode()).hexdigest()
        return identity

    def record(self, at, orders, minutes, volumes, cap, fills, rejects, decisions):
        filled = {f.order_id: f for f in fills}
        reasons = defaultdict(list)
        for r in rejects:
            reasons[r.order_id].append({"qty": r.qty, "reason": r.reason})
        used = defaultdict(int)
        for order in orders:
            s = order.symbol
            minute = minutes.get(s)
            fill = filled.get(order.order_id)
            decision = decisions.get(order.order_id)
            lots = volumes.get(s)
            self.orders.append({
                "order_id": order.order_id, "symbol": str(s), "at": at, "decision_at": order.created_at,
                **self.inputs.get((at, str(s)), {}),
                "source": minute.source if minute else None,
                "available_lots": lots, "limit": order.limit_price, "qty": order.qty,
                "cap_remaining": max(0, int(lots * 100 * cap) - used[s]) if lots is not None else 0,
                "pricing": decision.outcome if decision else None,
                "before_limit": decision.before_limit if decision else None,
                "decision_price": decision.price if decision else None,
                "fill_price": fill.price if fill else None, "fill_qty": fill.qty if fill else 0,
                "rejects": reasons[order.order_id],
            })
            if fill:
                used[s] += fill.qty


class ResearchEvidence(ContinuousEvidence):
    """09:32 规范行情独立留证。既不替换为 09:31，也不从混合首根反推。"""

    def __init__(self, root: Path, version: str, params: dict, jq_compat: bool):
        super().__init__(root)
        self.context = dict(strategy_version=version, params=dict(params), jq_compat=jq_compat)

    def identity(self) -> dict:
        return {
            **super().identity(), **self.context, "model": MODEL_0932,
            "minute_at": MINUTES[RESEARCH].isoformat(), "research_only": True,
        }

    def load(self, query: WarehouseQuery, day: date, at: time, symbols) -> dict[Symbol, MinuteBar]:
        if at != MINUTES[RESEARCH]:
            raise ValueError("研究撮合时刻必须为 09:32")
        moment = datetime.combine(day, at)
        requested = {str(s): s for s in symbols}
        if not requested:
            return {}
        visible = query.visible_minutes(list(requested), moment)
        result = {}
        for s in requested:
            self.inputs[moment, s] = {"missing": True, "symbol": s, "at": moment}
        for row in visible.iter_rows(named=True):
            s, source = row["symbol"], row["source"]
            try:
                if s not in requested or requested[s] in result:
                    raise ValueError("非请求标的或重复可见行")
                if source not in ("paid", "qmt", "joinquant"):
                    raise ValueError("未知来源")
                ts = moment.replace(minute=31) if source == "paid" else moment
                if row["ts"] != ts or row["visible_at"] != moment:
                    raise ValueError("标注时刻与可见时刻不符")
                _validate(row)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"{moment} {s} {source} 研究分钟异常：{exc}") from exc
            self.inputs[moment, s] = {"canonical": row}
            result[requested[s]] = MinuteBar(row["open"], row["low"], row["volume"], source)
        return result
