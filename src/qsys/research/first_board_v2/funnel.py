"""Stage A: Point-in-time financial hard funnels for First-Board v2 (#795).

Operates on the T-day evening research clock (19:35+ CST after tushare-sync completes).
All thresholds are frozen strictly on TRAIN/VALID before evaluating TEST/OBS.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import polars as pl

from qsys.data.query import connect_warehouse_query
from qsys.research.limit_up_v2.features import minute_bar_files


SPLIT_TRAIN_END = date(2024, 12, 31)
SPLIT_VALID_END = date(2025, 6, 30)
SPLIT_TEST_END = date(2025, 12, 31)

FUNNEL_COLUMNS: tuple[str, ...] = (
    "funnel_sector_sympathy",
    "funnel_main_force_accumulation",
    "funnel_limit_gene_rebound",
)


@dataclass(frozen=True)
class FunnelConfig:
    """Frozen Stage A financial hard-funnel parameters (Mainboard 10% + ChiNext/GEM 20%)."""

    min_circulating_cap_cny: float = 2e9      # 20 亿 CNY
    max_circulating_cap_cny: float = 2e10     # 200 亿 CNY
    min_avg_amount_5d_cny: float = 5e7        # 5,000 万 CNY
    # Funnel 1: sector sympathy (L2 board already has strong leaders)
    min_l2_limit_up_count: int = 2
    min_l2_max_limit_times: int = 2
    max_ret_5d_sympathy_main: float = 0.20    # 10cm mainboard anti-chase cap
    max_ret_5d_sympathy_gem: float = 0.35     # 20cm GEM anti-chase cap
    # Funnel 2: main-force stealth accumulation + breakout
    mf_top_quantile: float = 0.90             # top 10% of same-day universe
    min_distance_high_20d: float = -0.06      # within 6% of 20d high
    min_amount_ratio_5d: float = 1.50         # T amount / prior-5d avg (excludes T)
    # Funnel 3: limit-up gene + late-session push (ts >= 14:31)
    min_touch_count_20d: int = 1
    min_tail_30m_amount_ratio: float = 0.15
    min_tail_30m_return: float = 0.005
    # Execution & scope
    start_date: date = date(2023, 4, 1)
    end_date: date | None = None
    threads: int = 2
    include_intraday_tail: bool = True

    def __post_init__(self) -> None:
        if self.min_circulating_cap_cny <= 0 or self.min_circulating_cap_cny >= self.max_circulating_cap_cny:
            raise ValueError("invalid circulating cap range")
        if not (0.0 < self.mf_top_quantile < 1.0):
            raise ValueError("mf_top_quantile must be in (0, 1)")


def assign_split(day: date) -> str:
    if day <= SPLIT_TRAIN_END:
        return "TRAIN"
    if day <= SPLIT_VALID_END:
        return "VALID"
    if day <= SPLIT_TEST_END:
        return "TEST"
    return "OBS"


def _glob_sql(warehouse: Path, table: str, *, partitioned: bool = True) -> str:
    pattern = "year=*/part.parquet" if partitioned else "part.parquet"
    paths = sorted((warehouse / table).glob(pattern))
    if not paths:
        raise FileNotFoundError(f"required warehouse table missing: {warehouse / table / pattern}")
    escaped = str(warehouse / table / pattern).replace("'", "''")
    return f"read_parquet('{escaped}', union_by_name=true)"


def audit_warehouse_coverage(
    warehouse: Path,
    *,
    start_date: date = date(2023, 4, 1),
    end_date: date | None = None,
) -> pl.DataFrame:
    """Inspect 2023-2026 coverage across required daily tables and minute partitions."""
    wh = Path(warehouse)
    rows: list[dict[str, Any]] = []
    for table in (
        "trading_calendar",
        "bar_daily",
        "price_limit_daily",
        "daily_flags",
        "security_status_daily",
        "valuation_daily",
        "moneyflow_daily",
        "limit_list_daily",
        "industry_membership",
    ):
        partitioned = table != "industry_membership"
        pattern = "year=*/part.parquet" if partitioned else "part.parquet"
        files = sorted((wh / table).glob(pattern))
        if not files:
            rows.append({
                "table": table, "files": 0, "rows": 0,
                "min_dt": None, "max_dt": None, "distinct_days": 0,
            })
            continue
        lf = pl.scan_parquet(files)
        cols = set(lf.collect_schema().names())
        if "dt" in cols:
            if start_date is not None:
                lf = lf.filter(pl.col("dt") >= start_date)
            if end_date is not None:
                lf = lf.filter(pl.col("dt") <= end_date)
            agg = lf.select(
                pl.len().alias("rows"),
                pl.col("dt").min().alias("min_dt"),
                pl.col("dt").max().alias("max_dt"),
                pl.col("dt").n_unique().alias("distinct_days"),
            ).collect().to_dicts()[0]
            rows.append({"table": table, "files": len(files), **agg})
        else:
            cnt = lf.select(pl.len().alias("rows")).collect().item()
            rows.append({
                "table": table, "files": len(files), "rows": int(cnt),
                "min_dt": None, "max_dt": None, "distinct_days": 0,
            })
    m_files = minute_bar_files(wh)
    in_range_days: list[date] = []
    for p in m_files:
        tag = p.parent.name.split("=", 1)[-1]
        if len(tag) == 8 and tag.isdigit():
            d_val = date(int(tag[:4]), int(tag[4:6]), int(tag[6:8]))
            if d_val >= start_date and (end_date is None or d_val <= end_date):
                in_range_days.append(d_val)
    rows.append({
        "table": "bar_minute_1m",
        "files": len(in_range_days),
        "rows": None,
        "min_dt": min(in_range_days) if in_range_days else None,
        "max_dt": max(in_range_days) if in_range_days else None,
        "distinct_days": len(set(in_range_days)),
    })
    return pl.DataFrame(rows)


def build_funnel_candidates(
    warehouse: Path,
    config: FunnelConfig = FunnelConfig(),
) -> pl.DataFrame:
    """Build strictly PIT Stage A universe & 3 financial hard-funnel flags.

    Returns the full eligible Shanghai/Shenzhen Mainboard (10%) + ChiNext/GEM (20%) non-limit-up
    mother universe with ``funnel_*`` boolean flags and ``in_funnel`` union column so callers can
    compute same-day same-universe lift on TRAIN/VALID without survivor bias.
    """
    wh = Path(warehouse)
    cal_sql = _glob_sql(wh, "trading_calendar")
    bar_sql = _glob_sql(wh, "bar_daily")
    lim_sql = _glob_sql(wh, "price_limit_daily")
    flg_sql = _glob_sql(wh, "daily_flags")
    sts_sql = _glob_sql(wh, "security_status_daily")
    val_sql = _glob_sql(wh, "valuation_daily")
    mf_sql = _glob_sql(wh, "moneyflow_daily")
    ll_sql = _glob_sql(wh, "limit_list_daily")
    ind_sql = _glob_sql(wh, "industry_membership", partitioned=False)

    # Check canonical market/exchange column on trading_calendar (schema uses `market`)
    cal_cols = set(pl.scan_parquet(sorted((wh / "trading_calendar").glob("year=*/part.parquet"))).collect_schema().names())
    if "market" in cal_cols:
        cal_where = "is_open IS TRUE AND market = 'SSE'"
    elif "exchange" in cal_cols:
        cal_where = "is_open IS TRUE AND exchange = 'SSE'"
    else:
        cal_where = "is_open IS TRUE"

    # Optional adjustment_factor_daily for split-adjusted ret_5d / distance_high_20d (B-R2-1: canonical column is price_factor)
    adj_files = sorted((wh / "adjustment_factor_daily").glob("year=*/part.parquet"))
    if adj_files:
        adj_sql = _glob_sql(wh, "adjustment_factor_daily")
        adj_join = f"LEFT JOIN {adj_sql} af ON af.dt = b.dt AND af.symbol = b.symbol"
        # When adjustment table exists, missing price_factor yields NULL (never mix unadjusted & adjusted prices).
        adj_close_expr = "CASE WHEN af.price_factor IS NOT NULL AND isfinite(af.price_factor) AND af.price_factor > 0 THEN b.close * af.price_factor ELSE NULL END"
        adj_high_expr = "CASE WHEN af.price_factor IS NOT NULL AND isfinite(af.price_factor) AND af.price_factor > 0 THEN b.high * af.price_factor ELSE NULL END"
    else:
        adj_join = ""
        adj_close_expr = "b.close"
        adj_high_expr = "b.high"

    end_filter = f"AND b.dt <= DATE '{config.end_date.isoformat()}'" if config.end_date else ""

    # Strictly PIT SQL:
    # - Mainboard 10% (60xxxx.SH / 00xxxx.SZ) + ChiNext/GEM 20% (30xxxx.SZ) exact cents limit_up/down band
    # - Status guard: IS FALSE (never coalesce null -> false)
    # - Continuous trading-day windows: require exact 5-session / 20-session continuity (no halt/IPO gaps)
    # - 3d/5d moneyflow ratio: require full non-null window, exclude NULL/NaN from PERCENT_RANK
    sql = f"""
    WITH cal AS (
        SELECT
            dt,
            ROW_NUMBER() OVER (ORDER BY dt) AS session_idx,
            LEAD(dt) OVER (ORDER BY dt) AS target_session
        FROM (SELECT DISTINCT dt FROM {cal_sql} WHERE {cal_where})
    ),
    bars_raw AS (
        SELECT
            b.dt,
            c.session_idx,
            c.target_session,
            b.symbol,
            b.open, b.high, b.low, b.close, b.pre_close, b.amount,
            ({adj_close_expr}) AS adj_close,
            ({adj_high_expr}) AS adj_high,
            pl.limit_up, pl.limit_down,
            df.is_limit_up, df.is_st, df.touched_limit_up,
            st.is_suspended, st.is_delisting,
            v.circulating_market_cap, v.turnover_ratio
        FROM {bar_sql} b
        JOIN cal c ON c.dt = b.dt
        {adj_join}
        LEFT JOIN {lim_sql} pl ON pl.dt = b.dt AND pl.symbol = b.symbol
        LEFT JOIN {flg_sql} df ON df.dt = b.dt AND df.symbol = b.symbol
        LEFT JOIN {sts_sql} st ON st.dt = b.dt AND st.symbol = b.symbol
        LEFT JOIN {val_sql} v ON v.dt = b.dt AND v.symbol = b.symbol
        WHERE c.target_session IS NOT NULL
          {end_filter}
    ),
    bars AS (
        SELECT
            *,
            (close / NULLIF(pre_close, 0) - 1.0) AS ret_1d,
            CASE
                WHEN COUNT(amount) OVER (
                    PARTITION BY symbol ORDER BY session_idx
                    ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING
                ) = 5
                 AND (session_idx - LAG(session_idx, 5) OVER (PARTITION BY symbol ORDER BY session_idx)) = 5
                THEN AVG(amount) OVER (
                    PARTITION BY symbol ORDER BY session_idx
                    ROWS BETWEEN 5 PRECEDING AND 1 PRECEDING
                )
                ELSE NULL
            END AS avg_amount_5d_prev,
            CASE
                WHEN COUNT(adj_high) OVER (
                    PARTITION BY symbol ORDER BY session_idx
                    ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
                ) >= 5
                THEN MAX(adj_high) OVER (
                    PARTITION BY symbol ORDER BY session_idx
                    ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
                )
                ELSE NULL
            END AS adj_high_20d_prev,
            CASE
                WHEN (session_idx - LAG(session_idx, 5) OVER (PARTITION BY symbol ORDER BY session_idx)) = 5
                THEN (adj_close / NULLIF(LAG(adj_close, 5) OVER (
                    PARTITION BY symbol ORDER BY session_idx
                ), 0) - 1.0)
                ELSE NULL
            END AS ret_5d,
            SUM(CASE WHEN touched_limit_up IS TRUE THEN 1 ELSE 0 END) OVER (
                PARTITION BY symbol ORDER BY session_idx
                ROWS BETWEEN 20 PRECEDING AND 1 PRECEDING
            ) AS touch_count_20d
        FROM bars_raw
    ),
    mf AS (
        SELECT
            m.dt,
            m.symbol,
            m.net_mf_amount,
            (COALESCE(m.buy_lg_amount, 0) + COALESCE(m.buy_elg_amount, 0)
             - COALESCE(m.sell_lg_amount, 0) - COALESCE(m.sell_elg_amount, 0)) AS main_net_amount,
            (COALESCE(m.buy_sm_amount, 0) - COALESCE(m.sell_sm_amount, 0)) AS retail_net_amount
        FROM {mf_sql} m
    ),
    mf_roll AS (
        SELECT
            b.dt,
            b.symbol,
            CASE
                WHEN COUNT(mf.net_mf_amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
                ) = 3
                 AND COUNT(b.amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
                ) = 3
                 AND (b.session_idx - LAG(b.session_idx, 2) OVER (PARTITION BY b.symbol ORDER BY b.session_idx)) = 2
                THEN SUM(mf.net_mf_amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
                ) / NULLIF(SUM(b.amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 2 PRECEDING AND CURRENT ROW
                ), 0)
                ELSE NULL
            END AS net_mf_3d_ratio,
            CASE
                WHEN COUNT(mf.net_mf_amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
                ) = 5
                 AND COUNT(b.amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
                ) = 5
                 AND (b.session_idx - LAG(b.session_idx, 4) OVER (PARTITION BY b.symbol ORDER BY b.session_idx)) = 4
                THEN SUM(mf.net_mf_amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
                ) / NULLIF(SUM(b.amount) OVER (
                    PARTITION BY b.symbol ORDER BY b.session_idx
                    ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
                ), 0)
                ELSE NULL
            END AS net_mf_5d_ratio,
            CASE
                WHEN mf.net_mf_amount IS NOT NULL
                THEN (mf.main_net_amount - mf.retail_net_amount) / NULLIF(b.amount, 0)
                ELSE NULL
            END AS retail_vs_main_divergence
        FROM bars b
        LEFT JOIN mf ON mf.dt = b.dt AND mf.symbol = b.symbol
    ),
    ind_pit AS (
        SELECT
            b.dt,
            b.symbol,
            i.l2_code,
            i.l2_name
        FROM bars b
        LEFT JOIN {ind_sql} i
          ON i.symbol = b.symbol
         AND i.in_date <= b.dt
         AND (i.out_date IS NULL OR b.dt <= i.out_date)
        QUALIFY ROW_NUMBER() OVER (PARTITION BY b.dt, b.symbol ORDER BY i.in_date DESC NULLS LAST) = 1
    ),
    l2_heat AS (
        SELECT
            ll.dt,
            ip.l2_code,
            COUNT(*) FILTER (WHERE ll.limit_type = 'U') AS l2_limit_up_count,
            MAX(ll.limit_times) FILTER (WHERE ll.limit_type = 'U') AS l2_max_limit_times
        FROM {ll_sql} ll
        JOIN ind_pit ip ON ip.dt = ll.dt AND ip.symbol = ll.symbol
        WHERE ip.l2_code IS NOT NULL
        GROUP BY ll.dt, ip.l2_code
    ),
    next_labels AS (
        SELECT dt, symbol, is_first_board, is_st AS next_is_st, touched_limit_up AS next_touched_limit_up
        FROM {flg_sql}
    ),
    mother AS (
        SELECT
            b.dt AS prediction_date,
            b.target_session,
            b.symbol,
            CASE
                WHEN b.symbol LIKE '30%.SZ' THEN 'gem_20pct'
                ELSE 'main_10pct'
            END AS board_tier,
            b.close,
            b.pre_close,
            b.amount,
            b.avg_amount_5d_prev,
            b.amount / NULLIF(b.avg_amount_5d_prev, 0) AS amount_ratio_5d,
            b.ret_1d,
            b.ret_5d,
            (b.adj_close / NULLIF(b.adj_high_20d_prev, 0) - 1.0) AS distance_high_20d,
            b.touch_count_20d,
            b.circulating_market_cap,
            b.turnover_ratio,
            mr.net_mf_3d_ratio,
            mr.net_mf_5d_ratio,
            mr.retail_vs_main_divergence,
            ip.l2_code,
            ip.l2_name,
            COALESCE(lh.l2_limit_up_count, 0) AS l2_limit_up_count,
            COALESCE(lh.l2_max_limit_times, 0) AS l2_max_limit_times,
            CASE
                WHEN nl.is_first_board IS NULL OR nl.next_is_st IS NULL THEN NULL
                WHEN nl.next_is_st IS FALSE THEN nl.is_first_board
                ELSE FALSE
            END AS actual_first_board,
            nl.next_touched_limit_up AS actual_next_touch
        FROM bars b
        LEFT JOIN mf_roll mr ON mr.dt = b.dt AND mr.symbol = b.symbol
        LEFT JOIN ind_pit ip ON ip.dt = b.dt AND ip.symbol = b.symbol
        LEFT JOIN l2_heat lh ON lh.dt = b.dt AND lh.l2_code = ip.l2_code
        LEFT JOIN next_labels nl ON nl.dt = b.target_session AND nl.symbol = b.symbol
        WHERE b.dt >= DATE '{config.start_date.isoformat()}'
          -- Strict Mainboard 10% (60%.SH / 00%.SZ) + ChiNext/GEM 20% (30%.SZ), excluding STAR/BSE/IPO-unlimited
          AND b.limit_up IS NOT NULL AND b.limit_down IS NOT NULL AND b.pre_close IS NOT NULL
          AND b.pre_close > 0 AND b.limit_up > 0 AND b.limit_down > 0
          AND (
              (
                  (b.symbol LIKE '60%.SH' OR b.symbol LIKE '00%.SZ')
                  AND ABS(b.limit_up - ROUND(CAST(b.pre_close AS DECIMAL(18, 4)) * 1.10, 2)) <= 0.015
                  AND ABS(b.limit_down - ROUND(CAST(b.pre_close AS DECIMAL(18, 4)) * 0.90, 2)) <= 0.015
              )
              OR (
                  b.symbol LIKE '30%.SZ'
                  AND ABS(b.limit_up - ROUND(CAST(b.pre_close AS DECIMAL(18, 4)) * 1.20, 2)) <= 0.015
                  AND ABS(b.limit_down - ROUND(CAST(b.pre_close AS DECIMAL(18, 4)) * 0.80, 2)) <= 0.015
              )
          )
          -- Strict IS FALSE guards (never coerce NULL to False)
          AND b.is_limit_up IS FALSE
          AND b.is_st IS FALSE
          AND b.is_suspended IS FALSE
          AND b.is_delisting IS FALSE
          -- Base liquidity & market-cap guardrails
          AND b.circulating_market_cap IS NOT NULL
          AND b.circulating_market_cap BETWEEN {config.min_circulating_cap_cny} AND {config.max_circulating_cap_cny}
          AND b.avg_amount_5d_prev IS NOT NULL
          AND b.avg_amount_5d_prev >= {config.min_avg_amount_5d_cny}
    )
    SELECT
        *,
        CASE
            WHEN net_mf_3d_ratio IS NOT NULL AND isfinite(net_mf_3d_ratio)
            THEN PERCENT_RANK() OVER (
                PARTITION BY prediction_date, (net_mf_3d_ratio IS NOT NULL AND isfinite(net_mf_3d_ratio))
                ORDER BY net_mf_3d_ratio
            )
            ELSE NULL
        END AS mf_3d_pct_rank,
        CASE
            WHEN net_mf_5d_ratio IS NOT NULL AND isfinite(net_mf_5d_ratio)
            THEN PERCENT_RANK() OVER (
                PARTITION BY prediction_date, (net_mf_5d_ratio IS NOT NULL AND isfinite(net_mf_5d_ratio))
                ORDER BY net_mf_5d_ratio
            )
            ELSE NULL
        END AS mf_5d_pct_rank
    FROM mother
    ORDER BY prediction_date ASC, symbol ASC
    """

    with connect_warehouse_query() as con:
        con.execute(f"SET threads = {max(config.threads, 1)}")
        df = con.execute(sql).pl()

    if df.is_empty():
        return df.with_columns(
            pl.lit("").alias("split"),
            pl.lit(None, dtype=pl.Float64).alias("tail_30m_amount_ratio"),
            pl.lit(None, dtype=pl.Float64).alias("tail_30m_return"),
            pl.lit(False).alias("funnel_sector_sympathy"),
            pl.lit(False).alias("funnel_main_force_accumulation"),
            pl.lit(False).alias("funnel_limit_gene_rebound"),
            pl.lit(False).alias("in_funnel"),
            pl.lit(0, dtype=pl.Int64).alias("funnel_score"),
        )

    # Optional intraday tail 14:31..15:00 microstructure (strictly ts >= 14:31, excludes 14:29-14:30 bar)
    tail_df: pl.DataFrame | None = None
    if config.include_intraday_tail:
        m_files = minute_bar_files(wh)
        pred_days = set(df["prediction_date"].unique().to_list())
        matched_paths = [
            p for p in m_files
            if date(int(p.parent.name.split("=")[1][:4]), int(p.parent.name.split("=")[1][4:6]), int(p.parent.name.split("=")[1][6:8])) in pred_days
        ]
        if matched_paths:
            path_list = ", ".join("'" + str(p).replace("'", "''") + "'" for p in matched_paths)
            tail_sql = f"""
            WITH m AS (
                SELECT
                    CAST(ts AS DATE) AS prediction_date,
                    symbol,
                    ts,
                    open,
                    close,
                    amount
                FROM read_parquet([{path_list}], union_by_name=true)
                WHERE CAST(ts AS TIME) >= TIME '14:31:00'
                  AND CAST(ts AS TIME) <= TIME '15:00:00'
            ),
            agg AS (
                SELECT
                    prediction_date,
                    symbol,
                    SUM(COALESCE(amount, 0)) AS tail_amount,
                    ARG_MIN(open, ts) AS tail_open,
                    ARG_MAX(close, ts) AS tail_close
                FROM m
                GROUP BY prediction_date, symbol
            )
            SELECT
                prediction_date,
                symbol,
                tail_amount,
                (tail_close / NULLIF(tail_open, 0) - 1.0) AS tail_30m_return
            FROM agg
            """
            with connect_warehouse_query() as con:
                con.execute(f"SET threads = {max(config.threads, 1)}")
                tail_df = con.execute(tail_sql).pl()

    if tail_df is not None and not tail_df.is_empty():
        df = df.join(tail_df, on=["prediction_date", "symbol"], how="left")
        df = df.with_columns(
            (pl.col("tail_amount") / pl.col("amount").replace(0, None)).alias("tail_30m_amount_ratio")
        ).drop("tail_amount")
    else:
        df = df.with_columns(
            pl.lit(None, dtype=pl.Float64).alias("tail_30m_amount_ratio"),
            pl.lit(None, dtype=pl.Float64).alias("tail_30m_return"),
        )

    def _finite_ge(col: str, threshold: float) -> pl.Expr:
        return pl.col(col).is_not_null() & pl.col(col).is_finite() & (pl.col(col) >= threshold)

    def _finite_gt(col: str, threshold: float) -> pl.Expr:
        return pl.col(col).is_not_null() & pl.col(col).is_finite() & (pl.col(col) > threshold)

    def _finite_le(col: str, threshold: float) -> pl.Expr:
        return pl.col(col).is_not_null() & pl.col(col).is_finite() & (pl.col(col) <= threshold)

    sympathy_cap_expr = (
        pl.when(pl.col("board_tier") == "gem_20pct")
        .then(pl.lit(config.max_ret_5d_sympathy_gem))
        .otherwise(pl.lit(config.max_ret_5d_sympathy_main))
    )
    f1 = (
        (pl.col("l2_limit_up_count") >= config.min_l2_limit_up_count)
        & (pl.col("l2_max_limit_times") >= config.min_l2_max_limit_times)
        & _finite_gt("ret_1d", 0.0)
        & pl.col("ret_5d").is_not_null()
        & pl.col("ret_5d").is_finite()
        & (pl.col("ret_5d") <= sympathy_cap_expr)
    ).fill_null(False)

    f2 = (
        (_finite_ge("mf_3d_pct_rank", config.mf_top_quantile) | _finite_ge("mf_5d_pct_rank", config.mf_top_quantile))
        & _finite_gt("retail_vs_main_divergence", 0.0)
        & _finite_ge("distance_high_20d", config.min_distance_high_20d)
        & _finite_ge("amount_ratio_5d", config.min_amount_ratio_5d)
    ).fill_null(False)

    f3 = (
        (pl.col("touch_count_20d") >= config.min_touch_count_20d)
        & _finite_ge("tail_30m_amount_ratio", config.min_tail_30m_amount_ratio)
        & _finite_ge("tail_30m_return", config.min_tail_30m_return)
    ).fill_null(False)

    # H4: assign split strictly by target_session (label realization date) so boundary days
    # never leak next-split labels into the previous split.
    splits = [assign_split(d) for d in df["target_session"].to_list()]
    return df.with_columns(
        pl.Series("split", splits, dtype=pl.String),
        f1.alias("funnel_sector_sympathy"),
        f2.alias("funnel_main_force_accumulation"),
        f3.alias("funnel_limit_gene_rebound"),
        (f1 | f2 | f3).alias("in_funnel"),
        (f1.cast(pl.Int64) + f2.cast(pl.Int64) + f3.cast(pl.Int64)).alias("funnel_score"),
    )


def compute_funnel_lift(
    universe: pl.DataFrame,
    *,
    allowed_splits: tuple[str, ...] = ("TRAIN", "VALID"),
    allow_oos_audit: bool = False,
) -> pl.DataFrame:
    """Compute same-universe first-board hit-rate lift for each funnel and union.

    Enforces B4 & H4: refuses TEST/OBS by default and verifies target_session dates stay
    strictly within TRAIN/VALID boundaries when ``allow_oos_audit=False``.
    """
    if not allow_oos_audit and any(s in {"TEST", "OBS"} for s in allowed_splits):
        raise ValueError("Stage A lift selection is prohibited on TEST/OBS; pass allow_oos_audit=True only for frozen reporting")

    sub = universe.filter(
        pl.col("split").is_in(list(allowed_splits))
        & pl.col("actual_first_board").is_not_null()
    )
    if not sub.is_empty():
        for row_s, row_t in zip(sub["split"].to_list(), sub["target_session"].to_list(), strict=True):
            if assign_split(row_t) != row_s:
                raise ValueError(f"split label {row_s!r} mismatches target_session {row_t}")
        if not allow_oos_audit:
            max_target = sub["target_session"].max()
            if isinstance(max_target, date) and max_target > SPLIT_VALID_END:
                raise ValueError(f"target_session {max_target} crosses VALID boundary {SPLIT_VALID_END}")
    if sub.is_empty():
        return pl.DataFrame(schema={
            "split": pl.String, "board_tier": pl.String, "funnel": pl.String,
            "sessions": pl.Int64, "candidates": pl.Int64, "avg_per_day": pl.Float64,
            "base_hit_rate": pl.Float64, "funnel_hit_rate": pl.Float64, "lift": pl.Float64,
        })

    rows: list[dict[str, Any]] = []
    tiers_to_eval = ("ALL", "main_10pct", "gem_20pct") if "board_tier" in sub.columns else ("ALL",)
    for sp in allowed_splits:
        sp_df = sub.filter(pl.col("split") == sp)
        if sp_df.is_empty():
            continue
        for tier in tiers_to_eval:
            tier_df = sp_df if tier == "ALL" else sp_df.filter(pl.col("board_tier") == tier)
            if tier_df.is_empty():
                continue
            sessions = int(tier_df["prediction_date"].n_unique())
            base_rate = float(tier_df["actual_first_board"].mean() or 0.0)
            for col_name in (*FUNNEL_COLUMNS, "in_funnel"):
                sel = tier_df.filter(pl.col(col_name))
                cnt = int(sel.height)
                hit_rate = float(sel["actual_first_board"].mean() or 0.0) if cnt > 0 else 0.0
                lift = (hit_rate / base_rate) if base_rate > 0 else 0.0
                rows.append({
                    "split": sp,
                    "board_tier": tier,
                    "funnel": col_name,
                    "sessions": sessions,
                    "candidates": cnt,
                    "avg_per_day": round(cnt / max(sessions, 1), 2),
                    "base_hit_rate": round(base_rate, 6),
                    "funnel_hit_rate": round(hit_rate, 6),
                    "lift": round(lift, 3),
                })
    return pl.DataFrame(rows)
