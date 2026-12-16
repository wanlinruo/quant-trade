"""Issue #230 所需的另类数据指标。"""

from __future__ import annotations

from qsys.data import schema
from qsys.data.catalog.types import (
    UNCOVERED,
    Computed,
    Direct,
    Kind,
    Metric,
    MetricStatus,
    Validity,
)

DATASETS = frozenset({"moneyflow_daily", "block_trade_daily", "etf_daily", "etf_minute_bars"})

_MEANINGS = {
    "symbol": "规范证券代码",
    "dt": "资金流所属交易日",
    "buy_sm_vol": "小单主动买入成交量（手）",
    "buy_sm_amount": "小单主动买入成交额（元）",
    "sell_sm_vol": "小单主动卖出成交量（手）",
    "sell_sm_amount": "小单主动卖出成交额（元）",
    "buy_md_vol": "中单主动买入成交量（手）",
    "buy_md_amount": "中单主动买入成交额（元）",
    "sell_md_vol": "中单主动卖出成交量（手）",
    "sell_md_amount": "中单主动卖出成交额（元）",
    "buy_lg_vol": "大单主动买入成交量（手）",
    "buy_lg_amount": "大单主动买入成交额（元）",
    "sell_lg_vol": "大单主动卖出成交量（手）",
    "sell_lg_amount": "大单主动卖出成交额（元）",
    "buy_elg_vol": "特大单主动买入成交量（手）",
    "buy_elg_amount": "特大单主动买入成交额（元）",
    "sell_elg_vol": "特大单主动卖出成交量（手）",
    "sell_elg_amount": "特大单主动卖出成交额（元）",
    "net_mf_vol": "基于 L2 主动买卖单计算的净流入量（手）",
    "net_mf_amount": "基于 L2 主动买卖单计算的净流入额（元）；不能由大小单金额简单相减",
}


def _metrics() -> list[Metric]:
    out: list[Metric] = []
    for column in schema.MONEYFLOW_DAILY.names:
        field = {"symbol": "ts_code", "dt": "trade_date"}.get(column, column)
        multiplier = 10_000.0 if column.endswith("_amount") else 1.0
        out.append(Metric(
            id=f"moneyflow_daily.{column}",
            kind=Kind.DIRECT,
            validity=Validity.SESSION,
            status=MetricStatus.ACTIVE,
            meaning=_MEANINGS[column],
            lineage=Direct(
                "tushare.moneyflow", field, multiplier,
                note="源成交额单位为万元；落库统一换算为元"
                if multiplier != 1.0 else None,
            ),
            checks=(("B1.moneyflow_calendar",) if column == "dt" else
                    UNCOVERED("完整交易日替换、唯一键及存储契约验证")),
            ext_consumers=("首板研究",),
        ))
    return out


_BLOCK_MEANINGS = {
    "symbol": "规范证券代码",
    "dt": "大宗交易所属交易日",
    "seq": "该交易日内按（代码、价、量、额、买方、卖方）确定性排序后的序号，仅作行身份",
    "price": "成交价（元/股）",
    "vol": "成交量（万股，源单位，不换算）",
    "amount": "成交额（元）",
    "buyer": "买方营业部",
    "seller": "卖方营业部",
}


def _block_trade_metrics() -> list[Metric]:
    out: list[Metric] = []
    for column in schema.BLOCK_TRADE_DAILY.names:
        if column == "seq":
            lineage = Computed(
                ("block_trade_daily.symbol", "block_trade_daily.dt"),
                "同一交易日内按 (symbol, price, vol, amount, buyer, seller) 排序后的 0 起序号",
            )
            kind = Kind.DERIVED
        else:
            field = {"symbol": "ts_code", "dt": "trade_date"}.get(column, column)
            multiplier = 10_000.0 if column == "amount" else 1.0
            lineage = Direct(
                "tushare.block_trade", field, multiplier,
                note="源成交额单位为万元；落库换算为元" if multiplier != 1.0 else None,
            )
            kind = Kind.DIRECT
        out.append(Metric(
            id=f"block_trade_daily.{column}",
            kind=kind,
            validity=Validity.SESSION,
            status=MetricStatus.ACTIVE,
            meaning=_BLOCK_MEANINGS[column],
            lineage=lineage,
            checks=UNCOVERED("整天替换、空响应不写及存储契约验证"),
            ext_consumers=("A1 量纲规则（#608）",),
        ))
    return out


_ETF_DAILY_MEANINGS = {
    "symbol": "规范 ETF 代码",
    "name": "受管 ETF 中文名",
    "dt": "交易日",
    "open": "未复权开盘价（元）",
    "high": "未复权最高价（元）",
    "low": "未复权最低价（元）",
    "close": "未复权收盘价（元）",
    "pre_close": "未复权前收盘价（元）",
    "volume": "成交量（股；源手数 ×100）",
    "amount": "成交额（元；源千元 ×1000）",
    "adj_factor": "Tushare 基金复权因子（可空）",
}

_ETF_MINUTE_MEANINGS = {
    "symbol": "规范 ETF 代码",
    "dt": "分钟收盘时刻（PIT 可见时刻）",
    "open": "未复权分钟开盘价（元）",
    "high": "未复权分钟最高价（元）",
    "low": "未复权分钟最低价（元）",
    "close": "未复权分钟收盘价（元）",
    "volume": "分钟成交量（手）",
    "amount": "分钟成交额（元）",
}


def _etf_daily_metrics() -> list[Metric]:
    out: list[Metric] = []
    for column in schema.ETF_DAILY.names:
        if column == "adj_factor":
            lineage = Direct("tushare.fund_adj", "adj_factor", 1.0)
        elif column == "name":
            lineage = Computed(("etf_daily.symbol",), "受管 ETF 静态名称映射")
        else:
            field = {"symbol": "ts_code", "dt": "trade_date", "volume": "vol"}.get(column, column)
            multiplier = 100.0 if column == "volume" else (1000.0 if column == "amount" else 1.0)
            lineage = Direct("tushare.fund_daily", field, multiplier)
        out.append(Metric(
            id=f"etf_daily.{column}",
            kind=Kind.DERIVED if column == "name" else Kind.DIRECT,
            validity=Validity.SESSION,
            status=MetricStatus.ACTIVE,
            meaning=_ETF_DAILY_MEANINGS[column],
            lineage=lineage,
            checks=UNCOVERED("按年分区幂等合并、唯一键及与分钟线量对账"),
            ext_consumers=("三层ETF叠加策略（#768/#771）",),
        ))
    return out


def _etf_minute_metrics() -> list[Metric]:
    out: list[Metric] = []
    for column in schema.ETF_MINUTE_BARS.names:
        out.append(Metric(
            id=f"etf_minute_bars.{column}",
            kind=Kind.DIRECT,
            validity=Validity.SESSION,
            status=MetricStatus.ACTIVE,
            meaning=_ETF_MINUTE_MEANINGS[column],
            lineage=Direct("qmt.minute", column, 1.0),
            checks=UNCOVERED("首笔前0量填充剔除及与etf_daily逐日成交量对账"),
            ext_consumers=("三层ETF叠加策略回测（#768/#771）",),
        ))
    return out


METRICS: tuple[Metric, ...] = tuple(
    _metrics() + _block_trade_metrics() + _etf_daily_metrics() + _etf_minute_metrics()
)
