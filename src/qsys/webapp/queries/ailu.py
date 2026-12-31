"""新版 AI 涨停只读查询层：合并 snapshots / live / radar / equity / ledger / traces，永不 HTTP 500。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from math import isfinite
from pathlib import Path
from typing import Any

import structlog
from pydantic import ValidationError

from qsys.research.kpl_auction_shadow.io_guard import (
    ShadowPathError,
    compute_payload_sha256,
    read_json_safe,
    read_jsonl_safe,
    verify_premarket_chain,
)
from qsys.webapp.contracts.ailu import (
    AiluBook,
    AiluEquityPoint,
    AiluFunnelStep,
    AiluGateStatus,
    AiluLedger,
    AiluLiveReconcile,
    AiluOverview,
    AiluSentimentSummary,
    AiluSignalItem,
    AiluThemeItem,
    AiluTickPoint,
    AiluTickTrace,
    AiluTimelineStep,
    AiluTradeItem,
)

log = structlog.get_logger("webapp.ailu")

_FUNNEL_RULES = {
    1: "保留昨日自然涨停 + T-1 高人气 Top200（排除 ST / 北交所 / 停牌 / 流动性不足）",
    2: "归一化涨幅 rel_bid_pct ∈ [-0.20, 0.70]、竞价额 ≥ 1500万、占昨额比 ∈ [2%, 20%]，剔除一字与高开巨量坑",
    3: "09:20→09:25 不可撤单期归一化拉升 ≥ 0 且 09:24→09:25 尾分钟未跳水 (≥ -0.10)",
    4: "所属开盘啦题材命中今日 09:25 全市场 Top 5 资金主线，且 T-1 人气分 ≥ 阈值",
    5: "按 09:20→09:25 归一化抢筹斜率排序取前 K 槽位，09:32 物理可成交价买入（严格 T+1）",
}


def _display_name(symbol: str, name_lookup: Any, fallback: str = "") -> str:
    if name_lookup is not None:
        try:
            resolved = name_lookup.name_of(symbol) if hasattr(name_lookup, "name_of") else name_lookup(symbol)
            if resolved and resolved != symbol:
                return str(resolved)
        except Exception:
            pass
    return fallback or symbol


def _discover_days(root: Path) -> list[str]:
    days: set[str] = set()
    for sub, prefix in (("radar", "radar_"), ("live", "intraday_"), ("snapshots", "premarket_")):
        d = root / sub
        if d.is_dir() and not d.is_symlink():
            for p in d.glob(f"{prefix}*.json"):
                raw = p.stem[len(prefix):]
                if len(raw) == 8 and raw.isdigit():
                    days.add(f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}")
    return sorted(days, reverse=True)


def _compute_gate(
    book: AiluBook,
    eq_rows: list[dict[str, Any]],
    trades: list[dict[str, Any]],
) -> AiluGateStatus:
    book_eq = [r for r in eq_rows if r.get("book") == book]
    settled_days = len(book_eq)
    cum_ret = float(book_eq[-1].get("cum_return", 0.0)) if book_eq else 0.0
    bm_reg = float(book_eq[-1].get("bench_regime_cum_return", 0.0)) if book_eq else 0.0

    peak = 1.0
    mdd = 0.0
    for r in book_eq:
        nav = 1.0 + float(r.get("cum_return", 0.0))
        if nav > peak:
            peak = nav
        dd = (peak - nav) / peak if peak > 0 else 0.0
        if dd > mdd:
            mdd = dd

    b_trades = [t for t in trades if t.get("book") == book]
    rets = [float(t.get("net_ret", 0.0)) for t in b_trades]
    wins = [x for x in rets if x > 0]
    losses = [x for x in rets if x <= 0]
    pf = (sum(wins) / abs(sum(losses))) if losses and sum(losses) < 0 else (99.0 if wins else 0.0)
    win_rate = (len(wins) / len(rets)) if rets else 0.0

    return AiluGateStatus(
        settled_days=settled_days,
        closed_trades=len(b_trades),
        cum_return=round(cum_ret, 6),
        excess_vs_regime=round(cum_ret - bm_reg, 6),
        max_drawdown=round(mdd, 6),
        profit_factor=round(pf, 2),
        win_rate=round(win_rate, 4),
    )


def _build_equity_series(eq_rows: list[dict[str, Any]]) -> list[AiluEquityPoint]:
    by_day: dict[str, dict[str, Any]] = {}
    for r in eq_rows:
        sess = str(r.get("session") or "")
        if not sess:
            continue
        slot = by_day.setdefault(sess, {"session": sess})
        b = r.get("book")
        if b == "expanded":
            slot["expanded_cum_return"] = float(r.get("cum_return", 0.0))
        elif b == "zt_only":
            slot["zt_only_cum_return"] = float(r.get("cum_return", 0.0))
        if "bench_regime_cum_return" in r:
            slot["bench_regime_cum_return"] = float(r["bench_regime_cum_return"])
        if "bench_mkt_cum_return" in r:
            slot["bench_mkt_cum_return"] = float(r["bench_mkt_cum_return"])
    return [AiluEquityPoint(**by_day[k]) for k in sorted(by_day.keys())]


@dataclass(frozen=True)
class _BookView:
    snapshot: dict[str, Any] | None
    live: dict[str, Any] | None = None
    radar: dict[str, Any] | None = None
    warning: str = ""


def _valid_evaluation(row: Any) -> bool:
    if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
        return False
    stage = row.get("stage_reached")
    if type(stage) is not int or not 1 <= stage <= 5:
        return False
    expected = "buy" if stage == 5 else "wait" if stage == 4 else "drop"
    return (row.get("status") == expected
            and ("passed_final" not in row or row["passed_final"] is (stage == 5)))


def _valid_totals(data: dict[str, Any]) -> bool:
    days, closed, equity = data.get("settled_days"), data.get("closed_trades"), data.get("total_equity")
    # 布尔值与 0/1 可以相等，先验证雷达和终态各自的类型及范围。
    return (type(days) is int and days >= 1 and type(closed) is int and closed >= 0
            and (type(equity) is int or (type(equity) is float and isfinite(equity))) and equity >= 0)


def _book_view(root: Path, day: date, book: AiluBook) -> _BookView:
    """总览和轨迹共用同一交易日、账本和冻结名单，禁止用另一账本填空。"""
    session, ymd = day.isoformat(), day.strftime("%Y%m%d")

    def same_session_v1(record: dict[str, Any]) -> bool:
        version = record.get("schema_version")
        return record.get("session") == session and type(version) is int and version == 1

    ok, _, entry = verify_premarket_chain(root, session=day)
    snap = read_json_safe(root, f"snapshots/premarket_{ymd}.json")
    if (not ok or not entry or not snap or not same_session_v1(snap)
            or compute_payload_sha256(snap) != entry["snapshot_sha256"]):
        return _BookView(None, warning="盘前快照缺失或与当日链不匹配")
    pools = snap.get("pools")
    symbols = pools.get(book) if isinstance(pools, dict) else None
    if (not isinstance(symbols, list) or not all(isinstance(s, str) and s.strip() for s in symbols)
            or len(set(symbols)) != len(symbols)):
        return _BookView(None, warning="缺少有效的当日盘前名单")

    def matches(data: dict[str, Any]) -> bool:
        rows = data.get("evaluated")
        return (isinstance(rows, list) and len(rows) == len(symbols)
                and all(_valid_evaluation(r) for r in rows)
                and {r["symbol"] for r in rows} == set(symbols))

    warning = ""
    try:
        live = read_json_safe(root, f"live/intraday_{ymd}.json")
    except (OSError, ValueError, ShadowPathError):
        # 盘中证据不可用时仍可单独验收盘后账本，不再提供盘中对账。
        live = None
        warning = "仅盘前名单，盘中记录不可读"
    if live is not None and not (
        same_session_v1(live) and live.get("book") == book
        and live.get("stage") == "intraday_live" and matches(live)
    ):
        live = None
        warning = "仅盘前名单，暂无该账本可核验的盘中结果"

    radar = read_json_safe(root, f"radar/radar_{ymd}.json")
    if radar is None:
        return _BookView(snap, live, warning=warning)
    books = radar.get("books")
    data = books.get(book) if isinstance(books, dict) else None
    if (not same_session_v1(radar) or not isinstance(data, dict)
            or data.get("book") != book or not matches(data)):
        return _BookView(snap, warning="仅盘前名单，缺少该账本有效的盘后结果")
    state = read_json_safe(root, f"state/book_state_{ymd}.json") or {}
    states = state.get("books")
    final = states.get(book) if isinstance(states, dict) else None
    if (radar.get("chain_hash") != entry["chain_hash"]
            or state.get("session") != session or not isinstance(final, dict)
            or not _valid_totals(data) or not _valid_totals(final)
            or any(data[k] != final[k] for k in ("settled_days", "total_equity", "closed_trades"))):
        return _BookView(snap, warning="仅盘前名单，尚未核实该账本的结算状态")
    return _BookView(snap, live, radar)


def _reconcile(view: _BookView, book: AiluBook) -> AiluLiveReconcile | None:
    # settle 写入的顶层对账只比较 expanded。原池没有独立的盘中对账凭据。
    if book != "expanded" or not view.live or not view.radar:
        return None
    rec = view.radar.get("live_reconcile")
    settled = view.radar["books"][book]
    if not isinstance(rec, dict) or "selected" not in view.live or "selected" not in settled:
        return None

    def selected(data: dict[str, Any]) -> list[str] | None:
        rows = data["selected"]
        if not isinstance(rows, list):
            return None
        # 允许只含证券代码的名单。若同时给出筛选字段，则必须明确指向最终买入。
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("symbol"), str):
                return None
            if "status" in row and row["status"] != "buy":
                return None
            if "stage_reached" in row and (type(row["stage_reached"]) is not int or row["stage_reached"] != 5):
                return None
            if "passed_final" in row and row["passed_final"] is not True:
                return None
        names = sorted(x["symbol"] for x in rows)
        buys = [x for x in data["evaluated"] if x.get("status") == "buy"]
        return names if names == sorted(x["symbol"] for x in buys) else None

    before, after = selected(view.live), selected(settled)
    if before is None or after is None:
        return None
    if (rec.get("live_selected") != before or rec.get("settled_selected") != after
            or rec.get("matched") is not (before == after)):
        return None
    try:
        return AiluLiveReconcile(**rec)
    except ValidationError:
        # 对账附属字段无效不影响已独立核实的盘后结算。
        return None


def ailu_overview(
    shadow_root: Path | None,
    *,
    day: date | None = None,
    book: AiluBook = "expanded",
    name_lookup: Any = None,
) -> AiluOverview:
    if shadow_root is None or not shadow_root.exists():
        return AiluOverview(
            stage="uninitialized",
            book=book,
            message="新版 AI 涨停尚未初始化（未配置 --kpl-shadow-root 或目录尚未生成数据）",
        )

    try:
        available_days = _discover_days(shadow_root)
        eq_rows = read_jsonl_safe(shadow_root, "equity/equity_curve.jsonl")
        trades_rows = read_jsonl_safe(shadow_root, "ledger/trades.jsonl")
        eq_series = _build_equity_series(eq_rows)
        gate = _compute_gate(book, eq_rows, trades_rows)

        if not available_days:
            chain_ok, chain_msg, _ = verify_premarket_chain(shadow_root)
            return AiluOverview(
                stage="uninitialized",
                book=book,
                message="目录已就绪，等待首个交易日 09:00 盘前冻结快照生成",
                chain_verified=chain_ok,
                chain_message=chain_msg,
                equity_curve=eq_series,
                gate=gate,
            )

        target_str = day.isoformat() if day is not None else available_days[0]
        view = _book_view(shadow_root, date.fromisoformat(target_str), book)

        chain_ok = view.snapshot is not None
        chain_msg = "PASS" if chain_ok else view.warning
        rules = _FUNNEL_RULES if book == "expanded" else {**_FUNNEL_RULES, 1: "昨日自然涨停池"}
        # Deterministic merge priority (INT-H-1): settled radar > intraday live > premarket snapshot
        radar = view.radar
        if radar is not None:
            b_data = (radar.get("books") or {}).get(book) or {}
            all_pool = [
                AiluSignalItem(
                    symbol=x["symbol"],
                    name=_display_name(x["symbol"], name_lookup, x.get("name", "")),
                    stage_reached=x["stage_reached"],
                    passed_final=x["stage_reached"] == 5,
                    status=x["status"],
                    theme_code=str(x.get("theme_code", "")),
                    theme_name=str(x.get("theme_name", "")),
                    open_pct=float(x.get("open_pct", 0.0)),
                    bid_amt_ratio_pct=float(x.get("bid_amt_ratio_pct", 0.0)),
                    rel_slope=x.get("rel_slope"),
                    rel_tail=x.get("rel_tail"),
                    hot_num=int(x.get("hot_num", 0)),
                    buy_price=x.get("buy_price"),
                    reason=str(x.get("reason", "")),
                    drop_note=str(x.get("drop_note", "")),
                )
                for x in (b_data.get("evaluated") or [])
            ]
            current = [x for x in all_pool if x.stage_reached >= 4]
            steps = [
                AiluFunnelStep(
                    id=int(s["id"]),
                    step=str(s["step"]),
                    count=int(s["count"]),
                    pass_count=int(s["pass_count"]),
                    drop_count=int(s["drop_count"]),
                    desc=rules[1] if book == "zt_only" and int(s["id"]) == 1 else str(s.get("desc", "")),
                    rule=rules.get(int(s["id"]), ""),
                )
                for s in (b_data.get("funnel_steps") or [])
            ]
            themes = [AiluThemeItem(**t) for t in (radar.get("top_themes") or [])]
            reconcile = _reconcile(view, book)
            return AiluOverview(
                stage="settled",
                message="已结算，暂无同账本盘中对账凭据" if reconcile is None else "已完成盘后结算与对账",
                book=book,
                session=target_str,
                available_days=available_days,
                frozen_at=radar.get("frozen_at"),
                updated_at=radar.get("settled_at"),
                chain_verified=chain_ok,
                chain_message=chain_msg,
                theme_source="full_market_settle",
                degraded=False,
                hot_threshold=float(b_data.get("hot_threshold", 0.0)),
                sentiment=AiluSentimentSummary(**(radar.get("sentiment") or {})),
                funnel_steps=steps,
                top_themes=themes,
                current_signals=current,
                all_pool=all_pool,
                equity_curve=eq_series,
                gate=gate,
                live_reconcile=reconcile,
            )

        live = view.live
        if live is not None:
            all_pool = [
                AiluSignalItem(
                    symbol=x["symbol"],
                    name=_display_name(x["symbol"], name_lookup, x.get("name", "")),
                    stage_reached=x["stage_reached"],
                    passed_final=x["stage_reached"] == 5,
                    status=x["status"],
                    theme_code=str(x.get("theme_code", "")),
                    theme_name=str(x.get("theme_name", "")),
                    open_pct=float(x.get("open_pct", 0.0)),
                    bid_amt_ratio_pct=float(x.get("bid_amt_ratio_pct", 0.0)),
                    rel_slope=x.get("rel_slope"),
                    rel_tail=x.get("rel_tail"),
                    hot_num=int(x.get("hot_num", 0)),
                    buy_price=x.get("buy_price"),
                    reason=str(x.get("reason", "")),
                    drop_note=str(x.get("drop_note", "")),
                )
                for x in (live.get("evaluated") or [])
            ]
            current = [x for x in all_pool if x.stage_reached >= 4]
            steps = [
                AiluFunnelStep(
                    id=int(s["id"]),
                    step=str(s["step"]),
                    count=int(s["count"]),
                    pass_count=int(s["pass_count"]),
                    drop_count=int(s["drop_count"]),
                    desc=rules[1] if book == "zt_only" and int(s["id"]) == 1 else str(s.get("desc", "")),
                    rule=rules.get(int(s["id"]), ""),
                )
                for s in (live.get("funnel_steps") or [])
            ]
            return AiluOverview(
                stage="intraday_live",
                message="09:25 实时竞价已就绪，模拟盘盘中跟踪中（20:10 后切换终版对账）",
                book=book,
                session=target_str,
                available_days=available_days,
                updated_at=live.get("updated_at"),
                chain_verified=chain_ok,
                chain_message=chain_msg,
                theme_source=str(live.get("theme_source", "full_market_quote_latest")),
                degraded=bool(live.get("degraded", False)),
                hot_threshold=float(live.get("hot_threshold", 0.0)),
                sentiment=AiluSentimentSummary(**(live.get("sentiment") or {})),
                funnel_steps=steps,
                top_themes=[AiluThemeItem(**t) for t in (live.get("top_themes") or [])],
                current_signals=current,
                all_pool=all_pool,
                equity_curve=eq_series,
                gate=gate,
            )

        snap = view.snapshot
        if snap is not None:
            pool_syms: list[str] = list((snap.get("pools") or {}).get(book, []))
            t1_hot = snap.get("t1_hot") or {}
            t1_themes = snap.get("t1_themes_all") or {}
            pool_items = [
                AiluSignalItem(
                    symbol=sym,
                    name=_display_name(sym, name_lookup),
                    stage_reached=1,
                    status="wait",
                    theme_code=t1_themes[sym][0][0] if t1_themes.get(sym) else "",
                    theme_name=t1_themes[sym][0][1] if t1_themes.get(sym) else "待 09:25 聚合",
                    hot_num=int(t1_hot.get(sym, 0)),
                    reason="盘前已冻结",
                    drop_note=view.warning or "等待 09:25 集合竞价微观筛选",
                )
                for sym in pool_syms
            ]
            steps = [
                AiluFunnelStep(id=1, step="① 监控池", count=len(pool_syms), pass_count=0, drop_count=0, desc="09:00 已冻结，点此查看名单", rule=rules[1]),
                AiluFunnelStep(id=2, step="② 静态量比排雷", count=0, pass_count=0, drop_count=0, desc="等待 09:25 集合竞价", rule=_FUNNEL_RULES[2]),
                AiluFunnelStep(id=3, step="③ 09:20→25 微观", count=0, pass_count=0, drop_count=0, desc="等待 09:20–09:25 采样", rule=_FUNNEL_RULES[3]),
                AiluFunnelStep(id=4, step="④ Top5主线+人气", count=0, pass_count=0, drop_count=0, desc="等待 09:25 主线聚合", rule=_FUNNEL_RULES[4]),
                AiluFunnelStep(id=5, step="⑤ 最终执行买入", count=0, pass_count=0, drop_count=0, desc="等待 09:25 绿灯出单", rule=_FUNNEL_RULES[5]),
            ]
            return AiluOverview(
                stage="premarket_ready",
                degraded=bool(view.warning),
                message=view.warning or "09:00 盘前快照已冻结，等待 09:25 竞价实时筛选或 20:10 盘后结算",
                book=book,
                session=target_str,
                available_days=available_days,
                frozen_at=snap.get("frozen_at"),
                chain_verified=chain_ok,
                chain_message=chain_msg,
                hot_threshold=float(snap.get("hot_p80_threshold", 0.0)),
                sentiment=AiluSentimentSummary(**(snap.get("sentiment") or {})),
                funnel_steps=steps[:1] if view.warning else steps,
                all_pool=pool_items,
                equity_curve=eq_series,
                gate=gate,
            )

        return AiluOverview(
            stage="degraded",
            book=book,
            session=target_str,
            available_days=available_days,
            message=view.warning,
            chain_verified=chain_ok,
            chain_message=chain_msg,
            equity_curve=eq_series,
            gate=gate,
        )
    except Exception as exc:
        log.warning("webapp.ailu.overview_degraded", error=str(exc))
        return AiluOverview(stage="degraded", book=book, message=f"读取 AI 涨停数据异常（已安全降级）：{type(exc).__name__}")


def ailu_ledger(
    shadow_root: Path | None,
    *,
    book: AiluBook = "expanded",
    name_lookup: Any = None,
) -> AiluLedger:
    if shadow_root is None or not shadow_root.exists():
        return AiluLedger(book=book, chain_verified=False, chain_message="未配置 --kpl-shadow-root")
    try:
        chain_ok, chain_msg, _ = verify_premarket_chain(shadow_root)
        items: list[AiluTradeItem] = []

        # 1) Open positions from latest book_state_*.json
        state_dir = shadow_root / "state"
        if state_dir.is_dir() and not state_dir.is_symlink():
            state_files = sorted(state_dir.glob("book_state_*.json"))
            if state_files:
                latest_state = read_json_safe(shadow_root, f"state/{state_files[-1].name}") or {}
                b_state = (latest_state.get("books") or {}).get(book) or {}
                for sym, pos in (b_state.get("positions") or {}).items():
                    avg_cost = float(pos.get("avg_cost", 0.0))
                    last_px = float(pos.get("last_price", avg_cost))
                    qty = int(pos.get("qty", 0))
                    ret = (last_px / avg_cost - 1.0) if avg_cost > 0 else 0.0
                    pnl = (last_px - avg_cost) * qty
                    items.append(AiluTradeItem(
                        id=f"OPEN-{pos.get('buy_date', '')}-{sym}-{book}",
                        book=book,
                        state="open",
                        state_label="持仓中（严格T+1）",
                        buy_date=str(pos.get("buy_date", "")),
                        sell_date="持仓中",
                        symbol=sym,
                        name=_display_name(sym, name_lookup, pos.get("name", "")),
                        theme=str(pos.get("theme", "")),
                        buy_price=round(avg_cost, 3),
                        sell_price=round(last_px, 3),
                        qty=qty,
                        hold_days=1,
                        net_ret=round(ret, 6),
                        pnl_rmb=round(pnl, 2),
                        exit_reason="持有跟踪（E3 移动止盈 / 涨停锁仓）",
                        snapshot_hash=str(pos.get("snapshot_hash", "")),
                        timeline=[AiluTimelineStep(**s) for s in (pos.get("timeline") or [])],
                    ))

        # 2) Closed trades from ledger/trades.jsonl
        raw_trades = read_jsonl_safe(shadow_root, "ledger/trades.jsonl")
        for tr in reversed(raw_trades):
            if tr.get("book") != book:
                continue
            st = "win" if float(tr.get("net_ret", 0.0)) >= 0 else "loss"
            items.append(AiluTradeItem(
                id=str(tr.get("id", "")),
                book=book,
                state=st,
                state_label="已平仓 · 盈利" if st == "win" else "已平仓 · 亏损",
                buy_date=str(tr.get("buy_date", "")),
                sell_date=str(tr.get("sell_date", "")),
                symbol=str(tr.get("symbol", "")),
                name=_display_name(str(tr.get("symbol", "")), name_lookup, tr.get("name", "")),
                theme=str(tr.get("theme", "")),
                buy_price=float(tr.get("buy_price", 0.0)),
                sell_price=float(tr.get("sell_price", 0.0)),
                qty=int(tr.get("qty", 0)),
                hold_days=1,
                net_ret=float(tr.get("net_ret", 0.0)),
                pnl_rmb=float(tr.get("pnl_rmb", 0.0)),
                exit_reason=str(tr.get("exit_reason", "")),
                snapshot_hash=str(tr.get("snapshot_hash", "")),
                timeline=[AiluTimelineStep(**s) for s in (tr.get("timeline") or [])],
            ))

        return AiluLedger(
            book=book,
            chain_verified=chain_ok,
            chain_message=chain_msg,
            total_trades=len(items),
            open_count=sum(1 for x in items if x.state == "open"),
            win_count=sum(1 for x in items if x.state == "win"),
            loss_count=sum(1 for x in items if x.state == "loss"),
            trades=items,
        )
    except Exception as exc:
        log.warning("webapp.ailu.ledger_degraded", error=str(exc))
        return AiluLedger(book=book, chain_verified=False, chain_message=f"读取异常：{type(exc).__name__}")


def ailu_tick_trace(
    shadow_root: Path | None,
    *,
    day: date,
    symbol: str,
    book: AiluBook | None = None,
    name_lookup: Any = None,
) -> AiluTickTrace:
    disp = _display_name(symbol, name_lookup)
    # 旧客户端未传账本，无法判断选择的是原池还是扩大池。
    if book is None or shadow_root is None or not shadow_root.exists():
        return AiluTickTrace(book=book, session=day.isoformat(), symbol=symbol, name=disp, found=False)
    try:
        ymd = f"{day:%Y%m%d}"
        view = _book_view(shadow_root, day, book)
        missing = AiluTickTrace(book=book, session=day.isoformat(), symbol=symbol, name=disp, found=False)
        if view.warning or not view.snapshot or symbol not in view.snapshot["pools"][book]:
            return missing
        if view.radar:
            pool_list = view.radar["books"][book]["evaluated"]
            source = read_json_safe(shadow_root, f"traces/tick_trace_{ymd}.json")
        else:
            source = view.live
            pool_list = source["evaluated"] if source else []
        if not source or source.get("session") != day.isoformat():
            return missing
        pts_raw = source.get("traces", {}).get(symbol, [])
        brothers: list[str] = []
        target_row = next((x for x in pool_list if x.get("symbol") == symbol), None)
        if target_row and target_row.get("theme_code"):
            tc = target_row["theme_code"]
            for x in pool_list:
                if x.get("symbol") != symbol and x.get("theme_code") == tc:
                    bname = _display_name(x["symbol"], name_lookup, x.get("name", ""))
                    brothers.append(f"{bname} ({x.get('open_pct', 0):+.2f}% · {x.get('reason', '')})")
                if len(brothers) >= 5:
                    break

        return AiluTickTrace(
            book=book,
            session=day.isoformat(),
            symbol=symbol,
            name=disp,
            found=bool(pts_raw),
            points=[AiluTickPoint(**p) for p in pts_raw],
            brothers=brothers,
        )
    except Exception as exc:
        log.warning("webapp.ailu.tick_trace_degraded", error=str(exc))
        return AiluTickTrace(book=book, session=day.isoformat(), symbol=symbol, name=disp, found=False)
