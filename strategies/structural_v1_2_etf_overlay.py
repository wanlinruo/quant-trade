"""Structural V1.2 + 路线 A 双宽基 ETF 尾盘狙击 + 第 3 层逆回购（三层组合策略，#768）。

严格复用冻结的 Structural V1.2 主策略（不改原策略任何规则），在其外层组合：
- P0（09:25:10）：Structural V1.2 早盘首板选股（现金不足时优先腾挪已解锁路线 A ETF）
- P1（14:50）：路线 A 双宽基（510500.SH + 510300.SH）首次启动放量（前日<2%、当日≥3%、量≥1.2x）尾盘建仓，持有 5 日
- P2（14:55，可选）：剩余闲置现金 1 天期国债逆回购自动泊车（次日 09:00 可用）

默认仅用于回测与模拟盘（Paper）并行观察；实盘替换须待模拟盘验收与维护者授权。
"""

from pathlib import Path

from qsys.strategy.structural.selection import StructuralSelection
from qsys.strategy.structural.strategy import StructuralStrategy
from qsys.strategy.structural_etf_overlay import (
    RepoConfig,
    RouteAConfig,
    StructuralEtfOverlayStrategy,
)

PARAMETERS = {
    "require_auction_volume": {
        "type": "bool", "default": True, "label": "要求竞价成交量",
        "description": "继承 Structural V1.2 口径：缺少竞价量时是否拒绝候选标的",
    },
    "gate_enabled": {
        "type": "bool", "default": True, "label": "启用生态闸门",
        "description": "继承 Structural V1.2 S6/S7 生态闸门",
    },
    "auction_at": {
        "type": "str", "default": "09:25:10", "choices": ["09:30", "09:25:10"],
        "label": "竞价决策时刻",
        "description": "推荐 09:25:10 撮合后决策",
    },
    "entry_price_buffer": {
        "type": "float", "default": 0.03, "min": 0.0, "max": 0.2,
        "label": "保护价上浮", "description": "推荐 0.03",
    },
    "sizing_price_buffer": {
        "type": "float", "default": 0.005, "min": 0.0, "max": 0.2,
        "label": "定量价上浮", "description": "推荐 0.005",
    },
    "etf_overlay_enabled": {
        "type": "bool", "default": True, "label": "启用路线A双宽基尾盘狙击",
        "description": "关闭时退化为与 Structural V1.2 100% 等价策略",
    },
    "etf_symbols": {
        "type": "str", "default": "510500.SH,510300.SH",
        "label": "路线A宽基ETF列表",
        "description": "逗号分隔；同时触发各买 50% 上限，单只触发买 100% 上限",
    },
    "etf_max_cap": {
        "type": "float", "default": 0.80, "min": 0.1, "max": 0.95,
        "label": "路线A最大仓位上限", "description": "仅动用闲置现金，推荐 0.80",
    },
    "etf_hold_days": {
        "type": "int", "default": 5, "min": 1, "max": 10,
        "label": "路线A持有交易日数", "description": "实证最优为 5 个交易日",
    },
    "etf_parquet": {
        "type": "str", "default": "",
        "label": "ETF日线覆盖路径（留空则读受管仓库 etf_daily）",
        "description": "默认读取受管 warehouse/etf_daily；仅离线研究调试时才指定单文件覆盖路径",
    },
    "repo_enabled": {
        "type": "bool", "default": False, "label": "启用14:55第3层逆回购泊车（仅记账）",
        "description": "当前仅在策略状态中记录满千元闲置现金泊车，不发券商委托也不计利息，默认关闭",
    },
}


def create(deps):
    from qsys.data.etf_daily import EtfDailyStore

    params = deps.params or {}
    base = StructuralStrategy(
        StructuralSelection(
            deps.feed, deps.market, deps.query,
            require_auction_volume=bool(params.get("require_auction_volume", True)),
            gate_enabled=bool(params.get("gate_enabled", True)),
            capture_candidate_traces=True,
        ),
        calendar=deps.calendar,
    )
    raw_syms = str(params.get("etf_symbols", "510500.SH,510300.SH"))
    symbols = tuple(s.strip() for s in raw_syms.split(",") if s.strip())
    override = str(params.get("etf_parquet", "")).strip()
    if override:
        etf_source: Path | None = Path(override)
    elif deps.query is not None and hasattr(deps.query, "_wh"):
        etf_source = deps.query._wh.root
    else:
        etf_source = None
    return StructuralEtfOverlayStrategy(
        base,
        route_a=RouteAConfig(
            enabled=bool(params.get("etf_overlay_enabled", True)),
            symbols=symbols,
            hold_days=int(params.get("etf_hold_days", 5)),
            max_cap=float(params.get("etf_max_cap", 0.80)),
            etf_parquet=etf_source,
        ),
        repo=RepoConfig(enabled=bool(params.get("repo_enabled", False))),
        etf_store=EtfDailyStore(etf_source) if etf_source is not None else None,
    )
