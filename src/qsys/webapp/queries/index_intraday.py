"""指数分时读取（#675）：只读健康库 market_index_samples，不从当前价生成曲线。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from qsys.ops.health import SHANGHAI
from qsys.ops.market_index_watch import INDEX_INTERVAL_S
from qsys.webapp.contracts.market import IndexIntraday, IndexPoint

SSE = "000001.SH"
UNCONFIGURED = "健康观察库未配置，指数分时不可用"


def index_intraday(health, day: date, symbol: str = SSE, *, closed: bool = False) -> tuple[IndexIntraday | None, str | None]:
    """返回 (分时, 缺失原因)。读不到、当日没有采样时只给原因，不补点。"""
    if health is None:
        return None, UNCONFIGURED
    start = datetime.combine(day, time.min, SHANGHAI)
    try:
        rows = health.index_samples(start, start + timedelta(days=1), symbol)
    except Exception as exc:  # noqa: BLE001
        return None, f"指数分时读取失败：{type(exc).__name__}"
    points = []
    for r in rows:
        at = datetime.fromisoformat(str(r["snapshot_at_utc"]))
        if at.tzinfo is None or at.astimezone(SHANGHAI).date() != day:
            continue
        points.append(IndexPoint(at=at, price=float(r["price"]), change_pct=float(r["change_pct"])))
    if not points:
        if closed and not rows:
            return None, None  # 仅表示休市无需采样，不证明底层存储健康
        return None, f"{day} 没有指数分时采样（观察器只在交易日 09:15–15:05 采样，#675）"
    last = points[-1]
    prev_close = last.price / (1 + last.change_pct) if last.change_pct > -1 else None
    return IndexIntraday(symbol=symbol, name=str(rows[-1]["name"]), session=day,
                         interval_seconds=int(INDEX_INTERVAL_S), prev_close=prev_close, points=points), None
