"""Strictly PIT 09:25 opening-auction features for limit-up v2 Stage 1 (#816).

Design invariants:
* Only uses ``T`` close facts (``prediction_date``) and ``T+1`` 09:25 opening
  auction prices (``tushare_daily.open`` + ``price_limits_daily.pre_close`` /
  ``limit_up`` + ``security_status_daily.is_suspended``).
* Never reads ``T+1`` ``high`` / ``low`` / ``close`` / ``volume`` / ``amount``
  or ``bar_minute_1m`` (which mixes 09:30–09:31 continuous trading on ``paid``
  source rows in 2023–2025).
* Single shared formula ``compute_auction_0925_snapshot_features`` is used for
  both historical warehouse backfills and live 09:25:05 ``QuoteSnapshot`` scoring.
"""

from __future__ import annotations

import math
from datetime import date
from pathlib import Path

import polars as pl

from qsys.data.query import WarehouseQuery, connect_warehouse_query
from qsys.data.storage import Warehouse


AUCTION_0925_FEATURES: tuple[str, ...] = (
    "auction_gap",
    "auction_to_limit_up_ratio",
    "l2_auction_gap_mean",
    "l2_prev_limitup_auction_gap_mean",
    "l2_leader_auction_gap",
    "market_auction_advance_ratio",
    "prior_limitup_auction_gap_mean",
)


def compute_auction_0925_snapshot_features(day_frame: pl.DataFrame) -> pl.DataFrame:
    """Compute the 7 strictly PIT 09:25 auction features for a single session.

    Expected columns on ``day_frame`` (one row per symbol on ``target_session``):
    - ``symbol`` (str)
    - ``open`` (float | None): 09:25 opening auction price
    - ``pre_close`` (float | None): ``T+1`` exchange pre-close (ex-dividend adjusted)
    - ``limit_up`` (float | None): ``T+1`` exchange limit-up price
    - ``is_suspended`` (bool | None): whether suspended on ``target_session``
    - ``prev_is_limit_up`` (bool | None): whether closed at limit-up on ``T``
    - ``prev_limit_times`` (int | None): consecutive limit-up height on ``T``
    - ``l2_code`` (str | None): unique Shenwan L2 industry code as of ``T``
    """
    if day_frame.is_empty():
        return pl.DataFrame(
            schema={"symbol": pl.String, **{c: pl.Float64 for c in AUCTION_0925_FEATURES}},
        )

    rows = day_frame.to_dicts()
    n = len(rows)

    auction_gap: list[float | None] = [None] * n
    auction_ratio: list[float | None] = [None] * n
    active_gaps: list[float] = []
    prev_lu_gaps: list[float] = []
    l2_all_gaps: dict[str, list[float]] = {}
    l2_prev_lu_gaps: dict[str, list[float]] = {}
    # Per L2 sector: list of (prev_limit_times, symbol, auction_gap) for active prev-limit-up stocks
    l2_height_entries: dict[str, list[tuple[int, str, float]]] = {}

    for idx, r in enumerate(rows):
        if bool(r.get("is_suspended")):
            continue
        op = r.get("open")
        pc = r.get("pre_close")
        if op is None or pc is None:
            continue
        op_f = float(op)
        pc_f = float(pc)
        if not (math.isfinite(op_f) and math.isfinite(pc_f) and op_f > 0.0 and pc_f > 0.0):
            continue

        gap = (op_f - pc_f) / pc_f
        auction_gap[idx] = gap
        active_gaps.append(gap)

        lu = r.get("limit_up")
        if lu is not None:
            lu_f = float(lu)
            if math.isfinite(lu_f) and lu_f > pc_f:
                auction_ratio[idx] = (op_f - pc_f) / (lu_f - pc_f)

        prev_lu = bool(r.get("prev_is_limit_up"))
        if prev_lu:
            prev_lu_gaps.append(gap)

        l2 = r.get("l2_code")
        if l2 is not None and str(l2).strip():
            l2_str = str(l2).strip()
            l2_all_gaps.setdefault(l2_str, []).append(gap)
            if prev_lu:
                l2_prev_lu_gaps.setdefault(l2_str, []).append(gap)
            lt = r.get("prev_limit_times")
            if lt is not None:
                lt_f = float(lt)
                if math.isfinite(lt_f) and int(lt_f) > 0:
                    l2_height_entries.setdefault(l2_str, []).append((int(lt_f), str(r["symbol"]), gap))

    mkt_adv = (
        sum(1 for g in active_gaps if g > 0.0) / float(len(active_gaps))
        if active_gaps
        else None
    )
    mkt_prev_lu_mean = (
        sum(prev_lu_gaps) / float(len(prev_lu_gaps))
        if prev_lu_gaps
        else None
    )
    l2_mean_map = {k: sum(v) / float(len(v)) for k, v in l2_all_gaps.items()}
    l2_prev_lu_map = {k: sum(v) / float(len(v)) for k, v in l2_prev_lu_gaps.items()}

    # Precompute deterministic leave-one-out leader gap per L2 sector
    l2_leader_stats: dict[str, tuple[dict[str, float], float | None, float | None]] = {}
    for l2_str, entries in l2_height_entries.items():
        max_h = max(e[0] for e in entries)
        top_group = {sym: g for h, sym, g in entries if h == max_h}
        top_mean = sum(top_group.values()) / float(len(top_group))
        rem = [e for e in entries if e[0] < max_h]
        second_mean: float | None = None
        if rem:
            sec_h = max(e[0] for e in rem)
            sec_gaps = [g for h, _, g in rem if h == sec_h]
            second_mean = sum(sec_gaps) / float(len(sec_gaps))
        l2_leader_stats[l2_str] = (top_group, top_mean, second_mean)

    l2_gap_out: list[float | None] = [None] * n
    l2_prev_lu_out: list[float | None] = [None] * n
    l2_leader_out: list[float | None] = [None] * n
    for idx, r in enumerate(rows):
        l2 = r.get("l2_code")
        if l2 is None or not str(l2).strip():
            continue
        l2_str = str(l2).strip()
        l2_gap_out[idx] = l2_mean_map.get(l2_str)
        l2_prev_lu_out[idx] = l2_prev_lu_map.get(l2_str)
        stats = l2_leader_stats.get(l2_str)
        if stats is not None:
            top_group, top_mean, second_mean = stats
            sym = str(r["symbol"])
            if sym not in top_group:
                l2_leader_out[idx] = top_mean
            elif len(top_group) > 1:
                others = [g for s, g in top_group.items() if s != sym]
                l2_leader_out[idx] = sum(others) / float(len(others))
            else:
                l2_leader_out[idx] = second_mean

    return pl.DataFrame(
        {
            "symbol": [str(r["symbol"]) for r in rows],
            "auction_gap": auction_gap,
            "auction_to_limit_up_ratio": auction_ratio,
            "l2_auction_gap_mean": l2_gap_out,
            "l2_prev_limitup_auction_gap_mean": l2_prev_lu_out,
            "l2_leader_auction_gap": l2_leader_out,
            "market_auction_advance_ratio": [mkt_adv] * n,
            "prior_limitup_auction_gap_mean": [mkt_prev_lu_mean] * n,
        },
        schema={"symbol": pl.String, **{c: pl.Float64 for c in AUCTION_0925_FEATURES}},
    )


def _load_unique_l2_membership(
    warehouse: Path,
    prediction_dates: list[date],
    *,
    threads: int = 2,
) -> pl.DataFrame:
    """Resolve unique Shenwan L2 industry membership per ``(prediction_date, symbol)``."""
    ind_base = Path(warehouse) / "industry_membership"
    ind_files: list[Path] = []
    if (ind_base / "part.parquet").is_file():
        ind_files.append(ind_base / "part.parquet")
    ind_files.extend(sorted(ind_base.glob("year=*/part.parquet")))
    if not ind_files or not prediction_dates:
        return pl.DataFrame(
            schema={"prediction_date": pl.Date, "symbol": pl.String, "l2_code": pl.String},
        )
    con = connect_warehouse_query()
    try:
        if threads > 0:
            con.execute(f"SET threads TO {int(threads)}")
        dates_df = pl.DataFrame({"prediction_date": prediction_dates}, schema={"prediction_date": pl.Date})
        con.register("p_dates", dates_df)
        escaped = [p.as_posix().replace("'", "''") for p in ind_files]
        glob_list = ", ".join(f"'{p}'" for p in escaped)
        sql = f"""
        WITH raw_ind AS (
            SELECT
                d.prediction_date,
                m.symbol,
                m.l2_code,
                COUNT(*) OVER (PARTITION BY d.prediction_date, m.symbol) AS membership_count
            FROM p_dates d
            JOIN read_parquet([{glob_list}], union_by_name=true) m
              ON m.in_date <= d.prediction_date
             AND (m.out_date IS NULL OR m.out_date >= d.prediction_date)
        )
        SELECT prediction_date, symbol, l2_code
        FROM raw_ind
        WHERE membership_count = 1
        """
        return con.execute(sql).pl()
    finally:
        con.close()


def attach_auction_0925_features(
    warehouse: Path,
    dataset: pl.DataFrame,
    *,
    threads: int = 2,
) -> pl.DataFrame:
    """Attach the 7 strictly PIT 09:25 auction features to ``dataset`` in memory.

    Does not mutate ``dataset.parquet`` on disk.  Existing columns matching
    ``AUCTION_0925_FEATURES`` are replaced cleanly.
    """
    if dataset.is_empty():
        out = dataset.drop([c for c in AUCTION_0925_FEATURES if c in dataset.columns])
        return out.with_columns([pl.lit(None, dtype=pl.Float64).alias(c) for c in AUCTION_0925_FEATURES])

    pairs = (
        dataset.select("prediction_date", "target_session")
        .unique()
        .sort(["prediction_date", "target_session"])
        .to_dicts()
    )
    pred_dates = sorted({p["prediction_date"] for p in pairs})
    tgt_dates = sorted({p["target_session"] for p in pairs})
    min_pred, max_pred = pred_dates[0], pred_dates[-1]
    min_tgt, max_tgt = tgt_dates[0], tgt_dates[-1]

    wh = Warehouse(Path(warehouse))
    q = WarehouseQuery(wh)
    try:
        # Strictly read ONLY ``open`` from target_session daily bars (never high/low/close/volume/amount).
        # Full-day suspended stocks already have no daily bar; do NOT mask with day-level
        # security_status_daily.is_suspended, which includes intraday temporary halts (PIT leak).
        tgt_open = (
            q.daily_bars(None, min_tgt, max_tgt)
            .select("symbol", pl.col("dt").alias("target_session"), pl.col("open").cast(pl.Float64))
            .unique(subset=["target_session", "symbol"], keep="last")
        )
        tgt_limits = (
            q.price_limits(None, min_tgt, max_tgt)
            .select(
                "symbol",
                pl.col("dt").alias("target_session"),
                pl.col("pre_close").cast(pl.Float64),
                pl.col("limit_up").cast(pl.Float64),
            )
            .unique(subset=["target_session", "symbol"], keep="last")
        )
        prev_flags = (
            q.daily_flags(min_pred, max_pred)
            .select(
                "symbol",
                pl.col("dt").alias("prediction_date"),
                pl.col("is_limit_up").cast(pl.Boolean).alias("prev_is_limit_up"),
            )
            .unique(subset=["prediction_date", "symbol"], keep="last")
        )
        prev_limits_list = q.limit_list(None, min_pred, max_pred)
        if "limit_type" in prev_limits_list.columns:
            prev_limits_list = prev_limits_list.filter(pl.col("limit_type") == "U")
        prev_heights = (
            prev_limits_list.select(
                "symbol",
                pl.col("dt").alias("prediction_date"),
                pl.col("limit_times").cast(pl.Int64).alias("prev_limit_times"),
            )
            .group_by(["prediction_date", "symbol"])
            .agg(pl.col("prev_limit_times").max())
        )
    finally:
        q._con.close()
    l2_df = _load_unique_l2_membership(Path(warehouse), pred_dates, threads=threads)

    open_by_tgt = {
        k[0]: df for k, df in tgt_open.partition_by("target_session", as_dict=True).items()
    }
    lim_by_tgt = {
        k[0]: df for k, df in tgt_limits.partition_by("target_session", as_dict=True).items()
    }
    flag_by_pred = {
        k[0]: df for k, df in prev_flags.partition_by("prediction_date", as_dict=True).items()
    }
    ht_by_pred = {
        k[0]: df for k, df in prev_heights.partition_by("prediction_date", as_dict=True).items()
    }
    l2_by_pred = {
        k[0]: df for k, df in l2_df.partition_by("prediction_date", as_dict=True).items()
    }

    parts: list[pl.DataFrame] = []
    for pair in pairs:
        pday: date = pair["prediction_date"]
        tday: date = pair["target_session"]
        day_open = open_by_tgt.get(tday)
        day_lim = lim_by_tgt.get(tday)
        if day_open is None or day_lim is None:
            continue
        merged = (
            day_open.select("symbol", "open")
            .join(day_lim.select("symbol", "pre_close", "limit_up"), on="symbol", how="left")
            .with_columns(pl.lit(False).alias("is_suspended"))
        )

        day_flag = flag_by_pred.get(pday)
        if day_flag is not None:
            merged = merged.join(day_flag.select("symbol", "prev_is_limit_up"), on="symbol", how="left")
        else:
            merged = merged.with_columns(pl.lit(None, dtype=pl.Boolean).alias("prev_is_limit_up"))

        day_ht = ht_by_pred.get(pday)
        if day_ht is not None:
            merged = merged.join(day_ht.select("symbol", "prev_limit_times"), on="symbol", how="left")
        else:
            merged = merged.with_columns(pl.lit(None, dtype=pl.Int64).alias("prev_limit_times"))

        day_l2 = l2_by_pred.get(pday)
        if day_l2 is not None:
            merged = merged.join(day_l2.select("symbol", "l2_code"), on="symbol", how="left")
        else:
            merged = merged.with_columns(pl.lit(None, dtype=pl.String).alias("l2_code"))

        feats = compute_auction_0925_snapshot_features(merged).with_columns(
            pl.lit(pday, dtype=pl.Date).alias("prediction_date"),
            pl.lit(tday, dtype=pl.Date).alias("target_session"),
        )
        parts.append(feats)

    base = dataset.drop([c for c in AUCTION_0925_FEATURES if c in dataset.columns])
    if not parts:
        return base.with_columns([pl.lit(None, dtype=pl.Float64).alias(c) for c in AUCTION_0925_FEATURES])
    all_feats = pl.concat(parts, how="vertical_relaxed")
    return base.join(all_feats, on=["prediction_date", "target_session", "symbol"], how="left")
