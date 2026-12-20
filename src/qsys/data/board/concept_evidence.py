"""#881 盘前概念证据。只核本地快照一致性，不证明供应商完整性或收盘批次。"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from qsys.data.board.concepts import (
    EVIDENCE_VERSION,
    EXCLUDED_CONCEPTS,
    ConceptSnapshot,
    evidence_sha,
    snapshot_sha,
)

_SHANGHAI = ZoneInfo("Asia/Shanghai")


@dataclass(frozen=True)
class Unavailable:
    reason: str


def read_concept_evidence(path: Path, day: date) -> ConceptSnapshot | Unavailable:
    """读取同一 SQLite 快照，旧库不建表。返回的完整快照仍包含排除名单。"""
    try:
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True)) as con:
            con.execute("BEGIN")
            return _verify(con, day)
    except (OSError, sqlite3.Error):
        return Unavailable("概念证据读取失败")
    except (ValueError, TypeError, OverflowError, RecursionError):
        return Unavailable("概念证据格式错误")


def _verify(con: sqlite3.Connection, day: date) -> ConceptSnapshot | Unavailable:
    key = (day.isoformat(),)
    if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                       "AND name='concept_evidence'").fetchone():
        return Unavailable("缺少概念证据表")
    records = con.execute(
        "SELECT concept_fetched_at, concept_sha, concept_error, version, index_rows, binding_sha "
        "FROM day_meta JOIN concept_evidence USING(day) WHERE day=?", key).fetchall()
    if len(records) != 1:
        return Unavailable("当日概念证据缺失或重复")
    stamp, sha, error, version, raw, binding = records[0]
    if version != EVIDENCE_VERSION or error is not None:
        return Unavailable("概念证据版本不支持或采集失败")
    fetched = datetime.fromisoformat(stamp)
    local = fetched.astimezone(_SHANGHAI) if fetched.tzinfo else fetched
    if local.date() != day or local.time() >= time(9, 15):
        return Unavailable("未在当日 09:15 前取得概念快照")
    if stamp != fetched.isoformat() or binding != evidence_sha(day, fetched, sha):
        return Unavailable("概念快照日期或时间绑定不一致")

    rows = json.loads(raw)
    if not isinstance(rows, list) or not rows or rows != sorted(rows):
        return Unavailable("概念索引为空或顺序错误")
    index = {}
    for line in rows:
        row = json.loads(line)
        if (not isinstance(row, dict) or json.dumps(row, sort_keys=True) != line
                or row.get("type") != "N" or row.get("exchange") != "A"
                or "list_date" not in row or not re.fullmatch(r"[0-9]{6}\.TI", row.get("ts_code", ""))
                or not isinstance(row.get("name"), str) or not row["name"].strip()
                or type(row.get("count")) is not int or row["count"] < 0):
            return Unavailable("概念索引行无效")
        code = row["ts_code"]
        if code in index:
            return Unavailable("概念索引重复")
        index[code] = (row["name"], row["count"])

    sizes = {}
    for code, name, count, size in con.execute(
            "SELECT code, name, index_count, member_rows FROM concepts WHERE day=?", key):
        if code in sizes or index.get(code) != (name, count):
            return Unavailable("概念代码、名称或标称数不一致")
        sizes[code] = size
    if sizes.keys() != index.keys():
        return Unavailable("概念代码集合不一致")

    groups: dict[str, set[str]] = {code: set() for code in index}
    for code, symbol in con.execute("SELECT code, symbol FROM concept_members WHERE day=?", key):
        if (code not in groups or symbol in groups[code]
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ|NQ)", symbol)):
            return Unavailable("概念成员归属或证券代码无效")
        groups[code].add(symbol)
    if any(len(groups[code]) != size for code, size in sizes.items()):
        return Unavailable("概念实际成员数不一致")
    members = {code: frozenset(group) for code, group in groups.items()}
    if snapshot_sha(tuple(rows), members) != sha:
        return Unavailable("概念快照指纹不一致")
    eligible = index.keys() - EXCLUDED_CONCEPTS
    if not eligible or any(not members[code] for code in eligible):
        return Unavailable("无可用概念或存在空成分")
    return ConceptSnapshot(day, fetched, members, {c: n for c, (_, n) in index.items()},
                           sha, tuple(rows))
