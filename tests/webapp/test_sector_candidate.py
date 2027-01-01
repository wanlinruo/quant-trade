"""单日候选必须来自同一轮真实存储投影。"""

import json
from contextlib import closing
from datetime import datetime, timedelta
from time import monotonic

import polars as pl
import pyarrow as pa
import pytest

from qsys.data import schema
from qsys.data.board.concept_breadth import offline_breadth
from qsys.data.board.concepts import EVIDENCE_VERSION, build_snapshot, evidence_sha
from qsys.data.query import WarehouseQuery
from qsys.webapp.queries.sector_archive import _board_rows, _candidate_names, _names
from qsys.webapp.queries.sector_candidate import candidate
from tests.board.test_close_readback import populate, write
from tests.board.test_concept_evidence import INDEX
from tests.board.test_reconcile_evidence import DAY, EXTRA, U, Z, arguments, change
from tests.webapp.test_sector import later_sync


@pytest.fixture
def material(tmp_path, warehouse):
    args = populate(arguments(tmp_path, warehouse))
    stamp = datetime.combine(DAY, datetime.min.time()).replace(hour=8, minute=30)
    snap = build_snapshot(DAY, INDEX.head(1), {
        "885517.TI": pl.DataFrame({"con_code": [U, Z, "430001.NQ"]})}, stamp)
    change(args, "UPDATE day_meta SET concept_fetched_at=?, concept_sha=?",
           (stamp.isoformat(), snap.source_sha))
    change(args, "INSERT INTO concept_evidence VALUES (?,?,?,?)",
           (str(DAY), EVIDENCE_VERSION, json.dumps(snap.index_rows),
            evidence_sha(DAY, stamp, snap.source_sha)))
    change(args, "INSERT INTO concepts VALUES (?, '885517.TI', '机器人', 99, 3)", (str(DAY),))
    for symbol in snap.members["885517.TI"]:
        change(args, "INSERT INTO concept_members VALUES (?, '885517.TI', ?)", (str(DAY), symbol))
    write(warehouse, "trading_calendar", [dict(market="SSE", dt=d, is_open=True)
                                         for d in (DAY - timedelta(days=1), DAY)])
    warehouse.write("security_name_history", pa.Table.from_pylist(
        [dict(symbol=s, name="股票"+s, start_date=DAY) for s in (U, Z, EXTRA)],
        schema=schema.SECURITY_NAME_HISTORY))
    return args


def check(args):
    board = _board_rows(args["board_path"], (DAY,), monotonic()+10)[DAY]
    query = WarehouseQuery(args["warehouse"])
    with closing(query._con):
        return candidate(args["warehouse"], query, DAY, board, args["records"], args["cutoff"])


def test_candidate_projection(material, monkeypatch):
    for method in ("bar_daily", "tushare_daily", "metric_checks", "stock_st", "limit_list"):
        def once(fn):
            calls = 0

            def read(*args, **kwargs):
                nonlocal calls
                calls += 1
                assert calls == 1
                return fn(*args, **kwargs)
            return read
        monkeypatch.setattr(WarehouseQuery, method, once(getattr(WarehouseQuery, method)))
    result = check(material)
    row, = offline_breadth(DAY, result.archive.inputs, sessions=[DAY]).rows
    assert (row.members, row.excluded, row.valid) == (3, 1, 2)
    assert row.up_symbols == {U} and row.broken_symbols == {Z}
    assert len(result.version) == 64 and result.previous == DAY - timedelta(days=1)


@pytest.mark.parametrize("fault", ["calendar", "mixed", "binding", "member", "qc", "order"])
def test_incomplete_candidate(material, fault):
    if fault == "calendar":
        write(material["warehouse"], "trading_calendar", [dict(market="SSE", dt=DAY, is_open=True)])
    elif fault == "mixed":
        run = later_sync()
        material["records"]["2026/12/18/" + run["run_id"] + ".json"] = json.dumps(run).encode()
        material["cutoff"] += timedelta(days=3)
    elif fault == "binding":
        change(material, "UPDATE concept_evidence SET binding_sha='wrong'")
    elif fault == "member":
        change(material, "UPDATE concept_members SET symbol='430002.NQ' WHERE symbol='430001.NQ'")
    elif fault == "qc":
        write(material["warehouse"], "metric_checks", [])
    else:
        change(material, "UPDATE day_meta SET prepared_at=?", (f"{DAY}T09:15:00",))
    with pytest.raises(ValueError):
        check(material)


def test_overlapping_rename_omits_display_name_only_and_binds_all_rows(material):
    before = check(material)
    material["warehouse"].write("security_name_history", pa.Table.from_pylist([
        dict(symbol=U, name="旧名", start_date=DAY - timedelta(days=30), end_date=DAY + timedelta(days=5)),
        dict(symbol=U, name="新名", start_date=DAY - timedelta(days=2), end_date=None),
        dict(symbol=Z, name="股票" + Z, start_date=DAY),
        dict(symbol=EXTRA, name="股票" + EXTRA, start_date=DAY),
    ], schema=schema.SECURITY_NAME_HISTORY))
    after = check(material)
    assert U not in after.archive.names
    assert after.archive.names[Z] == "股票" + Z
    assert after.archive.names[EXTRA] == "股票" + EXTRA
    assert after.version != before.version
    # 严格 _names 语义保持不变
    query = WarehouseQuery(material["warehouse"])
    with closing(query._con):
        history = query.security_name_history()
    with pytest.raises(ValueError, match="ambiguous historical name"):
        _names(history, DAY, {U: None, Z: None, EXTRA: None})
    # 改动冲突区间任一字段必须改变版本摘要
    material["warehouse"].write("security_name_history", pa.Table.from_pylist([
        dict(symbol=U, name="旧名", start_date=DAY - timedelta(days=30), end_date=DAY + timedelta(days=6)),
        dict(symbol=U, name="新名", start_date=DAY - timedelta(days=2), end_date=None),
        dict(symbol=Z, name="股票" + Z, start_date=DAY),
        dict(symbol=EXTRA, name="股票" + EXTRA, start_date=DAY),
    ], schema=schema.SECURITY_NAME_HISTORY))
    assert check(material).version != after.version
    # 冲突个股经 _present() 序列化输出 name=None
    from qsys.webapp.queries.sector import _present
    presented = _present([after.archive], material["cutoff"], versions={DAY: after.version})
    u_stock = next(s for s in presented.review.stocks if s.symbol == U)
    assert u_stock.name is None
    # 3 条冲突记录（A/B/A 及不同顺序）始终省略展示名
    tri = [
        (U, "甲", DAY - timedelta(days=10), DAY + timedelta(days=5)),
        (U, "乙", DAY - timedelta(days=2), None),
        (U, "甲", DAY - timedelta(days=1), None),
    ]
    for order in (tri, list(reversed(tri))):
        df = pl.DataFrame(order, schema=["symbol", "name", "start_date", "end_date"], orient="row")
        names, rows = _candidate_names(df, DAY, {U: None})
        assert U not in names and len(rows) == 3


@pytest.mark.parametrize("bad", ["blank", "missing", "duplicate"])
def test_candidate_names_still_rejects_blank_missing_and_duplicate(bad):
    if bad == "blank":
        rows = [(U, "  ", DAY, None)]
    elif bad == "missing":
        rows = [(Z, "乙", DAY, None)]
    else:
        rows = [(U, "甲", DAY, None), (U, "甲", DAY, None)]
    df = pl.DataFrame(rows, schema=["symbol", "name", "start_date", "end_date"], orient="row")
    with pytest.raises(ValueError):
        _candidate_names(df, DAY, {U: None})
