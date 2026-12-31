"""KPL 归档查询的隔离、时点边界与证据缺失。"""

from datetime import datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ, append_premarket_chain, atomic_write_json
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.live_kill_status import LiveKillReader
from qsys.webapp.queries.kpl_workbench import kpl_workbench

_DAY = "2025-12-31"
_API = "/api/app/ailu/workbench"
_LIVE = "live/intraday_20251231.json"
_RADAR = "radar/radar_20251231.json"
_A, _B, _C = "000001.SZ", "600001.SH", "300001.SZ"


def _book(book, pairs):
    rows = [
        dict(symbol=symbol, name="不透传", status=status, stage_reached={"buy": 5, "wait": 4, "drop": 1}[status],
             passed_final=status == "buy", theme_code="T", theme_name="主题", reason="归档原因",
             open_pct=0.0, bid_amt_ratio_pct=3.0, hit_top5_theme=True,
             rel_slope={_B: 0.4, _C: 0.3, _A: 0.2}[symbol], rel_tail=0.1)
        for symbol, status in pairs
    ]
    counts = [sum(r["stage_reached"] >= i for r in rows) for i in range(1, 6)]
    return dict(book=book, evaluated=rows, selected=[r for r in rows if r["status"] == "buy"],
                waitlist=[r for r in rows if r["status"] == "wait"],
                funnel_steps=[dict(id=i, count=n, pass_count=m, drop_count=n-m)
                              for i, (n, m) in enumerate(zip(counts, counts[1:] + counts[-1:]), 1)])


@pytest.fixture
def archive(tmp_path):
    frozen = datetime(2025, 12, 31, 9, tzinfo=BJ_TZ)
    sentiment = dict(regime="neutral", n_zt=32, n_zb=8, n_dt=15, max_slots=2, max_exposure=0.5,
                     per_slot_budget=0.25, zb_rate=0.2)
    base = dict(session=_DAY, schema_version=1, sentiment=sentiment)
    snapshot = dict(**base, frozen_at=frozen.isoformat(), prev_day="2025-12-30",
                    pools={"expanded": [_A, _B, _C], "zt_only": [_A]})
    atomic_write_json(tmp_path, "snapshots/premarket_20251231.json", snapshot)
    entry = append_premarket_chain(tmp_path, session=frozen.date(), frozen_at=frozen, snapshot_payload=snapshot)
    expanded = _book("expanded", [(_A, "wait"), (_B, "buy"), (_C, "buy")])
    themes = [dict(code="T", name="主题", score=3, strong_count=0, yiziban_count=1, leader_text="先锋")]
    live = dict(**base, **expanded, stage="intraday_live", updated_at=_DAY + "T09:25:16+08:00",
                degraded=False, theme_source="full_market_quote_latest", top_themes=themes, traces={"later": 99})
    radar = dict(**base, settled_at=_DAY + "T20:10:02+08:00", frozen_at=frozen.isoformat(),
                 chain_hash=entry["chain_hash"], top_themes=themes, books={
                     "expanded": _book("expanded", [(_A, "buy"), (_B, "drop"), (_C, "drop")]),
                     "zt_only": _book("zt_only", [(_A, "drop")]),
                 })
    atomic_write_json(tmp_path, _LIVE, live)
    atomic_write_json(tmp_path, _RADAR, radar)
    return live, radar


def _read(root, cutoff="15:00:00", book="expanded"):
    return kpl_workbench(root, day=_DAY, cutoff=cutoff, book=book)


def _client(root):
    return TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None), kpl_shadow_root=root)))


def test_cutoff_book_and_source_are_independent(tmp_path, archive):
    assert _read(tmp_path, "09:00:00").pool is None
    for at in ("09:00:01", "09:25:14", "09:25:15", "09:25:16"):
        early = _read(tmp_path, at)
        assert early.stage == "premarket" and early.pool == [_A, _B, _C]
        assert early.candidates is early.funnel is early.themes is early.recorded_at is None
    for at in ("09:25:17", "14:57:00", "15:00:00", "20:10:02"):
        view = _read(tmp_path, at)
        assert view.stage == "intraday" and view.funnel == [3, 3, 3, 3, 2]
        assert [(r.symbol, r.status) for r in view.candidates] == [(_B, "buy"), (_C, "buy"), (_A, "wait")]
        assert "不透传" not in view.model_dump_json() and "later" not in view.model_dump_json()
        original = _read(tmp_path, at, "zt_only")
        assert original.pool == [_A] and original.candidates is None and _B not in original.model_dump_json()
    after = _read(tmp_path, "20:10:03", "zt_only")
    assert after.stage == "radar" and after.funnel == [1, 0, 0, 0, 0]
    assert after.candidates[0].status == "drop" and after.candidates[0].open_pct is None
    assert _B not in after.model_dump_json()
    assert _read(tmp_path, "20:10:03").funnel == [3, 1, 1, 1, 1]


def test_http_defaults_rewind_and_validation(tmp_path, archive):
    client = _client(tmp_path)
    response = client.get(_API)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    data = response.json()
    assert data["stage"] == "radar" and data["session"] == _DAY and data["cutoff"] == _DAY + "T23:59:59+08:00"
    assert client.post(_API).status_code == 405
    for param in ("day=9999-01-01", "day=20251231", "day=2025-02-29", "cutoff=09:25:16",
                  "day=2025-12-31&cutoff=09:25", "day=2025-12-31&cutoff=15:00:00Z",
                  "day=2025-12-31&cutoff=09:25:15.1", "day=2025-12-31&cutoff=24:00:00",
                  "book=unknown", "book=expanded&book=zt_only", "cutof=15:00:00"):
        assert client.get(_API + "?" + param).status_code == 422
    assert client.get(_API + "?day=2026-01-01").json()["stage"] == "missing"
    earlier = client.get(_API, params=dict(day=_DAY, cutoff="09:25:16", book="zt_only")).json()
    assert earlier["pool"] == [_A] and earlier["candidates"] is None
    assert _client(None).get(_API).json()["stage"] == "missing"


def test_no_future_dependency(tmp_path, archive):
    before = _read(tmp_path, "09:25:16")
    during = _read(tmp_path, "20:10:02")
    with (tmp_path / "premarket_chain.jsonl").open("ab") as f:
        f.write(b"\xff\n")
    for path in (_RADAR, "state/book_state_20251231.json", "equity/equity_curve.jsonl", "ledger/trades.jsonl"):
        target = tmp_path / path
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(b"\xff")
    assert _read(tmp_path, "20:10:02") == during
    (tmp_path / _LIVE).unlink()
    assert _read(tmp_path, "09:25:16") == before


@pytest.mark.parametrize("field,bad", [
    ("session", "2026-01-01"), ("book", "zt_only"), ("degraded", True), ("degraded", 0),
    ("schema_version", True), ("stage", "settled"), ("theme_source", "degraded_pool_only"),
    ("updated_at", _DAY + "T09:25:14+08:00"), ("updated_at", _DAY + "T09:25:16"),
    ("updated_at", _DAY + "T01:25:16+00:00"), ("updated_at", "2025-12-30T09:25:16+08:00"),
    ("evaluated", []), ("selected", []), ("waitlist", []), ("top_themes", [{}]),
    ("sentiment", {}), ("funnel_steps", None),
])
def test_partial_or_wrong_live_is_not_zero(tmp_path, archive, field, bad):
    live, _ = archive
    atomic_write_json(tmp_path, _LIVE, {**live, field: bad})
    view = _read(tmp_path)
    assert view.stage == "premarket" and view.candidates is view.funnel is None
    assert _read(tmp_path, "23:00:00").stage == "radar"


@pytest.mark.parametrize("kind", ["duplicate", "counts", "nan", "status", "slot", "malformed"])
def test_conflicting_selection_rejected(tmp_path, archive, kind):
    live, _ = archive
    if kind == "duplicate":
        live["evaluated"][0]["symbol"] = _B
    elif kind == "counts":
        live["funnel_steps"][3]["drop_count"] = 0
    elif kind == "nan":
        live["evaluated"][0]["rel_tail"] = float("nan")
    elif kind == "status":
        live["evaluated"][0]["passed_final"] = True
    elif kind == "slot":
        live.update(_book("expanded", [(_A, "buy"), (_B, "buy"), (_C, "buy")]))
    else:
        live["evaluated"][0] = None
    atomic_write_json(tmp_path, _LIVE, live)
    assert _read(tmp_path).candidates is None


@pytest.mark.parametrize("field", ["session", "frozen_at", "chain_hash", "schema_version", "books", "settled_at"])
def test_radar_requires_independent_binding(tmp_path, archive, field):
    _, radar = archive
    atomic_write_json(tmp_path, _RADAR, {**radar, field: None})
    assert _read(tmp_path, "23:59:59", "zt_only").candidates is None
    assert _read(tmp_path, "23:59:59").stage == "intraday"


@pytest.mark.parametrize("kind", ["chain", "snapshot", "symlink", "root", "empty", "duplicate"])
def test_invalid_premarket_is_missing(tmp_path: Path, archive, kind):
    path = tmp_path / "snapshots/premarket_20251231.json"
    chain = tmp_path / "premarket_chain.jsonl"
    if kind == "chain":
        chain.write_text(chain.read_text().replace("0" * 64, "1" * 64))
    elif kind == "snapshot":
        path.write_text(path.read_text().replace(_B, "600999.SH"))
    elif kind in ("symlink", "root"):
        target = path.parent if kind == "symlink" else tmp_path
        moved = target.rename(target.with_name(target.name + "-moved"))
        target.symlink_to(moved, target_is_directory=True)
    elif kind == "duplicate":
        path.write_text('{"schema_version":2,' + path.read_text()[1:])
    else:
        path.write_bytes(b"")
    view = _read(tmp_path)
    assert view.stage == "missing" and view.pool is view.sentiment is view.candidates is None


@pytest.mark.parametrize("path", [_LIVE, "premarket_chain.jsonl", "snapshots/premarket_20251231.json"])
def test_linked_archive_rejected(tmp_path, archive, path):
    (tmp_path / "copy").hardlink_to(tmp_path / path)
    assert _read(tmp_path).candidates is None
    assert _read(tmp_path).stage == ("premarket" if path == _LIVE else "missing")


def test_live_theme_and_reason_projection(tmp_path, archive):
    live, _ = archive
    live["top_themes"] = [dict(code="T", name="主题", score=4, strong_count=1, yiziban_count=1, leader_text="先锋")]
    atomic_write_json(tmp_path, _LIVE, live)
    view = _read(tmp_path)
    assert view.themes[0].name == "主题" and view.themes[0].score == 4
    assert view.candidates[0].reason == "入选" and view.candidates[0].open_pct == 0.0
    assert view.candidates[-1].reason == "名额已满，候补"


@pytest.mark.parametrize("source", ["live", "radar"])
@pytest.mark.parametrize("kind", ["empty", "wrong_code", "contradiction"])
def test_finalists_must_match_recorded_theme(tmp_path, archive, source, kind):
    live, radar = archive
    record = live if source == "live" else radar
    if kind == "empty":
        record["top_themes"] = []
    elif kind == "wrong_code":
        record["top_themes"] = [dict(code="X", name="主题", score=3, strong_count=0, yiziban_count=1, leader_text="先锋")]
    else:
        book = live if source == "live" else radar["books"]["expanded"]
        book["evaluated"][0]["hit_top5_theme"] = False
    if source == "live":
        atomic_write_json(tmp_path, _LIVE, record)
        assert _read(tmp_path).candidates is None
    else:
        atomic_write_json(tmp_path, _RADAR, record)
        assert _read(tmp_path, "23:59:59").stage == "intraday"


def test_ranking_and_fill_fields_are_independent(tmp_path, archive):
    live, _ = archive
    baseline = _read(tmp_path)
    live["selected"][0] = {**live["selected"][0], "buy_price": 999}
    atomic_write_json(tmp_path, _LIVE, live)
    assert _read(tmp_path) == baseline
    live["selected"].reverse()
    atomic_write_json(tmp_path, _LIVE, live)
    assert _read(tmp_path).candidates is None
    live["selected"].reverse()
    live["waitlist"][0]["rel_slope"] = 0.3  # 与 C 同分，代码 A 应排在 C 之前
    atomic_write_json(tmp_path, _LIVE, live)
    assert _read(tmp_path).candidates is None


def test_observed_flat_open_is_preserved(tmp_path, archive):
    _, radar = archive
    radar["books"]["zt_only"]["evaluated"][0].update(rel_bid_pct=0.0, bid_amt_rmb=123.0)
    atomic_write_json(tmp_path, _RADAR, radar)
    assert _read(tmp_path, "23:59:59", "zt_only").candidates[0].open_pct == 0.0


def test_frozen_and_empty_pool(tmp_path):
    frozen = datetime(2025, 12, 31, 9, tzinfo=BJ_TZ)
    sentiment = dict(regime="frozen", n_zt=32, n_zb=8, n_dt=35, max_slots=0, max_exposure=0.0,
                     per_slot_budget=0.0, zb_rate=0.2)
    base = dict(session=_DAY, schema_version=1, sentiment=sentiment)
    snap = dict(**base, frozen_at=frozen.isoformat(), prev_day="2025-12-30", pools={"expanded": [_A], "zt_only": []})
    atomic_write_json(tmp_path, "snapshots/premarket_20251231.json", snap)
    entry = append_premarket_chain(tmp_path, session=frozen.date(), frozen_at=frozen, snapshot_payload=snap)
    radar = dict(**base, settled_at=_DAY + "T20:10:02+08:00", frozen_at=frozen.isoformat(),
                 chain_hash=entry["chain_hash"], top_themes=[], books={
                     "expanded": _book("expanded", [(_A, "drop")]), "zt_only": _book("zt_only", []),
                 })
    atomic_write_json(tmp_path, _RADAR, radar)
    assert _read(tmp_path, "23:59:59").funnel == [1, 0, 0, 0, 0]
    assert _read(tmp_path, book="zt_only").candidates is None
    assert _read(tmp_path, "23:59:59", "zt_only").candidates == []


def test_damaged_earlier_chain_record_is_not_ignored(tmp_path, archive):
    chain = tmp_path / "premarket_chain.jsonl"
    prior = tmp_path / "prior"
    prior.mkdir()
    frozen = datetime(2025, 12, 30, 9, tzinfo=BJ_TZ)
    append_premarket_chain(prior, session=frozen.date(), frozen_at=frozen, snapshot_payload={})
    chain.write_bytes((prior / chain.name).read_bytes() + chain.read_bytes())
    assert _read(tmp_path).stage == "missing"
