"""开盘啦主线题材成分股（`kpl_concept_cons`）有界分页增量归档。

Phase 1 数据底座（独立只读存储根，绝不写入生产主 `warehouse`）：
- 按 `limit=3000, offset=0, 3000, ...` 循环拉取，强制断言末页 `< page_limit`（零截断 fail-closed）；
- 按 `(dt, theme_code, symbol)` 去重，保留最大 `hot_num`；
- 原子写入（同目录临时文件 + fsync + os.replace），并拒绝已有 symlink 越界写入。
"""

from __future__ import annotations

import os
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import polars as pl
import structlog

from qsys.data.providers.tushare_client import TushareClient

log = structlog.get_logger(__name__)

KPL_CONCEPT_SCHEMA = {
    "dt": pl.Date,
    "theme_code": pl.Utf8,
    "theme_name": pl.Utf8,
    "symbol": pl.Utf8,
    "hot_num": pl.Int64,
}
KPL_CONCEPT_FIELDS = "trade_date,ts_code,name,con_code,hot_num"
DEFAULT_PAGE_LIMIT = 3000
DEFAULT_MAX_OFFSET = 60000


class KplConceptTruncationError(RuntimeError):
    """分页达到上限仍未收敛（末页行数 >= page_limit），拒绝写入残缺数据。"""


@dataclass(frozen=True, slots=True)
class KplDaySyncResult:
    dt: date
    pages: int
    rows: int
    path: Path


def _empty_frame() -> pl.DataFrame:
    return pl.DataFrame(schema=KPL_CONCEPT_SCHEMA)


def _reject_symlink_path(root: Path, target: Path) -> None:
    """路径安全校验：受管根、父目录与目标文件均不得为 symlink。"""
    if root.is_symlink():
        raise OSError(f"Refusing symlink out_root: {root}")
    parent = target.parent
    if parent.is_symlink():
        raise OSError(f"Refusing symlink partition dir: {parent}")
    if target.is_symlink():
        raise OSError(f"Refusing symlink target file: {target}")


def fetch_kpl_concept_cons_day(
    client: TushareClient,
    day: date,
    *,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    max_offset: int = DEFAULT_MAX_OFFSET,
    sleep_seconds: float = 0.0,
) -> tuple[pl.DataFrame, int]:
    """按有界分页拉取单个交易日的全量 `kpl_concept_cons`。

    返回 `(deduped_frame, pages_fetched)`。若达到 `max_offset` 仍返回满页，
    立即抛出 `KplConceptTruncationError`（fail-closed）。
    """
    if page_limit < 1:
        raise ValueError(f"page_limit must be >= 1: {page_limit}")
    if max_offset < 0:
        raise ValueError(f"max_offset must be >= 0: {max_offset}")

    dt_str = day.strftime("%Y%m%d")
    dedup: dict[tuple[str, str], tuple[str, int]] = {}
    offset = 0
    pages = 0

    while True:
        pages += 1
        rows = client.call(
            "kpl_concept_cons",
            {"trade_date": dt_str, "limit": page_limit, "offset": offset},
            fields=KPL_CONCEPT_FIELDS,
        )
        for row in rows:
            th_code = str(row.get("ts_code") or "").strip()
            sym = str(row.get("con_code") or "").strip()
            if not th_code or not sym:
                continue
            th_name = str(row.get("name") or "").strip()
            raw_hot = row.get("hot_num")
            try:
                hot_i = int(raw_hot) if raw_hot is not None and str(raw_hot).strip() != "" else 0
            except (TypeError, ValueError):
                hot_i = 0

            key = (th_code, sym)
            prev = dedup.get(key)
            if prev is None or hot_i > prev[1] or (hot_i == prev[1] and th_name < prev[0]):
                dedup[key] = (th_name, hot_i)

        if len(rows) < page_limit:
            break
        offset += page_limit
        if offset > max_offset:
            raise KplConceptTruncationError(
                f"kpl_concept_cons on {day.isoformat()} truncated: reached offset={offset} "
                f"with full page={len(rows)} >= limit={page_limit}"
            )
        if sleep_seconds > 0:
            time.sleep(sleep_seconds)

    if not dedup:
        return _empty_frame(), pages

    ordered_keys = sorted(dedup.keys())
    frame = pl.DataFrame(
        {
            "dt": [day] * len(ordered_keys),
            "theme_code": [k[0] for k in ordered_keys],
            "theme_name": [dedup[k][0] for k in ordered_keys],
            "symbol": [k[1] for k in ordered_keys],
            "hot_num": [dedup[k][1] for k in ordered_keys],
        },
        schema=KPL_CONCEPT_SCHEMA,
    )
    return frame, pages


def partition_path(out_root: Path, year: int) -> Path:
    return Path(out_root) / f"year={year}" / "part.parquet"


def write_kpl_concept_day(out_root: Path, day: date, frame: pl.DataFrame) -> Path:
    """将单日 `kpl_concept_cons` 原子合并写入年度分区 parquet。"""
    root = Path(out_root)
    target = partition_path(root, day.year)
    _reject_symlink_path(root, target)
    target.parent.mkdir(parents=True, exist_ok=True)

    incoming = frame.select(list(KPL_CONCEPT_SCHEMA.keys())).cast(KPL_CONCEPT_SCHEMA)
    if target.exists():
        existing = (
            pl.read_parquet(target)
            .select(list(KPL_CONCEPT_SCHEMA.keys()))
            .cast(KPL_CONCEPT_SCHEMA)
            .filter(pl.col("dt") != day)
        )
        merged = pl.concat([existing, incoming], how="vertical")
    else:
        merged = incoming

    merged = (
        merged.sort(["dt", "theme_code", "symbol", "hot_num"], descending=[False, False, False, True])
        .unique(subset=["dt", "theme_code", "symbol"], keep="first")
        .sort(["dt", "theme_code", "symbol"])
    )

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".kpl_cons_", suffix=".parquet.tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        os.close(tmp_fd)
        merged.write_parquet(tmp_path)
        with tmp_path.open("rb") as fh:
            os.fsync(fh.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    log.info("kpl_concepts.written", dt=day.isoformat(), rows=incoming.height, path=str(target))
    return target


def read_kpl_concept_day(kpl_root: Path, day: date) -> pl.DataFrame:
    """纯只读读取指定交易日的 `kpl_concept_cons`；分区不存在时返回空表。"""
    target = partition_path(Path(kpl_root), day.year)
    if not target.exists():
        return _empty_frame()
    return (
        pl.read_parquet(target)
        .select(list(KPL_CONCEPT_SCHEMA.keys()))
        .cast(KPL_CONCEPT_SCHEMA)
        .filter(pl.col("dt") == day)
    )


def sync_kpl_concepts_days(
    client: TushareClient,
    out_root: Path,
    days: Sequence[date],
    *,
    page_limit: int = DEFAULT_PAGE_LIMIT,
    max_offset: int = DEFAULT_MAX_OFFSET,
    sleep_seconds: float = 0.12,
    require_nonempty: bool = True,
) -> list[KplDaySyncResult]:
    """按交易日序列增量拉取并原子落盘 `kpl_concept_cons`。"""
    results: list[KplDaySyncResult] = []
    for idx, day in enumerate(days):
        frame, pages = fetch_kpl_concept_cons_day(
            client,
            day,
            page_limit=page_limit,
            max_offset=max_offset,
            sleep_seconds=sleep_seconds,
        )
        if require_nonempty and frame.height == 0:
            raise RuntimeError(f"kpl_concept_cons returned 0 rows on trading day {day.isoformat()}")
        path = write_kpl_concept_day(out_root, day, frame)
        results.append(KplDaySyncResult(dt=day, pages=pages, rows=frame.height, path=path))
        if sleep_seconds > 0 and idx < len(days) - 1:
            time.sleep(sleep_seconds)
    return results
