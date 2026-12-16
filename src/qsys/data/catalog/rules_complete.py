"""B 类完整性规则：日历、内部空洞、双口径空值、到货与跨度。"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

import polars as pl

from qsys.data.catalog.checks import Category, Check, CheckContext, CheckResult, Scope, register
from qsys.data.pipeline.auction import missing_auction_days
from qsys.data.pipeline.candidates import candidate_stock_days
from qsys.data.quality.daily_rules import find_holes

_ROW_NULL_MAX = .02
_SYMBOL_NULL_MAX = .005
_LIMIT_LIST_SLA = time(19, 0)
# qsys-daily-archive 工作日 15:40 采当日竞价 tick，正常 1 分钟内完成
_AUCTION_SLA = time(16, 0)
# 候选由前一交易日首板推出；回看要跨过春节这类长假才能找到前一交易日
_CANDIDATE_LOOKBACK = timedelta(days=30)


def _now() -> datetime:
    """单独封装挂钟，保证到货 SLA 边界可测试。"""
    return datetime.now()


def _calendar(ctx: CheckContext) -> CheckResult:
    daily = ctx.query.tushare_daily(None, ctx.start, ctx.end, columns=["symbol", "dt"])
    flags = ctx.query.daily_flags(ctx.start, ctx.end)
    regime = ctx.query.market_regime(ctx.start, ctx.end)
    valuation = ctx.query.valuation(ctx.start, ctx.end)
    price_limits = ctx.query.price_limits(None, ctx.start, ctx.end)
    reference = set(daily["dt"].unique().to_list()) if daily.height else set()
    if not reference:
        # 冷启动夹具或日线未到时，至少检查已有派生表自身的日期集合。
        reference = set(flags["dt"].unique().to_list()) | set(regime["dt"].unique().to_list())
    if not reference:
        return CheckResult(0, 0, "区间内没有可建立日历基准的数据")
    bad: list[dict[str, object]] = []
    for name, frame, require_each in (
        ("daily_flags", flags, True), ("market_regime", regime, True),
        ("valuation_snapshot", valuation, False),
        ("price_limits_daily", price_limits, True),
    ):
        dates = set(frame["dt"].unique().to_list()) if frame.height else set()
        for day in sorted(dates - reference):
            bad.append({"dataset": name, "dt": day, "kind": "非交易日"})
        if require_each and daily.height:
            for day in sorted(reference - dates):
                bad.append({"dataset": name, "dt": day, "kind": "缺交易日"})
    sample = pl.DataFrame(bad) if bad else None
    return CheckResult(len(bad), len(reference), f"日历基准 {len(reference)} 个交易日，异常 {len(bad)}", sample)


register(Check("B1.calendar", Category.COMPLETENESS, Scope.INCREMENTAL,
               ("tushare_daily.dt", "daily_flags.dt", "market_regime.dt",
                "valuation_snapshot.dt", "price_limits_daily.dt"), (),
               "日频表日期与仓库交易日基准对齐", _calendar))


# #233 的受管历史从 2023 年开始。按年初重置会漏掉上年度的衔接缺口。
_MONEYFLOW_START = date(2023, 1, 1)


def _moneyflow_calendar(ctx: CheckContext) -> CheckResult:
    start = _MONEYFLOW_START
    if ctx.end < start:
        return CheckResult(0, 0, "早于资金流受管历史", applicable=False)
    incomplete = f"{start} 至 {ctx.end} 资金流历史未完成"
    expected: set[date] = set()
    actual: set[date] = set()
    for year in range(start.year, ctx.end.year + 1):
        lo, hi = date(year, 1, 1), min(date(year, 12, 31), ctx.end)
        calendar = ctx.warehouse.path_for("trading_calendar", year)
        failure = f"{incomplete}，{year} 年 SSE 日历"
        if not calendar.is_file():
            return CheckResult(1, 0, failure + "分区缺失")
        try:
            frame = pl.read_parquet(calendar, columns=["market", "dt", "is_open"])
        except (OSError, pl.exceptions.PolarsError) as exc:
            return CheckResult(1, 0, f"{failure} trading_calendar 读取失败 {type(exc).__name__}")
        if frame.schema["dt"] != pl.Date or frame.schema["is_open"] != pl.Boolean:
            return CheckResult(1, 0, failure + "字段类型错误")
        sessions = frame.filter(pl.col("market") == "SSE", pl.col("dt").is_between(lo, hi))
        count = (hi - lo).days + 1
        if (sessions.height != count or sessions["dt"].n_unique() != count
                or sessions["is_open"].null_count()):
            return CheckResult(1, 0, failure + "自然日缺失、重复或开市标志为空")
        opened = sessions.filter(pl.col("is_open"))["dt"]
        if opened.is_empty():
            reason = "全年无开市日" if hi == date(year, 12, 31) else f"截至 {hi} 无开市日证据"
            return CheckResult(1, 0, failure + reason)
        expected.update(opened.to_list())

        path = ctx.warehouse.path_for("moneyflow_daily", year)
        if path.is_file():
            try:
                dates = pl.read_parquet(path, columns=["dt"])["dt"]
            except (OSError, pl.exceptions.PolarsError) as exc:
                return CheckResult(1, 0, f"{incomplete}，{year} 年 moneyflow_daily "
                                         f"读取失败 {type(exc).__name__}")
            if dates.dtype != pl.Date or dates.null_count():
                return CheckResult(1, 0, f"{incomplete}，{year} 年资金流日期类型错误或为空")
            for day in dates.unique().to_list():
                if day.year != year:
                    return CheckResult(1, 0, f"{incomplete}，{year} 年资金流分区混入 {day}")
                if day <= ctx.end:
                    actual.add(day)

    missing, extra = sorted(expected - actual), sorted(actual - expected)
    bad = [{"dt": day, "kind": kind} for kind, days in (
        ("缺交易日", missing), ("非交易日", extra),
    ) for day in days]
    detail = (f"SSE 开市 {len(expected)} 日，资金流 {len(actual)} 日，"
              f"缺交易日 {len(missing)} {list(map(str, missing[:10]))}，"
              f"非交易日 {len(extra)} {list(map(str, extra[:10]))}")
    return CheckResult(len(bad), len(expected), detail, pl.DataFrame(bad) if bad else None,
                       scope_start=start)


register(Check("B1.moneyflow_calendar", Category.COMPLETENESS, Scope.FULL,
               ("moneyflow_daily.dt",), (),
               "2023 年起资金流日期与 SSE 开市日双向核对", _moneyflow_calendar))


def _holes(ctx: CheckContext) -> CheckResult:
    daily = ctx.query.tushare_daily(None, ctx.start, ctx.end, columns=["symbol", "dt"])
    sessions = sorted(daily["dt"].unique().to_list()) if daily.height else []
    report = find_holes(ctx.warehouse, ctx.start, ctx.end, sessions=sessions or None)
    # 停牌日本来就没有日线：suspend_d 直取记录为 S（停牌）的股-日不算空洞。
    # 复牌 R 不能解释缺 bar；suspend_daily 从 2022-08-04 起才有，更早的空洞照实报。
    suspended = ctx.query.suspensions(None, ctx.start, ctx.end).filter(
        pl.col("suspend_type") == "S"
    ).select("symbol", "dt").unique()
    holes = report.stock_days.join(suspended, on=["symbol", "dt"], how="anti")
    explained = report.total - holes.height
    return CheckResult(
        holes.height, daily.height,
        f"发现 {holes.height} 个无法解释的内部股-日空洞（另有 {explained} 个为直取停牌日，已扣除）",
        holes.head(5000) if holes.height else None,
    )


register(Check("B2.holes", Category.COMPLETENESS, Scope.FULL,
               ("tushare_daily.dt", "tushare_daily.symbol"), (),
               "每只标的首末记录之间不应有无法解释的交易日空洞（直取停牌日除外）", _holes))


def _null_rate(ctx: CheckContext) -> CheckResult:
    frame = ctx.query.daily_flags(ctx.start, ctx.end)
    if not frame.height:
        return CheckResult(0, 0, "区间内无 daily_flags")
    nulls = frame.filter(pl.col("is_st").is_null())
    row_rate = nulls.height / frame.height
    total_symbols = frame["symbol"].n_unique()
    null_symbols = nulls["symbol"].n_unique()
    symbol_rate = null_symbols / total_symbols if total_symbols else 0
    violations = max(nulls.height if row_rate > _ROW_NULL_MAX else 0,
                     null_symbols if symbol_rate > _SYMBOL_NULL_MAX else 0)
    detail = (f"is_st 空值：按行 {row_rate:.2%}（阈值 {_ROW_NULL_MAX:.0%}）；"
              f"按标的 {null_symbols}/{total_symbols}={symbol_rate:.2%}"
              f"（阈值 {_SYMBOL_NULL_MAX:.1%}）")
    return CheckResult(violations, frame.height, detail,
                       nulls.head(5000) if nulls.height else None)


register(Check("B3.null_rate", Category.COMPLETENESS, Scope.INCREMENTAL,
               ("daily_flags.is_st", "daily_flags.symbol", "tushare_daily.close",
                "tushare_daily.open", "tushare_daily.high", "tushare_daily.low",
                "tushare_daily.volume", "tushare_daily.amount", "tushare_daily.pre_close",
                "valuation_snapshot.close", "valuation_snapshot.symbol",
                "market_regime.valid_stock_count"), ("D-10",),
               "空值率同时按行和受影响标的统计", _null_rate))


def _auction_misses(ctx: CheckContext) -> tuple[list[dict[str, object]], int]:
    """首板次日应有竞价 tick（D-7）。QMT 只留约 20 个交易日，缺了就永久缺。

    期望集合与 daily_archive 的下载清单同源（``candidate_stock_days``），
    只扣掉当日直取停牌的标的——停牌没有竞价，不是缺货。
    """
    wanted = candidate_stock_days(ctx.warehouse, ctx.start - _CANDIDATE_LOOKBACK, ctx.end)
    wanted = wanted.filter(pl.col("dt").is_between(ctx.start, ctx.end))
    now = _now()
    if now.time() < _AUCTION_SLA:
        wanted = wanted.filter(pl.col("dt") != now.date())
    if not wanted.height:
        return [], 0
    suspended = (ctx.query.suspensions(None, ctx.start, ctx.end)
                 .filter(pl.col("suspend_type") == "S").select(["symbol", "dt"]).unique())
    trading = wanted.join(suspended, on=["symbol", "dt"], how="anti")
    missed = missing_auction_days(ctx.warehouse, trading)
    # 停牌候选也逐个核对过（结论是豁免），计入分母
    return ([{"dataset": "auction_ticks", "symbol": row["symbol"], "dt": row["dt"],
              "reason": "首板次日未到货"} for row in missed.iter_rows(named=True)],
            wanted.height)


def _arrival(ctx: CheckContext) -> CheckResult:
    daily = ctx.query.tushare_daily(None, ctx.start, ctx.end, columns=["symbol", "dt"])
    sessions = set(daily["dt"].unique().to_list()) if daily.height else set()
    missing: list[dict[str, object]] = []
    if sessions:
        for name, frame in (
            ("daily_flags", ctx.query.daily_flags(ctx.start, ctx.end)),
            ("market_regime", ctx.query.market_regime(ctx.start, ctx.end)),
        ):
            have = set(frame["dt"].unique().to_list()) if frame.height else set()
            missing.extend({"dataset": name, "dt": day, "reason": "未到货"}
                           for day in sorted(sessions - have))
        if ctx.query.instruments().height == 0:
            missing.append({"dataset": "instruments", "dt": ctx.end, "reason": "空表"})
    recon_parts = sorted((ctx.warehouse.root / "live_recon").glob("year=*/part.parquet"))
    # diagonal：`journal._merge` 只重写它写入的那一年，所以老分区会一直缺 `mode`，
    # 新分区有。默认的纵向拼接遇到宽度不同直接抛 ShapeError，会让这条唯一的到货
    # 阻断规则从跨年后第一次写入起整条挂掉。
    recon = (pl.concat([pl.read_parquet(path) for path in recon_parts], how="diagonal")
             if recon_parts else pl.DataFrame())
    notes: list[str] = []
    if recon.height:
        if "mode" not in recon.columns:          # 2026-10-06 之前落盘的行没有这一列
            recon = recon.with_columns(pl.lit(None, dtype=pl.Utf8).alias("mode"))
        in_window = recon.filter(pl.col("dt").is_between(ctx.start, ctx.end))
        # 同一交易日和对账层会在盘中重复写入。历史失败必须保留供审计，
        # 到货门禁只判断该层最后一次结果，避免已恢复的瞬时故障持续阻断。
        latest = (in_window.sort(["dt", "layer", "at"])
                  .unique(subset=["dt", "layer"], keep="last", maintain_order=True))
        failed_before_recovery = in_window.filter(~pl.col("is_consistent"))
        failed = latest.filter(~pl.col("is_consistent"))
        # 影子盘的**资金**与账户对不上是正当的：维护者自己要转账、买国债逆回购，
        # 到期回款与利息也都入账，而影子核心一张单都发不出去，所以
        # `runtime._assert_reconciled` 在影子模式下不拿现金判一致性。这里跟着分级，
        # 否则一条正当的漂移会每天伪装成阻断违规（2026-09-28 起生产实际发生，#134）。
        #
        # 但**持仓差不在豁免之内**：`ShadowBroker.poll_fills` 恒为空、
        # `on_market_data` 不撮合，影子盘永远不会有自己的成交，所以它的持仓差只
        # 可能来自「账户里出现了核心不知道的持仓」——那是真信号，照旧阻断。
        #
        # 模式为 null 的是 2026-10-06 之前落盘的行，当时还没有这一列。它们不计入
        # 违规，只报「判不了」：实盘核心从未启用过（`qsys-live-core` 一直停用），
        # 所以历史上不存在被这条豁免掉的实盘不一致。未来若出现 null，detail 会把
        # 它报出来，不会静默。
        exempt = (pl.col("mode") == "shadow") & (pl.col("n_mismatches") == 0)
        shadow = failed.filter(exempt).height
        undetermined = failed.filter(pl.col("mode").is_null()).height
        blocking = failed.filter(pl.col("mode").is_not_null() & ~exempt)
        missing.extend({"dataset": "live_recon", "dt": row["dt"], "reason": row["layer"]}
                       for row in blocking.iter_rows(named=True))
        if shadow:
            notes.append(f"影子盘漂移 {shadow} 条不计入违规")
        if undetermined:
            notes.append(f"模式未记录 {undetermined} 条，判不了")
        recovered = failed_before_recovery.height - failed.height
        if recovered:
            notes.append(f"对账失败 {recovered} 条已由后续成功结果修复")
    auction_missed, auction_checked = _auction_misses(ctx)
    missing.extend(auction_missed)
    checked = (len(sessions) * 2 + (1 if sessions else 0) + auction_checked
               + (recon.height if recon.height else 0))
    detail = f"到货或采集失败 {len(missing)} 项"
    if notes:
        detail = f"{detail}（{'；'.join(notes)}）"
    return CheckResult(len(missing), checked, detail,
                       pl.DataFrame(missing) if missing else None,
                       failed_metrics=_blame(missing))


# 违规里的 dataset -> 该由哪个指标担责。没列出的（daily_flags、market_regime）
# 不对应本规则声明的任何指标，归到"说不清"，那时三个指标一起判失败才是诚实的。
_BLAME = {
    "live_recon": "live_recon.is_consistent",
    "instruments": "instruments.symbol",
    "auction_ticks": "auction_ticks.dt",
}


def _blame(missing: list[dict[str, object]]) -> tuple[str, ...] | None:
    """点名真正出问题的指标。

    一条规则管好几张表时，不点名就会连坐：2026-09-30 维护者截图显示
    auction_ticks.dt 与 instruments.symbol 都标着「失败」，而 10,382 条违规
    其实全部来自 live_recon——页面上看就像三个数据源同时出事。
    """
    if not missing:
        return None
    datasets = {str(item.get("dataset", "")) for item in missing}
    if not datasets <= set(_BLAME):
        return None          # 出现没法归因的数据集，保守地全判
    return tuple(sorted({_BLAME[name] for name in datasets}))


# D-18：原先还登记了 ingest_log / name_snapshots / suspend_daily / minute_bars，
# 实现却从未检查（ingest_log 自换源后已不再写入）。这些到货检查改由服务管理的
# 每日服务质检承担（scripts/service_checks.py），这里只保留真正检查的项。
register(Check("B4.arrival", Category.COMPLETENESS, Scope.INCREMENTAL,
               ("live_recon.is_consistent", "instruments.symbol", "auction_ticks.dt"), (),
               "事实表到货后派生消费者也必须到货，实盘对账不得不一致", _arrival))


def _zero_limit(ctx: CheckContext) -> CheckResult:
    flags = ctx.query.daily_flags(ctx.start, ctx.end)
    listed = ctx.query.limit_list(None, ctx.start, ctx.end)
    if not flags.height:
        return CheckResult(0, 0, "区间内无交易日数据")
    sessions = set(flags["dt"].unique().to_list())
    now = _now()
    # limit_list_d 实测到 19:00 才发布。当日 SLA 前缺席不是异常；若本次
    # 区间只有今天，明确写 N/A，不能提前制造 D-12 告警。
    if now.time() < _LIMIT_LIST_SLA:
        sessions.discard(now.date())
        if not sessions:
            return CheckResult(
                0, 0,
                f"当日 limit_list_d 尚未到 {_LIMIT_LIST_SLA:%H:%M} 发布 SLA",
                applicable=False,
            )
    have = set(listed.filter(pl.col("limit_type") == "U")["dt"].unique().to_list())
    empty = sorted(sessions - have)
    return CheckResult(len(empty), len(sessions), f"{len(empty)} 个交易日零涨停：{empty[:10]}",
                       pl.DataFrame({"dt": empty}) if empty else None)


register(Check("B4.zero_limit_up", Category.COMPLETENESS, Scope.INCREMENTAL,
               ("limit_list_daily.dt", "limit_list_daily.limit_type"), ("D-12",),
               "全市场零涨停通常意味着接口尚未发布", _zero_limit))


def _span(ctx: CheckContext) -> CheckResult:
    daily = ctx.query.tushare_daily(None, ctx.start, ctx.end, columns=["symbol", "dt"])
    if not daily.height:
        return CheckResult(0, 0, "区间内无日线，无法验证跨度")
    dates = sorted(daily["dt"].unique().to_list())
    # 请求边界可能落在周末或长假；超过十个自然日才算真正没覆盖到边界。
    violations = int((dates[0] - ctx.start).days > 10) + int((ctx.end - dates[-1]).days > 10)
    return CheckResult(violations, len(dates), f"实际跨度 {dates[0]} 至 {dates[-1]}；请求 {ctx.start} 至 {ctx.end}")


register(Check("B5.span", Category.COMPLETENESS, Scope.FULL,
               ("tushare_daily.dt", "bars_daily.dt", "paid_daily.dt",
                "index_bars.dt", "corporate_actions.ex_date"), (),
               "历史数据首末日期覆盖声明区间", _span))
