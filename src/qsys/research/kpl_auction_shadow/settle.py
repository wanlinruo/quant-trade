"""Post-close 20:10 blind settlement: verifies premarket chain, settles dual books (E3), writes radar/ledger/traces."""

from __future__ import annotations

import argparse
import math
from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import polars as pl
import structlog

from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ,
    PremarketChainError,
    append_jsonl_safe,
    assert_no_holiday_artifacts,
    atomic_write_json,
    ensure_safe_dir,
    read_json_safe,
    read_jsonl_safe,
    resolve_trading_day,
    verify_premarket_chain,
)
from qsys.research.kpl_auction_shadow.rules import (
    AuctionCandidateInput,
    SentimentDecision,
    compute_entry_qty,
    evaluate_auction_funnel,
    evaluate_exit_e3,
    is_limit_down,
    is_limit_up,
    rank_top_themes,
)

log = structlog.get_logger("kpl-shadow-settle")

INITIAL_CASH = 1_000_000.0
FRICTION_RATE = 0.004


def _load_today_limits(warehouse: Path, session: date) -> dict[str, tuple[float, float]]:
    part = warehouse / "price_limits_daily" / f"year={session.year}" / "part.parquet"
    if not part.exists():
        return {}
    df = pl.scan_parquet(part)
    dcol = "dt" if "dt" in df.collect_schema().names() else "trade_date"
    rows = df.filter(pl.col(dcol) == session).select(["symbol", "limit_up", "limit_down"]).collect()
    return {
        str(r["symbol"]): (float(r["limit_up"]), float(r["limit_down"]))
        for r in rows.iter_rows(named=True)
        if r["limit_up"] is not None and r["limit_down"] is not None
    }


def _load_today_daily_close(warehouse: Path, session: date) -> dict[str, tuple[float, float]]:
    """Return symbol -> (close, prev_close)."""
    part = warehouse / "tushare_daily" / f"year={session.year}" / "part.parquet"
    if not part.exists():
        return {}
    lf = pl.scan_parquet(part)
    cols = set(lf.collect_schema().names())
    dcol = "dt" if "dt" in cols else "trade_date"
    pcol = "pre_close" if "pre_close" in cols else "prev_close"
    sel = ["symbol", "close"] + ([pcol] if pcol in cols else [])
    rows = lf.filter(pl.col(dcol) == session).select(sel).collect()
    out: dict[str, tuple[float, float]] = {}
    for r in rows.iter_rows(named=True):
        out[str(r["symbol"])] = (float(r["close"] or 0.0), float(r.get(pcol) or 0.0))
    return out


def _load_minute_bars(
    warehouse: Path, session: date, watch_symbols: set[str]
) -> tuple[dict[str, dict[str, float]], dict[str, list[tuple[int, int, float, float, float, float]]]]:
    """Read 09:30 opening auction bars (all market) + full intraday bars for watched symbols (visible_at guarded)."""
    part = warehouse / "bar_minute_1m" / f"year={session.year}" / f"date={session:%Y%m%d}" / "part.parquet"
    if not part.exists():
        return {}, {}
    lf = pl.scan_parquet(part)
    schema_cols = set(lf.collect_schema().names())
    cols = ["symbol", "ts", "open", "high", "low", "close", "amount"]
    has_vis = "visible_at" in schema_cols
    if has_vis:
        cols.append("visible_at")
    df = lf.select(cols).collect()
    if has_vis:
        bad = df.filter(pl.col("visible_at").is_null() | (pl.col("visible_at") < pl.col("ts"))).height
        if bad > 0:
            raise PremarketChainError(f"bar_minute_1m 存在 {bad} 条 visible_at < ts 的前视污染记录")
        df = df.sort(["symbol", "ts", "visible_at"]).unique(subset=["symbol", "ts"], keep="last")
    else:
        df = df.sort(["symbol", "ts"]).unique(subset=["symbol", "ts"], keep="last")
    df = df.with_columns([
        pl.col("ts").dt.hour().cast(pl.Int32).alias("hh"),
        pl.col("ts").dt.minute().cast(pl.Int32).alias("mm"),
    ])
    open_bars: dict[str, dict[str, float]] = {}
    for sym, op, cl, amt in (
        df.filter((pl.col("hh") == 9) & (pl.col("mm") == 30))
        .select(["symbol", "open", "close", "amount"])
        .iter_rows()
    ):
        open_bars[str(sym)] = {"open": float(op or cl or 0.0), "price": float(cl or op or 0.0), "amount": float(amt or 0.0)}

    intraday: dict[str, list[tuple[int, int, float, float, float, float]]] = {}
    if watch_symbols:
        sub = (
            df.filter(pl.col("symbol").is_in(sorted(watch_symbols)))
            .filter((pl.col("hh") * 60 + pl.col("mm") >= 9 * 60 + 31) & (pl.col("hh") * 60 + pl.col("mm") <= 15 * 60))
            .sort(["symbol", "ts"])
        )
        for sym, hh, mm, op, hi, lo, cl in sub.select(["symbol", "hh", "mm", "open", "high", "low", "close"]).iter_rows():
            intraday.setdefault(str(sym), []).append(
                (int(hh), int(mm), float(op or 0.0), float(hi or 0.0), float(lo or 0.0), float(cl or 0.0))
            )
    return open_bars, intraday


def _load_auction_ticks(
    warehouse: Path, session: date, symbols: set[str]
) -> tuple[dict[str, tuple[float | None, float | None]], dict[str, list[dict[str, Any]]]]:
    """Extract p_0920, p_0924 (LOCF) & compact trace from warehouse/auction_ticks/year=YYYY/part.parquet (2A-B-1)."""
    part = warehouse / "auction_ticks" / f"year={session.year}" / "part.parquet"
    if not part.exists():
        # Legacy fallback for synthetic per-date layouts
        part = warehouse / "auction_ticks" / f"year={session.year}" / f"date={session:%Y%m%d}" / "part.parquet"
    if not part.exists() or not symbols:
        return {}, {}
    lf = pl.scan_parquet(part)
    schema_cols = set(lf.collect_schema().names())
    if "dt" in schema_cols:
        lf = lf.filter(pl.col("dt") == session)
    vol_col = "bid_vol1" if "bid_vol1" in schema_cols else ("bid1_volume" if "bid1_volume" in schema_cols else None)
    sel_cols = ["symbol", "ts", "bid1"] + ([vol_col] if vol_col else [])
    df = (
        lf.filter(pl.col("symbol").is_in(sorted(symbols)) & (pl.col("ts").dt.date() == session))
        .select(sel_cols)
        .collect()
        .with_columns([
            (
                pl.col("ts").dt.hour().cast(pl.Int32) * 3600
                + pl.col("ts").dt.minute().cast(pl.Int32) * 60
                + pl.col("ts").dt.second().cast(pl.Int32)
            ).alias("sec"),
            pl.col("ts").dt.time().is_between(time(9, 20), time(9, 20, 15)).alias("by_p20"),
            pl.col("ts").dt.time().is_between(time(9, 20), time(9, 24)).alias("by_p24"),
        ])
        .filter((pl.col("sec") >= 9 * 3600 + 15 * 60) & (pl.col("sec") <= 9 * 3600 + 25 * 60 + 5))
        .sort(["symbol", "ts"], maintain_order=True)
    )
    micro: dict[str, tuple[float | None, float | None]] = {}
    traces: dict[str, list[dict[str, Any]]] = {}
    for (sym,), grp in df.group_by(["symbol"], maintain_order=True):
        s_str = str(sym)
        p20: float | None = None
        p24: float | None = None
        pts: list[dict[str, Any]] = []
        last_bucket = -1
        for row in grp.iter_rows(named=True):
            b1 = float(row["bid1"] or 0.0)
            if not math.isfinite(b1) or b1 <= 0:
                continue
            sec_i = int(row["sec"])
            if row["by_p20"]:
                p20 = b1
            if row["by_p24"]:
                p24 = b1
            bucket = sec_i // 30
            if bucket != last_bucket:
                last_bucket = bucket
                pts.append({
                    "t": f"{sec_i // 3600:02d}:{(sec_i % 3600) // 60:02d}:{sec_i % 60:02d}",
                    "price": b1,
                    "vol": int((row.get(vol_col) if vol_col else 0) or 0),
                })
        micro[s_str] = (p20, p24)
        traces[s_str] = pts
    return micro, traces


def _load_latest_book_state(shadow_root: Path, session: date) -> dict[str, Any]:
    state_dir = ensure_safe_dir(shadow_root, "state")
    prev_files = sorted(p for p in state_dir.glob("book_state_*.json") if p.stem < f"book_state_{session:%Y%m%d}")
    if prev_files:
        data = read_json_safe(shadow_root, f"state/{prev_files[-1].name}")
        if data is not None:
            return data
    return {
        "books": {
            "expanded": {"cash": INITIAL_CASH, "positions": {}, "settled_days": 0, "closed_trades": 0},
            "zt_only": {"cash": INITIAL_CASH, "positions": {}, "settled_days": 0, "closed_trades": 0},
        }
    }


def _settle_one_book(
    *,
    book_name: str,
    book_state: dict[str, Any],
    snapshot: dict[str, Any],
    session: date,
    open_bars: dict[str, dict[str, float]],
    intraday_bars: dict[str, list[tuple[int, int, float, float, float, float]]],
    limits: dict[str, tuple[float, float]],
    daily_close: dict[str, tuple[float, float]],
    micro_map: dict[str, tuple[float | None, float | None]],
    top_themes: list[Any],
    chain_hash: str,
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    """Settle chronologically: (1) 09:25 funnel -> (2) 09:32 entries using pre-open cash/slots -> (3) 09:35-14:55 T+1 exits (2A-B-2)."""
    cash = float(book_state.get("cash", INITIAL_CASH))
    positions: dict[str, dict[str, Any]] = {k: dict(v) for k, v in (book_state.get("positions") or {}).items()}
    closed_trades_today: list[dict[str, Any]] = []

    # Pre-open corporate-action adjustment for existing positions (avg_cost / qty consistency)
    for sym, pos in positions.items():
        _, today_pc = daily_close.get(sym, (0.0, 0.0))
        prev_last = float(pos.get("last_price") or 0.0)
        if prev_last > 0 and today_pc > 0 and abs(today_pc - prev_last) / prev_last > 0.02:
            ratio = today_pc / prev_last
            pos["avg_cost"] = round(float(pos["avg_cost"]) * ratio, 4)
            pos["qty"] = max(1, int(round(int(pos["qty"]) / ratio)))
            pos["last_price"] = today_pc

    # Snapshot pre-open equity, cash, and occupied slots BEFORE any intraday sells (no lookahead cash reuse!)
    preopen_equity = cash + sum(int(p["qty"]) * float(p.get("last_price", p["avg_cost"])) for p in positions.values())
    existing_symbols = set(positions.keys())

    # 1) Evaluate 09:25 funnel
    sent_raw = snapshot["sentiment"]
    sentiment = SentimentDecision(
        regime=sent_raw["regime"],
        max_exposure=float(sent_raw["max_exposure"]),
        max_slots=int(sent_raw["max_slots"]),
        per_slot_budget=float(sent_raw["per_slot_budget"]),
        n_zt=int(sent_raw["n_zt"]),
        n_zb=int(sent_raw["n_zb"]),
        n_dt=int(sent_raw["n_dt"]),
        zb_rate=float(sent_raw["zb_rate"]),
    )
    pool_syms: list[str] = list(snapshot["pools"].get(book_name, []))
    t1_themes_all = snapshot.get("t1_themes_all", {})
    t1_hot = snapshot.get("t1_hot", {})
    prev_close = snapshot.get("prev_close", {})
    prev_amount = snapshot.get("prev_amount", {})

    cands: list[AuctionCandidateInput] = []
    for sym in pool_syms:
        ob = open_bars.get(sym, {})
        lim = limits.get(sym, (None, None))
        p20, p24 = micro_map.get(sym, (None, None))
        th_pairs = tuple((t[0], t[1]) for t in t1_themes_all.get(sym, []))
        cands.append(AuctionCandidateInput(
            symbol=sym,
            name=sym,
            prev_close=float(prev_close.get(sym) or 0.0),
            prev_amount=float(prev_amount.get(sym) or 0.0),
            limit_up=lim[0],
            limit_down=lim[1],
            op_0925=float(ob.get("open") or 0.0),
            bid_amt=float(ob.get("amount") or 0.0),
            p_0920=p20,
            p_0924=p24,
            themes=th_pairs,
            hot_num=int(t1_hot.get(sym, 0)),
        ))

    funnel = evaluate_auction_funnel(
        cands,
        sentiment=sentiment,
        top_themes=top_themes,
        book=book_name,
        frozen_hot_p80=float(snapshot.get("hot_p80_threshold", 0.0)),
    )

    # 2) Execute 09:32 entries strictly using pre-open free slots & pre-open cash (ts=09:33 bar open = 09:32:00 fill)
    free_slots = max(0, sentiment.max_slots - len(existing_symbols))
    for item in funnel.selected[:free_slots]:
        sym = item["symbol"]
        if sym in positions:
            continue
        bars = intraday_bars.get(sym, [])
        up, dn = limits.get(sym, (None, None))
        bar_0931 = next((b for b in bars if b[0] == 9 and b[1] == 31), None)
        if bar_0931 is not None and is_limit_up(bar_0931[5], up):
            continue  # 09:31 already sealed limit-up -> unfillable
        bar_fill = next((b for b in bars if b[0] == 9 and b[1] == 33), None) or next(
            (b for b in bars if b[0] == 9 and b[1] == 32), None
        )
        if bar_fill is None or bar_fill[2] <= 0:
            continue
        buy_px = bar_fill[2]
        qty = compute_entry_qty(
            budget=preopen_equity * sentiment.per_slot_budget,
            avail_cash=cash,
            buy_price=buy_px,
            prev_amount=float(prev_amount.get(sym) or 0.0),
            bid_amt=float(item.get("bid_amt_rmb") or 0.0),
            limit_up=up,
            limit_down=dn,
            friction_half=FRICTION_RATE / 2.0,
        )
        if qty <= 0:
            continue
        cost = qty * buy_px * (1.0 + FRICTION_RATE / 2.0)
        cash -= cost
        cl_today = daily_close.get(sym, (buy_px, buy_px))[0]
        positions[sym] = {
            "symbol": sym,
            "name": item["name"],
            "buy_date": session.isoformat(),
            "avg_cost": round(buy_px, 4),
            "qty": qty,
            "last_price": cl_today,
            "peak_ret": 0.0,
            "theme": item["theme_name"],
            "snapshot_hash": chain_hash[:12],
            "timeline": [
                {
                    "type": "pre",
                    "time": str(snapshot.get("frozen_at", "")),
                    "title": "盘前零前视快照冻结",
                    "tag": f"{sentiment.regime} 档位",
                    "desc": f"T-1 涨停 {sentiment.n_zt} / 客观跌停 {sentiment.n_dt} / 炸板率 {sentiment.zb_rate*100:.1f}%，人气阈值 {funnel.hot_threshold:.0f}。",
                    "pills": [f"T-1 人气分：{item['hot_num']}", f"快照哈希：{chain_hash[:12]}"],
                },
                {
                    "type": "buy",
                    "time": f"{session.isoformat()} 09:32:00",
                    "title": "09:25 绿灯确认 → 09:32 物理可成交价建仓",
                    "tag": f"买入 {qty} 股",
                    "desc": f"命中主线「{item['theme_name']}」，09:20→25 归一化斜率 {item['rel_slope']:+.3f}，按 09:32 物理可成交价 ¥{buy_px:.2f} 建仓（严格 T+1 冻结）。",
                    "pills": [f"成交价：¥{buy_px:.2f}", f"建仓金额：¥{cost:,.0f}"],
                },
            ],
        }
        item["buy_price"] = round(buy_px, 3)

    # 3) Exits on pre-existing positions (strict T+1: buy_date < session) chronologically AFTER 09:32
    for sym in list(existing_symbols):
        pos = positions[sym]
        buy_dt = date.fromisoformat(pos["buy_date"])
        if buy_dt >= session:
            continue
        bars = intraday_bars.get(sym, [])
        up, dn = limits.get(sym, (None, None))
        avg_cost = float(pos["avg_cost"])
        peak_ret = float(pos.get("peak_ret", 0.0))
        pending_reason: str | None = None
        sold = False

        for hh, mm, op, hi, lo, cl in bars:
            if pending_reason is not None:
                if op > 0 and not is_limit_down(op, dn):
                    qty = int(pos["qty"])
                    proceeds = qty * op * (1.0 - FRICTION_RATE / 2.0)
                    cash += proceeds
                    net_ret = (op / avg_cost) * (1.0 - FRICTION_RATE) - 1.0
                    pnl = proceeds - qty * avg_cost * (1.0 + FRICTION_RATE / 2.0)
                    timeline = list(pos.get("timeline", []))
                    timeline.append({
                        "type": "sell-win" if net_ret >= 0 else "sell-loss",
                        "time": f"{session.isoformat()} {hh:02d}:{mm:02d}:00",
                        "title": pending_reason,
                        "tag": f"净收益 {net_ret * 100:+.2f}%",
                        "desc": f"严格 T+1 触发 {pending_reason}，按下一分钟开盘价 ¥{op:.2f} 纪律平仓。",
                        "pills": [f"卖出价：¥{op:.2f}", f"扣 0.40% 摩擦净收益：{net_ret * 100:+.2f}%"],
                    })
                    closed_trades_today.append({
                        "id": f"TR-{pos['buy_date'].replace('-', '')}-{sym}-{book_name}",
                        "book": book_name,
                        "state": "win" if net_ret >= 0 else "loss",
                        "buy_date": pos["buy_date"],
                        "sell_date": session.isoformat(),
                        "symbol": sym,
                        "name": pos.get("name", sym),
                        "theme": pos.get("theme", ""),
                        "buy_price": round(avg_cost, 3),
                        "sell_price": round(op, 3),
                        "qty": qty,
                        "net_ret": round(net_ret, 6),
                        "pnl_rmb": round(pnl, 2),
                        "exit_reason": pending_reason,
                        "snapshot_hash": pos.get("snapshot_hash", chain_hash[:12]),
                        "timeline": timeline,
                    })
                    del positions[sym]
                    sold = True
                    break
                continue

            if cl <= 0:
                continue
            hi_ret = (hi / avg_cost - 1.0) if hi > 0 else (cl / avg_cost - 1.0)
            peak_ret = max(peak_ret, hi_ret)
            decision = evaluate_exit_e3(
                cur_price=cl,
                avg_cost=avg_cost,
                prev_peak_ret=peak_ret,
                limit_up=up,
                now_time=time(hh, mm),
                buy_date=buy_dt,
                today=session,
                available_qty=int(pos["qty"]),
            )
            peak_ret = decision.new_peak_ret
            if decision.should_sell:
                pending_reason = decision.reason

        if not sold:
            pos["peak_ret"] = round(peak_ret, 6)
            cl_today = daily_close.get(sym, (avg_cost, avg_cost))[0]
            pos["last_price"] = cl_today
            pos.setdefault("timeline", []).append({
                "type": "hold",
                "time": f"{session.isoformat()} 15:00:00",
                "title": "收盘封板 / 规则锁仓持有",
                "tag": "涨停不卖",
                "desc": f"收盘价 ¥{cl_today:.2f}，按 E3 + 涨停锁仓规则继续持有至下一交易日。",
                "pills": [f"收盘价：¥{cl_today:.2f}", f"累计最高浮盈：{peak_ret * 100:+.1f}%"],
            })

    # 4) End-of-day mark to market
    mv = sum(int(p["qty"]) * float(daily_close.get(sym, (p["avg_cost"], p["avg_cost"]))[0]) for sym, p in positions.items())
    total_equity = round(cash + mv, 2)
    next_state = {
        "cash": round(cash, 2),
        "positions": positions,
        "total_equity": total_equity,
        "settled_days": int(book_state.get("settled_days", 0)) + 1,
        "closed_trades": int(book_state.get("closed_trades", 0)) + len(closed_trades_today),
    }
    book_radar = {
        "book": book_name,
        "hot_threshold": funnel.hot_threshold,
        "funnel_steps": funnel.funnel_steps,
        "evaluated": funnel.evaluated,
        "selected": funnel.selected,
        "waitlist": funnel.waitlist,
        "total_equity": total_equity,
        "cum_return": round(total_equity / INITIAL_CASH - 1.0, 6),
        "settled_days": next_state["settled_days"],
        "closed_trades": next_state["closed_trades"],
        "open_positions": list(positions.values()),
    }
    return next_state, book_radar, closed_trades_today


def run_settle(
    *,
    warehouse: Path,
    shadow_root: Path,
    session: date,
) -> dict[str, Any]:
    """Run idempotent 20:10 post-close settlement for both shadow books."""
    state_rel = f"state/book_state_{session:%Y%m%d}.json"

    is_open, _ = resolve_trading_day(warehouse, session, need_prev_day=False)
    if not is_open:
        assert_no_holiday_artifacts(shadow_root, session)
        log.info(
            "kpl_shadow.settle_skipped_non_trading_day",
            session=str(session),
            status="skipped",
            reason="non_trading_day",
        )
        return {"status": "skipped", "reason": "non_trading_day", "session": str(session)}

    for sub in ("radar", "equity", "ledger", "state", "traces"):
        ensure_safe_dir(shadow_root, sub)

    if read_json_safe(shadow_root, state_rel) is not None:
        log.info("kpl_shadow.settle_already_done", session=str(session))
        return {"status": "already_settled", "session": str(session)}

    ok, msg, chain_entry = verify_premarket_chain(shadow_root, session=session)
    if not ok or chain_entry is None:
        raise PremarketChainError(f"20:10 结算拒绝（盘前哈希链校验失败）：{msg}")

    snapshot = read_json_safe(shadow_root, f"snapshots/premarket_{session:%Y%m%d}.json")
    if snapshot is None:
        raise PremarketChainError(f"缺少盘前快照: {session}")

    limits = _load_today_limits(warehouse, session)
    daily_close = _load_today_daily_close(warehouse, session)
    st_part = warehouse / "stock_st_daily" / f"year={session.year}" / "part.parquet"
    has_st_today = False
    if st_part.exists():
        st_lf = pl.scan_parquet(st_part)
        st_dcol = "dt" if "dt" in st_lf.collect_schema().names() else "trade_date"
        has_st_today = st_lf.filter(pl.col(st_dcol) == session).limit(1).collect().height > 0
    prev_state = _load_latest_book_state(shadow_root, session)

    watch_syms: set[str] = set(snapshot["pools"].get("expanded", [])) | set(snapshot["pools"].get("zt_only", []))
    for b in ("expanded", "zt_only"):
        watch_syms.update((prev_state["books"].get(b, {}).get("positions") or {}).keys())

    open_bars, intraday_bars = _load_minute_bars(warehouse, session, watch_syms)
    if not open_bars or not limits or not daily_close or not has_st_today:
        return {"status": "data_missing", "session": str(session), "reason": "today_archive_incomplete"}

    micro_map, traces_map = _load_auction_ticks(warehouse, session, watch_syms)

    # Shared full-market Top-5 themes (identical function to live quote_latest)
    t1_themes_all = {
        sym: [(t[0], t[1]) for t in items]
        for sym, items in (snapshot.get("t1_themes_all") or {}).items()
    }
    prev_close_all = {sym: vals[1] for sym, vals in daily_close.items() if vals[1] > 0}
    top_themes = rank_top_themes(open_bars, limits, prev_close_all, t1_themes_all, top_n=5)

    new_books_state: dict[str, Any] = {}
    books_radar: dict[str, Any] = {}
    all_closed: list[dict[str, Any]] = []

    for bname in ("expanded", "zt_only"):
        nxt_state, b_radar, closed = _settle_one_book(
            book_name=bname,
            book_state=prev_state["books"][bname],
            snapshot=snapshot,
            session=session,
            open_bars=open_bars,
            intraday_bars=intraday_bars,
            limits=limits,
            daily_close=daily_close,
            micro_map=micro_map,
            top_themes=top_themes,
            chain_hash=str(chain_entry["chain_hash"]),
        )
        new_books_state[bname] = nxt_state
        books_radar[bname] = b_radar
        all_closed.extend(closed)

    live_snap = read_json_safe(shadow_root, f"live/intraday_{session:%Y%m%d}.json")
    live_reconcile = None
    if live_snap is not None:
        live_sel = sorted(x["symbol"] for x in live_snap.get("selected", []))
        settle_sel = sorted(x["symbol"] for x in books_radar["expanded"]["selected"])
        live_reconcile = {
            "live_selected": live_sel,
            "settled_selected": settle_sel,
            "matched": live_sel == settle_sel,
            "live_theme_source": live_snap.get("theme_source", "unknown"),
        }

    radar_payload = {
        "schema_version": 1,
        "session": session.isoformat(),
        "settled_at": datetime.now(BJ_TZ).isoformat(timespec="seconds"),
        "frozen_at": snapshot.get("frozen_at"),
        "chain_hash": chain_entry["chain_hash"],
        "sentiment": snapshot["sentiment"],
        "top_themes": [
            {
                "code": t.code,
                "name": t.name,
                "score": t.score,
                "yiziban_count": t.yiziban_count,
                "strong_count": t.strong_count,
                "leader_text": t.leader_text,
            }
            for t in top_themes
        ],
        "books": books_radar,
        "live_reconcile": live_reconcile,
    }
    atomic_write_json(shadow_root, f"radar/radar_{session:%Y%m%d}.json", radar_payload)
    atomic_write_json(shadow_root, f"traces/tick_trace_{session:%Y%m%d}.json", {"session": session.isoformat(), "traces": traces_map})

    # Compute equal-weighted market daily return & regime-scaled benchmark (2A-M-1)
    mkt_rets = [(cl / pc - 1.0) for cl, pc in daily_close.values() if cl > 0 and pc > 0]
    mkt_day_ret = (sum(mkt_rets) / len(mkt_rets)) if mkt_rets else 0.0
    max_exp = float(snapshot["sentiment"]["max_exposure"])
    prev_bm_mkt = float(prev_state.get("bench_mkt_nav", 1.0))
    prev_bm_reg = float(prev_state.get("bench_regime_nav", 1.0))
    bm_mkt_nav = round(prev_bm_mkt * (1.0 + mkt_day_ret), 6)
    bm_reg_nav = round(prev_bm_reg * (1.0 + mkt_day_ret * max_exp), 6)

    existing_eq_keys = {
        (r.get("session"), r.get("book"))
        for r in read_jsonl_safe(shadow_root, "equity/equity_curve.jsonl")
    }
    for bname in ("expanded", "zt_only"):
        if (session.isoformat(), bname) not in existing_eq_keys:
            append_jsonl_safe(shadow_root, "equity/equity_curve.jsonl", {
                "session": session.isoformat(),
                "book": bname,
                "total_equity": new_books_state[bname]["total_equity"],
                "cum_return": books_radar[bname]["cum_return"],
                "bench_mkt_cum_return": round(bm_mkt_nav - 1.0, 6),
                "bench_regime_cum_return": round(bm_reg_nav - 1.0, 6),
                "settled_days": new_books_state[bname]["settled_days"],
                "closed_trades": new_books_state[bname]["closed_trades"],
            })

    existing_trade_ids = {r.get("id") for r in read_jsonl_safe(shadow_root, "ledger/trades.jsonl")}
    for tr in all_closed:
        if tr["id"] not in existing_trade_ids:
            append_jsonl_safe(shadow_root, "ledger/trades.jsonl", tr)

    atomic_write_json(shadow_root, state_rel, {
        "session": session.isoformat(),
        "bench_mkt_nav": bm_mkt_nav,
        "bench_regime_nav": bm_reg_nav,
        "books": new_books_state,
    })
    log.info("kpl_shadow.settle_done", session=str(session), closed_trades=len(all_closed))
    return {"status": "settled", "session": str(session), "closed_trades": len(all_closed)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KPL 主线竞价影子盘 20:10 盘后盲测结算")
    parser.add_argument("--warehouse", type=Path, default=Path("warehouse"))
    parser.add_argument("--shadow-root", type=Path, required=True)
    parser.add_argument("--date", default=None, help="目标交易日 YYYY-MM-DD，默认今日 CST")
    args = parser.parse_args(argv)

    session = date.fromisoformat(args.date) if args.date else datetime.now(BJ_TZ).date()
    result = run_settle(warehouse=args.warehouse, shadow_root=args.shadow_root, session=session)
    return 0 if result["status"] in ("settled", "already_settled", "skipped") else 2


if __name__ == "__main__":
    raise SystemExit(main())
