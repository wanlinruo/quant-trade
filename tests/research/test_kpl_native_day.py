"""KPL 真实单日引擎与竞价档案时间边界。"""
from dataclasses import replace
from datetime import date, datetime, time, timedelta
import hashlib
import json

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from qsys.core.trading import to_cents
from qsys.core.types import Symbol
from qsys.data.pipeline.auction_native import SCHEMA
from qsys.research.kpl_auction_shadow.conditional import History, Minute
from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ, append_premarket_chain, atomic_write_json
from qsys.research.kpl_auction_shadow.native_day import (
    ENTRY_TIME, EXIT_MONITOR_TIMES, MATCH, POINTS, replay_day,
)

A, B = "000823.SZ", "002463.SZ"
S = Symbol.parse(A)
PREV, DAY = date(2026, 12, 25), date(2026, 12, 28)


def _freeze(root, hour=time(9), *, frozen=False):
    at = datetime.combine(DAY, hour, BJ_TZ)
    snap = dict(schema_version=1, frozen_at=at.isoformat(), session=str(DAY), prev_day=str(PREV),
                pools={"expanded": [A]}, prev_close={A: 10, B: 20}, prev_amount={A: 300_000_000},
                t1_hot={A: 4820}, t1_themes_all={s: [["pcb", "PCB"]] for s in (A, B)},
                hot_p80_threshold=1000, sentiment=dict(regime="strong", max_exposure=.9, max_slots=3,
                    per_slot_budget=.3, n_zt=60, n_zb=12, n_dt=3, zb_rate=.1667))
    if frozen:
        snap["sentiment"].update(regime="frozen", n_dt=69, max_slots=0, max_exposure=0, per_slot_budget=0)
    atomic_write_json(root, "snapshots/premarket_20261228.json", snap)
    append_premarket_chain(root, session=DAY, frozen_at=at, snapshot_payload=snap)


def _write(root, rows):
    path = root / "quotes.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=SCHEMA), path)
    receipt = dict(session=str(DAY), status="pending_review", schema=1, expected=2,
                   expected_sha256=hashlib.sha256(json.dumps([A, B]).encode()).hexdigest(),
                   parquet_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), rows=len(rows),
                   producer_stats=dict(incomplete=0, future=0, disorder=0, rows=len(rows)),
                   late_start=False, early_finish=False, missing=[], extra=[], missing_minutes=[],
                   absent_final_nonhalt=[], future_symbols=[], full_day_halts=[],
                   observed_without_positive_fill_by_cutoff=[])
    (root / "receipt.json").write_text(json.dumps(receipt))


@pytest.fixture
def sample(tmp_path):
    rows = []
    for t, bid in zip(POINTS, (10.15, 10.25, 10.32, 10.35), strict=True):
        ms = int(datetime.combine(DAY, t, BJ_TZ).timestamp()) * 1000
        for sym, price, pc in [(A, bid, 10), (B, 22, 20)]:
            row = dict(symbol=sym, source_ms=ms, received_ns=ms * 1000000, part=0, line=len(rows) + 1,
                       lastPrice=price, lastClose=pc, bidPrice=[price] * 5, bidVol=[5000] * 5,
                       askPrice=[price] * 5, askVol=[5000] * 5, open=price, high=price, low=price,
                       volume=20000, amount=24000000, pvolume=0, stockStatus=0)
            rows.append(row)
    _write(tmp_path, rows)
    bars = {}
    for t in (ENTRY_TIME, MATCH, *EXIT_MONITOR_TIMES):
        at = datetime.combine(DAY, t)
        bars[at, S] = Minute(at, 10.40, 50000)
    history = History(
        [PREV, DAY], pl.DataFrame([dict(symbol=A, dt=DAY, open=10.35, high=11., low=10.,
                                        close=10.5, volume=1e6, amount=1e9)]),
        bars, {DAY: {S: (11., 9.), Symbol.parse(B): (22., 18.)}}, {}, {}, {}, set(),
    )
    return history, rows


def test_freeze_and_next_minute_execution(tmp_path, sample):
    _freeze(tmp_path)
    history, _ = sample
    baseline = replay_day(tmp_path, tmp_path, history, 100000)
    assert not baseline.decision["degraded"] and baseline.decision["top_themes"][0]["score"] == 4
    assert [v["symbol"] for v in baseline.decision["selected"]] == [A]
    assert [o.qty for o in baseline.intents] == [2800]
    assert baseline.result.state["buy_dates"][A] == str(DAY)
    assert baseline.result.positions["available_qty"].to_list() == [0]
    key = datetime.combine(DAY, MATCH), S
    history.minutes[key] = Minute(key[0], 10.6, 200)
    trial = replay_day(tmp_path, tmp_path, history, 100000)
    assert trial.intents == baseline.intents
    assert trial.result.run_id != baseline.result.run_id
    assert [o.created_at for o in trial.result.orders] == [key[0]]
    fill, = trial.result.fills
    assert fill.qty == 1000 and fill.price > 10.6 and fill.fee >= 5
    assert trial.result.final_value == to_cents(100000 + fill.cash_delta + 10.5 * fill.qty)
    assert sum(r.qty for r in trial.result.rejects) == 1800
    history.minutes[key] = Minute(key[0], 11, 20000)
    blocked = replay_day(tmp_path, tmp_path, history, 100000)
    assert not blocked.result.fills and blocked.result.rejects[0].qty == 2800
    assert not (tmp_path / "live").exists()


def test_counterfactual_does_not_change_frozen_input(tmp_path, sample):
    _freeze(tmp_path, frozen=True)
    history, _ = sample
    trial = replay_day(tmp_path, tmp_path, history, 100000, neutral_instead_of_frozen=True)
    actual = replay_day(tmp_path, tmp_path, history, 100000)
    assert trial.result.params["scenario"] == "neutral_counterfactual" and trial.result.fills
    assert trial.result.params["chain"] == actual.result.params["chain"]
    assert actual.result.final_value == 100000 and not actual.intents
    assert actual.decision["sentiment"]["regime"] == "frozen"


@pytest.mark.parametrize("fault", ["late", "future", "invalid", "zero", "duplicate_line"])
def test_no_lookahead_or_backfill(tmp_path, sample, fault):
    _freeze(tmp_path)
    history, rows = sample
    row = rows[4]  # 09:24 首条，前两个检查点均有报价
    if fault == "late":
        rows[5]["received_ns"] += 1
        row["received_ns"] += 1
    elif fault == "future":
        row["source_ms"] += 1
    elif fault == "invalid":
        row["bidPrice"][0] = 0
    elif fault == "zero":
        rows.append(dict(rows[-2], volume=0, amount=0, line=9))
    else:
        rows.append(rows[-1])
    _write(tmp_path, rows)
    with pytest.raises(ValueError, match="竞价缺样|零成交|行序"):
        replay_day(tmp_path, tmp_path, history, 100000)


@pytest.mark.parametrize("fault", ["minute", "late_minute", "limit", "close", "hash", "frozen_at"])
def test_incomplete_inputs_rejected(tmp_path, sample, fault):
    history, _ = sample
    _freeze(tmp_path, time(9, 15) if fault == "frozen_at" else time(9))
    key = datetime.combine(DAY, MATCH), S
    if fault == "minute":
        del history.minutes[key]
    elif fault == "late_minute":
        history.minutes[key] = replace(history.minutes[key], visible_at=key[0] + timedelta(seconds=1))
    elif fault == "limit":
        del history.limits[DAY][S]
    elif fault == "close":
        history.daily = history.daily.clear()
    elif fault == "hash":
        with (tmp_path / "quotes.parquet").open("ab") as f:
            f.write(b"tampered")
    with pytest.raises(ValueError, match="分钟价量|限价|收盘价|摘要|冻结"):
        replay_day(tmp_path, tmp_path, history, 100000)


def test_same_source_time_last_line_wins(tmp_path, sample):
    _freeze(tmp_path)
    history, rows = sample
    rows.insert(6, dict(rows[4], bidPrice=[10.30] * 5))
    _write(tmp_path, [dict(row, line=i) for i, row in enumerate(rows, 1)])
    day = replay_day(tmp_path, tmp_path, history, 100000)
    assert day.decision["traces"][A][-1]["price"] == 10.30
    assert day.decision["stage"] == "offline_research"
    assert day.decision["theme_source"] == "native_auction_cutoff"
    assert day.decision["archive_status"] == "pending_review"


def test_missing_non_candidate_cannot_degrade(tmp_path, sample):
    _freeze(tmp_path)
    history, rows = sample
    _write(tmp_path, rows[:-1])
    with pytest.raises(ValueError, match="终段可见性"):
        replay_day(tmp_path, tmp_path, history, 100000)


def test_ambiguous_local_freeze_rejected(tmp_path, sample):
    from qsys.research.kpl_auction_shadow.io_guard import compute_payload_sha256

    history, _ = sample
    _freeze(tmp_path)
    path = tmp_path / "snapshots/premarket_20261228.json"
    chain = tmp_path / "premarket_chain.jsonl"
    snap, entry = json.loads(path.read_text()), json.loads(chain.read_text())
    entry["frozen_at"] = snap["frozen_at"] = f"{DAY}T09:00:00"
    entry["snapshot_sha256"] = compute_payload_sha256(snap)
    del entry["chain_hash"]
    entry["chain_hash"] = compute_payload_sha256(entry)
    path.write_text(json.dumps(snap))
    chain.write_text(json.dumps(entry))
    with pytest.raises(ValueError, match="冻结"):
        replay_day(tmp_path, tmp_path, history, 100000)


@pytest.mark.parametrize("price,lots", [(10.4, 0), (11.01, 100)])
def test_unusable_entry_minute_rejected(tmp_path, sample, price, lots):
    history, _ = sample
    _freeze(tmp_path)
    at = datetime.combine(DAY, ENTRY_TIME)
    history.minutes[at, S] = Minute(at, price, lots)
    with pytest.raises(ValueError, match="分钟价量异常"):
        replay_day(tmp_path, tmp_path, history, 100000)


@pytest.mark.parametrize("fault", ["bid", "final", "latest_invalid"])
def test_invalid_latest_auction_quote(tmp_path, sample, fault):
    history, rows = sample
    _freeze(tmp_path)
    if fault == "bid":
        rows[0]["bidPrice"][0] = 8.99
    elif fault == "final":
        rows[6]["lastPrice"] = 11.01
    else:
        rows.insert(6, dict(rows[4], bidPrice=[0.] * 5))
    _write(tmp_path, [dict(row, line=i) for i, row in enumerate(rows, 1)])
    with pytest.raises(ValueError, match="竞价价格超出限价范围|竞价缺样"):
        replay_day(tmp_path, tmp_path, history, 100000)
