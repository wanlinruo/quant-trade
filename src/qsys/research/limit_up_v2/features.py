"""Leak-free PIT microstructure feature builder for limit-up v2 dual pools.

Pools:
* ``continuation``: stocks closed at limit-up on prediction day T (1->2, 2->3, 3+);
* ``first_board``: stocks NOT closed at limit-up on prediction day T (cold / rebound).

All features are strictly point-in-time as of prediction day T close.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

import polars as pl

from qsys.research import limit_up_ranking as ranking
from qsys.research.limit_up_v2.common import file_sha256


PoolKind = Literal["continuation", "first_board"]
VALID_POOLS: tuple[PoolKind, ...] = ("continuation", "first_board")

BASE_FEATURE_COLUMNS = ranking.FEATURE_COLUMNS

SEAL_QUALITY_FEATURES = (
    "limit_times",
    "open_times",
    "first_seal_minutes",
    "fd_to_amount",
    "fd_to_float_mv",
    "is_one_word_today",
    "seal_strength_rank",
)

MONEYFLOW_V2_FEATURES = (
    "net_mf_amount_ratio",
    "large_net_amount_ratio",
    "elg_net_amount_ratio",
    "net_mf_3d_ratio",
    "net_mf_5d_ratio",
    "retail_vs_main_divergence",
)

SECTOR_RESONANCE_FEATURES = (
    "l1_limit_up_count",
    "l2_limit_up_count",
    "l2_broken_board_rate",
    "l2_advance_ratio",
    "l2_max_limit_times",
    "height_gap_to_sector_leader",
    "l2_amount_market_ratio",
    "l2_prior_limitup_premium",
)

INTRADAY_MICRO_FEATURES = (
    "tail_30m_amount_ratio",
    "tail_30m_return",
    "close_to_vwap",
    "morning_amount_ratio",
)

V2_EXTRA_FEATURES = (
    SEAL_QUALITY_FEATURES
    + MONEYFLOW_V2_FEATURES
    + SECTOR_RESONANCE_FEATURES
    + INTRADAY_MICRO_FEATURES
)
# Exclude strictly monotonic calendar-date proxies from v2 GBDT training (#814):
# ``valid_stock_count`` grows monotonically with A-share IPOs, causing trees to
# memorise calendar dates and trap out-of-sample months in a terminal leaf bias.
# ``BASE_FEATURE_COLUMNS`` (56-dim legacy baseline) and ``dataset_sql`` retain
# the column so legacy ablations and previously frozen 81-dim artifacts stay intact.
NON_STATIONARY_EXCLUDED_FEATURES: tuple[str, ...] = ("valid_stock_count",)
FEATURE_COLUMNS: tuple[str, ...] = tuple(
    col for col in (BASE_FEATURE_COLUMNS + V2_EXTRA_FEATURES)
    if col not in NON_STATIONARY_EXCLUDED_FEATURES
)

TIER_COLUMN = "pool_tier"


@dataclass(frozen=True)
class V2DatasetConfig(ranking.ResearchConfig):
    """Configuration for materialising a v2 dual-pool PIT dataset."""

    pool: PoolKind = "continuation"
    random_seed: int = 260
    include_intraday_micro: bool = True

    def __post_init__(self) -> None:
        if self.pool not in VALID_POOLS:
            raise ValueError(f"unsupported pool: {self.pool!r}")


def parse_first_seal_minutes(raw: str | None) -> float | None:
    """Convert Tushare ``limit_list_d.first_time`` to trading minutes since 09:30.

    Observed warehouse formats (#669):
    * 5-digit ``HMMSS`` without leading zero for 09:xx (e.g. ``92500`` -> 0.0);
    * 6-digit ``HHMMSS`` for 10:00-15:00 (e.g. ``100000`` -> 30.0, ``130000`` -> 120.0);
    * sentinel ``"0"`` or blank -> ``None``.
    """
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) == 5 and text.isdigit():
        hh, mm, ss = int(text[0]), int(text[1:3]), int(text[3:5])
    elif len(text) == 6 and text.isdigit():
        hh, mm, ss = int(text[0:2]), int(text[2:4]), int(text[4:6])
    else:
        return None
    if not (0 <= hh <= 23 and 0 <= mm <= 59 and 0 <= ss <= 59):
        return None
    total = hh * 60 + mm + ss / 60.0
    if total <= 9 * 60 + 30:
        return 0.0
    if total <= 11 * 60 + 30:
        return total - (9 * 60 + 30)
    if total < 13 * 60:
        return 120.0
    return min(240.0, 120.0 + (total - 13 * 60))


def _first_seal_minutes_sql(column: str) -> str:
    """DuckDB SQL equivalent of :func:`parse_first_seal_minutes`."""
    cleaned = f"trim(CAST({column} AS VARCHAR))"
    hh = (
        f"CASE WHEN length({cleaned}) = 5 AND regexp_matches({cleaned}, '^[0-9]{{5}}$') "
        f"THEN CAST(substr({cleaned}, 1, 1) AS INTEGER) "
        f"WHEN length({cleaned}) = 6 AND regexp_matches({cleaned}, '^[0-9]{{6}}$') "
        f"THEN CAST(substr({cleaned}, 1, 2) AS INTEGER) END"
    )
    mm = (
        f"CASE WHEN length({cleaned}) = 5 AND regexp_matches({cleaned}, '^[0-9]{{5}}$') "
        f"THEN CAST(substr({cleaned}, 2, 2) AS INTEGER) "
        f"WHEN length({cleaned}) = 6 AND regexp_matches({cleaned}, '^[0-9]{{6}}$') "
        f"THEN CAST(substr({cleaned}, 3, 2) AS INTEGER) END"
    )
    ss = (
        f"CASE WHEN length({cleaned}) = 5 AND regexp_matches({cleaned}, '^[0-9]{{5}}$') "
        f"THEN CAST(substr({cleaned}, 4, 2) AS INTEGER) "
        f"WHEN length({cleaned}) = 6 AND regexp_matches({cleaned}, '^[0-9]{{6}}$') "
        f"THEN CAST(substr({cleaned}, 5, 2) AS INTEGER) END"
    )
    total = f"(({hh}) * 60.0 + ({mm}) + ({ss}) / 60.0)"
    return (
        f"CASE "
        f"WHEN ({hh}) IS NULL OR ({mm}) > 59 OR ({ss}) > 59 OR ({hh}) > 23 THEN NULL "
        f"WHEN {total} <= 570.0 THEN 0.0 "
        f"WHEN {total} <= 690.0 THEN {total} - 570.0 "
        f"WHEN {total} < 780.0 THEN 120.0 "
        f"ELSE least(240.0, 120.0 + ({total} - 780.0)) END"
    )


def _optional_parquet(
    root: Path, dataset: str, *, pattern: str = "year=*/part.parquet",
) -> str | None:
    folder = root / dataset
    if not folder.exists() or not list(folder.glob(pattern)):
        return None
    escaped = str(folder / pattern).replace("'", "''")
    return f"read_parquet('{escaped}', union_by_name=true)"


def _required_parquet(
    root: Path, dataset: str, *, pattern: str = "year=*/part.parquet",
) -> str:
    expr = _optional_parquet(root, dataset, pattern=pattern)
    if expr is None:
        raise FileNotFoundError(
            f"required limit_up_v2 dataset is missing: {root / dataset / pattern}"
        )
    return expr


def minute_bar_files(warehouse: Path) -> list[Path]:
    """Return canonical ``bar_minute_1m`` partition files (``year=*/date=*/part.parquet``)."""
    folder = Path(warehouse) / "bar_minute_1m"
    if not folder.exists():
        return []
    return sorted(folder.glob("year=*/date=*/part.parquet"))


def _minute_files_in_range(warehouse: Path, start: date, end: date) -> list[Path]:
    """Filter two-level ``bar_minute_1m`` partitions (``date=YYYYMMDD``) by date range."""
    selected: list[Path] = []
    for path in minute_bar_files(warehouse):
        date_dir = path.parent.name
        if date_dir.startswith("date="):
            raw_day = date_dir[5:]
            day: date | None = None
            if len(raw_day) == 8 and raw_day.isdigit():
                try:
                    day = date(int(raw_day[:4]), int(raw_day[4:6]), int(raw_day[6:8]))
                except ValueError:
                    day = None
            else:
                try:
                    day = date.fromisoformat(raw_day)
                except ValueError:
                    day = None
            if day is None or start <= day <= end:
                selected.append(path)
        else:
            selected.append(path)
    return selected


def dataset_sql(
    warehouse: Path,
    config: V2DatasetConfig,
    *,
    target_session_override: date | None = None,
) -> str:
    """Build the PIT DuckDB SQL for either the continuation or first_board pool."""
    base_sql = ranking.dataset_sql(
        warehouse, config, target_session_override=target_session_override,
    )
    if config.pool == "first_board":
        old_label = "coalesce(nf.is_limit_up, false) AS actual_close"
        new_label = "coalesce(nf.is_first_board, false) AS actual_close"
        if base_sql.count(old_label) != 1:
            raise RuntimeError("shared ranking label SQL contract changed")
        base_sql = base_sql.replace(old_label, new_label)

    daily = _required_parquet(warehouse, "tushare_daily")
    flags = _required_parquet(warehouse, "daily_flags")
    regime = _required_parquet(warehouse, "market_regime")
    limit_list = _optional_parquet(warehouse, "limit_list_daily")
    moneyflow = _optional_parquet(warehouse, "moneyflow_daily")
    membership = _optional_parquet(warehouse, "industry_membership", pattern="part.parquet")

    # P0-1 & P1-11: bar_minute_1m uses two-level partitioning year=*/date=*/part.parquet;
    # prune to [feature_start, feature_end] at file-list level to avoid OOM.
    minutes_expr: str | None = None
    if config.include_intraday_micro:
        in_range = _minute_files_in_range(warehouse, config.feature_start, config.feature_end)
        if in_range:
            escaped_list = ", ".join(
                "'" + str(p).replace("'", "''") + "'" for p in in_range
            )
            minutes_expr = f"read_parquet([{escaped_list}], union_by_name=true)"

    start = config.history_start.isoformat()
    end = (config.feature_end + timedelta(days=10)).isoformat()
    pool_filter = (
        "tf.is_limit_up = true"
        if config.pool == "continuation"
        else "tf.is_limit_up = false"
    )

    # P1-2: authoritative consecutive trading session index for lag continuity checks.
    session_cte = f"""
v2_sessions AS (
    SELECT dt,
           row_number() OVER (ORDER BY dt) AS session_idx,
           lag(dt) OVER (ORDER BY dt) AS prev_session_dt
    FROM {regime}
    WHERE dt BETWEEN DATE '{start}' AND DATE '{end}'
)"""

    if limit_list is not None:
        # P1-3: seal_strength_rank & fd_to_amount strictly scoped to sealed limit-up stocks (limit_type = 'U').
        ll_cte = f"""
ll_dedup AS (
    SELECT symbol, dt, limit_type,
           coalesce(limit_times, 0)::DOUBLE AS limit_times,
           coalesce(open_times, 0)::DOUBLE AS open_times,
           {_first_seal_minutes_sql('first_time')} AS first_seal_minutes,
           fd_amount::DOUBLE AS fd_amount,
           float_mv::DOUBLE AS float_mv,
           row_number() OVER (
               PARTITION BY symbol, dt
               ORDER BY CASE limit_type WHEN 'U' THEN 0 WHEN 'Z' THEN 1 ELSE 2 END
           ) AS rn
    FROM {limit_list}
    WHERE dt BETWEEN DATE '{start}' AND DATE '{end}'
),
ll AS (
    SELECT d.symbol, d.dt,
           CASE WHEN ll.limit_type = 'U' THEN ll.limit_times ELSE 0.0 END AS limit_times,
           coalesce(ll.open_times, 0.0) AS open_times,
           ll.first_seal_minutes,
           CASE WHEN ll.limit_type = 'U' AND coalesce(tf.is_limit_up, false)
                THEN ll.fd_amount / nullif(d.amount, 0)
                ELSE NULL END AS fd_to_amount,
           CASE WHEN ll.limit_type = 'U' AND coalesce(tf.is_limit_up, false)
                THEN ll.fd_amount / nullif(coalesce(ll.float_mv, d.circulating_market_cap), 0)
                ELSE NULL END AS fd_to_float_mv,
           CASE
             WHEN coalesce(tf.is_limit_up, false)
               AND d.low >= tf.limit_up - 0.005
               AND d.high <= tf.limit_up + 0.005
             THEN 1.0 ELSE 0.0
           END AS is_one_word_today,
           (ll.limit_type = 'U' AND coalesce(tf.is_limit_up, false) AND ll.fd_amount IS NOT NULL) AS is_sealed_ranked
    FROM {daily} d
    LEFT JOIN ll_dedup ll ON ll.symbol = d.symbol AND ll.dt = d.dt AND ll.rn = 1
    LEFT JOIN {flags} tf ON tf.symbol = d.symbol AND tf.dt = d.dt
    WHERE d.dt BETWEEN DATE '{start}' AND DATE '{end}'
),
ll_ranked AS (
    SELECT *,
           CASE WHEN is_sealed_ranked THEN
             percent_rank() OVER (
               PARTITION BY dt, is_sealed_ranked
               ORDER BY fd_to_amount
             )
           ELSE NULL END AS seal_strength_rank
    FROM ll
)"""
        ll_select = """
        coalesce(llr.limit_times, 0.0) AS limit_times,
        coalesce(llr.open_times, 0.0) AS open_times,
        llr.first_seal_minutes,
        llr.fd_to_amount,
        llr.fd_to_float_mv,
        coalesce(llr.is_one_word_today, 0.0) AS is_one_word_today,
        llr.seal_strength_rank"""
        ll_join = "LEFT JOIN ll_ranked llr ON llr.symbol = base.symbol AND llr.dt = base.prediction_date"
    else:
        ll_cte = """
ll_ranked AS (
    SELECT CAST(NULL AS VARCHAR) AS symbol, CAST(NULL AS DATE) AS dt,
           0.0 AS limit_times WHERE FALSE
)"""
        ll_select = """
        0.0 AS limit_times,
        0.0 AS open_times,
        CAST(NULL AS DOUBLE) AS first_seal_minutes,
        CAST(NULL AS DOUBLE) AS fd_to_amount,
        CAST(NULL AS DOUBLE) AS fd_to_float_mv,
        0.0 AS is_one_word_today,
        CAST(NULL AS DOUBLE) AS seal_strength_rank"""
        ll_join = ""

    if moneyflow is not None:
        # P1-2: Range-based window over session_idx ensures suspended days never stretch 3d/5d windows.
        mf_cte = f"""
mf AS (
    SELECT m.symbol, m.dt,
           m.net_mf_amount::DOUBLE AS net_mf_amount,
           (m.buy_lg_amount + m.buy_elg_amount - m.sell_lg_amount - m.sell_elg_amount)::DOUBLE AS large_net_amount,
           (m.buy_elg_amount - m.sell_elg_amount)::DOUBLE AS elg_net_amount,
           (m.buy_sm_amount - m.sell_sm_amount)::DOUBLE AS sm_net_amount,
           sum(m.net_mf_amount::DOUBLE) OVER (
               PARTITION BY m.symbol ORDER BY vs.session_idx RANGE BETWEEN 2 PRECEDING AND CURRENT ROW
           ) AS net_mf_3d,
           sum(m.net_mf_amount::DOUBLE) OVER (
               PARTITION BY m.symbol ORDER BY vs.session_idx RANGE BETWEEN 4 PRECEDING AND CURRENT ROW
           ) AS net_mf_5d
    FROM {moneyflow} m
    JOIN v2_sessions vs ON vs.dt = m.dt
    WHERE m.dt BETWEEN DATE '{start}' AND DATE '{end}'
)"""
        mf_select = """
        mf.net_mf_amount / nullif(exp(base.log_amount), 0) AS net_mf_amount_ratio,
        mf.large_net_amount / nullif(exp(base.log_amount), 0) AS large_net_amount_ratio,
        mf.elg_net_amount / nullif(exp(base.log_amount), 0) AS elg_net_amount_ratio,
        mf.net_mf_3d / nullif(exp(base.log_amount), 0) AS net_mf_3d_ratio,
        mf.net_mf_5d / nullif(exp(base.log_amount), 0) AS net_mf_5d_ratio,
        (mf.large_net_amount - mf.sm_net_amount) / nullif(exp(base.log_amount), 0) AS retail_vs_main_divergence"""
        mf_join = "LEFT JOIN mf ON mf.symbol = base.symbol AND mf.dt = base.prediction_date"
    else:
        mf_cte = "mf AS (SELECT CAST(NULL AS VARCHAR) AS symbol, CAST(NULL AS DATE) AS dt WHERE FALSE)"
        mf_select = """
        CAST(NULL AS DOUBLE) AS net_mf_amount_ratio,
        CAST(NULL AS DOUBLE) AS large_net_amount_ratio,
        CAST(NULL AS DOUBLE) AS elg_net_amount_ratio,
        CAST(NULL AS DOUBLE) AS net_mf_3d_ratio,
        CAST(NULL AS DOUBLE) AS net_mf_5d_ratio,
        CAST(NULL AS DOUBLE) AS retail_vs_main_divergence"""
        mf_join = ""

    if membership is not None:
        # P1-2: verify prev_dt == vs.prev_session_dt so resumed suspended stocks do not pollute prior_limitup_premium.
        sector_cte = f"""
daily_with_prev_limit AS (
    SELECT d.dt, d.symbol, d.amount,
           (d.close > d.pre_close)::INTEGER AS advanced,
           d.close / nullif(d.pre_close, 0) - 1.0 AS day_ret,
           coalesce(f.is_limit_up, false)::INTEGER AS is_limit_up,
           coalesce(f.is_broken_board, false)::INTEGER AS is_broken_board,
           CASE
             WHEN lag(d.dt) OVER (PARTITION BY d.symbol ORDER BY d.dt) = vs.prev_session_dt
             THEN lag(coalesce(f.is_limit_up, false)) OVER (PARTITION BY d.symbol ORDER BY d.dt)
             ELSE false
           END AS prev_was_limit_up,
           coalesce(llr.limit_times, 0.0) AS limit_times
    FROM {daily} d
    JOIN v2_sessions vs ON vs.dt = d.dt
    JOIN {flags} f ON f.symbol = d.symbol AND f.dt = d.dt
    LEFT JOIN ll_ranked llr ON llr.symbol = d.symbol AND llr.dt = d.dt
    WHERE d.dt BETWEEN DATE '{start}' AND DATE '{end}'
),
ind_members AS (
    SELECT d.dt, d.symbol, m.l1_code, m.l2_code,
           d.amount, d.advanced, d.day_ret, d.is_limit_up,
           d.is_broken_board, d.prev_was_limit_up, d.limit_times
    FROM daily_with_prev_limit d
    JOIN {membership} m
      ON m.symbol = d.symbol
     AND m.in_date <= d.dt
     AND (m.out_date IS NULL OR m.out_date >= d.dt)
),
ind_l1 AS (
    SELECT dt, l1_code,
           sum(is_limit_up)::DOUBLE AS l1_limit_up_count
    FROM ind_members
    GROUP BY dt, l1_code
),
ind_l2 AS (
    SELECT dt, l2_code,
           sum(is_limit_up)::DOUBLE AS l2_limit_up_count,
           avg(is_broken_board::DOUBLE) AS l2_broken_board_rate,
           avg(advanced::DOUBLE) AS l2_advance_ratio,
           max(limit_times)::DOUBLE AS l2_max_limit_times,
           sum(amount)::DOUBLE AS l2_amount,
           avg(CASE WHEN prev_was_limit_up THEN day_ret ELSE NULL END) AS l2_prior_limitup_premium
    FROM ind_members
    GROUP BY dt, l2_code
),
active_membership AS (
    SELECT b.prediction_date, b.symbol,
           min(m.l1_code) AS l1_code,
           min(m.l2_code) AS l2_code,
           count(*) AS membership_count
    FROM base b
    JOIN {membership} m
      ON m.symbol = b.symbol
     AND m.in_date <= b.prediction_date
     AND (m.out_date IS NULL OR m.out_date >= b.prediction_date)
    GROUP BY b.prediction_date, b.symbol
)"""
        sector_select = """
        il1.l1_limit_up_count,
        il2.l2_limit_up_count,
        il2.l2_broken_board_rate,
        il2.l2_advance_ratio,
        il2.l2_max_limit_times,
        coalesce(llr.limit_times, 0.0) - il2.l2_max_limit_times AS height_gap_to_sector_leader,
        il2.l2_amount / nullif(base.market_total_money, 0) AS l2_amount_market_ratio,
        il2.l2_prior_limitup_premium"""
        sector_join = """
    LEFT JOIN active_membership am
      ON am.symbol = base.symbol
     AND am.prediction_date = base.prediction_date
     AND am.membership_count = 1
    LEFT JOIN ind_l1 il1
      ON il1.dt = base.prediction_date AND il1.l1_code = am.l1_code
    LEFT JOIN ind_l2 il2
      ON il2.dt = base.prediction_date AND il2.l2_code = am.l2_code"""
    else:
        sector_cte = "active_membership AS (SELECT CAST(NULL AS VARCHAR) AS symbol WHERE FALSE)"
        sector_select = """
        CAST(NULL AS DOUBLE) AS l1_limit_up_count,
        CAST(NULL AS DOUBLE) AS l2_limit_up_count,
        CAST(NULL AS DOUBLE) AS l2_broken_board_rate,
        CAST(NULL AS DOUBLE) AS l2_advance_ratio,
        CAST(NULL AS DOUBLE) AS l2_max_limit_times,
        CAST(NULL AS DOUBLE) AS height_gap_to_sector_leader,
        CAST(NULL AS DOUBLE) AS l2_amount_market_ratio,
        CAST(NULL AS DOUBLE) AS l2_prior_limitup_premium"""
        sector_join = ""

    if minutes_expr is not None:
        # P1-1: slice intraday session windows by market-fact timestamp ``ts`` (not ``visible_at``)
        # while enforcing post-close visibility (visible_at <= 15:30 on the same trading date).
        min_cte = f"""
intraday_raw AS (
    SELECT symbol,
           CAST(ts AS DATE) AS dt,
           CAST(ts AS TIME) AS tm,
           open::DOUBLE AS open,
           close::DOUBLE AS close,
           volume::DOUBLE AS volume,
           amount::DOUBLE AS amount
    FROM {minutes_expr}
    WHERE CAST(ts AS DATE) BETWEEN DATE '{config.feature_start.isoformat()}'
      AND DATE '{config.feature_end.isoformat()}'
      AND CAST(visible_at AS DATE) = CAST(ts AS DATE)
      AND CAST(visible_at AS TIME) <= TIME '15:30:00'
),
intraday_agg AS (
    SELECT symbol, dt,
           sum(amount) AS total_amt,
           sum(CASE WHEN tm >= TIME '14:30:00' THEN amount ELSE 0.0 END) AS tail_amt,
           sum(CASE WHEN tm <= TIME '10:30:00' THEN amount ELSE 0.0 END) AS morning_amt,
           arg_min(open, CASE WHEN tm >= TIME '14:30:00' THEN tm ELSE NULL END) AS tail_open,
           arg_max(close, tm) AS day_close,
           sum(amount) / nullif(sum(volume) * 100.0, 0) AS vwap
    FROM intraday_raw
    GROUP BY symbol, dt
)"""
        min_select = """
        ia.tail_amt / nullif(ia.total_amt, 0) AS tail_30m_amount_ratio,
        ia.day_close / nullif(ia.tail_open, 0) - 1.0 AS tail_30m_return,
        ia.day_close / nullif(ia.vwap, 0) - 1.0 AS close_to_vwap,
        ia.morning_amt / nullif(ia.total_amt, 0) AS morning_amount_ratio"""
        min_join = "LEFT JOIN intraday_agg ia ON ia.symbol = base.symbol AND ia.dt = base.prediction_date"
    else:
        min_cte = "intraday_agg AS (SELECT CAST(NULL AS VARCHAR) AS symbol WHERE FALSE)"
        min_select = """
        CAST(NULL AS DOUBLE) AS tail_30m_amount_ratio,
        CAST(NULL AS DOUBLE) AS tail_30m_return,
        CAST(NULL AS DOUBLE) AS close_to_vwap,
        CAST(NULL AS DOUBLE) AS morning_amount_ratio"""
        min_join = ""

    return f"""
WITH base AS ({base_sql}),
{session_cte},
{ll_cte},
{mf_cte},
{sector_cte},
{min_cte}
SELECT base.*,
       {ll_select},
       {mf_select},
       {sector_select},
       {min_select}
FROM base
JOIN {flags} tf ON tf.symbol = base.symbol AND tf.dt = base.prediction_date
{ll_join}
{mf_join}
{sector_join}
{min_join}
WHERE {pool_filter}
"""


def add_pool_tier(frame: pl.DataFrame, pool: PoolKind) -> pl.DataFrame:
    """Attach a human-readable structural tier column for stratified evaluation."""
    if pool == "continuation":
        if "limit_times" not in frame.columns:
            raise ValueError("continuation dataset misses limit_times")
        lt = pl.col("limit_times").fill_null(1.0)
        tier = (
            pl.when(lt <= 1.5)
            .then(pl.lit("1to2"))
            .when(lt <= 2.5)
            .then(pl.lit("2to3"))
            .otherwise(pl.lit("3plus"))
        )
    elif pool == "first_board":
        if "close_count_20d" not in frame.columns:
            raise ValueError("first_board dataset misses close_count_20d")
        tier = (
            pl.when(pl.col("close_count_20d").fill_null(0) == 0)
            .then(pl.lit("cold_20d"))
            .otherwise(pl.lit("rebound_20d"))
        )
    else:
        raise ValueError(f"unsupported pool: {pool!r}")
    return frame.with_columns(tier.alias(TIER_COLUMN))


def materialise_dataset(
    warehouse: Path,
    output: Path,
    config: V2DatasetConfig = V2DatasetConfig(),
) -> dict[str, Any]:
    """Materialise and fingerprint a v2 dual-pool research dataset under DuckDB query budget."""
    from qsys.data.query_budget import connect_warehouse_query

    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_suffix(output.suffix + ".tmp")
    temporary.unlink(missing_ok=True)
    con = connect_warehouse_query()
    try:
        con.execute(f"PRAGMA threads={max(config.threads, 1)}")
        escaped = str(temporary).replace("'", "''")
        sql = dataset_sql(warehouse, config)
        con.execute(
            f"COPY ({sql}) TO '{escaped}' "
            "(FORMAT PARQUET, COMPRESSION ZSTD, ROW_GROUP_SIZE 100000)"
        )
    finally:
        con.close()
    frame = add_pool_tier(pl.read_parquet(temporary), config.pool)
    frame.write_parquet(output, compression="zstd")
    temporary.unlink(missing_ok=True)
    return dataset_manifest(output, pool=config.pool)


def dataset_manifest(output: Path, *, pool: PoolKind) -> dict[str, Any]:
    """Validate invariants and return a compact dataset manifest."""
    frame = pl.read_parquet(output)
    required = {*ranking.IDENTITY_COLUMNS, *FEATURE_COLUMNS, TIER_COLUMN}
    if missing := required - set(frame.columns):
        raise ValueError(f"limit_up_v2 dataset misses columns: {sorted(missing)}")
    invalid = frame.filter(pl.col("actual_close") & ~pl.col("actual_touch")).height
    if invalid:
        raise ValueError(f"label invariant violated: {invalid} closes did not touch limit")
    duplicates = frame.select(
        pl.struct("prediction_date", "target_session", "symbol").is_duplicated().sum()
    ).item()
    if duplicates:
        raise ValueError(f"limit_up_v2 dataset contains {duplicates} duplicate identities")
    summary = (
        frame.group_by("split", TIER_COLUMN)
        .agg(
            pl.len().alias("rows"),
            pl.col("prediction_date").n_unique().alias("sessions"),
            pl.col("actual_touch").sum().alias("touches"),
            pl.col("actual_close").sum().alias("closes"),
        )
        .sort(["split", TIER_COLUMN])
    )
    missing_rates = {
        col: float(frame[col].null_count() / frame.height) if frame.height else 0.0
        for col in V2_EXTRA_FEATURES
    }
    return {
        "pool": pool,
        "path": str(output),
        "sha256": file_sha256(output),
        "rows": summary.to_dicts(),
        "feature_count": len(FEATURE_COLUMNS),
        "features": list(FEATURE_COLUMNS),
        "extra_feature_null_rates": missing_rates,
    }
