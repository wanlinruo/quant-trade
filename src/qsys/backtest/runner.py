"""CLI 与工作台共用的标准 A 股回测装配。"""

from __future__ import annotations

import shutil
from dataclasses import asdict
from datetime import date, datetime, time
from pathlib import Path
from typing import Callable, Mapping, Sequence

import polars as pl

from qsys.backtest.artifacts import write_run
from qsys.backtest.corporate import CorporateAction
from qsys.backtest.coverage import validate_minute_coverage
from qsys.backtest.engine import BacktestEngine
from qsys.backtest.entry_fill import EntryFill, EntryFillMode, MinuteBar
from qsys.backtest.fees import (
    ACCOUNT_COMMISSION_RATE,
    ACCOUNT_MIN_COMMISSION,
    AShareFeeModel,
)
from qsys.backtest.metrics import compute_metrics
from qsys.backtest.slippage import FixedRateSlippage
from qsys.core.types import Symbol
from qsys.data.cutover import CutoverConfig, CutoverMarketData, FacadeMode
from qsys.markets.ashare import ashare_pipeline
from qsys.strategy.deps import build_deps, intraday_quotes
from qsys.strategy.loader import load_strategy
from qsys.strategy.parameters import parameter_specs_from_file, validate_parameters


def price_limit_loader(query) -> Callable[[date, date], dict[date, dict[Symbol, tuple[float, float]]]]:
    """回测撮合用的当日直取涨跌停价（price_limits_daily，Tushare stk_limit）。

    缺行的股-日不出现在结果里，撮合按「买单拒绝、卖单放行」处理（D-19）。
    """
    market_data = CutoverMarketData(query, CutoverConfig.from_env())

    def load(start: date, end: date) -> dict[date, dict[Symbol, tuple[float, float]]]:
        from qsys.data.etf_daily import etf_price_limits

        frame = market_data.price_limits(None, start, end).filter(
            pl.col("limit_up").is_not_null() & pl.col("limit_down").is_not_null()
        )
        out: dict[date, dict[Symbol, tuple[float, float]]] = {}
        for row in frame.iter_rows(named=True):
            out.setdefault(row["dt"], {})[Symbol.parse(row["symbol"])] = (
                float(row["limit_up"]), float(row["limit_down"])
            )
        # 场内 ETF 不在 Tushare stk_limit 中；按受管 etf_daily.pre_close 补充交易所涨跌停价，
        # 不放宽 PriceLimitConstraint 对个股的直取要求。
        etf_frame = query.etf_daily(None, start, end).filter(
            pl.col("pre_close").is_not_null() & (pl.col("pre_close") > 0)
        )
        for row in etf_frame.iter_rows(named=True):
            sym = Symbol.parse(row["symbol"])
            day_map = out.setdefault(row["dt"], {})
            if sym not in day_map:
                day_map[sym] = etf_price_limits(str(row["symbol"]), float(row["pre_close"]))
        return out

    return load


ENTRY_FILL_MODES = ("open", "continuous")
ENTRY_FILL_LABELS = {
    "open": "开盘价成交（原口径）",
    "continuous": "连续竞价判定（09:31 分钟线）",
}


def entry_fill_rule(mode: str) -> EntryFill | None:
    """网页回测的竞价入场口径。

    ``open`` 为原口径（开盘价 + 通用滑点，不配入场规则）；
    ``continuous`` 按 09:31 分钟线判定限价能否成交，缺分钟线拒单
    （研究文档第 6 节的推荐口径）。
    """
    if mode == "open":
        return None
    if mode == "continuous":
        return EntryFill(EntryFillMode.CONTINUOUS, slippage=0.005, fallback_on_missing=False)
    raise ValueError(f"未知的竞价入场口径：{mode}")


def _validate_minute_volume(frame: pl.DataFrame, moment: datetime) -> None:
    volume = pl.col("volume")
    if "volume" not in frame.columns or frame.filter(
        volume.is_null() | ~volume.is_finite() | (volume < 0)
    ).height:
        raise ValueError(f"{moment} 分钟成交量缺失或非法")


def entry_minute_loader(
    market_data, *, with_volume=False,
) -> Callable[[date, time, Sequence[Symbol]], dict[Symbol, MinuteBar]]:
    """竞价入场连续竞价口径用的分钟线：取标注为 `at`（bar 收盘时刻）的那一根。

    只认该时刻本身的 bar；没有就不给，由入场口径拒单并计数——不拿别的分钟冒充。
    """

    def load(session: date, at: time, symbols: Sequence[Symbol]) -> dict[Symbol, MinuteBar]:
        if not symbols:
            return {}
        moment = datetime.combine(session, at)
        frame = market_data.minute_bars([str(s) for s in symbols], moment, moment).filter(
            pl.col("dt") == moment
        )
        if frame["symbol"].is_duplicated().any():
            raise ValueError(f"{moment} 同一证券存在重复分钟线")
        if with_volume:
            _validate_minute_volume(frame, moment)
        frame = frame.filter(
            pl.col("open").is_finite() & (pl.col("open") > 0)
            & pl.col("low").is_finite() & (pl.col("low") > 0)
        )
        return {
            Symbol.parse(row["symbol"]): MinuteBar(
                float(row["open"]), float(row["low"]), row.get("volume") if with_volume else None,
                "qmt" if with_volume else None,
            )
            for row in frame.iter_rows(named=True)
        }

    return load


def standard_entry_minute_loader(query, market_data: CutoverMarketData, *, with_volume=False):
    """工作台和 CLI 共用，规范表按可见时间读取，并保留股票分区完整性检查。"""
    if market_data.config.mode is FacadeMode.CANONICAL:
        return _visible_loader(query.historical_minute_bars, with_volume=with_volume)
    return entry_minute_loader(market_data, with_volume=with_volume)


def visible_entry_minute_loader(
    query,
) -> Callable[[date, time, Sequence[Symbol]], dict[Symbol, MinuteBar]]:
    """Load the canonical bar that becomes visible exactly at ``at``.

    Provider timestamps are not interchangeable: the paid first continuous
    minute is labelled 09:30 but visible at 09:31, while QMT labels it 09:31.
    Delayed-entry research must therefore key on canonical ``visible_at``.
    """

    return _visible_loader(query.bar_minute_1m)


def _visible_loader(read_bars, *, with_volume=True):
    def load(session: date, at: time, symbols: Sequence[Symbol]) -> dict[Symbol, MinuteBar]:
        if not symbols:
            return {}
        moment = datetime.combine(session, at)
        visible = read_bars(
            [str(symbol) for symbol in symbols],
            datetime.combine(session, time(9, 30)), moment,
            columns=("symbol", "ts", "open", "low", "visible_at") + (("volume", "source") if with_volume else ()),
        ).filter((pl.col("visible_at") == moment) & (pl.col("ts") <= moment))
        if visible["symbol"].is_duplicated().any():
            raise ValueError(f"{moment} 同一证券存在重复可见分钟线")
        if with_volume and ("volume" in visible.columns or "source" in visible.columns):
            _validate_minute_volume(visible, moment)
        valid = visible.filter(
            pl.col("open").is_finite() & (pl.col("open") > 0)
            & pl.col("low").is_finite() & (pl.col("low") > 0)
        )
        return {
            Symbol.parse(row["symbol"]): MinuteBar(
                float(row["open"]), float(row["low"]), row.get("volume"),
                row.get("source") if with_volume else None,
            )
            for row in valid.iter_rows(named=True)
        }

    return load


def execute_backtest(
    strategy_file: Path, *, start: date, end: date, cash: float,
    warehouse: Path, out_dir: Path, params: Mapping[str, object] | None = None,
    jq_compat: bool = False, progress: Callable[[int, int, date], None] | None = None,
    strategy_source: str | None = None, entry_fill: str = "open",
    entry_rule: EntryFill | None = None,
    entry_minutes: Callable[
        [date, time, Sequence[Symbol]], dict[Symbol, MinuteBar]
    ] | None = None,
) -> Path:
    if start > end:
        raise ValueError("开始日期不能晚于结束日期")
    if cash <= 0:
        raise ValueError("初始资金必须大于 0")
    typed = validate_parameters(parameter_specs_from_file(strategy_file), params or {})
    deps, query, calendar, sessions, universe, boards = build_deps(warehouse, typed)
    requested = calendar.sessions_in_range(start, end)
    if not requested:
        raise ValueError("所选区间没有可用交易日数据")
    strategy = load_strategy(strategy_file, deps)

    fees, slippage, cost_label = cost_model(jq_compat)
    if entry_rule is not None and entry_fill != "open":
        raise ValueError("entry_rule and non-default entry_fill cannot be combined")
    entry = entry_rule if entry_rule is not None else entry_fill_rule(entry_fill)
    market_data = CutoverMarketData(query, CutoverConfig.from_env())
    # 当使用仓库默认分钟加载器（entry_minutes is None）且入场口径为连续竞价时，Worker 端强制复核仓库分钟覆盖；
    # 若调用方显式注入内存 entry_minutes（单测/离线回放），则由注入方自行保证分钟数据源。
    entry_needs_minute = (
        entry is not None and entry.mode is EntryFillMode.CONTINUOUS and entry_minutes is None
    )

    def validate_schedule(checkpoints, auction_at):
        if not checkpoints and not entry_needs_minute:
            return
        covered_days = market_data.intraday_days()
        bounds = (min(covered_days), max(covered_days)) if covered_days else None
        if checkpoints and entry_needs_minute:
            reason = "策略声明了盘中检查点且选择了连续竞价入场（09:31 分钟线）"
        elif checkpoints:
            reason = "策略声明了盘中检查点"
        else:
            reason = "选择了连续竞价入场（09:31 分钟线）"
        validate_minute_coverage(
            start, end, bounds, calendar=calendar, covered_days=covered_days,
            reason=reason,
        )
    result = BacktestEngine(
        strategy, feed=deps.feed, calendar=calendar, universe=universe,
        initial_cash=cash, pipeline=ashare_pipeline(), fees=fees, slippage=slippage,
        price_limits=price_limit_loader(query),
        intraday=intraday_quotes(deps.market), market=deps.market,
        corporate_actions=corporate_actions(query, start, end),
        boards={Symbol.parse(k): v for k, v in boards.items()},
        params={"strategy": type(strategy).__name__, **typed}, progress=progress,
        schedule_validator=validate_schedule,
        entry_fill=entry,
        entry_minutes=(
            entry_minutes or standard_entry_minute_loader(query, market_data, with_volume=True)
            if entry is not None else None
        ),
    ).run(start, end)

    benchmark = benchmark_nav(result.equity, query.index_bars(["000300.SH"], start, end), cash)
    benchmark_values = benchmark["total_value"].to_list() if benchmark.height == result.equity.height else ()
    metrics = asdict(compute_metrics(result.equity, result.fills,
                                     benchmark_values=benchmark_values))
    average_equity = float(result.equity["total_value"].mean() or 0.0)
    metrics["turnover_rate"] = metrics["turnover"] / (2 * average_equity) if average_equity else 0.0
    if not benchmark_values:
        for key in ("benchmark_return", "excess_return", "alpha", "beta",
                    "tracking_error", "information_ratio"):
            metrics.pop(key, None)
    selection = getattr(strategy, "_selection", None)
    staging = out_dir.with_name(f".{out_dir.name}.tmp")
    if staging.exists():
        shutil.rmtree(staging)
    write_run(
        result, staging, strategy=type(strategy).__name__, start=start, end=end,
        initial_cash=cash,
        config={"strategy_file": str(strategy_file), "strategy_version": _sha(strategy_file),
                "cost_model": cost_label, "jq_compat": jq_compat,
                # 谁发起的这次回测：网页排队 vs 命令行研究，页面据此打标识
                "source": "web",
                # 单独存一份策略参数，页面无需从平铺的配置里猜哪些是参数
                "params": dict(typed),
                "volume_model": "visible-volume-v1",
                "entry_fill": entry.label() if entry is not None else "开盘价成交",
                "entry_fill_mode": (
                    entry.mode.value if entry_rule is not None else entry_fill
                ),
                **({"entry_fill_stats": ",".join(
                    f"{k}={v}" for k, v in sorted(result.diagnostics.items()))}
                   if entry is not None else {}),
                "benchmark": "000300.SH", "universe_size": len(universe), **typed},
        metrics=metrics, decisions=getattr(selection, "history", None) or getattr(selection, "decisions", ()),
        regime=CutoverMarketData(query, CutoverConfig.from_env()).market_regime(),
        sessions=sessions, benchmark=benchmark,
        strategy_source=strategy_source or strategy_file.read_text(encoding="utf-8"),
    )
    archive = staging / f"{staging.name}.zip"
    if archive.exists():
        archive.rename(staging / f"{out_dir.name}.zip")
    if out_dir.exists():
        raise FileExistsError(f"运行目录已存在: {out_dir}")
    staging.rename(out_dir)
    return out_dir


def benchmark_nav(equity: pl.DataFrame, index: pl.DataFrame, cash: float) -> pl.DataFrame:
    if equity.height == 0 or index.height == 0:
        return pl.DataFrame(schema={"date": pl.Date, "close": pl.Float64,
                                    "total_value": pl.Float64, "daily_return": pl.Float64})
    joined = equity.select(pl.col("dt").alias("date")).join(
        index.select(pl.col("dt").alias("date"), "close"), on="date", how="inner"
    ).sort("date")
    if joined.height != equity.height or not joined.height:
        return pl.DataFrame(schema={"date": pl.Date, "close": pl.Float64,
                                    "total_value": pl.Float64, "daily_return": pl.Float64})
    first = float(joined["close"][0])
    return joined.with_columns(
        (pl.col("close") / first * cash).alias("total_value"),
        (pl.col("close") / pl.col("close").shift(1) - 1.0).fill_null(0.0).alias("daily_return"),
    )


def _sha(path: Path) -> str:
    import hashlib
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def cost_model(jq_compat: bool):
    if jq_compat:
        return (AShareFeeModel(commission_rate=0.0003, min_commission=5.0,
                               stamp_duty_rate=0.001, transfer_fee_rate=0.0),
                FixedRateSlippage(0.00123), "聚宽默认（滑点 0.123% / 印花税 0.1% / 无过户费）")
    return (AShareFeeModel(commission_rate=ACCOUNT_COMMISSION_RATE,
                           min_commission=ACCOUNT_MIN_COMMISSION),
            FixedRateSlippage(0.0005),
            "qsys 实盘档位（佣金万0.75最低5元 / 滑点 0.05% / 印花税 0.05% / 含过户费）")


def corporate_actions(query, start: date, end: date):
    actions: dict[date, list[CorporateAction]] = {}
    frame = query.corporate_actions()
    if frame.height == 0:
        return actions
    rows = frame.filter(
        (pl.col("ex_date") >= start) & (pl.col("ex_date") <= end)
        & ((pl.col("cash_per_share") > 0) | (pl.col("stock_per_share") > 0))
    )
    for row in rows.iter_rows(named=True):
        actions.setdefault(row["ex_date"], []).append(CorporateAction(
            symbol=Symbol.parse(row["symbol"]), ex_date=row["ex_date"],
            cash_per_share=row["cash_per_share"] or 0.0,
            stock_per_share=row["stock_per_share"] or 0.0,
        ))
    return actions
