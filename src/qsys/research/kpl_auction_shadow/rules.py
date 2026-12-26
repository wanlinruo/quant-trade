"""Shared pure rules for P4_from_P3 (normalized 10cm/20cm) and E3 trailing-stop exit.

Used identically by prepare, BacktestEngine, PaperRuntime live mode, and settle (20:10).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, time
from statistics import median
from typing import Any

LIMIT_TOL = 0.005
UNBOUNDED_LIMIT_SENTINEL = 999_000.0

# Frozen Mainline-4 P4_from_P3 normalized parameters (INT-B-1: never silently drift)
MIN_REL_BID_PCT = -0.20
MAX_REL_BID_PCT = 0.70
MIN_BID_AMT_RMB = 15_000_000.0
MIN_BID_AMT_RATIO = 0.02
MAX_BID_AMT_RATIO = 0.20
TRAP_REL_BID_PCT = 0.50
TRAP_BID_AMT_RATIO = 0.15
MIN_REL_SLOPE = 0.0
MIN_REL_TAIL = -0.10
THEME_STRONG_REL_BID_PCT = 0.30

# Frozen T-1 sentiment thresholds (Mainline 4 GO)
FROZEN_LIMIT_DOWN_MIN = 25
FROZEN_ZT_MAX = 25
FROZEN_ZB_RATE_MIN = 0.40
STRONG_ZT_MIN = 45
STRONG_ZB_RATE_MAX = 0.35
STRONG_DT_MAX = 10

THEME_YIZIBAN_MIN_AMT = 5_000_000.0
THEME_YIZIBAN_WEIGHT = 3
THEME_MIN_SCORE = 3

# Frozen E3 exit defaults (strict T+1)
DEFAULT_TRAIL_TRIGGER = 0.05
DEFAULT_TRAIL_DRAWDOWN = 0.03
DEFAULT_EOD_CHECK_TIME = time(14, 55)


def is_valid_limit_price(price: float | None) -> bool:
    return price is not None and 0.02 < float(price) < UNBOUNDED_LIMIT_SENTINEL


def limit_pct_of(limit_up: float, prev_close: float) -> float:
    if prev_close <= 0 or not is_valid_limit_price(limit_up):
        return 0.10
    raw = round(limit_up / prev_close - 1.0, 2)
    return raw if raw >= 0.04 else 0.10


def is_limit_up(price: float, limit_up: float | None) -> bool:
    return is_valid_limit_price(limit_up) and price >= float(limit_up) - LIMIT_TOL


def is_limit_down(price: float, limit_down: float | None) -> bool:
    return is_valid_limit_price(limit_down) and price <= float(limit_down) + LIMIT_TOL


@dataclass(frozen=True, slots=True)
class SentimentDecision:
    regime: str  # strong | neutral | frozen
    max_exposure: float
    max_slots: int
    per_slot_budget: float
    n_zt: int
    n_zb: int
    n_dt: int
    zb_rate: float


def classify_sentiment(n_zt: int, n_zb: int, n_dt: int) -> SentimentDecision:
    zb_rate = (n_zb / (n_zt + n_zb)) if (n_zt + n_zb) > 0 else 0.0
    if n_dt >= FROZEN_LIMIT_DOWN_MIN or (n_zt < FROZEN_ZT_MAX and zb_rate > FROZEN_ZB_RATE_MIN):
        return SentimentDecision("frozen", 0.0, 0, 0.0, n_zt, n_zb, n_dt, round(zb_rate, 4))
    if n_zt >= STRONG_ZT_MIN and zb_rate < STRONG_ZB_RATE_MAX and n_dt < STRONG_DT_MAX:
        return SentimentDecision("strong", 0.90, 3, 0.30, n_zt, n_zb, n_dt, round(zb_rate, 4))
    return SentimentDecision("neutral", 0.50, 2, 0.25, n_zt, n_zb, n_dt, round(zb_rate, 4))


@dataclass(frozen=True, slots=True)
class ThemeScore:
    code: str
    name: str
    score: int
    yiziban_count: int
    strong_count: int
    leader_text: str


def rank_top_themes(
    quotes_by_symbol: Mapping[str, Mapping[str, float]],
    limits_by_symbol: Mapping[str, tuple[float, float]],
    prev_close_by_symbol: Mapping[str, float],
    t1_themes_by_symbol: Mapping[str, Sequence[tuple[str, str]]],
    *,
    name_by_symbol: Mapping[str, str] | None = None,
    top_n: int = 5,
) -> list[ThemeScore]:
    """Aggregate 09:25 Top-N capital themes identically across live quote_latest & 20:10 settle."""
    scores: dict[str, int] = defaultdict(int)
    yz_counts: dict[str, int] = defaultdict(int)
    st_counts: dict[str, int] = defaultdict(int)
    theme_names: dict[str, str] = {}
    leaders: dict[str, tuple[int, float, str]] = {}

    for sym, q in quotes_by_symbol.items():
        themes = t1_themes_by_symbol.get(sym)
        if not themes:
            continue
        op = float(q.get("open") or q.get("price") or 0.0)
        amt = float(q.get("amount") or 0.0)
        pc = float(prev_close_by_symbol.get(sym) or q.get("prev_close") or 0.0)
        if op <= 0 or pc <= 0:
            continue
        lim = limits_by_symbol.get(sym)
        up = lim[0] if lim else None
        l_pct = limit_pct_of(up, pc) if is_valid_limit_price(up) else 0.10
        rel_bid = ((op / pc) - 1.0) / l_pct

        is_yz = is_limit_up(op, up) and (amt >= THEME_YIZIBAN_MIN_AMT)
        is_strong = (not is_limit_up(op, up)) and (rel_bid >= THEME_STRONG_REL_BID_PCT) and (amt >= MIN_BID_AMT_RMB)
        if not is_yz and not is_strong:
            continue

        disp = (name_by_symbol or {}).get(sym, sym)
        pct_str = f"{(op / pc - 1.0) * 100:+.1f}%"
        cand_rank = (THEME_YIZIBAN_WEIGHT if is_yz else 1, amt, f"先锋：{disp}({'一字' if is_yz else pct_str})")

        for code, tname in themes:
            theme_names.setdefault(code, tname or code)
            if is_yz:
                scores[code] += THEME_YIZIBAN_WEIGHT
                yz_counts[code] += 1
            else:
                scores[code] += 1
                st_counts[code] += 1
            prev_lead = leaders.get(code)
            if prev_lead is None or cand_rank[:2] > prev_lead[:2]:
                leaders[code] = cand_rank

    ranked = sorted(
        ((code, sc) for code, sc in scores.items() if sc >= THEME_MIN_SCORE),
        key=lambda kv: (-kv[1], kv[0]),
    )[:top_n]
    return [
        ThemeScore(
            code=code,
            name=theme_names.get(code, code),
            score=sc,
            yiziban_count=yz_counts[code],
            strong_count=st_counts[code],
            leader_text=leaders.get(code, (0, 0.0, ""))[2],
        )
        for code, sc in ranked
    ]


@dataclass(frozen=True, slots=True)
class AuctionCandidateInput:
    symbol: str
    name: str
    prev_close: float
    prev_amount: float
    limit_up: float | None
    limit_down: float | None
    op_0925: float
    bid_amt: float
    p_0920: float | None
    p_0924: float | None
    themes: tuple[tuple[str, str], ...]
    hot_num: int


@dataclass(frozen=True, slots=True)
class FunnelResult:
    sentiment: SentimentDecision
    top_themes: list[ThemeScore]
    hot_threshold: float
    funnel_steps: list[dict[str, Any]]
    evaluated: list[dict[str, Any]]
    selected: list[dict[str, Any]]
    waitlist: list[dict[str, Any]]


def evaluate_auction_funnel(
    candidates: Sequence[AuctionCandidateInput],
    *,
    sentiment: SentimentDecision,
    top_themes: list[ThemeScore],
    book: str,
    frozen_hot_p80: float,
) -> FunnelResult:
    """Evaluate 5-step P4_from_P3 funnel with per-layer pass/drop diagnostics."""
    top_codes = {t.code for t in top_themes}
    evaluated: list[dict[str, Any]] = []

    if sentiment.regime == "frozen" or sentiment.max_slots <= 0:
        for c in candidates:
            evaluated.append({
                "symbol": c.symbol,
                "name": c.name,
                "stage_reached": 1,
                "passed_final": False,
                "status": "drop",
                "theme_code": c.themes[0][0] if c.themes else "",
                "theme_name": c.themes[0][1] if c.themes else "无主线",
                "open_pct": round((c.op_0925 / c.prev_close - 1.0) * 100, 2) if c.prev_close > 0 and c.op_0925 > 0 else 0.0,
                "bid_amt_ratio_pct": round((c.bid_amt / c.prev_amount) * 100, 2) if c.prev_amount > 0 else 0.0,
                "rel_slope": None,
                "rel_tail": None,
                "hot_num": c.hot_num,
                "reason": "情绪冰点熔断",
                "drop_note": f"T-1 客观跌停 {sentiment.n_dt} >= {FROZEN_LIMIT_DOWN_MIN}，强制空仓防守",
            })
        steps = [
            {"id": 1, "step": "① 监控池", "count": len(candidates), "pass_count": 0, "drop_count": len(candidates), "desc": "正常归档留证"},
            {"id": 2, "step": "② 情绪熔断门禁", "count": 0, "pass_count": 0, "drop_count": 0, "desc": f"T-1 跌停 {sentiment.n_dt} 触发冰点熔断"},
            {"id": 3, "step": "③ 09:20→25 微观", "count": 0, "pass_count": 0, "drop_count": 0, "desc": "冰点日停止开仓"},
            {"id": 4, "step": "④ Top5主线+人气", "count": 0, "pass_count": 0, "drop_count": 0, "desc": "冰点日停止开仓"},
            {"id": 5, "step": "⑤ 最终执行买入", "count": 0, "pass_count": 0, "drop_count": 0, "desc": "0% 空仓防守"},
        ]
        return FunnelResult(sentiment, top_themes, float(frozen_hot_p80), steps, evaluated, [], [])

    # Pass 1 & 2: Static + Ratio filter + Micro filter (compute P1 first to support zt_only median)
    stage2_items: list[dict[str, Any]] = []
    stage3_items: list[dict[str, Any]] = []

    for c in candidates:
        if c.prev_close <= 0 or c.prev_amount <= 0 or c.op_0925 <= 0:
            evaluated.append({
                "symbol": c.symbol, "name": c.name, "stage_reached": 1, "passed_final": False, "status": "drop",
                "theme_code": c.themes[0][0] if c.themes else "",
                "theme_name": c.themes[0][1] if c.themes else "无主线",
                "open_pct": 0.0, "bid_amt_ratio_pct": 0.0, "rel_slope": None, "rel_tail": None, "hot_num": c.hot_num,
                "reason": "竞价数据缺失", "drop_note": "第 2 层淘汰：缺少有效 09:25 竞价价或前日成交额",
            })
            continue

        l_pct = limit_pct_of(c.limit_up, c.prev_close) if is_valid_limit_price(c.limit_up) else 0.10
        open_ret = c.op_0925 / c.prev_close - 1.0
        rel_bid = open_ret / l_pct
        ratio = c.bid_amt / c.prev_amount
        rel_slope = (((c.op_0925 - c.p_0920) / c.prev_close) / l_pct) if c.p_0920 is not None and c.p_0920 > 0 else None
        rel_tail = (((c.op_0925 - c.p_0924) / c.prev_close) / l_pct) if c.p_0924 is not None and c.p_0924 > 0 else None

        hit_theme = next(((tc, tn) for tc, tn in c.themes if tc in top_codes), None)
        disp_tc, disp_tn = hit_theme if hit_theme else (c.themes[0] if c.themes else ("", "非Top5主线"))

        item: dict[str, Any] = {
            "symbol": c.symbol,
            "name": c.name,
            "stage_reached": 1,
            "passed_final": False,
            "status": "drop",
            "theme_code": disp_tc,
            "theme_name": disp_tn,
            "hit_top5_theme": hit_theme is not None,
            "open_pct": round(open_ret * 100, 2),
            "rel_bid_pct": round(rel_bid, 4),
            "bid_amt_rmb": round(c.bid_amt, 2),
            "bid_amt_ratio_pct": round(ratio * 100, 2),
            "rel_slope": round(rel_slope, 4) if rel_slope is not None else None,
            "rel_tail": round(rel_tail, 4) if rel_tail is not None else None,
            "hot_num": c.hot_num,
            "reason": "",
            "drop_note": "",
        }
        evaluated.append(item)

        # Step 2: static + ratio + trap
        if is_limit_up(c.op_0925, c.limit_up):
            item["reason"] = "一字顶板买不进"
            item["drop_note"] = "第 2 层淘汰：09:25 一字涨停无成交空间"
            continue
        if not (MIN_REL_BID_PCT <= rel_bid <= MAX_REL_BID_PCT):
            item["reason"] = "归一化涨幅越界"
            item["drop_note"] = f"第 2 层淘汰：rel_bid_pct={rel_bid:.2f} 不在 [{MIN_REL_BID_PCT}, {MAX_REL_BID_PCT}]"
            continue
        if c.bid_amt < MIN_BID_AMT_RMB:
            item["reason"] = "竞价额不足1500万"
            item["drop_note"] = f"第 2 层淘汰：竞价额 {c.bid_amt/1e4:.0f} 万 < 1500 万"
            continue
        if not (MIN_BID_AMT_RATIO <= ratio <= MAX_BID_AMT_RATIO):
            item["reason"] = "竞价量比越界"
            item["drop_note"] = f"第 2 层淘汰：占昨成交额比 {ratio*100:.1f}% 不在 [2%, 20%]"
            continue
        if rel_bid >= TRAP_REL_BID_PCT and ratio >= TRAP_BID_AMT_RATIO:
            item["reason"] = "高开巨量坑"
            item["drop_note"] = f"第 2 层淘汰：高开巨量核按钮特征 (rel_bid={rel_bid:.2f}, ratio={ratio*100:.1f}%)"
            continue

        item["stage_reached"] = 2
        stage2_items.append(item)

        # Step 3: 09:20 -> 09:25 micro
        if rel_slope is None or rel_tail is None:
            item["reason"] = "缺少09:20/24采样"
            item["drop_note"] = "第 3 层淘汰：无完整 09:20→09:25 不可撤单期采样"
            continue
        if rel_slope < MIN_REL_SLOPE or rel_tail < MIN_REL_TAIL:
            item["reason"] = "09:20→25 砸盘"
            item["drop_note"] = f"第 3 层淘汰：rel_slope={rel_slope:+.3f}, rel_tail={rel_tail:+.3f}"
            continue

        item["stage_reached"] = 3
        stage3_items.append(item)

    # Determine hot threshold per book
    if book == "zt_only":
        pos_hots = [x["hot_num"] for x in stage3_items if x["hot_num"] > 0]
        hot_threshold = float(median(pos_hots)) if pos_hots else 0.0
    else:
        hot_threshold = float(frozen_hot_p80)

    # Step 4: Top 5 theme resonance + T-1 hot_num
    stage4_items: list[dict[str, Any]] = []
    for item in stage3_items:
        if not item["hit_top5_theme"]:
            item["reason"] = "非Top5主线"
            item["drop_note"] = "第 4 层淘汰：未命中今日 09:25 Top 5 资金主线"
            continue
        if item["hot_num"] <= 0 or item["hot_num"] < hot_threshold:
            item["reason"] = "人气分不足"
            item["drop_note"] = f"第 4 层淘汰：hot_num={item['hot_num']} < 阈值 {hot_threshold:.0f}"
            continue
        item["stage_reached"] = 4
        stage4_items.append(item)

    # Step 5: Rank by (-rel_slope, symbol) and take top max_slots
    stage4_items.sort(key=lambda x: (-(x["rel_slope"] or 0.0), x["symbol"]))
    selected: list[dict[str, Any]] = []
    waitlist: list[dict[str, Any]] = []
    for rank, item in enumerate(stage4_items, start=1):
        if rank <= sentiment.max_slots:
            item["stage_reached"] = 5
            item["passed_final"] = True
            item["status"] = "buy"
            item["reason"] = f"绿灯买入 #{rank}"
            item["drop_note"] = f"通过全部 5 层，归一化抢筹斜率第 {rank} 顺位买入"
            selected.append(item)
        else:
            item["status"] = "wait"
            item["reason"] = f"满槽候补 #{rank}"
            item["drop_note"] = f"四维全部达标，但当日 {sentiment.max_slots} 槽已满排第 {rank} 位"
            waitlist.append(item)

    n1 = len(candidates)
    n2 = len(stage2_items)
    n3 = len(stage3_items)
    n4 = len(stage4_items)
    n5 = len(selected)
    steps = [
        {"id": 1, "step": "① 监控池", "count": n1, "pass_count": n2, "drop_count": n1 - n2, "desc": "昨日涨停 + T-1 高人气池"},
        {"id": 2, "step": "② 静态量比排雷", "count": n2, "pass_count": n3, "drop_count": n2 - n3, "desc": "归一化涨幅[-0.2,0.7] & 量比[2%,20%]"},
        {"id": 3, "step": "③ 09:20→25 微观", "count": n3, "pass_count": n4, "drop_count": n3 - n4, "desc": "不可撤单期拉升且尾分钟未砸"},
        {"id": 4, "step": "④ Top5主线+人气", "count": n4, "pass_count": n5, "drop_count": n4 - n5, "desc": f"Top5 主线 & hot ≥ {hot_threshold:.0f}"},
        {"id": 5, "step": "⑤ 最终执行买入", "count": n5, "pass_count": n5, "drop_count": 0, "desc": f"{sentiment.regime} 档位上限 {sentiment.max_slots} 槽"},
    ]
    return FunnelResult(sentiment, top_themes, hot_threshold, steps, evaluated, selected, waitlist)


def compute_entry_qty(
    *,
    budget: float,
    avail_cash: float,
    buy_price: float,
    prev_amount: float,
    bid_amt: float,
    limit_up: float | None,
    limit_down: float | None,
    friction_half: float = 0.002,
) -> int:
    """Compute entry lot-aligned shares with limit-price guard & liquidity capacity cap (2A-H-2)."""
    if buy_price <= 0 or avail_cash <= 0 or budget <= 0:
        return 0
    if is_limit_up(buy_price, limit_up) or is_limit_down(buy_price, limit_down):
        return 0
    cap = min(budget, avail_cash)
    if prev_amount > 0:
        cap = min(cap, prev_amount * 0.005)
    if bid_amt > 0:
        cap = min(cap, bid_amt * 0.05)
    if cap <= 0:
        return 0
    return (int(cap / (buy_price * (1.0 + friction_half))) // 100) * 100


@dataclass(frozen=True, slots=True)
class ExitDecision:
    should_sell: bool
    reason: str
    new_peak_ret: float


def evaluate_exit_e3(
    *,
    cur_price: float,
    avg_cost: float,
    prev_peak_ret: float,
    limit_up: float | None,
    now_time: time,
    buy_date: date,
    today: date,
    available_qty: int,
    trail_trigger: float = DEFAULT_TRAIL_TRIGGER,
    trail_drawdown: float = DEFAULT_TRAIL_DRAWDOWN,
    hard_stop_pct: float | None = None,
    eod_check_time: time = DEFAULT_EOD_CHECK_TIME,
) -> ExitDecision:
    """Strict T+1 E3 exit decision (avg_cost-based for corporate-action safety)."""
    if available_qty <= 0 or today <= buy_date:
        return ExitDecision(False, "T+1 冻结期不可卖", prev_peak_ret)
    if cur_price <= 0 or avg_cost <= 0:
        return ExitDecision(False, "缺少有效价格", prev_peak_ret)

    cur_ret = cur_price / avg_cost - 1.0
    peak_ret = max(prev_peak_ret, cur_ret)

    # D-19 authoritative limit-up check: if sealed limit-up, hold overnight
    if is_limit_up(cur_price, limit_up):
        return ExitDecision(False, "涨停锁仓", peak_ret)

    # Optional hard stop (disabled by default in E3)
    if hard_stop_pct is not None and cur_ret <= -abs(hard_stop_pct):
        return ExitDecision(True, f"盘中硬止损(≤-{abs(hard_stop_pct)*100:.1f}%)", peak_ret)

    # E3 trailing stop: peak >= +5% and drawdown >= 3%
    if peak_ret >= trail_trigger and (peak_ret - cur_ret) >= trail_drawdown:
        return ExitDecision(
            True,
            f"E3移动止盈(高+{peak_ret*100:.1f}%回撤{trail_drawdown*100:.0f}%)",
            peak_ret,
        )

    # 14:55 EOD non-limit-up exit (only when authoritative limit_up is known)
    if now_time >= eod_check_time:
        if not is_valid_limit_price(limit_up):
            return ExitDecision(False, "缺权威涨停价，延迟判定", peak_ret)
        return ExitDecision(True, "14:55 断板平仓", peak_ret)

    return ExitDecision(False, "持有观察", peak_ret)
