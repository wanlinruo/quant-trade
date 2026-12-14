from datetime import date
import json
import shutil

import pandas as pd
import polars as pl
import pyarrow.parquet as pq
import pytest

from scripts.win_download_dividends import export, bundle_snapshot
from qsys.data import schema
from qsys.data.pipeline.dividend_sync import (
    append_events, dividend_universe, import_window, sync_dividends, validate_snapshot,
)
from qsys.data.query import WarehouseQuery


DAY = date(2026, 10, 28)
SYMBOLS = ["000001.SZ", "600017.SH"]


def source(symbol, **_):
    if symbol == SYMBOLS[0]:
        return pd.DataFrame()
    return pd.DataFrame([dict(interest=.033, stockBonus=.1, stockGift=.2,
                             allotNum=0., allotPrice=0., dr=1.01)], index=["20261028"])


def make_bundle(tmp_path, fetch=source, run_id="sync-1"):
    snapshot = tmp_path / "snapshot"
    export(SYMBOLS, snapshot, DAY, DAY, fetch)
    bundle = tmp_path / "bundle"
    bundle_snapshot(snapshot, bundle, SYMBOLS, DAY, DAY, run_id)
    return bundle


def validate(bundle):
    return validate_snapshot(bundle, symbols=SYMBOLS, start=DAY, end=DAY, run_id="sync-1")


def test_complete_bundle_preserves_raw_arithmetic_and_observed_empty(tmp_path):
    bundle = make_bundle(tmp_path)
    frame = validate(bundle)
    assert frame.height == 1
    assert frame["stock_per_share"][0] == .1 + .2
    result = json.loads((bundle / "result.json").read_text())
    assert [r["status"] for r in result["receipts"]] == ["empty", "done"]
    assert {p.name for p in bundle.iterdir()} == {"events.parquet", "result.json"}


def test_export_and_bundle_fsync_use_writable_handles(tmp_path, monkeypatch):
    import os
    original = os.fsync
    def windows_flush(fd):
        # A zero-byte write changes no bytes, but rejects read-only handles on
        # POSIX too, matching the Windows FlushFileBuffers access requirement.
        os.write(fd, b"")
        original(fd)
    monkeypatch.setattr(os, "fsync", windows_flush)
    assert validate(make_bundle(tmp_path)).height == 1


@pytest.mark.parametrize("mutation", ["coverage", "run", "empty", "failed", "rows", "window"])
def test_incomplete_or_misbound_bundle_is_rejected(tmp_path, mutation):
    bundle = make_bundle(tmp_path)
    path = bundle / "result.json"
    result = json.loads(path.read_text())
    if mutation == "coverage":
        result["receipts"].pop()
    elif mutation == "run":
        result["run_id"] = "another-run"
    elif mutation == "empty":
        result["receipts"][1]["status"] = "empty"
    elif mutation == "failed":
        result["receipts"][0]["status"] = "failed"
    elif mutation == "rows":
        result["rows"] += 1
    else:
        result["start"] = "20261027"
    path.write_text(json.dumps(result))
    with pytest.raises(ValueError):
        validate(bundle)


def test_incomplete_source_cannot_be_bundled(tmp_path):
    snapshot = tmp_path / "snapshot"
    export(SYMBOLS, snapshot, DAY, DAY, lambda *_a, **_kw: None)
    with pytest.raises(ValueError, match="incomplete"):
        bundle_snapshot(snapshot, tmp_path / "bundle", SYMBOLS, DAY, DAY, "sync-1")
    assert not (tmp_path / "bundle").exists()


def test_changed_bytes_are_rejected_at_source_and_receiver(tmp_path):
    bundle = make_bundle(tmp_path)
    (bundle / "events.parquet").write_bytes(b"changed")
    with pytest.raises(ValueError, match="digest"):
        validate(bundle)
    (tmp_path / "snapshot" / (SYMBOLS[1] + ".parquet")).write_bytes(b"changed")
    with pytest.raises(ValueError, match="changed"):
        bundle_snapshot(tmp_path / "snapshot", tmp_path / "another", SYMBOLS, DAY, DAY, "sync-2")


def test_append_preserves_old_rows_and_refuses_entire_conflicting_batch(warehouse, tmp_path):
    fresh = validate(make_bundle(tmp_path))
    assert append_events(warehouse, fresh) == 1
    path = warehouse.path_for("corporate_actions")
    before = path.read_bytes()
    # The Warehouse layout is checked through actual query values as well as bytes.
    old = WarehouseQuery(warehouse).corporate_actions()
    assert append_events(warehouse, fresh) == 0
    assert path.read_bytes() == before
    conflict = pl.concat([
        fresh.with_columns(pl.lit(99.).alias("cash_per_share")),
        fresh.with_columns(pl.lit(SYMBOLS[0]).alias("symbol")),
    ])
    with pytest.raises(ValueError, match="conflicts"):
        append_events(warehouse, conflict)
    assert WarehouseQuery(warehouse).corporate_actions().equals(old)
    assert path.read_bytes() == before


def test_empty_response_does_not_delete_old_events(warehouse, tmp_path):
    fresh = validate(make_bundle(tmp_path))
    append_events(warehouse, fresh)
    assert append_events(warehouse, fresh.head(0)) == 0
    assert WarehouseQuery(warehouse).corporate_actions().equals(fresh)


def test_window_tracks_successful_response_not_last_event(tmp_path):
    checkpoint = tmp_path / "last-imported.json"
    start = date(2026, 10, 1)
    assert import_window(DAY, start, checkpoint) == start
    checkpoint.write_text(json.dumps({"protocol": "qsys-dividend-import-v1",
                                     "initial_start": start.isoformat(), "end": "2026-10-25"}))
    assert import_window(DAY, start, checkpoint) == date(2026, 10, 18)
    with pytest.raises(ValueError, match="backwards"):
        import_window(date(2026, 10, 24), start, checkpoint)
    with pytest.raises(ValueError, match="scope changed"):
        import_window(DAY, date(2026, 10, 2), checkpoint)
    with pytest.raises(ValueError, match="exceeds"):
        import_window(date(2026, 12, 1), start, checkpoint)


def test_window_keeps_deferred_cash_events_in_scope_until_resolved(tmp_path):
    """#636：暂缓的事件超出7天回看后仍要回查，不能静默丢出窗口。"""
    checkpoint = tmp_path / "last-imported.json"
    start = date(2026, 10, 1)
    checkpoint.write_text(json.dumps({
        "protocol": "qsys-dividend-import-v1", "initial_start": start.isoformat(),
        "end": "2026-10-25",
        "deferred_cash": [{"symbol": "600017.SH", "ex_date": "2026-10-12", "issue": "cash_value_missing"}]}))
    assert import_window(DAY, start, checkpoint) == date(2026, 10, 12)
    with pytest.raises(ValueError, match="exceeds"):
        import_window(date(2026, 11, 20), start, checkpoint)


def test_native_scope_keeps_native_and_unknown_history_without_alias_mapping():
    import pyarrow as pa
    instruments = pl.from_arrow(pa.Table.from_pylist([
        {"symbol": "T600018.SH", "delist_date": date(2006, 10, 20), "as_of": DAY},
        {"symbol": "600018.SH", "delist_date": None, "as_of": DAY},
        {"symbol": "000001.SZ", "delist_date": date(2026, 10, 27), "as_of": DAY},
    ], schema=schema.INSTRUMENTS))
    actions = pl.DataFrame({"symbol": ["600017.SH", "T600018.SH"]})
    before = actions.clone()
    symbols, excluded = dividend_universe(instruments, actions, DAY)
    assert symbols == ["000001.SZ", "600017.SH", "600018.SH"]
    assert excluded == [{"symbol": "T600018.SH", "delist_date": "2006-10-20", "as_of": "2026-10-28"}]
    assert actions.equals(before)


@pytest.mark.parametrize("delisted", [None, DAY, date(2026, 10, 29)])
def test_non_native_identity_without_past_delisting_is_not_silently_dropped(delisted):
    import pyarrow as pa
    instruments = pl.from_arrow(pa.Table.from_pylist([
        {"symbol": "T600018.SH", "delist_date": delisted, "as_of": DAY},
        {"symbol": "600018.SH", "as_of": DAY},
    ], schema=schema.INSTRUMENTS))
    with pytest.raises(ValueError, match="explicit source verification"):
        dividend_universe(instruments, pl.DataFrame({"symbol": ["600017.SH"]}), DAY)


def test_real_export_bundle_import_checkpoint_and_unknown_delivery(warehouse, tmp_path):
    # Include a symbol absent from today's master via the existing event table.
    fresh = validate(make_bundle(tmp_path / "seed"))
    append_events(warehouse, fresh)
    instruments = pl.from_arrow(schema.INSTRUMENTS.empty_table())
    instruments = pl.DataFrame({"symbol": [SYMBOLS[0]]}).join(instruments, on="symbol", how="left")
    warehouse.write("instruments", instruments.to_arrow().cast(schema.INSTRUMENTS))
    script = tmp_path / "approved.py"
    script.write_text("# approved test script")
    import hashlib
    calls = []

    class Transport:
        fail = False

        def probe(self):
            return {"scripts": {"dividend": hashlib.sha256(script.read_bytes()).hexdigest()}}

        def prepare(self, job, manifest):
            calls.append(("prepare", job))
            assert manifest.read_text().splitlines()[1:] == [s + ",2026-10-28" for s in SYMBOLS]

        def run_snapshot(self, job, script, run_id, start, end, *, timeout):
            calls.append(("run", job))
            assert timeout == 900
            if self.fail:
                raise TimeoutError("unknown delivery")
            out = tmp_path / run_id
            export(SYMBOLS, out / "snapshot", start, end, source)
            self.bundle = out / "bundle"
            bundle_snapshot(out / "snapshot", self.bundle, SYMBOLS, start, end, run_id)

        def receive(self, job, destination):
            shutil.copytree(self.bundle, destination)

    transport = Transport()
    work = tmp_path / "work"
    assert sync_dividends(warehouse, DAY, initial_start=DAY, work_root=work,
                          transport=transport, script=script, run_id="sync-1") == 0
    checkpoint = work / "dividends" / "last-imported.json"
    before = checkpoint.read_bytes()
    assert json.loads(before)["scope_sha256"]
    transport.fail = True
    with pytest.raises(TimeoutError):
        sync_dividends(warehouse, DAY, initial_start=DAY, work_root=work,
                       transport=transport, script=script, run_id="sync-2")
    assert checkpoint.read_bytes() == before
    assert len([c for c in calls if c[0] == "run"]) == 2
    assert (work / "dividends" / "dividend_20261028_sync-2" / "requested.json").exists()
    with pytest.raises(FileExistsError):
        sync_dividends(warehouse, DAY, initial_start=DAY, work_root=work,
                       transport=transport, script=script, run_id="sync-2")
    assert len([c for c in calls if c[0] == "run"]) == 2


def cash_client(cash=.033001, *, mutation=None, calls=None, extra=None):
    from qsys.data.providers.tushare_client import TushareClient

    def transport(body, timeout):
        request = json.loads(body)
        if calls is not None:
            calls.append(request)
        assert request['api_name'] == 'dividend'
        fields = [
            'ts_code', 'ann_date', 'div_proc',
            'cash_div', 'cash_div_tax',
            'stk_div', 'stk_bo_rate', 'stk_co_rate',
            'ex_date', 'pay_date',
        ]
        assert request['fields'] == ','.join(fields)
        row_map = {
            'ts_code': request['params']['ts_code'],
            'ann_date': '20260917',
            'div_proc': '实施',
            'cash_div': cash,
            'cash_div_tax': cash,
            'stk_div': 0.0,
            'stk_bo_rate': 0.0,
            'stk_co_rate': 0.0,
            'ex_date': request['params']['ex_date'],
            'pay_date': '20261028',
            **(extra or {}),
        }
        if mutation == 'wrong_symbol':
            row_map['ts_code'] = SYMBOLS[0]
        if mutation == 'wrong_date':
            row_map['ex_date'] = '20261027'
        if mutation == 'proposal':
            row_map['div_proc'] = '预案'
        if mutation == 'request_error':
            raise RuntimeError('PRIVATE_INPUT_MUST_NOT_LEAK')
        value = [row_map[k] for k in fields]
        rows = [] if mutation == 'missing' else [value]
        if mutation == 'duplicate':
            rows.append(value)
        return {'code': 0, 'data': {'fields': fields, 'items': rows}}

    return TushareClient('synthetic-test-token', transport=transport, max_retries=1)


def test_cash_selection_preserves_raw_bundle_and_every_non_cash_value(tmp_path):
    from qsys.data.pipeline.dividend_sync import select_tushare_cash, _sha
    bundle = make_bundle(tmp_path)
    fresh = validate(bundle)
    original = (bundle / 'events.parquet').read_bytes()
    calls = []
    result, deferred = select_tushare_cash(
        fresh, client=cash_client(calls=calls), audit_dir=tmp_path,
        run_id='sync-1', qmt_sha256=_sha(bundle / 'events.parquet'))
    assert deferred == []
    assert result['cash_per_share'].to_list() == [.033001]
    assert result.drop('cash_per_share').equals(fresh.drop('cash_per_share'))
    assert (bundle / 'events.parquet').read_bytes() == original
    assert len(calls) == 1
    assert pq.read_schema(tmp_path / 'cash-selected.parquet').equals(schema.CORPORATE_ACTIONS)
    records = [json.loads(line) for line in (tmp_path / 'cash-source.jsonl').read_text().splitlines()]
    assert records[0]['qmt_sha256'] == _sha(bundle / 'events.parquet')
    assert records[-1]['status'] == 'accepted'


@pytest.mark.parametrize('cash,mutation', [
    (None, None), (True, None), ('0.033001', None), (-.1, None), (float('inf'), None),
    (float('nan'), None), (10**400, None), (2**53 + 1, None),
    (.033001, 'missing'), (.033001, 'duplicate'), (.033001, 'wrong_symbol'),
    (.033001, 'wrong_date'), (.033001, 'proposal'), (.033001, 'request_error'),
])
def test_cash_quality_issue_defers_only_that_event_without_qmt_fallback(tmp_path, cash, mutation):
    """#636：Tushare 上游缺值/重复/请求失败只暂缓该事件入库并告警，不整批拒绝、不补值。"""
    from qsys.data.pipeline.dividend_sync import select_tushare_cash, _sha
    bundle = make_bundle(tmp_path)
    fresh = validate(bundle)
    accepted, deferred = select_tushare_cash(
        fresh, client=cash_client(cash, mutation=mutation), audit_dir=tmp_path,
        run_id='sync-1', qmt_sha256=_sha(bundle / 'events.parquet'))
    assert accepted.is_empty()
    assert [(d['symbol'], d['ex_date']) for d in deferred] == [(SYMBOLS[1], '2026-10-28')]
    assert deferred[0]['issue'].startswith('cash_')
    candidate = pl.read_parquet(tmp_path / 'cash-selected.parquet')
    assert candidate['cash_per_share'].to_list() == [None]
    assert candidate.drop('cash_per_share').equals(fresh.drop('cash_per_share'))
    receipts = (tmp_path / 'cash-source.jsonl').read_text()
    final = json.loads(receipts.splitlines()[-1])
    assert final['status'] == 'deferred' and final['deferred'] == deferred
    assert 'Infinity' not in receipts and ': NaN' not in receipts
    assert 'PRIVATE_INPUT_MUST_NOT_LEAK' not in receipts


def test_cash_empty_snapshot_does_not_request_or_invent_a_cash_event(tmp_path):
    from qsys.data.pipeline.dividend_sync import select_tushare_cash
    class Forbidden:
        def call(self, *args):
            raise AssertionError('no events need cash lookup')
    fresh = pl.from_arrow(schema.CORPORATE_ACTIONS.empty_table())
    accepted, deferred = select_tushare_cash(fresh, client=Forbidden(), audit_dir=tmp_path,
                                             run_id='empty', qmt_sha256='a' * 64)
    assert accepted.is_empty() and deferred == []


def test_cash_budget_exhaustion_keeps_null_candidate_and_makes_no_more_requests(tmp_path, monkeypatch):
    from qsys.data.pipeline import dividend_sync
    fresh = validate(make_bundle(tmp_path))
    clock = iter([0., 121.])
    monkeypatch.setattr(dividend_sync, 'monotonic', lambda: next(clock))
    class Forbidden:
        def call(self, *args):
            raise AssertionError('expired cash lookup must not start a request')
    accepted, deferred = dividend_sync.select_tushare_cash(
        fresh, client=Forbidden(), audit_dir=tmp_path, run_id='expired', qmt_sha256='a' * 64)
    assert accepted.is_empty()
    assert [d['issue'] for d in deferred] == ['cash_source_deadline_exceeded']
    assert pl.read_parquet(tmp_path / 'cash-selected.parquet')['cash_per_share'].to_list() == [None]
    assert 'cash_source_deadline_exceeded' in (tmp_path / 'cash-source.jsonl').read_text()


def test_cash_policy_cannot_revert_checkpoint_or_run_without_client(warehouse, tmp_path):
    root = tmp_path / 'dividends'
    root.mkdir()
    checkpoint = root / 'last-imported.json'
    checkpoint.write_text(json.dumps({'protocol': 'qsys-dividend-import-v1',
                                      'initial_start': DAY.isoformat(), 'end': DAY.isoformat(),
                                      'cash_source': 'tushare'}))
    before = checkpoint.read_bytes()
    for source, client, message in [('qmt', None, 'silently revert'),
                                    ('tushare', None, 'client required')]:
        with pytest.raises(ValueError, match=message):
            sync_dividends(warehouse, DAY, initial_start=DAY, work_root=tmp_path,
                           transport=None, script=None, run_id='blocked',
                           cash_source=source, cash_client=client)
    assert checkpoint.read_bytes() == before
    assert sorted(p.name for p in root.iterdir()) == ['last-imported.json']


@pytest.mark.parametrize('failure', [None, 'existing_conflict', 'cash_lookup'])
def test_real_snapshot_cash_source_import_and_conflict_checkpoint_boundary(warehouse, tmp_path, failure):
    import hashlib
    fresh = validate(make_bundle(tmp_path / 'seed'))
    if failure == 'existing_conflict':
        append_events(warehouse, fresh)
    baseline = WarehouseQuery(warehouse).corporate_actions()
    import pyarrow as pa
    instruments = pa.Table.from_pylist([{'symbol': symbol, 'as_of': DAY} for symbol in SYMBOLS],
                                       schema=schema.INSTRUMENTS)
    warehouse.write('instruments', instruments)
    script = tmp_path / 'approved.py'
    script.write_text('# approved unchanged QMT downloader')
    class Transport:
        def probe(self):
            return {'scripts': {'dividend': hashlib.sha256(script.read_bytes()).hexdigest()}}
        def prepare(self, job, manifest):
            pass
        def run_snapshot(self, job, script, run_id, start, end, **kwargs):
            path = tmp_path / 'exported'
            export(SYMBOLS, path / 'snapshot', start, end, source)
            self.bundle = path / 'bundle'
            bundle_snapshot(path / 'snapshot', self.bundle, SYMBOLS, start, end, run_id)
            self.raw_bytes = (self.bundle / 'events.parquet').read_bytes()
        def receive(self, job, destination):
            shutil.copytree(self.bundle, destination)
    transport = Transport()
    work = tmp_path / 'work'
    kwargs = dict(initial_start=DAY, work_root=work, transport=transport, script=script,
                  run_id='cash-1', cash_source='tushare',
                  cash_client=cash_client(mutation='request_error' if failure == 'cash_lookup' else None))
    checkpoint = work / 'dividends' / 'last-imported.json'
    if failure == 'existing_conflict':
        with pytest.raises(ValueError, match='existing dividend event conflicts'):
            sync_dividends(warehouse, DAY, **kwargs)
        assert not checkpoint.exists()
        assert WarehouseQuery(warehouse).corporate_actions().equals(baseline)
    elif failure == 'cash_lookup':
        warnings = []
        assert sync_dividends(warehouse, DAY, warn=warnings.append, **kwargs) == 0
        assert WarehouseQuery(warehouse).corporate_actions().equals(baseline)
        receipt = json.loads(checkpoint.read_text())
        assert [(d['symbol'], d['ex_date']) for d in receipt['deferred_cash']] == [
            (SYMBOLS[1], DAY.isoformat())]
        assert len(warnings) == 1 and SYMBOLS[1] in warnings[0]
    else:
        assert sync_dividends(warehouse, DAY, **kwargs) == 1
        assert WarehouseQuery(warehouse).corporate_actions()['cash_per_share'].to_list() == [.033001]
        receipt = json.loads(checkpoint.read_text())
        assert receipt['cash_source'] == 'tushare'
        assert len(receipt['cash_receipts_sha256']) == len(receipt['cash_selected_sha256']) == 64
    assert (transport.bundle / 'events.parquet').read_bytes() == transport.raw_bytes
    policy = work / 'dividends' / 'cash-source-policy.json'
    binding = policy.read_bytes()
    # N/N-1兼容基线恢复旧默认参数时，即使首个Tushare导入失败也不能换回QMT。
    with pytest.raises(ValueError, match='silently revert'):
        sync_dividends(warehouse, DAY, initial_start=DAY, work_root=work,
                       transport=None, script=None, run_id='compensated-default')
    assert policy.read_bytes() == binding


def test_compatible_cli_checks_bound_policy_before_calendar_or_raw_writes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from qsys.data import tushare_sync_cli
    from qsys.data.pipeline.dividend_sync import prepare_cash_source
    class ForbiddenClient:
        def call(self, *args):
            raise AssertionError('policy must be checked before any API')
    work = tmp_path / 'work'
    prepare_cash_source(work, cash_source='tushare', cash_client=ForbiddenClient(), run_id='activated')
    binding = (work / 'dividends' / 'cash-source-policy.json').read_bytes()
    monkeypatch.setattr(tushare_sync_cli, 'load_tushare_config', lambda _: SimpleNamespace(token='synthetic'))
    monkeypatch.setattr(tushare_sync_cli, 'TushareClient', lambda *args, **kwargs: ForbiddenClient())
    runs = tmp_path / 'runs'
    warehouse = tmp_path / 'warehouse'
    monkeypatch.setattr('sys.argv', ['qsys-tushare-sync', '--warehouse', str(warehouse),
        '--service-runs', str(runs), '--dividend-sync', '--dividend-initial-start', DAY.isoformat(),
        '--late-minute-work-root', str(work), '--late-minute-win-transport', 'gateway',
        '--late-minute-win-known-hosts', str(tmp_path / 'hosts'),
        '--dividend-win-script-source', str(tmp_path / 'approved.py')])
    with pytest.raises(ValueError, match='silently revert'):
        tushare_sync_cli.main()
    assert not warehouse.exists()
    assert (work / 'dividends' / 'cash-source-policy.json').read_bytes() == binding
    records = [json.loads(p.read_text()) for p in runs.rglob('*.json')]
    assert len(records) == 1 and records[0]['status'] == 'failed'


def test_cli_cash_policy_cannot_be_silently_ignored(monkeypatch, capsys):
    from qsys.data import tushare_sync_cli
    monkeypatch.setattr('sys.argv', ['qsys-tushare-sync', '--dividend-cash-source', 'tushare'])
    with pytest.raises(SystemExit) as exc:
        tushare_sync_cli.main()
    assert exc.value.code == 2
    assert '--dividend-cash-source requires --dividend-sync' in capsys.readouterr().err


def test_activation_unit_argument_is_supported_by_compatible_baseline_before_api(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from qsys.data import tushare_sync_cli
    work = tmp_path / 'work'
    marker = work / 'dividends' / 'cash-source-policy.json'
    constructors = []
    class StopBeforeAnyData:
        def __init__(self, token, **kwargs):
            constructors.append(kwargs)
        def call(self, *args, **kwargs):
            assert json.loads(marker.read_text())['cash_source'] == 'tushare'
            raise RuntimeError('stop_before_any_market_data')
    monkeypatch.setattr(tushare_sync_cli, 'load_tushare_config', lambda _: SimpleNamespace(token='synthetic'))
    monkeypatch.setattr(tushare_sync_cli, 'TushareClient', StopBeforeAnyData)
    warehouse = tmp_path / 'warehouse'
    monkeypatch.setattr('sys.argv', ['qsys-tushare-sync', '--warehouse', str(warehouse),
        '--service-runs', str(tmp_path / 'runs'), '--dividend-sync', '--dividend-initial-start', DAY.isoformat(),
        '--late-minute-work-root', str(work), '--late-minute-win-transport', 'gateway',
        '--late-minute-win-known-hosts', str(tmp_path / 'hosts'),
        '--dividend-win-script-source', str(tmp_path / 'approved.py'), '--dividend-cash-source', 'tushare'])
    with pytest.raises(RuntimeError, match='stop_before_any_market_data'):
        tushare_sync_cli.main()
    assert constructors == [{}, {'max_retries': 1, 'timeout': 10.0}]
    assert marker.is_file() and not (marker.parent / 'last-imported.json').exists()
    assert not warehouse.exists()


def test_pure_stock_zero_cash_confirmed_by_both_sources(tmp_path):
    """#869：603596.SH 类纯送转实施行（cash_div_tax=None, pay_date=None, 双源送转比例一致且 QMT 现金为 0）确认入库 0.0。"""
    from qsys.data.pipeline.dividend_sync import select_tushare_cash
    fresh = pl.DataFrame({
        'symbol': ['603596.SH'],
        'ex_date': [date(2026, 11, 10)],
        'cash_per_share': [0.0],
        'stock_per_share': [0.42],
        'rights_per_share': [0.0],
        'rights_price': [0.0],
    })
    client = cash_client(None, extra={
        'cash_div': None, 'cash_div_tax': None,
        'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42,
        'pay_date': None,
    })
    accepted, deferred = select_tushare_cash(
        fresh, client=client, audit_dir=tmp_path, run_id='pure-stock', qmt_sha256='a' * 64)
    assert deferred == []
    assert accepted['cash_per_share'].to_list() == [0.0]
    assert accepted['stock_per_share'].to_list() == [0.42]
    records = [json.loads(line) for line in (tmp_path / 'cash-source.jsonl').read_text().splitlines()]
    assert any(r.get('pure_stock_zero_cash_confirmed') is True for r in records)
    assert records[-1]['status'] == 'accepted'


@pytest.mark.parametrize('qmt_cash,qmt_stock,extra', [
    # QMT 侧有现金：不可静默归零
    (0.10, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': None}),
    # Tushare cash_div 非零
    (0.0, 0.42, {'cash_div': 0.05, 'cash_div_tax': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': None}),
    # Tushare cash_div 为 bool False（不能当作 0.0）
    (0.0, 0.42, {'cash_div': False, 'cash_div_tax': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': None}),
    # Tushare 有派息日 pay_date
    (0.0, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': '20261110'}),
    # 双源送转比例不一致
    (0.0, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': 0.50, 'stk_bo_rate': None, 'stk_co_rate': 0.50, 'pay_date': None}),
    # Tushare stk_bo_rate + stk_co_rate != stk_div
    (0.0, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': 0.42, 'stk_bo_rate': 0.10, 'stk_co_rate': 0.42, 'pay_date': None}),
    # stk_bo_rate 与 stk_co_rate 全为 None
    (0.0, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': None, 'pay_date': None}),
    # stk_div 非有限数或字符串
    (0.0, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': float('nan'), 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': None}),
    (0.0, 0.42, {'cash_div': None, 'cash_div_tax': None, 'stk_div': '0.42', 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': None}),
])
def test_pure_stock_zero_cash_rejects_any_inconsistent_or_missing_evidence(tmp_path, qmt_cash, qmt_stock, extra):
    """#869：任一双源一致性条件不满足时仍必须 fail-closed 暂缓为 cash_value_missing。"""
    from qsys.data.pipeline.dividend_sync import select_tushare_cash
    fresh = pl.DataFrame({
        'symbol': ['603596.SH'],
        'ex_date': [date(2026, 11, 10)],
        'cash_per_share': [qmt_cash],
        'stock_per_share': [qmt_stock],
        'rights_per_share': [0.0],
        'rights_price': [0.0],
    })
    accepted, deferred = select_tushare_cash(
        fresh, client=cash_client(None, extra=extra), audit_dir=tmp_path,
        run_id='neg', qmt_sha256='b' * 64)
    assert accepted.is_empty()
    assert deferred == [{'symbol': '603596.SH', 'ex_date': '2026-11-10', 'issue': 'cash_value_missing'}]


def test_import_window_splits_regular_gap_and_deferred_gap(tmp_path):
    """#869：max_deferred_gap_days 只放宽 deferred_cash 回查，绝不放宽 previous 主断流 31 天上限。"""
    from qsys.data.pipeline.dividend_sync import validate_max_deferred_gap_days
    checkpoint = tmp_path / 'last-imported.json'
    start = date(2026, 10, 28)
    # 生产真实场景：previous=2026-12-11（正常 3 天），deferred=2026-11-10（34 天 > 31）
    checkpoint.write_text(json.dumps({
        'protocol': 'qsys-dividend-import-v1',
        'initial_start': start.isoformat(),
        'end': '2026-12-11',
        'deferred_cash': [{'symbol': '603596.SH', 'ex_date': '2026-11-10', 'issue': 'cash_value_missing'}],
    }))
    # 默认 31 天拒绝；显式 45 天放行
    with pytest.raises(ValueError, match='exceeds'):
        import_window(date(2026, 12, 14), start, checkpoint)
    assert import_window(date(2026, 12, 14), start, checkpoint, max_deferred_gap_days=45) == date(2026, 11, 10)

    # 主断流超 31 天（previous=2026-11-10 -> regular_start=2026-11-03，距 12-14 为 41 天）：即使 45 天也必须拒绝！
    checkpoint.write_text(json.dumps({
        'protocol': 'qsys-dividend-import-v1',
        'initial_start': start.isoformat(),
        'end': '2026-11-10',
        'deferred_cash': [{'symbol': '603596.SH', 'ex_date': '2026-11-10', 'issue': 'cash_value_missing'}],
    }))
    with pytest.raises(ValueError, match='exceeds'):
        import_window(date(2026, 12, 14), start, checkpoint, max_deferred_gap_days=45)

    # 参数边界校验：接受 31/90，拒绝 bool、< 31、> 90、非整数
    assert validate_max_deferred_gap_days(31) == 31
    assert validate_max_deferred_gap_days(90) == 90
    for bad in (True, False, 0, 30, 91, -1, '45', 45.0, None):
        with pytest.raises(ValueError, match='max_deferred_gap_days'):
            validate_max_deferred_gap_days(bad)


def test_pure_stock_edge_cases_and_audit_safety(tmp_path):
    """#869：覆盖双向单侧缺失、-0.0、超大比例拒绝、非字符串 pay_date（模拟 pd.NA）及坏 __repr__ 审计安全。"""
    from decimal import Decimal
    from qsys.data.pipeline.dividend_sync import _audit_value, select_tushare_cash

    class BadRepr:
        def __repr__(self):
            raise RuntimeError('boom')

    class AmbiguousNA:
        def __eq__(self, other):
            raise TypeError('boolean value of NA is ambiguous')

    assert _audit_value(BadRepr()) == {'non_json_value': '<unrepresentable>', 'type': 'BadRepr'}
    assert _audit_value(Decimal('0.42')) == {'non_json_value': "Decimal('0.42')", 'type': 'Decimal'}

    # 反向单侧缺失（stk_bo_rate=0.3, stk_co_rate=None）+ cash_div=-0.0 + pay_date="" 合法通过并规范为 0.0
    fresh_ok = pl.DataFrame({
        'symbol': ['603596.SH'], 'ex_date': [date(2026, 11, 10)],
        'cash_per_share': [0.0], 'stock_per_share': [0.3], 'rights_per_share': [0.0], 'rights_price': [0.0],
    })
    (tmp_path / 'ok').mkdir()
    acc, defd = select_tushare_cash(
        fresh_ok,
        client=cash_client(None, extra={'cash_div': -0.0, 'stk_div': 0.3, 'stk_bo_rate': 0.3, 'stk_co_rate': None, 'pay_date': ''}),
        audit_dir=tmp_path / 'ok', run_id='rev', qmt_sha256='c' * 64)
    assert defd == [] and acc['cash_per_share'].to_list() == [0.0]

    # 超大比例（1000.0 > 10.0）与 pay_date 为 AmbiguousNA（模拟 pd.NA）或空白串均安全暂缓不抛异常
    for idx, (qmt_s, ex) in enumerate([
        (1000.0, {'cash_div': None, 'stk_div': 1000.0, 'stk_bo_rate': 1000.0, 'stk_co_rate': 0.0, 'pay_date': None}),
        (0.42, {'cash_div': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': AmbiguousNA()}),
        (0.42, {'cash_div': None, 'stk_div': 0.42, 'stk_bo_rate': None, 'stk_co_rate': 0.42, 'pay_date': '   '}),
    ]):
        d = tmp_path / f'neg-{idx}'
        d.mkdir()
        fresh_n = pl.DataFrame({
            'symbol': ['603596.SH'], 'ex_date': [date(2026, 11, 10)],
            'cash_per_share': [0.0], 'stock_per_share': [qmt_s], 'rights_per_share': [0.0], 'rights_price': [0.0],
        })
        acc_n, defd_n = select_tushare_cash(
            fresh_n, client=cash_client(None, extra=ex), audit_dir=d, run_id=f'n-{idx}', qmt_sha256='d' * 64)
        assert acc_n.is_empty() and defd_n[0]['issue'] == 'cash_value_missing'


@pytest.mark.parametrize('val', ['30', '91', '0', '-1', 'abc'])
def test_cli_max_deferred_gap_days_requires_dividend_sync_and_valid_bounds(monkeypatch, capsys, val):
    from qsys.data import tushare_sync_cli
    monkeypatch.setattr('sys.argv', ['qsys-tushare-sync', '--dividend-max-deferred-gap-days', '45'])
    with pytest.raises(SystemExit) as exc:
        tushare_sync_cli.main()
    assert exc.value.code == 2
    assert '--dividend-max-deferred-gap-days requires --dividend-sync' in capsys.readouterr().err

    monkeypatch.setattr('sys.argv', [
        'qsys-tushare-sync', '--dividend-sync', '--dividend-initial-start', DAY.isoformat(),
        '--late-minute-win-transport', 'gateway', '--late-minute-win-known-hosts', '/tmp/kh',
        '--dividend-win-script-source', '/tmp/s.py', '--dividend-max-deferred-gap-days', val,
    ])
    with pytest.raises(SystemExit) as exc2:
        tushare_sync_cli.main()
    assert exc2.value.code == 2


def test_split_dividend_windows_bounds_and_validation():
    """#871：窗口切分覆盖单日、31 天、32 天、34 天、90 天边界，并拒绝非法输入。"""
    from datetime import datetime
    from qsys.data.pipeline.dividend_sync import split_dividend_windows

    assert split_dividend_windows(date(2026, 11, 10), date(2026, 11, 10)) == [
        (date(2026, 11, 10), date(2026, 11, 10)),
    ]
    assert split_dividend_windows(date(2026, 11, 10), date(2026, 12, 11)) == [
        (date(2026, 11, 10), date(2026, 12, 11)),
    ]
    assert split_dividend_windows(date(2026, 11, 10), date(2026, 12, 12)) == [
        (date(2026, 11, 10), date(2026, 12, 11)),
        (date(2026, 12, 12), date(2026, 12, 12)),
    ]
    # #869/#871 真实 34 天复现窗口
    assert split_dividend_windows(date(2026, 11, 10), date(2026, 12, 14)) == [
        (date(2026, 11, 10), date(2026, 12, 11)),
        (date(2026, 12, 12), date(2026, 12, 14)),
    ]
    # 90 天窗口拆为 3 段，且每段 <= 31 天
    segs_90 = split_dividend_windows(date(2026, 9, 15), date(2026, 12, 14))
    assert segs_90 == [
        (date(2026, 9, 15), date(2026, 10, 16)),
        (date(2026, 10, 17), date(2026, 11, 17)),
        (date(2026, 11, 18), date(2026, 12, 14)),
    ]
    assert all((e - s).days <= 31 for s, e in segs_90)

    with pytest.raises(ValueError, match="not exceed"):
        split_dividend_windows(date(2026, 12, 14), date(2026, 12, 13))
    with pytest.raises(ValueError, match="date instances"):
        split_dividend_windows(datetime(2026, 11, 10), date(2026, 12, 14))
    for bad_span in (0, -1, 32, True, False, "31", 31.0):
        with pytest.raises(ValueError, match="max_span_days"):
            split_dividend_windows(date(2026, 11, 10), date(2026, 12, 14), max_span_days=bad_span)


def _seed_instruments(warehouse):
    instruments = pl.from_arrow(schema.INSTRUMENTS.empty_table())
    instruments = pl.DataFrame({"symbol": SYMBOLS}).join(instruments, on="symbol", how="left")
    warehouse.write("instruments", instruments.to_arrow().cast(schema.INSTRUMENTS))


def _make_gateway_enforcing_transport(tmp_path, script, fetch_fn, *, fail_on_segment=None, fail_stage=None):
    """复刻并直接调用 deploy/windows/data_gateway.py 的真实校验逻辑。"""
    import base64
    import hashlib
    import importlib.util

    from pathlib import Path
    repo_gw = Path(__file__).resolve().parents[2] / "deploy" / "windows" / "data_gateway.py"
    spec = importlib.util.spec_from_file_location("data_gateway_under_test", repo_gw)
    gw = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gw)

    script_sha = hashlib.sha256(script.read_bytes()).hexdigest()
    calls: list[tuple] = []
    manifests: dict[str, bytes] = {}
    bundles: dict[str, Path] = {}

    def _encode_cmd(op: str, **fields) -> str:
        payload = json.dumps({"op": op, **fields}, separators=(",", ":"), ensure_ascii=True)
        return "qsys-data " + base64.urlsafe_b64encode(payload.encode()).decode()

    class GatewayTransport:
        probe_count = 0

        def probe(self):
            self.probe_count += 1
            gw.request(_encode_cmd("probe"))
            return {"scripts": {"dividend": script_sha}}

        def prepare(self, job, manifest):
            seg_idx = len([c for c in calls if c[0] == "prepare"]) + 1
            calls.append(("prepare", job))
            gw.request(_encode_cmd("prepare", job=job))
            if job in manifests:
                raise ValueError("duplicate immutable dividend job")
            data = manifest.read_bytes()
            gw.request(_encode_cmd("put", job=job, size=len(data), sha256=hashlib.sha256(data).hexdigest()))
            gw.validate_manifest(data)
            if fail_on_segment == seg_idx and fail_stage == "prepare":
                raise RuntimeError("injected prepare failure")
            manifests[job] = data

        def run_snapshot(self, job, script_path, run_id, start, end, *, timeout):
            seg_idx = len([c for c in calls if c[0] == "run"]) + 1
            calls.append(("run", job, run_id, start, end))
            assert timeout == 900
            req = gw.request(_encode_cmd(
                "run", job=job, sha256=script_sha, run_id=run_id,
                start=start.isoformat(), end=end.isoformat(),
            ))
            # 严格执行 data_gateway.py:204-217 窗口与 manifest 校验
            assert req["job"] == f"dividend_{end:%Y%m%d}_{run_id}"
            assert start <= end and (end - start).days <= 31, f"gateway rejects >31d: {start}..{end}"
            gw.validate_manifest(manifests[job], start=start, end=end)
            lines = manifests[job].decode("utf-8").splitlines()[1:]
            assert lines == [f"{s},{end.isoformat()}" for s in SYMBOLS]
            if fail_on_segment == seg_idx and fail_stage == "run":
                raise TimeoutError("injected run failure")
            out = tmp_path / f"win_{run_id}"
            export(SYMBOLS, out / "snapshot", start, end, fetch_fn)
            bundle_dir = out / "bundle"
            bundle_snapshot(out / "snapshot", bundle_dir, SYMBOLS, start, end, run_id)
            if fail_on_segment == seg_idx and fail_stage == "validate":
                (bundle_dir / "events.parquet").write_bytes(b"corrupted")
            bundles[job] = bundle_dir

        def receive(self, job, destination):
            seg_idx = len([c for c in calls if c[0] == "receive"]) + 1
            calls.append(("receive", job))
            if fail_on_segment == seg_idx and fail_stage == "receive":
                raise OSError("injected receive failure")
            shutil.copytree(bundles[job], destination)

    return GatewayTransport(), calls


def test_segmented_sync_34d_and_90d_with_tushare_cash_and_real_gateway_contract(warehouse, tmp_path):
    """#871：34 天（2 段）含 Tushare 现金选源与 90 天（3 段）全空事件均通过真实网关契约校验。"""
    import hashlib
    _seed_instruments(warehouse)
    script = tmp_path / "approved.py"
    script.write_text("# approved test script")

    # 34 天场景：previous=2026-12-11，deferred=2026-11-10，day=2026-12-14
    work = tmp_path / "work34"
    (work / "dividends").mkdir(parents=True)
    checkpoint = work / "dividends" / "last-imported.json"
    checkpoint.write_text(json.dumps({
        "protocol": "qsys-dividend-import-v1",
        "initial_start": "2026-10-28",
        "end": "2026-12-11",
        "cash_source": "tushare",
        "deferred_cash": [{"symbol": "600017.SH", "ex_date": "2026-11-10", "issue": "cash_value_missing"}],
    }))

    def multi_seg_source(symbol, start_time="", end_time="", **_):
        if symbol == "600017.SH" and start_time <= "20261110" <= end_time:
            return pd.DataFrame([dict(interest=0.05, stockBonus=0.1, stockGift=0.0,
                                      allotNum=0.0, allotPrice=0.0, dr=1.02)], index=["20261110"])
        if symbol == "000001.SZ" and start_time <= "20261214" <= end_time:
            return pd.DataFrame([dict(interest=0.12, stockBonus=0.0, stockGift=0.0,
                                      allotNum=0.0, allotPrice=0.0, dr=1.01)], index=["20261214"])
        return pd.DataFrame()

    transport, calls = _make_gateway_enforcing_transport(tmp_path / "gw34", script, multi_seg_source)
    added = sync_dividends(
        warehouse, date(2026, 12, 14), initial_start=date(2026, 10, 28),
        work_root=work, transport=transport, script=script, run_id="rec-34d",
        cash_source="tushare", cash_client=cash_client(0.08),
        max_deferred_gap_days=45,
    )
    assert added == 2
    assert transport.probe_count == 1
    run_calls = [c for c in calls if c[0] == "run"]
    assert [(c[2], c[3], c[4]) for c in run_calls] == [
        ("rec-34d_s1", date(2026, 11, 10), date(2026, 12, 11)),
        ("rec-34d_s2", date(2026, 12, 12), date(2026, 12, 14)),
    ]

    # 核对合并 6 列 parquet、checkpoint 审计与每段原始 7 列 source_bundle_sha256
    work_dir = work / "dividends" / "dividend_20261214_rec-34d"
    merged_path = work_dir / "bundle" / "events.parquet"
    merged_table = pq.read_table(merged_path)
    assert merged_table.schema.equals(schema.CORPORATE_ACTIONS)
    assert merged_table.num_rows == 2
    merged_sha = hashlib.sha256(merged_path.read_bytes()).hexdigest()

    cp = json.loads(checkpoint.read_text())
    assert cp["bundle_sha256"] == merged_sha
    assert cp["deferred_cash"] == []
    assert cp["added"] == 2
    assert len(cp["segments"]) == 2
    for idx, seg in enumerate(cp["segments"], start=1):
        seg_raw = work_dir / f"segment_{idx:02d}" / "bundle" / "events.parquet"
        assert seg["source_bundle_sha256"] == hashlib.sha256(seg_raw.read_bytes()).hexdigest()
        assert seg["rows"] == 1
    cash_header = json.loads((work_dir / "cash-source.jsonl").read_text().splitlines()[0])
    assert cash_header["qmt_sha256"] == merged_sha
    assert cash_header["source_segments"] == cp["segments"]

    stored = WarehouseQuery(warehouse).corporate_actions().sort(["symbol", "ex_date"])
    assert stored["symbol"].to_list() == ["000001.SZ", "600017.SH"]
    assert stored["cash_per_share"].to_list() == [0.08, 0.08]

    # 90 天（3 段）全空事件场景：0 行合并表保留 6 列 schema 且正常推进 checkpoint
    work90 = tmp_path / "work90"
    (work90 / "dividends").mkdir(parents=True)
    cp90 = work90 / "dividends" / "last-imported.json"
    cp90.write_text(json.dumps({
        "protocol": "qsys-dividend-import-v1",
        "initial_start": "2026-09-01",
        "end": "2026-12-11",
        "deferred_cash": [{"symbol": "600017.SH", "ex_date": "2026-09-15", "issue": "cash_value_missing"}],
    }))
    t90, calls90 = _make_gateway_enforcing_transport(
        tmp_path / "gw90", script, lambda *_a, **_kw: pd.DataFrame(),
    )
    assert sync_dividends(
        warehouse, date(2026, 12, 14), initial_start=date(2026, 9, 1),
        work_root=work90, transport=t90, script=script, run_id="rec-90d",
        max_deferred_gap_days=90,
    ) == 0
    assert len([c for c in calls90 if c[0] == "run"]) == 3
    merged90 = pq.read_table(work90 / "dividends" / "dividend_20261214_rec-90d" / "bundle" / "events.parquet")
    assert merged90.schema.equals(schema.CORPORATE_ACTIONS)
    assert merged90.num_rows == 0
    cp90_after = json.loads(cp90.read_text())
    assert cp90_after["end"] == "2026-12-14"
    assert [s["rows"] for s in cp90_after["segments"]] == [0, 0, 0]


@pytest.mark.parametrize("fail_stage,exc_type", [
    ("prepare", RuntimeError),
    ("run", TimeoutError),
    ("receive", OSError),
    ("validate", ValueError),
])
def test_segmented_sync_partial_failure_does_not_write_corporate_actions_or_advance_checkpoint(
    warehouse, tmp_path, fail_stage, exc_type,
):
    """#871：第 1 段成功、第 2 段在 prepare/run/validate 失败时，绝不写 corporate_actions 或推进 checkpoint。"""
    _seed_instruments(warehouse)
    script = tmp_path / "approved.py"
    script.write_text("# approved test script")
    work = tmp_path / f"work_{fail_stage}"
    (work / "dividends").mkdir(parents=True)
    checkpoint = work / "dividends" / "last-imported.json"
    checkpoint.write_text(json.dumps({
        "protocol": "qsys-dividend-import-v1",
        "initial_start": "2026-10-28",
        "end": "2026-12-11",
        "deferred_cash": [{"symbol": "600017.SH", "ex_date": "2026-11-10", "issue": "cash_value_missing"}],
    }))
    cp_before = checkpoint.read_bytes()
    actions_before = WarehouseQuery(warehouse).corporate_actions()

    def seg1_has_event(symbol, start_time="", end_time="", **_):
        if symbol == "600017.SH" and start_time <= "20261110" <= end_time:
            return pd.DataFrame([dict(interest=0.05, stockBonus=0.0, stockGift=0.0,
                                      allotNum=0.0, allotPrice=0.0, dr=1.01)], index=["20261110"])
        return pd.DataFrame()

    transport, calls = _make_gateway_enforcing_transport(
        tmp_path / f"gw_{fail_stage}", script, seg1_has_event,
        fail_on_segment=2, fail_stage=fail_stage,
    )
    with pytest.raises(exc_type):
        sync_dividends(
            warehouse, date(2026, 12, 14), initial_start=date(2026, 10, 28),
            work_root=work, transport=transport, script=script, run_id=f"fail-{fail_stage}",
            max_deferred_gap_days=45,
        )

    assert checkpoint.read_bytes() == cp_before
    assert WarehouseQuery(warehouse).corporate_actions().equals(actions_before)
    work_dir = work / "dividends" / f"dividend_20261214_fail-{fail_stage}"
    assert (work_dir / "requested.json").exists()
    assert (work_dir / "segment_01" / "requested.json").exists()
    # 同 run_id 禁止重放
    with pytest.raises(FileExistsError):
        sync_dividends(
            warehouse, date(2026, 12, 14), initial_start=date(2026, 10, 28),
            work_root=work, transport=transport, script=script, run_id=f"fail-{fail_stage}",
            max_deferred_gap_days=45,
        )


@pytest.mark.parametrize("cash_source", ["qmt", "tushare"])
@pytest.mark.parametrize("bad_run_id", ["a" * 98, "bad/id", "bad id", ""])
def test_segmented_sync_rejects_invalid_or_overlong_run_id_before_any_rpc_or_mkdir(
    warehouse, tmp_path, bad_run_id, cash_source,
):
    """#871：派生 seg_run_id 超 100 字符或含非法字符时，在任何 policy 落盘/probe/RPC/mkdir 前 fail-closed 拒绝。"""
    _seed_instruments(warehouse)
    script = tmp_path / "approved.py"
    script.write_text("# approved test script")
    work = tmp_path / "work"
    (work / "dividends").mkdir(parents=True)
    (work / "dividends" / "last-imported.json").write_text(json.dumps({
        "protocol": "qsys-dividend-import-v1",
        "initial_start": "2026-10-28",
        "end": "2026-12-11",
        "deferred_cash": [{"symbol": "600017.SH", "ex_date": "2026-11-10", "issue": "cash_value_missing"}],
    }))

    class MustNotCallTransport:
        def probe(self):
            raise AssertionError("probe must not be called for invalid run_id")

    with pytest.raises(ValueError, match="identity"):
        sync_dividends(
            warehouse, date(2026, 12, 14), initial_start=date(2026, 10, 28),
            work_root=work, transport=MustNotCallTransport(), script=script,
            run_id=bad_run_id, cash_source=cash_source,
            cash_client=cash_client(0.08) if cash_source == "tushare" else None,
            max_deferred_gap_days=45,
        )
    # 除了预设的 last-imported.json 外，不得创建 cash-source-policy.json 或任何 job 目录
    assert [p.name for p in (work / "dividends").iterdir()] == ["last-imported.json"]


def test_merge_and_persist_segments_rejects_cross_segment_duplicate_keys(tmp_path):
    """#871：跨段出现重复 (symbol, ex_date) 时 fail-closed 拒绝且不落盘合并文件。"""
    from qsys.data.pipeline.dividend_sync import _merge_and_persist_segments

    row = pl.DataFrame({
        "symbol": ["600017.SH"],
        "ex_date": [date(2026, 11, 10)],
        "cash_per_share": [0.05],
        "stock_per_share": [0.1],
        "rights_per_share": [0.0],
        "rights_price": [0.0],
    })
    out = tmp_path / "bundle" / "events.parquet"
    with pytest.raises(ValueError, match="duplicate incoming dividend event"):
        _merge_and_persist_segments([row, row], out)
    assert not out.exists()
