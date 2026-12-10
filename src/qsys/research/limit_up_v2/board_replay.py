"""Read-only ``board.sqlite3`` 15s-to-1m replay adapter and #674 parity auditor (#817).

Strict invariants:
- Opens ``board.sqlite3`` strictly with ``file:<path>?mode=ro`` (NEVER ``immutable=1``).
- Aggregates 15-second cumulative ``series`` snapshots into synthetic 1-minute bars
  (diffing cumulative ``amount`` and ``volume``) and feeds them into the exact same
  ``step_intraday_signal_state()`` state machine used by offline backtesting.
- Queries ``series_retention`` and ``day_meta`` first to evaluate only unpruned,
  cleanly compacted overlap days, explicitly scoping coverage to ``board``-tracked symbols.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import polars as pl

from qsys.research.first_board_v2.ignition import _validate_board_limit_band
from qsys.research.limit_up_v2.intraday_backtest import (
    _build_day_minute_frames,
    _load_day_candidate_metadata,
    _load_day_limits_all,
    _load_pit_l2_map,
    _minute_partition,
    _safe_float,
    load_ref_daily_amounts,
)
from qsys.research.limit_up_v2.intraday_signals import (
    IntradaySignalConfig,
    IntradaySignalEvent,
    IntradaySignalState,
    IntradayTriggerDecision,
    MORNING_START_VISIBLE,
    step_intraday_signal_state,
)
from qsys.research.limit_up_v2.outcomes import SEALED_TOLERANCE


def _parse_naive_dt(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt.replace(tzinfo=None) if dt.tzinfo is not None else dt


def _minute_bucket_visible_at(at: datetime) -> datetime:
    """Map a 15-second snapshot timestamp to its enclosing 1-minute bar end ``visible_at``."""
    base = at.replace(second=0, microsecond=0)
    if at.second == 0 and at.microsecond == 0:
        return base
    return base + timedelta(minutes=1)


def _open_board_ro(board_db: Path) -> sqlite3.Connection:
    resolved = Path(board_db).resolve()
    return sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)


def list_unpruned_compacted_days(board_db: Path) -> tuple[list[date], list[date]]:
    """Return ``(eligible_days, pruned_or_incomplete_days)`` from ``board.sqlite3``."""
    with closing(_open_board_ro(board_db)) as con:
        pruned_rows = con.execute("SELECT day FROM series_retention").fetchall()
        pruned_set = {str(r[0]) for r in pruned_rows}
        meta_rows = con.execute(
            "SELECT day, compacted_at, compact_error FROM day_meta ORDER BY day"
        ).fetchall()
    eligible: list[date] = []
    skipped: list[date] = []
    for day_str, compacted_at, compact_error in meta_rows:
        d = date.fromisoformat(str(day_str))
        if str(day_str) in pruned_set or not compacted_at or compact_error:
            skipped.append(d)
        else:
            eligible.append(d)
    return eligible, skipped


def _safe_int(val: Any) -> int:
    f = _safe_float(val)
    if not math.isfinite(f):
        return 0
    return int(f)


def aggregate_series_to_synthetic_1m(
    rows: list[dict[str, Any]],
    *,
    expected_day: date | None = None,
) -> list[dict[str, Any]]:
    """Aggregate 15s cumulative ``series`` snapshots for one symbol into synthetic 1m bars.

    Hardened (Audit Blocker-1 & Medium-1/2):
    - Strictly buckets and orders by ``eff_ts = max(at, published_at)`` so late-arriving quotes
      never backfill past minutes or contaminate historical LOO / trigger timestamps.
    - Rejects cross-day stale quotes when ``expected_day`` is provided.
    - Excludes lunch break ``11:30 < vis <= 13:00`` and post-close ``vis > 15:00``.
    - Uses ``math.isfinite`` guards so NaN/Inf never poisons cumulative amount/volume or orderbook ints.
    - Emits ``continuous_cum_amount`` (strictly >=09:31 continuous increments) aligned with ``bar_minute_1m``.
    """
    if not rows:
        return []

    parsed: list[tuple[datetime, datetime, datetime, dict[str, Any]]] = []
    for r in rows:
        at = _parse_naive_dt(str(r["at"]))
        pub = _parse_naive_dt(str(r["published_at"])) if r.get("published_at") is not None else at
        eff_ts = max(at, pub)
        if expected_day is not None and (
            at.date() != expected_day
            or pub.date() != expected_day
            or eff_ts.date() != expected_day
        ):
            continue
        parsed.append((eff_ts, at, pub, r))
    parsed.sort(key=lambda item: (item[0], item[1], item[2]))

    prev_cum_amt = 0.0
    prev_cum_vol = 0.0
    has_preopen_baseline = False
    buckets: dict[datetime, list[tuple[datetime, datetime, dict[str, Any]]]] = {}
    for eff_ts, at, pub, r in parsed:
        vis = _minute_bucket_visible_at(eff_ts)
        # Audit R4 Blocker-1: guard midnight rollover (e.g. 23:59:59 -> next day 00:00:00)
        if vis.date() != at.date():
            continue
        vt = vis.time()
        # Audit R3 Blocker-1: pre-open auction quotes (at < 09:30) may ONLY update the pre-open
        # baseline if they were also published before continuous trading started (vt < 09:31).
        if at.time() < time(9, 30):
            if vt < MORNING_START_VISIBLE:
                amt = _safe_float(r.get("amount"))
                vol = _safe_float(r.get("volume"))
                if math.isfinite(amt) and amt >= 0 and math.isfinite(vol) and vol >= 0:
                    prev_cum_amt = max(prev_cum_amt, amt)
                    prev_cum_vol = max(prev_cum_vol, vol)
                    has_preopen_baseline = True
            continue
        if vt < MORNING_START_VISIBLE:
            amt = _safe_float(r.get("amount"))
            vol = _safe_float(r.get("volume"))
            if math.isfinite(amt) and amt >= 0 and math.isfinite(vol) and vol >= 0:
                prev_cum_amt = max(prev_cum_amt, amt)
                prev_cum_vol = max(prev_cum_vol, vol)
                has_preopen_baseline = True
            continue
        # Audit R3 High-1: drop stale cross-minute late quotes (quote minute already closed before
        # published visible bucket) so historical lows/prices cannot contaminate later minute OHLC.
        if _minute_bucket_visible_at(at) < vis:
            continue
        if (time(11, 30) < vt < time(13, 1)) or vt > time(15, 0):
            continue
        buckets.setdefault(vis, []).append((at, pub, r))

    bars: list[dict[str, Any]] = []
    prev_vis: datetime | None = None
    prev_qty_valid = True
    continuous_cum_amt = 0.0
    for vis in sorted(buckets.keys()):
        # Audit High-1: within a visible minute bucket, order by quote time (at, pub) so a late older
        # quote cannot overwrite a newer quote's close or orderbook snapshot.
        grp_items = sorted(buckets[vis], key=lambda item: (item[0], item[1]))
        grp = [item[2] for item in grp_items]
        prices = [
            p
            for x in grp
            if math.isfinite(p := _safe_float(x.get("price"))) and p > 0
        ]
        if not prices:
            continue
        last = grp[-1]
        valid_amts = [a for x in grp if math.isfinite(a := _safe_float(x.get("amount"))) and a >= 0]
        valid_vols = [v for x in grp if math.isfinite(v := _safe_float(x.get("volume"))) and v >= 0]
        # Audit Medium-2: require BOTH amount and volume finite on the bucket's latest quote to compute delta.
        last_amt = _safe_float(last.get("amount"))
        last_vol = _safe_float(last.get("volume"))
        qty_valid = (
            math.isfinite(last_amt)
            and last_amt >= 0
            and math.isfinite(last_vol)
            and last_vol >= 0
            and bool(valid_amts)
            and bool(valid_vols)
        )
        cum_amt = max(valid_amts) if qty_valid else prev_cum_amt
        cum_vol = max(valid_vols) if qty_valid else prev_cum_vol

        # Detect multi-minute gaps, missing pre-open baseline on first bar, or prior invalid amount/volume.
        is_lunch_resume = (
            prev_vis is not None
            and prev_vis.time() == time(11, 30)
            and vis.time() == time(13, 1)
        )
        has_gap = (
            not prev_qty_valid
            or (prev_vis is None and (vis.time() > MORNING_START_VISIBLE or not has_preopen_baseline))
            or (
                prev_vis is not None
                and not is_lunch_resume
                and (vis - prev_vis) > timedelta(minutes=1)
            )
        )
        if has_gap or not qty_valid:
            bar_amt = 0.0
            bar_vol = 0.0
        else:
            bar_amt = max(0.0, cum_amt - prev_cum_amt)
            bar_vol = max(0.0, cum_vol - prev_cum_vol)

        if qty_valid:
            prev_cum_amt = max(prev_cum_amt, cum_amt)
            prev_cum_vol = max(prev_cum_vol, cum_vol)
        continuous_cum_amt += bar_amt
        prev_qty_valid = qty_valid
        prev_vis = vis
        raw_bid1 = _safe_float(last.get("bid1"))
        valid_pcs = [pc for x in grp if math.isfinite(pc := _safe_float(x.get("prev_close"))) and pc > 0]
        bars.append({
            "ts": vis,
            "visible_at": vis,
            "open": prices[0],
            "high": max(prices),
            "low": min(prices),
            "close": prices[-1],
            "prev_close": valid_pcs[0] if valid_pcs else math.nan,
            "volume": bar_vol,
            "bar_amount": bar_amt,
            "cum_amount": prev_cum_amt,
            "continuous_cum_amount": continuous_cum_amt,
            "last_ask1_volume": _safe_int(last.get("ask1_volume")),
            "last_bid1_volume": _safe_int(last.get("bid1_volume")),
            "last_bid1": raw_bid1 if math.isfinite(raw_bid1) else 0.0,
        })
    return bars


def replay_board_day_triggers(
    board_db: Path,
    day: date,
    signal_config: IntradaySignalConfig,
    *,
    day_open_by_symbol: dict[str, float],
    ref_daily_amount_by_symbol: dict[str, float],
    l2_by_symbol: dict[str, str],
    symbols_filter: set[str] | None = None,
) -> tuple[dict[str, IntradayTriggerDecision], dict[str, Any]]:
    """Replay one unpruned day from ``board.sqlite3`` through ``step_intraday_signal_state()``."""
    day_iso = day.isoformat()
    with closing(_open_board_ro(board_db)) as con:
        lim_rows = con.execute(
            "SELECT symbol, up, down FROM limits WHERE day = ?", (day_iso,)
        ).fetchall()
        limits_map = {str(s): (up, down) for s, up, down in lim_rows}

        snap_rows = con.execute(
            "SELECT published_at, sealed, seal_rate FROM snapshots WHERE day = ? ORDER BY published_at",
            (day_iso,),
        ).fetchall()

        board_rows = con.execute(
            "SELECT symbol, open_times, ever_sealed FROM board WHERE day = ?", (day_iso,)
        ).fetchall()
        board_meta = {str(s): (int(ot or 0), bool(es)) for s, ot, es in board_rows}

        series_rows = con.execute(
            "SELECT symbol, published_at, at, price, high, prev_close, volume, amount, "
            "bid1, bid1_volume, ask1_volume "
            "FROM series WHERE day = ? ORDER BY symbol, published_at",
            (day_iso,),
        ).fetchall()
    cols = (
        "symbol", "published_at", "at", "price", "high", "prev_close",
        "volume", "amount", "bid1", "bid1_volume", "ask1_volume",
    )
    by_sym: dict[str, list[dict[str, Any]]] = {}
    max_at_by_pub: dict[str, datetime] = {}
    for row in series_rows:
        rec = dict(zip(cols, row, strict=True))
        at_dt = _parse_naive_dt(str(rec["at"]))
        pub_str = str(rec["published_at"])
        pub_dt = _parse_naive_dt(pub_str)
        if at_dt.date() != day or pub_dt.date() != day:
            continue
        prev_max = max_at_by_pub.get(pub_str)
        if prev_max is None or at_dt > prev_max:
            max_at_by_pub[pub_str] = at_dt
        sym = str(rec["symbol"])
        by_sym.setdefault(sym, []).append(rec)

    # Audit Blocker-2 & R3 Medium-1: guard snapshots against cross-day published_at and clock skew.
    mkt_by_vis: dict[datetime, tuple[int, float | None]] = {}
    for pub, sealed, srate in snap_rows:
        pub_str = str(pub)
        pub_dt = _parse_naive_dt(pub_str)
        if pub_dt.date() != day:
            continue
        eff_pub = max(pub_dt, max_at_by_pub.get(pub_str, pub_dt))
        if eff_pub.date() != day:
            continue
        vis = _minute_bucket_visible_at(eff_pub)
        mkt_by_vis[vis] = (int(sealed or 0), float(srate) if srate is not None else None)

    synth_by_sym: dict[str, list[dict[str, Any]]] = {}
    # Count L2 sealed across ALL board-tracked symbols BEFORE symbols_filter (Audit High-1)
    l2_sealed_counts: dict[tuple[datetime, str], int] = {}
    proxy_limit_minutes = 0
    proxy_false_seal_minutes = 0
    raw_open_syms = 0
    debounced_div_syms = 0
    replayed_count = 0

    for sym, srows in by_sym.items():
        up_down = limits_map.get(sym)
        if up_down is None or up_down[0] is None or up_down[1] is None:
            continue
        up = _safe_float(up_down[0])
        if not math.isfinite(up) or up <= 0:
            continue
        bars = aggregate_series_to_synthetic_1m(srows, expected_day=day)
        if not bars:
            continue
        synth_by_sym[sym] = bars
        l2 = l2_by_symbol.get(sym)
        in_scope = symbols_filter is None or sym in symbols_filter
        for b in bars:
            at_lim = b["close"] >= up - SEALED_TOLERANCE
            if at_lim:
                if in_scope:
                    proxy_limit_minutes += 1
                    if b["last_ask1_volume"] > 0:
                        proxy_false_seal_minutes += 1
                if l2:
                    key = (b["visible_at"], l2)
                    l2_sealed_counts[key] = l2_sealed_counts.get(key, 0) + 1

    decisions: dict[str, IntradayTriggerDecision] = {}
    for sym, bars in synth_by_sym.items():
        if symbols_filter is not None and sym not in symbols_filter:
            continue
        replayed_count += 1
        up_down = limits_map.get(sym)
        if up_down is None or up_down[0] is None or up_down[1] is None:
            continue
        up, down = _safe_float(up_down[0]), _safe_float(up_down[1])
        # Audit R4/R5 High-1: strictly take prev_close from bars[0] only (never scan future bars).
        pre_close = _safe_float(bars[0].get("prev_close"))
        valid_band, limit_pct = _validate_board_limit_band(sym, pre_close, up, down)
        if not valid_band:
            continue
        day_open = day_open_by_symbol.get(sym, bars[0]["open"])
        ref_amt = ref_daily_amount_by_symbol.get(sym, 0.0)
        l2 = l2_by_symbol.get(sym)
        if board_meta.get(sym, (0, False))[0] > 0:
            raw_open_syms += 1

        state = IntradaySignalState()
        for b in bars:
            vis = b["visible_at"]
            at_lim = b["close"] >= up - SEALED_TOLERANCE
            l2_total = l2_sealed_counts.get((vis, l2), 0) if l2 else 0
            sector_loo = max(0, l2_total - int(at_lim))
            mkt_sealed, mkt_srate = mkt_by_vis.get(vis, (0, None))
            ev = IntradaySignalEvent(
                symbol=sym,
                ts=b["ts"],
                visible_at=vis,
                open=b["open"],
                high=b["high"],
                low=b["low"],
                close=b["close"],
                volume=b["volume"],
                bar_amount=b["bar_amount"],
                cum_amount=b["continuous_cum_amount"],
                day_open=day_open,
                pre_close=pre_close,
                limit_up=up,
                limit_pct=limit_pct,
                ref_daily_amount=ref_amt,
                sector_sealed_count=sector_loo,
                market_sealed_count=mkt_sealed,
                market_seal_rate=mkt_srate,
            )
            state, trig = step_intraday_signal_state(state, ev, signal_config)
            if trig is not None:
                decisions[sym] = trig
                break
        if state.seen_divergence:
            debounced_div_syms += 1

    diagnostics = {
        "board_symbols_replayed": replayed_count,
        "proxy_limit_minutes": proxy_limit_minutes,
        "proxy_false_seal_minutes": proxy_false_seal_minutes,
        "raw_open_symbols": raw_open_syms,
        "debounced_divergence_symbols": debounced_div_syms,
    }
    return decisions, diagnostics


def audit_board_minute_parity(
    warehouse: Path,
    board_db: Path,
    signal_config: IntradaySignalConfig = IntradaySignalConfig(),
    *,
    days: list[date] | None = None,
    mainboard_only: bool = False,
) -> dict[str, Any]:
    """Compare ``board.sqlite3`` 15s->1m replay against ``bar_minute_1m`` on unpruned overlap days."""
    eligible_days, skipped_days = list_unpruned_compacted_days(board_db)
    target_days = [d for d in eligible_days if (days is None or d in days)]
    overlap_days = [d for d in target_days if _minute_partition(warehouse, d).is_file()]

    total_board_syms = 0
    board_triggers = 0
    minute_triggers = 0
    both_triggered = 0
    board_only = 0
    minute_only = 0
    time_diffs_min: list[float] = []
    proxy_lim_total = 0
    proxy_fp_total = 0
    raw_open_total = 0
    debounced_div_total = 0

    for day in overlap_days:
        l2_df = _load_pit_l2_map(warehouse, day)
        l2_map = {str(r["symbol"]): str(r["l2_code"]) for r in l2_df.iter_rows(named=True)}
        all_limits = _load_day_limits_all(warehouse, day)

        with closing(_open_board_ro(board_db)) as con:
            b_syms = sorted(
                str(r[0])
                for r in con.execute(
                    "SELECT DISTINCT symbol FROM series WHERE day = ?", (day.isoformat(),)
                ).fetchall()
            )
        if not b_syms:
            continue

        daily_map, limit_map, st_map, delist_map = _load_day_candidate_metadata(
            warehouse, day, b_syms
        )
        # Unified PIT ref_daily_amount via shared helper (Audit Blocker-1)
        ref_amt_map = load_ref_daily_amounts(warehouse, day, b_syms)

        day_open_map = {
            s: float(d["open"])
            for s, d in daily_map.items()
            if d.get("open") is not None and math.isfinite(float(d["open"]))
        }
        eligible_syms: set[str] = set()
        for s in b_syms:
            if st_map.get(s) is not False or delist_map.get(s) is not False or s not in day_open_map:
                continue
            if mainboard_only:
                l_row = limit_map.get(s)
                d_row = daily_map.get(s)
                if l_row is None or d_row is None:
                    continue
                pc = _safe_float(l_row.get("pre_close") if l_row.get("pre_close") is not None else d_row.get("pre_close"))
                up_v = _safe_float(l_row.get("limit_up"))
                dn_v = _safe_float(l_row.get("limit_down"))
                ok_b, lp = _validate_board_limit_band(s, pc, up_v, dn_v)
                if not ok_b or abs(lp - 0.10) > 1e-6:
                    continue
            eligible_syms.add(s)
        if not eligible_syms:
            continue

        b_dec, diag = replay_board_day_triggers(
            board_db,
            day,
            signal_config,
            day_open_by_symbol=day_open_map,
            ref_daily_amount_by_symbol=ref_amt_map,
            l2_by_symbol=l2_map,
            symbols_filter=eligible_syms,
        )
        total_board_syms += diag["board_symbols_replayed"]
        proxy_lim_total += diag["proxy_limit_minutes"]
        proxy_fp_total += diag["proxy_false_seal_minutes"]
        raw_open_total += diag["raw_open_symbols"]
        debounced_div_total += diag["debounced_divergence_symbols"]

        minute_map = _build_day_minute_frames(
            warehouse, day, sorted(eligible_syms), all_limits, l2_df
        )
        m_dec: dict[str, IntradayTriggerDecision] = {}
        for sym in eligible_syms:
            l_row = limit_map.get(sym)
            d_row = daily_map.get(sym)
            if l_row is None or d_row is None:
                continue
            pre_close = _safe_float(
                l_row.get("pre_close") if l_row.get("pre_close") is not None else d_row.get("pre_close")
            )
            up = _safe_float(l_row.get("limit_up"))
            down = _safe_float(l_row.get("limit_down"))
            ok, lim_pct = _validate_board_limit_band(sym, pre_close, up, down)
            if not ok:
                continue
            state = IntradaySignalState()
            for b in minute_map.get(sym, []):
                ev = IntradaySignalEvent(
                    symbol=sym,
                    ts=b["ts"],
                    visible_at=b["visible_at"],
                    open=_safe_float(b.get("open")),
                    high=_safe_float(b.get("high")),
                    low=_safe_float(b.get("low")),
                    close=_safe_float(b.get("close")),
                    volume=_safe_float(b.get("volume")),
                    bar_amount=_safe_float(b.get("amount")),
                    cum_amount=_safe_float(b.get("cum_amount")),
                    day_open=day_open_map[sym],
                    pre_close=pre_close,
                    limit_up=up,
                    limit_pct=lim_pct,
                    ref_daily_amount=ref_amt_map.get(sym, 0.0),
                    sector_sealed_count=int(b["sector_sealed_count"]),
                    market_sealed_count=int(b["market_sealed_count"]),
                    market_seal_rate=(
                        _safe_float(b["market_seal_rate"])
                        if b.get("market_seal_rate") is not None
                        else None
                    ),
                )
                state, trig = step_intraday_signal_state(state, ev, signal_config)
                if trig is not None:
                    m_dec[sym] = trig
                    break

        b_set, m_set = set(b_dec.keys()), set(m_dec.keys())
        board_triggers += len(b_set)
        minute_triggers += len(m_set)
        both = b_set & m_set
        both_triggered += len(both)
        board_only += len(b_set - m_set)
        minute_only += len(m_set - b_set)
        for sym in both:
            diff_min = abs((b_dec[sym].decision_at - m_dec[sym].decision_at).total_seconds()) / 60.0
            time_diffs_min.append(diff_min)

    time_diffs_min.sort()
    union_triggers = board_triggers + minute_triggers - both_triggered
    return {
        "signal_mode": signal_config.mode,
        "scope_note": "Restricted to unpruned compacted days in board.sqlite3 and board-tracked symbols (>=7%, touched, or prior-day limit-up).",
        "input_parity_diagnostics": {
            "cum_amount_basis": "continuous_0931_aligned",
            "board_ohlc_sampling": "15s_last_price",
            "board_sector_coverage": "board_tracked_symbols_only",
            "minute_sector_coverage": "all_market_bar_minute_1m",
            "board_market_seal_rate_source": "snapshots_orderbook",
            "minute_market_seal_rate_source": "all_market_1m_close_proxy",
        },
        "overlap_days_checked": [d.isoformat() for d in overlap_days],
        "pruned_or_incomplete_days_skipped": [d.isoformat() for d in skipped_days],
        "total_board_symbol_days": total_board_syms,
        "board_triggers": board_triggers,
        "minute_triggers": minute_triggers,
        "both_triggered": both_triggered,
        "board_only": board_only,
        "minute_only": minute_only,
        "jaccard_agreement_rate": round(both_triggered / union_triggers, 4) if union_triggers else None,
        "decision_time_diff_min_p50": (
            round(time_diffs_min[len(time_diffs_min) // 2], 2) if time_diffs_min else None
        ),
        "decision_time_diff_min_p90": (
            round(time_diffs_min[min(len(time_diffs_min) - 1, int(len(time_diffs_min) * 0.9))], 2)
            if time_diffs_min
            else None
        ),
        "one_minute_seal_proxy_false_positive_rate": (
            round(proxy_fp_total / proxy_lim_total, 4) if proxy_lim_total else None
        ),
        "hash674_raw_open_symbol_days": raw_open_total,
        "hash674_debounced_divergence_symbol_days": debounced_div_total,
    }
