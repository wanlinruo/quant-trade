"""Premarket 09:00 freeze job: computes T-1 sentiment, hot_p80, candidate pools, and hash chain."""

from __future__ import annotations

import argparse
import math
from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import structlog

from qsys.data.pipeline.kpl_concepts import read_kpl_concept_day
from qsys.research.kpl_auction_shadow.io_guard import (
    BJ_TZ,
    PREMARKET_CUTOFF,
    PremarketChainError,
    append_premarket_chain,
    atomic_write_json,
    ensure_safe_dir,
    read_json_safe,
)
from qsys.research.kpl_auction_shadow.rules import (
    LIMIT_TOL,
    classify_sentiment,
    is_valid_limit_price,
)

log = structlog.get_logger("kpl-shadow-prepare")


MIN_PREV_AMOUNT_RMB = 100_000_000.0
MIN_LISTED_DAYS = 60


def _is_bse(symbol: str) -> bool:
    code = symbol.split(".", 1)[0]
    return symbol.endswith(".BJ") or code.startswith(("8", "4", "92"))


def _load_list_dates(warehouse: Path) -> dict[str, date]:
    for cand in (
        warehouse / "instruments" / "part.parquet",
        warehouse / "stock_basic" / "part.parquet",
    ):
        if cand.exists():
            df = pl.read_parquet(cand)
            cols = set(df.collect_schema().names())
            lcol = "list_date" if "list_date" in cols else None
            if lcol and "symbol" in cols:
                out: dict[str, date] = {}
                for sym, ld in df.select(["symbol", lcol]).iter_rows():
                    if ld is None:
                        continue
                    if isinstance(ld, date):
                        out[str(sym)] = ld
                    else:
                        s = str(ld).strip()
                        if len(s) == 8 and s.isdigit():
                            out[str(sym)] = date(int(s[:4]), int(s[4:6]), int(s[6:8]))
                        elif len(s) >= 10:
                            out[str(sym)] = date.fromisoformat(s[:10])
                return out
    return {}


def _load_open_days(warehouse: Path) -> list[date]:
    cal_dir = warehouse / "trading_calendar"
    if not cal_dir.exists():
        return []
    frames = [pl.read_parquet(p) for p in sorted(cal_dir.glob("year=*/part.parquet"))]
    if not frames:
        return []
    df = pl.concat(frames).filter(pl.col("is_open")).select("dt").unique().sort("dt")
    return [d if isinstance(d, date) else date.fromisoformat(str(d)[:10]) for d in df["dt"].to_list()]


def _read_day_table(warehouse: Path, table: str, day: date, columns: list[str] | None = None) -> pl.DataFrame:
    part = warehouse / table / f"year={day.year}" / "part.parquet"
    if not part.exists():
        return pl.DataFrame()
    lf = pl.scan_parquet(part)
    schema_cols = set(lf.collect_schema().names())
    dcol = "dt" if "dt" in schema_cols else "trade_date"
    lf = lf.filter(pl.col(dcol) == day)
    if columns:
        keep = [c for c in columns if c in schema_cols]
        lf = lf.select(keep)
    return lf.collect()


def _percentile(values: list[int], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * q
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo))


def run_prepare(
    *,
    warehouse: Path,
    kpl_concept_root: Path,
    shadow_root: Path,
    session: date,
    now: datetime | None = None,
    max_extra_hot: int = 200,
) -> dict[str, Any]:
    """Generate and freeze snapshots/premarket_YYYYMMDD.json + append premarket_chain.jsonl."""
    ensure_safe_dir(shadow_root, "snapshots")
    now_cst = (now.astimezone(BJ_TZ) if now and now.tzinfo else (now.replace(tzinfo=BJ_TZ) if now else datetime.now(BJ_TZ)))

    open_days = _load_open_days(warehouse)
    if session not in open_days:
        log.info("kpl_shadow.prepare_skipped_non_trading_day", session=str(session))
        return {"status": "skipped", "reason": "non_trading_day", "session": str(session)}

    snap_rel = f"snapshots/premarket_{session:%Y%m%d}.json"
    existing = read_json_safe(shadow_root, snap_rel)
    if existing is not None:
        log.info("kpl_shadow.prepare_already_frozen", session=str(session))
        return {"status": "already_frozen", "session": str(session), "snapshot": existing}

    if now_cst.date() != session or now_cst.time() >= PREMARKET_CUTOFF:
        raise PremarketChainError(
            f"盘前冻结必须在交易日 {session} 09:25:00 CST 前执行，当前时刻: {now_cst.isoformat()}"
        )

    idx = open_days.index(session)
    if idx == 0:
        return {"status": "data_missing", "reason": "no_prev_trading_day", "session": str(session)}
    prev_day = open_days[idx - 1]

    # Check 5 required T-1 tables
    daily_df = _read_day_table(warehouse, "tushare_daily", prev_day, ["symbol", "close", "volume", "amount"])
    limits_df = _read_day_table(warehouse, "price_limits_daily", prev_day, ["symbol", "limit_up", "limit_down"])
    st_df = _read_day_table(warehouse, "stock_st_daily", prev_day, ["symbol", "is_st"])
    limit_list_df = _read_day_table(warehouse, "limit_list_daily", prev_day, ["symbol", "limit_type"])
    kpl_df = read_kpl_concept_day(kpl_concept_root, prev_day)

    missing_tables = []
    if daily_df.is_empty():
        missing_tables.append("tushare_daily")
    if limits_df.is_empty():
        missing_tables.append("price_limits_daily")
    if st_df.is_empty():
        missing_tables.append("stock_st_daily")
    if limit_list_df.is_empty():
        missing_tables.append("limit_list_daily")
    if kpl_df.is_empty():
        missing_tables.append("kpl_concept_cons")

    if missing_tables:
        log.error("kpl_shadow.prepare_data_missing", session=str(session), prev_day=str(prev_day), missing=missing_tables)
        return {
            "status": "data_missing",
            "session": str(session),
            "prev_day": str(prev_day),
            "missing_tables": missing_tables,
        }

    st_map = {str(r["symbol"]): bool(r["is_st"]) for r in st_df.iter_rows(named=True)}
    limits_map = {
        str(r["symbol"]): (
            float(r["limit_up"]) if r["limit_up"] is not None else None,
            float(r["limit_down"]) if r["limit_down"] is not None else None,
        )
        for r in limits_df.iter_rows(named=True)
    }

    # Objective T-1 limit-down count (non-ST, non-BSE, volume > 0)
    n_dt = 0
    prev_close_map: dict[str, float] = {}
    prev_amount_map: dict[str, float] = {}
    active_non_st: set[str] = set()
    for row in daily_df.iter_rows(named=True):
        sym = str(row["symbol"])
        if _is_bse(sym):
            continue
        cl = float(row["close"] or 0.0)
        vol = float(row["volume"] or 0.0)
        amt = float(row["amount"] or 0.0)
        if cl > 0:
            prev_close_map[sym] = cl
        if amt > 0:
            prev_amount_map[sym] = amt
        # Fail-closed ST check: only explicitly False is non-ST
        if st_map.get(sym) is not False or vol <= 0:
            continue
        active_non_st.add(sym)
        _, ld = limits_map.get(sym, (None, None))
        if is_valid_limit_price(ld) and cl <= float(ld) + LIMIT_TOL:
            n_dt += 1

    zt_symbols: set[str] = set()
    zb_symbols: set[str] = set()
    for row in limit_list_df.iter_rows(named=True):
        sym = str(row["symbol"])
        if _is_bse(sym) or st_map.get(sym) is not False:
            continue
        ltype = str(row.get("limit_type") or "").upper()
        if ltype == "U":
            zt_symbols.add(sym)
        elif ltype == "Z":
            zb_symbols.add(sym)

    sentiment = classify_sentiment(len(zt_symbols), len(zb_symbols), n_dt)

    # T-1 KPL themes & hot_num
    t1_themes: dict[str, list[list[str]]] = {}
    t1_hot: dict[str, int] = {}
    for row in kpl_df.iter_rows(named=True):
        sym = str(row["symbol"])
        if _is_bse(sym):
            continue
        code = str(row["theme_code"])
        cname = str(row["theme_name"] or code)
        hot = int(row["hot_num"] or 0)
        t1_themes.setdefault(sym, [])
        if not any(x[0] == code for x in t1_themes[sym]):
            t1_themes[sym].append([code, cname])
        if hot > t1_hot.get(sym, 0):
            t1_hot[sym] = hot

    pos_hots = [v for sym, v in t1_hot.items() if v > 0 and sym in active_non_st]
    hot_p80 = round(_percentile(pos_hots, 0.80), 2)

    list_dates = _load_list_dates(warehouse)

    def _listed_ok(sym: str) -> bool:
        ld = list_dates.get(sym)
        if ld is None:
            return True
        return (prev_day - ld).days >= MIN_LISTED_DAYS

    # Expanded pool = zt_symbols union Top-N T-1 hot_num (aligned with Stage 1 kpl_hot_stock_days, 2A-H-3)
    hot_ranked = sorted(
        (
            (sym, h, prev_amount_map.get(sym, 0.0))
            for sym, h in t1_hot.items()
            if h > 0
            and sym in active_non_st
            and sym not in zt_symbols
            and prev_amount_map.get(sym, 0.0) >= MIN_PREV_AMOUNT_RMB
            and _listed_ok(sym)
        ),
        key=lambda kv: (-kv[1], -kv[2], kv[0]),
    )[:max_extra_hot]
    expanded_symbols = sorted(zt_symbols | {sym for sym, _, _ in hot_ranked})
    zt_only_symbols = sorted(zt_symbols)

    snapshot_payload: dict[str, Any] = {
        "schema_version": 1,
        "session": session.isoformat(),
        "prev_day": prev_day.isoformat(),
        "frozen_at": now_cst.isoformat(timespec="seconds"),
        "sentiment": {
            "regime": sentiment.regime,
            "max_exposure": sentiment.max_exposure,
            "max_slots": sentiment.max_slots,
            "per_slot_budget": sentiment.per_slot_budget,
            "n_zt": sentiment.n_zt,
            "n_zb": sentiment.n_zb,
            "n_dt": sentiment.n_dt,
            "zb_rate": sentiment.zb_rate,
        },
        "hot_p80_threshold": hot_p80,
        "pools": {
            "zt_only": zt_only_symbols,
            "expanded": expanded_symbols,
        },
        "t1_hot": {sym: t1_hot[sym] for sym in expanded_symbols if sym in t1_hot},
        "t1_themes_all": t1_themes,
        "prev_close": {sym: prev_close_map[sym] for sym in expanded_symbols if sym in prev_close_map},
        "prev_amount": {sym: prev_amount_map[sym] for sym in expanded_symbols if sym in prev_amount_map},
    }

    atomic_write_json(shadow_root, snap_rel, snapshot_payload)
    chain_entry = append_premarket_chain(
        shadow_root,
        session=session,
        frozen_at=now_cst,
        snapshot_payload=snapshot_payload,
    )
    log.info(
        "kpl_shadow.prepare_done",
        session=str(session),
        regime=sentiment.regime,
        zt_count=len(zt_only_symbols),
        expanded_count=len(expanded_symbols),
        hot_p80=hot_p80,
        chain_hash=chain_entry["chain_hash"][:12],
    )
    return {
        "status": "ready",
        "session": str(session),
        "chain_entry": chain_entry,
        "snapshot": snapshot_payload,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="KPL 主线竞价影子盘 09:00 盘前冻结")
    parser.add_argument("--warehouse", type=Path, default=Path("warehouse"))
    parser.add_argument("--kpl-concept-root", type=Path, default=Path("warehouse/kpl_concept_cons"))
    parser.add_argument("--shadow-root", type=Path, required=True)
    parser.add_argument("--date", default=None, help="目标交易日 YYYY-MM-DD，默认今日 CST")
    parser.add_argument("--max-extra-hot", type=int, default=200)
    args = parser.parse_args(argv)

    now_cst = datetime.now(BJ_TZ)
    session = date.fromisoformat(args.date) if args.date else now_cst.date()
    result = run_prepare(
        warehouse=args.warehouse,
        kpl_concept_root=args.kpl_concept_root,
        shadow_root=args.shadow_root,
        session=session,
        now=now_cst,
        max_extra_hot=args.max_extra_hot,
    )
    return 0 if result["status"] in ("ready", "already_frozen", "skipped") else 2


if __name__ == "__main__":
    raise SystemExit(main())
