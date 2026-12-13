"""数据组页面的纯派生（#662，设计文档 §8.13；R4 起位于新后端查询层）。

- quality_runs：按 run_id 汇总近 30 次质检结构；某 run 没有表级记录时 tables 为 None，不当 0。
- warning_sources：最新一次 run 的未通过、非阻断记录按 known_issue 归类（设计者决定）。
- lineage_graph：数据源 → 各层数据集 → 消费者；节点状态由调用方合并。
- table_sample：只读最新分区最后一个行组的一批，不整表加载、不经 DuckDB，null 原样保留。
"""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import polars as pl
import pyarrow.parquet as pq

from qsys.data.catalog import DATASETS, DEPENDENCIES, SOURCES
from qsys.data.catalog.types import Dataset

RUN_LIMIT = 30
SAMPLE_LIMIT = 20
SAMPLES_PER_SOURCE = 5
BLOCKING = "blocking"
UPSTREAM_SELF_CONTRADICTION = "上游数据自相矛盾"
TABLE_STATUSES = ("red", "yellow", "green", "gray")


def _status_buckets(frame: pl.DataFrame | None) -> tuple[dict[str, dict[str, int]], dict[str, Any]]:
    buckets: dict[str, dict[str, int]] = {}
    latest_at: dict[str, Any] = {}
    if frame is None or frame.height == 0:
        return buckets, latest_at
    if "checked_at" in frame.columns:
        for run_id, at in frame.group_by("run_id").agg(pl.col("checked_at").max()).iter_rows():
            if run_id is not None and at is not None:
                latest_at[str(run_id)] = at
    for run_id, status, n in frame.group_by(["run_id", "status"]).len().iter_rows():
        if run_id is None:
            continue
        rid = str(run_id)
        bucket = buckets.setdefault(rid, dict.fromkeys(TABLE_STATUSES, 0))
        if status in bucket:
            bucket[status] = int(n)
    return buckets, latest_at


def quality_runs(metric_checks: pl.DataFrame, dataset_checks: pl.DataFrame,
                 relation_checks: pl.DataFrame | None = None,
                 limit: int = RUN_LIMIT) -> list[dict]:
    """按字段/表/关系三表 run_id 并集聚合最近质检记录；缺某层时为 None，不填 0（#852）。"""
    fields_by_run: dict[str, dict[str, int]] = {}
    checked_at: dict[str, Any] = {}
    if metric_checks.height:
        agg = (metric_checks.group_by("run_id")
               .agg(pl.col("checked_at").max().alias("checked_at"),
                    pl.len().alias("total"),
                    pl.col("passed").fill_null(False).sum().alias("passed"),
                    ((~pl.col("passed").fill_null(False)) & (pl.col("severity") == BLOCKING)).sum().alias("blocking"),
                    ((~pl.col("passed").fill_null(False)) & (pl.col("severity") != BLOCKING)).sum().alias("warning")))
        for r in agg.iter_rows(named=True):
            if r["run_id"] is None:
                continue
            rid = str(r["run_id"])
            fields_by_run[rid] = {
                "total": int(r["total"]), "passed": int(r["passed"]),
                "blocking": int(r["blocking"]), "warning": int(r["warning"]),
            }
            if r["checked_at"] is not None:
                checked_at[rid] = r["checked_at"]

    tables_by_run, table_at = _status_buckets(dataset_checks)
    rel_by_run, rel_at = _status_buckets(relation_checks)
    has_required_col = relation_checks is not None and "required" in relation_checks.columns
    req_frame = (relation_checks.filter(pl.col("required") == True)  # noqa: E712
                 if has_required_col and relation_checks.height
                 else None)
    rel_req_by_run, _ = _status_buckets(req_frame)
    # 仅当某 run 确实有关系级记录、且该 run 的 required 全部非空（无 NULL）时，才能认定必需关系完整：
    # - 无 NULL 且全为 False → 补全零字典（0 条必需关系，不误报缺证）；
    # - 存在 required=NULL：若已有必需 red 则保留（不降级 red），否则 fail-closed 置 None（绝不假绿，#852）。
    if has_required_col and relation_checks.height:
        runs_with_null_req = {
            str(r[0])
            for r in relation_checks.filter(pl.col("required").is_null()).select("run_id").unique().iter_rows()
            if r[0] is not None
        }
        for rid in rel_by_run:
            if rid in runs_with_null_req:
                existing = rel_req_by_run.get(rid)
                if not existing or existing.get("red", 0) == 0:
                    rel_req_by_run.pop(rid, None)
            else:
                rel_req_by_run.setdefault(rid, dict.fromkeys(TABLE_STATUSES, 0))

    for src in (table_at, rel_at):
        for rid, at in src.items():
            prev = checked_at.get(rid)
            if prev is None or at > prev:
                checked_at[rid] = at

    all_ids = set(fields_by_run) | set(tables_by_run) | set(rel_by_run)
    if not all_ids:
        return []

    def _sort_key(rid: str):
        at = checked_at.get(rid)
        return (at is not None, at.isoformat() if isinstance(at, datetime) else str(at or ""), rid)

    ordered = sorted(all_ids, key=_sort_key, reverse=True)[:limit]
    return [{
        "run_id": rid,
        "checked_at": checked_at.get(rid),
        "fields": fields_by_run.get(rid),
        "tables": tables_by_run.get(rid),
        "relations": rel_by_run.get(rid),
        "relations_required": rel_req_by_run.get(rid),
    } for rid in ordered]


def warning_sources(metric_checks: pl.DataFrame) -> list[dict]:
    groups = [
        {"key": "upstream", "issue": "#653", "count": 0, "samples": []},
        {"key": "registered", "issue": "#594", "count": 0, "samples": []},
        {"key": "unclassified", "issue": None, "count": 0, "samples": []},
    ]
    if metric_checks.height == 0:
        return groups
    latest = (metric_checks.group_by("run_id").agg(pl.col("checked_at").max())
              .sort("checked_at", descending=True)["run_id"][0])
    rows = metric_checks.filter(
        (pl.col("run_id") == latest) & ~pl.col("passed").fill_null(False)
        & (pl.col("severity") != BLOCKING)).sort(["metric_id", "check_id"])
    by_key = {g["key"]: g for g in groups}
    for r in rows.iter_rows(named=True):
        known = (r["known_issue"] or "").strip()
        key = "upstream" if known == UPSTREAM_SELF_CONTRADICTION else "registered" if known else "unclassified"
        g = by_key[key]
        g["count"] += 1
        if len(g["samples"]) < SAMPLES_PER_SOURCE:
            g["samples"].append({"metric_id": r["metric_id"], "check_id": r["check_id"],
                                 "detail": r["detail"], "known_issue": known or None})
    return groups


def lineage_graph() -> dict:
    nodes: dict[str, dict] = {}
    edges: set[tuple[str, str]] = set()

    def add(node_id: str, label: str, kind: str, ref: str | None = None) -> str:
        nodes.setdefault(node_id, {"id": node_id, "label": label, "kind": kind, "ref": ref,
                                   "status": None})
        return node_id

    for ds in DATASETS.values():
        add(f"dataset:{ds.id}", ds.name, str(ds.layer), ds.id)
    for ds in DATASETS.values():
        target = f"dataset:{ds.id}"
        for src in ds.sources:
            if src in DATASETS:
                edges.add((f"dataset:{src}", target))
                continue
            s = SOURCES.get(src)
            label = f"{s.provider} {s.api}" if s else src
            edges.add((add(f"source:{src}", label, "source", src), target))
        for consumer in ds.consumers:
            if consumer in DATASETS:
                edges.add((target, f"dataset:{consumer}"))
            else:
                edges.add((target, add(f"consumer:{consumer}", consumer, "consumer", consumer)))
    for dep in DEPENDENCIES:
        edges.add((f"dataset:{dep.upstream}", f"dataset:{dep.downstream}"))
    valid = [e for e in sorted(edges) if e[0] in nodes and e[1] in nodes]
    return {"nodes": list(nodes.values()), "edges": [{"source": a, "target": b} for a, b in valid]}


def _jsonable(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, bytes):
        return v.hex()
    return v


def table_sample(root: Path, dataset: Dataset, limit: int = SAMPLE_LIMIT) -> dict:
    """reason：ok / logical_view / no_file / empty_file（文字由前端映射）；读取异常由调用方记 read_failed。"""
    out: dict[str, Any] = {"available": False, "reason": "ok", "file": None, "row_group": None,
                           "columns": [], "rows": [], "limit": limit}
    if not dataset.physical:
        out["reason"] = "logical_view"
        return out
    base = Path(root) / dataset.id
    parts = sorted(base.glob("year=*/part.parquet"))
    target = parts[-1] if parts else base / "part.parquet"
    if not target.is_file():
        out["reason"] = "no_file"
        return out
    pf = pq.ParquetFile(target)
    out["file"] = str(target.relative_to(Path(root)))
    out["columns"] = list(pf.schema_arrow.names)
    if pf.metadata.num_row_groups == 0:
        out.update(available=True, reason="empty_file")
        return out
    last = pf.metadata.num_row_groups - 1
    out["row_group"] = last
    batch = next(pf.iter_batches(batch_size=limit, row_groups=[last]), None)
    rows = batch.to_pylist() if batch is not None else []
    out["rows"] = [{k: _jsonable(v) for k, v in r.items()} for r in rows]
    out["available"] = True
    return out
