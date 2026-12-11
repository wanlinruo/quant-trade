"""Strictly date-bounded Shenwan L2/L3 theme & echelon features for limit-up v2 (#818).

Decision-cutoff & PIT semantics (``THEME_ECHELON_PIT_SEMANTICS``):
* Intended post-close decision cutoff is ``>= 19:35 Asia/Shanghai`` after
  ``tushare-sync`` publishes ``tushare_daily``, ``daily_flags``, and
  ``limit_list_daily`` (and verifies ``industry_membership`` health).
* Historical warehouse tables do not carry per-row publication timestamps (they
  are overwritten/revised during syncs), so historical backtests are explicitly
  labelled ``revised_warehouse_date_bounded`` offline research rather than
  cryptographic proof of historical 17:00 visibility.
* Every feature for ``(prediction_date, symbol)`` strictly uses facts with
  ``dt <= prediction_date`` and never reads ``target_session`` (``T+1``).

Core fail-closed invariants:
1. Authoritative trading-session grid comes from full SSE ``trading_calendar``
   covering ``[query_start, max_pred]`` continuously, with strict ``Date`` /
   ``Boolean`` types and ``pretrade_date`` continuity across all open sessions.
2. Daily cross-section completeness requires non-empty, duplicate-free
   ``tushare_daily`` and ``daily_flags`` covering every traded symbol. Only
   rows explicitly confirmed as no-price-limit (``limit_up IS NULL AND
   limit_pct IS NULL``) are exempted from ``is_limit_up IS NULL`` failure.
3. Unique PIT ``industry_membership`` (``COUNT(*) == 1`` per ``(dt, symbol)``
   from canonical ``industry_membership/part.parquet``) is resolved *before*
   any L2/L3 sector aggregation.
4. Height competition universe is strictly confirmed non-ST limit-up stocks
   (``is_limit_up == true AND is_st == false``). Unknown ``is_st``, any
   ``limit_list_daily`` type/height conflict (regardless of ``is_limit_up``),
   or missing non-ST heights fail closed to ``None``.
5. Prior-limit-up daily returns use ``tushare_daily.pre_close`` (ex-dividend
   exchange reference price). Invalid prices on prior-limit-up traded stocks
   fail closed for the affected sector/day rather than being silently skipped.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from qsys.data.query import WarehouseQuery, connect_warehouse_query
from qsys.data.storage import Warehouse


THEME_ECHELON_PIT_SEMANTICS = "revised_warehouse_date_bounded"
STREAK_CAP_DAYS = 10
LOOKBACK_CALENDAR_DAYS = 60
_CANONICAL_A_SHARE_SYMBOL_RE = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)", re.ASCII)

THEME_ECHELON_FEATURES: tuple[str, ...] = (
    "l2_active_streak_days",
    "l2_limit_up_sum_3d_ratio",
    "l2_limit_up_count_rank_pct",
    "l2_echelon_depth",
    "l2_is_sector_leader",
    "l2_is_market_height_leader",
    "l2_prior_premium_3d_mean",
    "l3_limit_up_share_in_l2",
)


def _load_industry_membership(
    warehouse: Path,
    sessions: list[date],
    *,
    threads: int = 2,
) -> pl.DataFrame:
    """Load PIT Shenwan L2/L3 membership rows per ``(dt, symbol)``.

    Reads ONLY canonical ``industry_membership/part.parquet`` so mixed or
    legacy partitioned files cannot silently duplicate memberships. Returns all
    active rows so ``compute_theme_echelon_features`` can both enforce unique
    membership (``COUNT(*) == 1``) and propagate height conflicts across every
    affected L2 sector on boundary-overlap days.
    """
    ind_file = Path(warehouse) / "industry_membership" / "part.parquet"
    if not ind_file.is_file() or not sessions:
        return pl.DataFrame(
            schema={
                "dt": pl.Date,
                "symbol": pl.String,
                "l2_code": pl.String,
                "l3_code": pl.String,
            },
        )
    con = connect_warehouse_query()
    try:
        if threads > 0:
            con.execute(f"SET threads TO {int(threads)}")
        dates_df = pl.DataFrame({"dt": sessions}, schema={"dt": pl.Date})
        con.register("t_sessions", dates_df)
        escaped = ind_file.as_posix().replace("'", "''")
        sql = f"""
        SELECT
            s.dt,
            m.symbol,
            m.l2_code,
            m.l3_code
        FROM t_sessions s
        JOIN read_parquet('{escaped}') m
          ON m.in_date <= s.dt
         AND (m.out_date IS NULL OR m.out_date >= s.dt)
        """
        return con.execute(sql).pl()
    finally:
        con.close()


def _load_tushare_daily_close_preclose(
    warehouse: Path,
    start: date,
    end: date,
    *,
    threads: int = 2,
) -> pl.DataFrame:
    """Project ``(dt, symbol, close, pre_close)`` directly from ``tushare_daily``."""
    base_dir = Path(warehouse) / "tushare_daily"
    files = sorted(base_dir.glob("year=*/part.parquet"))
    if not files:
        return pl.DataFrame(
            schema={"dt": pl.Date, "symbol": pl.String, "close": pl.Float64, "pre_close": pl.Float64}
        )
    con = connect_warehouse_query()
    try:
        if threads > 0:
            con.execute(f"SET threads TO {int(threads)}")
        escaped = ", ".join("'" + p.as_posix().replace("'", "''") + "'" for p in files)
        sql = f"""
        SELECT dt, symbol, close::DOUBLE AS close, pre_close::DOUBLE AS pre_close
        FROM read_parquet([{escaped}], union_by_name=true)
        WHERE dt BETWEEN ? AND ?
        """
        return con.execute(sql, [start, end]).pl()
    finally:
        con.close()


def _validate_calendar_and_extract_sessions(
    cal_df: pl.DataFrame,
    pred_dates: list[date],
    *,
    expected_start: date,
    expected_end: date,
) -> list[date]:
    """Validate full SSE ``trading_calendar`` continuity and return open sessions."""
    if cal_df.is_empty():
        raise ValueError("warehouse trading_calendar (SSE) is empty for requested range")
    for req_col, req_dtype in (("dt", pl.Date), ("is_open", pl.Boolean), ("pretrade_date", pl.Date)):
        if req_col not in cal_df.columns:
            raise ValueError(f"warehouse trading_calendar missing required column {req_col!r}")
        if cal_df[req_col].dtype != req_dtype:
            raise ValueError(
                f"warehouse trading_calendar column {req_col!r} must have dtype {req_dtype} "
                f"(got {cal_df[req_col].dtype})"
            )
    if cal_df["dt"].null_count() > 0 or cal_df["is_open"].null_count() > 0:
        raise ValueError("warehouse trading_calendar contains null dt or is_open values")
    if cal_df["dt"].n_unique() != cal_df.height:
        raise ValueError("warehouse trading_calendar contains duplicate dt rows")

    cal_sorted = cal_df.sort("dt")
    all_dts: list[date] = cal_sorted["dt"].to_list()
    is_open_list: list[bool] = cal_sorted["is_open"].to_list()
    pretrade_list: list[date | None] = cal_sorted["pretrade_date"].to_list()

    if all_dts[0] != expected_start or all_dts[-1] != expected_end:
        raise ValueError(
            f"warehouse trading_calendar range [{all_dts[0]}, {all_dts[-1]}] does not cover "
            f"requested [{expected_start}, {expected_end}]"
        )

    for i in range(1, len(all_dts)):
        if (all_dts[i] - all_dts[i - 1]).days != 1:
            raise ValueError(
                f"warehouse trading_calendar has natural-date gap between {all_dts[i - 1]} and {all_dts[i]}"
            )

    open_sessions: list[date] = []
    open_pretrade: dict[date, date | None] = {}
    for d, is_op, pt in zip(all_dts, is_open_list, pretrade_list, strict=True):
        if is_op:
            if pt is None:
                raise ValueError(f"trading_calendar open session {d} has null pretrade_date")
            open_sessions.append(d)
            open_pretrade[d] = pt

    if not open_sessions:
        raise ValueError("warehouse trading_calendar has no open SSE sessions in requested range")

    first_pt = open_pretrade[open_sessions[0]]
    if first_pt is None or first_pt >= open_sessions[0]:
        raise ValueError(
            f"trading_calendar first open session {open_sessions[0]} has invalid pretrade_date {first_pt}"
        )
    for i in range(1, len(open_sessions)):
        pt = open_pretrade[open_sessions[i]]
        if pt != open_sessions[i - 1]:
            raise ValueError(
                f"trading_calendar pretrade_date mismatch on {open_sessions[i]}: "
                f"expected {open_sessions[i - 1]}, got {pt}"
            )

    session_set = set(open_sessions)
    missing_pred = [d for d in pred_dates if d not in session_set]
    if missing_pred:
        raise ValueError(
            f"prediction_date not found in authoritative SSE trading_calendar: {missing_pred[:5]}"
        )
    return open_sessions


def _clean_code(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


def _compute_rank_pct(counts_by_l2: dict[str, int]) -> dict[str, float]:
    """Ascending average-rank percentile in ``[0, 1]`` over active L2 sectors."""
    active = [(l2, cnt) for l2, cnt in counts_by_l2.items() if cnt > 0]
    n_active = len(active)
    if n_active == 0:
        return {}
    if n_active == 1:
        return {active[0][0]: 1.0}

    grouped: dict[int, list[str]] = defaultdict(list)
    for l2, cnt in active:
        grouped[cnt].append(l2)

    out: dict[str, float] = {}
    rank_cursor = 1
    for cnt in sorted(grouped):
        l2s = grouped[cnt]
        k = len(l2s)
        avg_rank = rank_cursor + (k - 1) / 2.0
        pct = (avg_rank - 1.0) / float(n_active - 1)
        for l2 in l2s:
            out[l2] = pct
        rank_cursor += k
    return out


def _is_ipo_no_limit_window(
    sym: str,
    dt_val: date,
    ordered_sessions: list[date],
    session_to_idx: dict[date, int],
    list_dates: dict[str, date] | None,
) -> bool:
    """Return True iff ``sym`` is provably within its exchange no-price-limit IPO window.

    Exchange rules (fail-closed on unknown suffixes):
    * ``.BJ`` (BSE): first 1 open trading session only (day 2+ has 30% limits).
    * ``.SH`` / ``.SZ`` (SSE / SZSE): first 5 open trading sessions.
    """
    if not list_dates or not _CANONICAL_A_SHARE_SYMBOL_RE.fullmatch(sym):
        return False
    max_days = 1 if sym.endswith(".BJ") else 5
    ld = list_dates.get(sym)
    if ld is None or dt_val < ld:
        return False
    if not ordered_sessions or ordered_sessions[0] > ld:
        return False
    d_idx = session_to_idx.get(dt_val)
    if d_idx is None:
        return False
    count = 0
    for k in range(d_idx, -1, -1):
        if ordered_sessions[k] < ld:
            break
        count += 1
        if count > max_days:
            return False
    return 1 <= count <= max_days


def _parse_security_master_list_dates(sm_df: pl.DataFrame) -> dict[str, date]:
    """Extract unambiguous ``symbol -> list_date`` mapping from ``security_master``.

    Validates ``list_date`` dtype is ``pl.Date`` and excludes any ``symbol``
    with conflicting or null-mixed ``list_date`` values (fail-closed).
    """
    if sm_df.is_empty() or "symbol" not in sm_df.columns or "list_date" not in sm_df.columns:
        return {}
    if sm_df["list_date"].dtype != pl.Date:
        raise ValueError(
            f"security_master column 'list_date' must have dtype Date (got {sm_df['list_date'].dtype})"
        )
    seen: dict[str, set[date | None]] = defaultdict(set)
    for sym_v, ld_v in sm_df.select("symbol", "list_date").iter_rows():
        if sym_v is None:
            continue
        seen[str(sym_v)].add(ld_v)
    out: dict[str, date] = {}
    for sym_s, vals in seen.items():
        if len(vals) == 1:
            only = next(iter(vals))
            if only is not None:
                out[sym_s] = only
    return out


def compute_theme_echelon_features(
    sessions: list[date],
    target_keys: pl.DataFrame,
    *,
    flags_df: pl.DataFrame,
    daily_df: pl.DataFrame,
    limit_list_df: pl.DataFrame,
    membership_df: pl.DataFrame,
    list_dates: dict[str, date] | None = None,
) -> pl.DataFrame:
    """Compute the 8 strictly date-bounded Shenwan L2/L3 theme/echelon features."""
    out_schema = {
        "prediction_date": pl.Date,
        "symbol": pl.String,
        **{c: pl.Float64 for c in THEME_ECHELON_FEATURES},
    }
    if target_keys.is_empty():
        return pl.DataFrame(schema=out_schema)

    ordered_sessions = sorted(set(sessions))
    session_to_idx = {d: i for i, d in enumerate(ordered_sessions)}
    session_set = set(ordered_sessions)
    target_dates = sorted(set(target_keys["prediction_date"].to_list()))
    target_date_set = set(target_dates)

    # 1. Enforce unique PIT membership per (dt, symbol) before any aggregation,
    #    while retaining all_l2_by_key for multi-L2 conflict propagation (H4).
    mem_counts: dict[tuple[date, str], int] = defaultdict(int)
    mem_raw: dict[tuple[date, str], tuple[str | None, str | None]] = {}
    all_l2_by_key: dict[tuple[date, str], set[str]] = defaultdict(set)
    if not membership_df.is_empty():
        for dt_val, sym, l2_raw, l3_raw in membership_df.select(
            "dt", "symbol", "l2_code", "l3_code"
        ).iter_rows():
            if dt_val not in session_set:
                continue
            key = (dt_val, str(sym))
            l2_c = _clean_code(l2_raw)
            l3_c = _clean_code(l3_raw)
            mem_counts[key] += 1
            mem_raw[key] = (l2_c, l3_c)
            if l2_c is not None:
                all_l2_by_key[key].add(l2_c)

    unique_mem: dict[tuple[date, str], tuple[str, str | None]] = {}
    for key, cnt in mem_counts.items():
        if cnt == 1:
            l2_c, l3_c = mem_raw[key]
            if l2_c is not None:
                unique_mem[key] = (l2_c, l3_c)

    # 2. Parse daily_df: detect ANY duplicate (dt, symbol) key and record invalid-price rows (H2, H3).
    daily_ret_by_day: dict[date, dict[str, float]] = defaultdict(dict)
    daily_syms_by_day: dict[date, set[str]] = defaultdict(set)
    daily_bad_price_syms: dict[date, set[str]] = defaultdict(set)
    daily_invalid_days: set[date] = set()
    if not daily_df.is_empty():
        for dt_val, sym, close_v, pre_close_v in daily_df.select(
            "dt", "symbol", "close", "pre_close"
        ).iter_rows():
            if dt_val not in session_set:
                continue
            sym_s = str(sym)
            if sym_s in daily_syms_by_day[dt_val]:
                daily_invalid_days.add(dt_val)
                continue
            daily_syms_by_day[dt_val].add(sym_s)
            if close_v is None or pre_close_v is None:
                daily_bad_price_syms[dt_val].add(sym_s)
                continue
            c_f = float(close_v)
            pc_f = float(pre_close_v)
            if math.isfinite(c_f) and math.isfinite(pc_f) and c_f > 0.0 and pc_f > 0.0:
                daily_ret_by_day[dt_val][sym_s] = c_f / pc_f - 1.0
            else:
                daily_bad_price_syms[dt_val].add(sym_s)

    complete_daily_days = {
        d
        for d in ordered_sessions
        if d not in daily_invalid_days and len(daily_syms_by_day.get(d, ())) > 0
    }

    # 3. Parse daily_flags per session (H2):
    #    - Any duplicate (dt, symbol) invalidates the day.
    #    - Preserve 3-state is_st (True / False / None).
    #    - is_limit_up=None is exempted ONLY when explicitly confirmed no-price-limit
    #      (both limit_up and limit_pct columns present AND both are None).
    #    - Session completeness requires complete_daily_days AND full symbol coverage.
    flags_by_day: dict[date, dict[str, tuple[bool | None, bool | None]]] = defaultdict(dict)
    flags_day_non_null_count: dict[date, int] = defaultdict(int)
    flags_day_incomplete: set[date] = set()
    if not flags_df.is_empty():
        has_limit_up = "limit_up" in flags_df.columns
        has_limit_pct = "limit_pct" in flags_df.columns
        sel_cols = ["dt", "symbol", "is_limit_up", "is_st"]
        if has_limit_up:
            sel_cols.append("limit_up")
        if has_limit_pct:
            sel_cols.append("limit_pct")

        for row in flags_df.select(sel_cols).iter_rows():
            dt_val = row[0]
            if dt_val not in session_set:
                continue
            sym_s = str(row[1])
            if sym_s in flags_by_day[dt_val]:
                flags_day_incomplete.add(dt_val)
                continue
            is_lu_raw = row[2]
            is_st_raw = row[3]
            idx_extra = 4
            lu_price = row[idx_extra] if has_limit_up else None
            if has_limit_up:
                idx_extra += 1
            lpct = row[idx_extra] if has_limit_pct else None

            is_lu_val: bool | None = None if is_lu_raw is None else bool(is_lu_raw)
            is_st_val: bool | None = None if is_st_raw is None else bool(is_st_raw)

            if is_lu_val is None:
                # Strict IPO no-price-limit exemption (H2): requires BOTH limit_up & limit_pct
                # columns present and None AND verified list_date within first 5 open IPO sessions.
                is_verified_ipo = (
                    has_limit_up
                    and has_limit_pct
                    and lu_price is None
                    and lpct is None
                    and _is_ipo_no_limit_window(
                        sym_s, dt_val, ordered_sessions, session_to_idx, list_dates
                    )
                )
                if not is_verified_ipo:
                    flags_day_incomplete.add(dt_val)
            else:
                flags_day_non_null_count[dt_val] += 1

            flags_by_day[dt_val][sym_s] = (is_lu_val, is_st_val)

    complete_flags_days: set[date] = set()
    for d in ordered_sessions:
        if d in flags_day_incomplete or flags_day_non_null_count.get(d, 0) <= 0:
            continue
        if d not in complete_daily_days:
            continue
        if not daily_syms_by_day[d].issubset(flags_by_day[d].keys()):
            continue
        complete_flags_days.add(d)

    # 4. Parse limit_list_daily across ALL limit_type values per (dt, symbol) (H4).
    ll_types_seen: dict[tuple[date, str], set[str]] = defaultdict(set)
    ll_heights_raw: dict[tuple[date, str], set[int]] = defaultdict(set)
    ll_invalid: set[tuple[date, str]] = set()
    ll_keys_by_day: dict[date, set[str]] = defaultdict(set)
    if not limit_list_df.is_empty():
        if "limit_type" not in limit_list_df.columns or "limit_times" not in limit_list_df.columns:
            raise ValueError("limit_list_df must contain 'limit_type' and 'limit_times' columns")
        for dt_val, sym, ltype, ltimes in limit_list_df.select(
            "dt", "symbol", "limit_type", "limit_times"
        ).iter_rows():
            if dt_val not in session_set:
                continue
            sym_s = str(sym)
            key = (dt_val, sym_s)
            ll_keys_by_day[dt_val].add(sym_s)
            if ltype is None or not str(ltype).strip():
                ll_invalid.add(key)
                continue
            lt_code = str(ltype).strip()
            ll_types_seen[key].add(lt_code)
            if lt_code != "U":
                continue
            if ltimes is None:
                ll_invalid.add(key)
                continue
            lt_f = float(ltimes)
            if not math.isfinite(lt_f) or lt_f < 1.0 or lt_f != math.floor(lt_f):
                ll_invalid.add(key)
                continue
            ll_heights_raw[key].add(int(lt_f))

    confirmed_u_height: dict[tuple[date, str], int] = {}
    ll_conflict_keys_by_day: dict[date, set[str]] = defaultdict(set)
    for dt_val, syms in ll_keys_by_day.items():
        for sym_s in syms:
            key = (dt_val, sym_s)
            types = ll_types_seen.get(key, set())
            heights = ll_heights_raw.get(key, set())
            has_conflict = (
                key in ll_invalid
                or len(types) > 1
                or (types == {"U"} and len(heights) != 1)
            )
            if has_conflict:
                ll_conflict_keys_by_day[dt_val].add(sym_s)
            elif types == {"U"} and len(heights) == 1:
                confirmed_u_height[key] = next(iter(heights))

    # 5. Per-session aggregates (strictly before candidate filtering).
    market_lu_count: dict[date, int] = {}
    l2_lu_count: dict[date, dict[str, int]] = {}
    l2_non_st_lu_count: dict[date, dict[str, int]] = {}
    l3_lu_count: dict[date, dict[tuple[str, str], int]] = {}
    l2_rank_pct: dict[date, dict[str, float]] = {}

    market_max_height: dict[date, int] = {}
    market_has_unknown_height: dict[date, bool] = {}
    l2_heights: dict[date, dict[str, set[int]]] = {}
    l2_max_height: dict[date, dict[str, int]] = {}
    l2_unknown_height: dict[date, set[str]] = {}
    stock_confirmed_height: dict[tuple[date, str], int] = {}

    l2_prior_prem: dict[date, dict[str, float]] = {}
    l2_prior_prem_invalid: dict[date, set[str]] = defaultdict(set)
    prior_prem_day_valid: set[date] = set()

    for idx, d in enumerate(ordered_sessions):
        if d in complete_flags_days:
            day_flags = flags_by_day[d]
            mkt_cnt = 0
            l2_cnts: dict[str, int] = defaultdict(int)
            l2_non_st_cnts: dict[str, int] = defaultdict(int)
            l3_cnts: dict[tuple[str, str], int] = defaultdict(int)

            is_target = d in target_date_set
            mkt_max_h = 0
            mkt_unk = False
            l2_h_sets: dict[str, set[int]] = defaultdict(set)
            l2_unk: set[str] = set()

            # H4: propagate ANY limit_list_daily conflict on target day d regardless of is_limit_up,
            # across EVERY L2 sector associated with that (d, symbol) (including multi-L2 overlaps).
            if is_target:
                for c_sym in ll_conflict_keys_by_day.get(d, ()):
                    mkt_unk = True
                    l2_unk.update(all_l2_by_key.get((d, c_sym), ()))

            for sym, (is_lu, is_st) in day_flags.items():
                if is_lu is not True:
                    continue
                mkt_cnt += 1
                mem = unique_mem.get((d, sym))
                if mem is not None:
                    l2_c, l3_c = mem
                    l2_cnts[l2_c] += 1
                    if is_st is False:
                        l2_non_st_cnts[l2_c] += 1
                    if l3_c is not None:
                        l3_cnts[(l2_c, l3_c)] += 1

                if is_target:
                    if is_st is None:
                        mkt_unk = True
                        l2_unk.update(all_l2_by_key.get((d, sym), ()))
                    elif is_st is False:
                        h = confirmed_u_height.get((d, sym))
                        if h is None:
                            mkt_unk = True
                            l2_unk.update(all_l2_by_key.get((d, sym), ()))
                        else:
                            stock_confirmed_height[(d, sym)] = h
                            if h > mkt_max_h:
                                mkt_max_h = h
                            if mem is not None:
                                l2_h_sets[mem[0]].add(h)

            market_lu_count[d] = mkt_cnt
            l2_lu_count[d] = dict(l2_cnts)
            l2_non_st_lu_count[d] = dict(l2_non_st_cnts)
            l3_lu_count[d] = dict(l3_cnts)
            if is_target:
                l2_rank_pct[d] = _compute_rank_pct(l2_cnts)
                market_max_height[d] = mkt_max_h
                market_has_unknown_height[d] = mkt_unk
                l2_heights[d] = dict(l2_h_sets)
                l2_max_height[d] = {l2_c: max(hs) for l2_c, hs in l2_h_sets.items() if hs}
                l2_unknown_height[d] = l2_unk

        # Prior-limit-up premium on day d using exact preceding open session ordered_sessions[idx - 1].
        if idx >= 1 and d in complete_daily_days:
            prev_d = ordered_sessions[idx - 1]
            if prev_d in complete_flags_days:
                prev_flags = flags_by_day[prev_d]
                day_rets = daily_ret_by_day[d]
                bad_syms = daily_bad_price_syms.get(d, set())
                l2_ret_sums: dict[str, float] = defaultdict(float)
                l2_ret_cnts: dict[str, int] = defaultdict(int)
                day_prem_corrupted = False
                for sym, (prev_lu, _prev_st) in prev_flags.items():
                    if prev_lu is not True:
                        continue
                    # H3: if a prior-limit-up stock has a daily row on d with invalid close/pre_close,
                    # fail closed for its L2 (or whole day if unmapped) instead of skipping it.
                    if sym in bad_syms:
                        mem = unique_mem.get((d, sym))
                        if mem is not None:
                            l2_prior_prem_invalid[d].add(mem[0])
                        else:
                            day_prem_corrupted = True
                        continue
                    ret = day_rets.get(sym)
                    if ret is None:
                        continue
                    mem = unique_mem.get((d, sym))
                    if mem is None:
                        continue
                    l2_c = mem[0]
                    l2_ret_sums[l2_c] += ret
                    l2_ret_cnts[l2_c] += 1
                if not day_prem_corrupted:
                    prior_prem_day_valid.add(d)
                    l2_prior_prem[d] = {
                        l2_c: l2_ret_sums[l2_c] / float(l2_ret_cnts[l2_c])
                        for l2_c in l2_ret_cnts
                    }

    # 6. Precompute per-(target_date, l2_code) rolling / streak metrics.
    def _streak_days(d_idx: int, l2_c: str) -> float | None:
        d0 = ordered_sessions[d_idx]
        if d0 not in complete_flags_days:
            return None
        if l2_lu_count[d0].get(l2_c, 0) < 2:
            return 0.0
        streak = 1
        for k in range(1, STREAK_CAP_DAYS):
            p_idx = d_idx - k
            if p_idx < 0:
                return None
            pd = ordered_sessions[p_idx]
            if pd not in complete_flags_days:
                return None
            if l2_lu_count[pd].get(l2_c, 0) >= 2:
                streak += 1
            else:
                break
        return float(streak)

    def _sum_3d_ratio(d_idx: int, l2_c: str) -> float | None:
        if d_idx < 2:
            return None
        mkt_sum = 0
        l2_sum = 0
        for k in range(3):
            pd = ordered_sessions[d_idx - k]
            if pd not in complete_flags_days:
                return None
            mkt_sum += market_lu_count[pd]
            l2_sum += l2_lu_count[pd].get(l2_c, 0)
        if mkt_sum <= 0:
            return None
        return float(l2_sum) / float(mkt_sum)

    def _prior_prem_3d_mean(d_idx: int, l2_c: str) -> float | None:
        if d_idx < 2:
            return None
        vals: list[float] = []
        for k in range(3):
            pd = ordered_sessions[d_idx - k]
            if pd not in prior_prem_day_valid or l2_c in l2_prior_prem_invalid.get(pd, ()):
                return None
            v = l2_prior_prem[pd].get(l2_c)
            if v is not None:
                vals.append(v)
        if not vals:
            return None
        return sum(vals) / float(len(vals))

    l2_cache: dict[
        tuple[date, str],
        tuple[float | None, float | None, float | None, float | None, float | None, float | None],
    ] = {}

    def _get_l2_metrics(
        d: date, l2_c: str
    ) -> tuple[float | None, float | None, float | None, float | None, float | None, float | None]:
        key = (d, l2_c)
        cached = l2_cache.get(key)
        if cached is not None:
            return cached
        d_idx = session_to_idx.get(d)
        if d_idx is None or d not in complete_flags_days:
            res = (None, None, None, None, None, None)
            l2_cache[key] = res
            return res

        streak = _streak_days(d_idx, l2_c)
        ratio_3d = _sum_3d_ratio(d_idx, l2_c)
        day_l2_cnt = l2_lu_count[d].get(l2_c, 0)
        if market_lu_count[d] == 0:
            rank_pct: float | None = None
        elif day_l2_cnt == 0:
            rank_pct = 0.0
        else:
            rank_pct = l2_rank_pct[d].get(l2_c)

        l2_has_unk = l2_c in l2_unknown_height.get(d, set())
        if l2_has_unk:
            echelon_depth: float | None = None
        else:
            echelon_depth = float(len(l2_heights[d].get(l2_c, set())))

        mkt_unk = market_has_unknown_height.get(d, False)
        if mkt_unk or l2_has_unk:
            is_mkt_leader: float | None = None
        else:
            mkt_max = market_max_height.get(d, 0)
            l2_max = l2_max_height[d].get(l2_c, 0)
            if mkt_max >= 2 and l2_max == mkt_max:
                is_mkt_leader = 1.0
            else:
                is_mkt_leader = 0.0

        prem_3d = _prior_prem_3d_mean(d_idx, l2_c)
        res = (streak, ratio_3d, rank_pct, echelon_depth, is_mkt_leader, prem_3d)
        l2_cache[key] = res
        return res

    # 7. Materialize output in exact input row order of target_keys.
    pred_dates_out: list[date] = []
    symbols_out: list[str] = []
    cols_out: dict[str, list[float | None]] = {c: [] for c in THEME_ECHELON_FEATURES}

    for d_val, sym in target_keys.select("prediction_date", "symbol").iter_rows():
        sym_s = str(sym)
        pred_dates_out.append(d_val)
        symbols_out.append(sym_s)

        mem = unique_mem.get((d_val, sym_s))
        if mem is None or d_val not in complete_flags_days or d_val not in session_to_idx:
            for c in THEME_ECHELON_FEATURES:
                cols_out[c].append(None)
            continue

        l2_c, l3_c = mem
        streak, ratio_3d, rank_pct, echelon_depth, is_mkt_leader, prem_3d = _get_l2_metrics(d_val, l2_c)

        l2_has_unk = l2_c in l2_unknown_height.get(d_val, set())
        day_l2_cnt = l2_lu_count[d_val].get(l2_c, 0)
        day_l2_non_st_cnt = l2_non_st_lu_count[d_val].get(l2_c, 0)
        if l2_has_unk:
            is_sec_leader: float | None = None
        else:
            sym_flag = flags_by_day[d_val].get(sym_s)
            if sym_flag is not None and sym_flag[0] is True and sym_flag[1] is False:
                sym_h = stock_confirmed_height.get((d_val, sym_s))
                l2_max = l2_max_height[d_val].get(l2_c, 0)
                if (
                    sym_h is not None
                    and sym_h >= 1
                    and l2_max >= 1
                    and sym_h == l2_max
                    and day_l2_non_st_cnt >= 2
                ):
                    is_sec_leader = 1.0
                else:
                    is_sec_leader = 0.0
            else:
                is_sec_leader = 0.0

        if l3_c is None or day_l2_cnt <= 0:
            l3_share: float | None = None
        else:
            l3_cnt = l3_lu_count[d_val].get((l2_c, l3_c), 0)
            l3_share = float(l3_cnt) / float(day_l2_cnt)

        cols_out["l2_active_streak_days"].append(streak)
        cols_out["l2_limit_up_sum_3d_ratio"].append(ratio_3d)
        cols_out["l2_limit_up_count_rank_pct"].append(rank_pct)
        cols_out["l2_echelon_depth"].append(echelon_depth)
        cols_out["l2_is_sector_leader"].append(is_sec_leader)
        cols_out["l2_is_market_height_leader"].append(is_mkt_leader)
        cols_out["l2_prior_premium_3d_mean"].append(prem_3d)
        cols_out["l3_limit_up_share_in_l2"].append(l3_share)

    return pl.DataFrame(
        {"prediction_date": pred_dates_out, "symbol": symbols_out, **cols_out},
        schema=out_schema,
    )


def attach_theme_echelon_features(
    warehouse: Path,
    dataset: pl.DataFrame,
    *,
    threads: int = 2,
) -> pl.DataFrame:
    """Attach the 8 strictly date-bounded Shenwan L2/L3 features in memory.

    Does not mutate ``dataset.parquet`` on disk. Preserves exact row count,
    key set, and row order of ``dataset``. Replaces any existing columns
    matching ``THEME_ECHELON_FEATURES``.
    """
    base = dataset.drop([c for c in THEME_ECHELON_FEATURES if c in dataset.columns])
    # L1: validate key column dtypes even on 0-row DataFrames when columns are present.
    if "prediction_date" in base.columns and base["prediction_date"].dtype != pl.Date:
        raise ValueError(f"prediction_date must have dtype Date (got {base['prediction_date'].dtype})")
    if "symbol" in base.columns and base["symbol"].dtype != pl.String:
        raise ValueError(f"symbol must have dtype String (got {base['symbol'].dtype})")
    if base.is_empty():
        schema = {**dict(base.schema), **{c: pl.Float64 for c in THEME_ECHELON_FEATURES}}
        return pl.DataFrame(schema=schema)

    if "prediction_date" not in base.columns or "symbol" not in base.columns:
        raise ValueError("dataset must contain 'prediction_date' and 'symbol' columns")
    if base["prediction_date"].null_count() > 0 or base["symbol"].null_count() > 0:
        raise ValueError("dataset contains null prediction_date or symbol keys")

    pred_dates = sorted(set(base["prediction_date"].to_list()))
    min_pred, max_pred = pred_dates[0], pred_dates[-1]
    query_start = min_pred - timedelta(days=LOOKBACK_CALENDAR_DAYS)

    wh = Warehouse(Path(warehouse))
    q = WarehouseQuery(wh)
    try:
        cal_df = q.trading_calendar(query_start, max_pred, market="SSE", open_only=False)
        sessions = _validate_calendar_and_extract_sessions(
            cal_df,
            pred_dates,
            expected_start=query_start,
            expected_end=max_pred,
        )

        first_idx = sessions.index(min_pred)
        keep_start_idx = max(0, first_idx - (STREAK_CAP_DAYS + 5))
        window_sessions = sessions[keep_start_idx:]
        hist_start = window_sessions[0]

        flags_raw = q.daily_flags(hist_start, max_pred)
        flag_cols = [
            c
            for c in ("dt", "symbol", "is_limit_up", "is_st", "limit_up", "limit_pct")
            if c in flags_raw.columns
        ]
        flags_df = flags_raw.select(flag_cols)

        limit_list_raw = q.limit_list(None, hist_start, max_pred)
        if limit_list_raw.is_empty():
            limit_list_df = pl.DataFrame(
                schema={"dt": pl.Date, "symbol": pl.String, "limit_type": pl.String, "limit_times": pl.Int64}
            )
        else:
            if "limit_type" not in limit_list_raw.columns or "limit_times" not in limit_list_raw.columns:
                raise ValueError("warehouse limit_list_daily missing 'limit_type' or 'limit_times'")
            limit_list_df = limit_list_raw.select("dt", "symbol", "limit_type", "limit_times")
        sm_df = q.security_master()
        list_dates = _parse_security_master_list_dates(sm_df)
    finally:
        q._con.close()

    daily_df = _load_tushare_daily_close_preclose(Path(warehouse), hist_start, max_pred, threads=threads)
    membership_df = _load_industry_membership(Path(warehouse), window_sessions, threads=threads)

    feats = compute_theme_echelon_features(
        window_sessions,
        base.select("prediction_date", "symbol"),
        flags_df=flags_df,
        daily_df=daily_df,
        limit_list_df=limit_list_df,
        membership_df=membership_df,
        list_dates=list_dates,
    )
    if (
        feats.height != base.height
        or not feats["prediction_date"].equals(base["prediction_date"])
        or not feats["symbol"].equals(base["symbol"])
    ):
        raise RuntimeError("theme feature key alignment mismatch")
    return base.with_columns([feats[c] for c in THEME_ECHELON_FEATURES])
