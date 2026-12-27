"""D-7：竞价 tick 采集失败必须让归档以失败退出，而不是只打日志。"""

from __future__ import annotations

from argparse import Namespace
import json
import sys
from datetime import date, datetime
from types import SimpleNamespace

import polars as pl
import pytest

from qsys.data.pipeline.auction import ImportResult
from qsys.data import schema
from qsys.data import daily_archive_cli as daily_archive

DAY = date(2026, 9, 16)
ARGS = Namespace(win_root="C:/qsys/daily", win_host="Administrator@win",
                 win_python="python", win_auction_script="auction.py", work_root="var")
WANTED = pl.DataFrame({"symbol": ["600036.SH"], "dt": [DAY]})


def test_archive_uses_direct_current_instruments_without_overwriting_warehouse(monkeypatch, tmp_path):
    from qsys.data.pipeline.tushare_reference import ingest_instruments
    from qsys.data.storage import Warehouse

    def basic(symbols, listed, delisted):
        return pl.DataFrame({"ts_code": symbols, "name": symbols,
                             "list_date": listed, "delist_date": delisted},
                            schema_overrides={"delist_date": pl.Utf8})

    old = basic(["000016.SZ"], ["19920327"], [None])
    wh = Warehouse(tmp_path / "warehouse")
    ingest_instruments(SimpleNamespace(stock_basic=lambda status: old if status == "L" else old.clear()),
                       wh, date(2026, 10, 22))
    original = wh.path_for("instruments").read_bytes()
    listed = basic(["000001.SZ", "301999.SZ"], ["19910403", "20261023"], [None, None])
    retired = basic(["000016.SZ"], ["19920327"], ["20261023"])
    calls = []
    def stock_basic(status):
        calls.append(status)
        return {"L": listed, "D": retired}[status]
    monkeypatch.setattr(daily_archive, "load_tushare_config", lambda _: SimpleNamespace(token="test"))
    monkeypatch.setattr(daily_archive, "TushareProvider", lambda _: SimpleNamespace(stock_basic=stock_basic))
    current = daily_archive._archive_instruments("unused", date(2026, 10, 23))
    assert calls == ["L", "D"]
    assert current.filter(pl.col("symbol") == "000016.SZ")["delist_date"].item() == date(2026, 10, 23)
    assert current["as_of"].unique().to_list() == [date(2026, 10, 23)]
    assert wh.path_for("instruments").read_bytes() == original
    wanted = daily_archive._full_market_stock_days(
        current, [date(2026, 10, 22), date(2026, 10, 23)], {"main", "gem"},
    )
    assert wanted.filter(pl.col("symbol") == "000016.SZ")["dt"].to_list() == [date(2026, 10, 22)]
    assert wanted.filter(pl.col("symbol") == "301999.SZ")["dt"].to_list() == [date(2026, 10, 23)]


def test_candidate_and_held_supplements_do_not_reintroduce_retired_stock_days():
    instruments = pl.DataFrame({"symbol": ["000016.SZ"], "delist_date": [date(2026, 10, 23)]})
    days = pl.DataFrame({"symbol": ["000016.SZ", "000016.SZ", "600999.SH"],
                         "dt": [date(2026, 10, 22), date(2026, 10, 23), date(2026, 10, 23)]})
    result = daily_archive._before_delisting(days, instruments)
    assert result.rows() == [("000016.SZ", date(2026, 10, 22)), ("600999.SH", date(2026, 10, 23))]


def test_empty_current_master_is_not_replaced_by_stale_warehouse(monkeypatch):
    monkeypatch.setattr(daily_archive, "load_tushare_config", lambda _: SimpleNamespace(token="test"))
    monkeypatch.setattr(daily_archive, "TushareProvider", lambda _: SimpleNamespace(stock_basic=lambda _: pl.DataFrame()))
    monkeypatch.setattr(daily_archive.WarehouseQuery, "instruments", lambda _: pytest.fail("stale fallback"))
    with pytest.raises(RuntimeError, match="返回空主表"):
        daily_archive._archive_instruments("unused", date(2026, 10, 23))


def test_archive_uses_current_delisting_for_auction_full_market_and_supplements(monkeypatch, tmp_path):
    from qsys.core.calendar import AShareCalendar
    current_day = date(2026, 10, 23)
    prior = date(2026, 10, 22)
    monkeypatch.setattr(daily_archive, "datetime", SimpleNamespace(now=lambda: datetime(2026, 10, 23, 16)))
    monkeypatch.setattr(daily_archive, "load_trading_calendar", lambda _: AShareCalendar([prior, current_day]))
    monkeypatch.setattr(daily_archive, "load_tushare_config", lambda _: SimpleNamespace(token="test"))
    monkeypatch.setattr(daily_archive, "sync_premarket_suspensions", lambda *a, **kw: SimpleNamespace(
        row_count=0, detail="test", accepted=True, unresolved_ids=(), observation_id="fixture"))
    snapshot = pl.DataFrame({"symbol": ["000016.SZ", "600036.SH"], "board": ["main", "main"],
                             "list_date": [date(1992, 3, 27), date(2002, 4, 9)],
                             "delist_date": [current_day, None]})
    def fresh(config, observed_on):
        assert observed_on == current_day
        return snapshot
    monkeypatch.setattr(daily_archive, "_archive_instruments", fresh)
    monkeypatch.setattr(daily_archive.WarehouseQuery, "instruments", lambda _: pytest.fail("stale master"))
    candidates = pl.DataFrame({"symbol": ["000016.SZ", "000016.SZ", "600036.SH"],
                               "dt": [prior, current_day, current_day]})
    monkeypatch.setattr(daily_archive, "candidate_stock_days", lambda *a, **k: candidates)
    monkeypatch.setattr(daily_archive, "_paper_fills", lambda *a: pl.DataFrame())
    monkeypatch.setattr(daily_archive, "held_stock_days", lambda *a, **k: candidates)
    monkeypatch.setattr(daily_archive, "drop_suspended", lambda _, days: days)
    captured = {}
    def auction(args, wh, wanted, *a):
        captured["auction"] = wanted
        return True
    def missing(wh, wanted):
        captured["minute"] = wanted
        return wanted.clear()
    monkeypatch.setattr(daily_archive, "_archive_auction", auction)
    monkeypatch.setattr(daily_archive, "missing_stock_days", missing)
    monkeypatch.setattr(daily_archive, "_check_minute_days", lambda *a: 0)
    monkeypatch.setattr(daily_archive, "_publish_canonical_minutes", lambda *a: None)
    assert daily_archive.main(["--warehouse", str(tmp_path / "wh"), "--config", "unused",
                               "--record-root", str(tmp_path / "records")]) == 0
    for wanted in captured.values():
        assert ("000016.SZ", current_day) not in wanted.rows()
        assert ("000016.SZ", prior) in wanted.rows()
        assert ("600036.SH", current_day) in wanted.rows()


def _archive(monkeypatch, tmp_path, *, missing=WANTED, run=None, imported=ImportResult(1, 10, 0)):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(daily_archive, "missing_auction_days", lambda wh, wanted: missing)
    monkeypatch.setattr(daily_archive, "run", run or (lambda *a, **k: "完成"))
    monkeypatch.setattr(daily_archive, "import_auction_ticks", lambda *a, **k: imported)
    return daily_archive._archive_auction(ARGS, None, WANTED, ["ssh"], "key", "20260916")


def test_nothing_missing_is_ok(monkeypatch, tmp_path):
    assert _archive(monkeypatch, tmp_path, missing=WANTED.clear()) is True


def test_successful_download_and_import_is_ok(monkeypatch, tmp_path):
    assert _archive(monkeypatch, tmp_path) is True


def test_windows_failure_is_reported(monkeypatch, tmp_path):
    def boom(*args, **kwargs):
        raise RuntimeError("Windows 下载竞价 tick 失败 (rc=1)")
    assert _archive(monkeypatch, tmp_path, run=boom) is False


def test_import_errors_are_reported(monkeypatch, tmp_path):
    assert _archive(monkeypatch, tmp_path, imported=ImportResult(1, 0, 1)) is False


def test_auction_failure_turns_success_into_failure():
    assert daily_archive._exit_code(0, auction_ok=False) == 1
    assert daily_archive._exit_code(0, auction_ok=True) == 0
    assert daily_archive._exit_code(1, auction_ok=True) == 1


def test_minute_manifest_includes_paper_holdings(tmp_path):
    import sqlite3

    store = tmp_path / "workbench.sqlite3"
    with sqlite3.connect(store) as conn:
        conn.execute("CREATE TABLE paper_fills (id INTEGER PRIMARY KEY, account_id TEXT, "
                     "order_id TEXT, symbol TEXT, side TEXT, qty INTEGER, price REAL, "
                     "fee REAL, filled_at TEXT)")
        conn.execute("INSERT INTO paper_fills (account_id, order_id, symbol, side, qty, price, "
                     "fee, filled_at) VALUES ('a', 'o1', '001399.SZ', 'buy', 2000, 23.84, "
                     "14.78, '2026-09-15T09:30:03')")
    fills = daily_archive._paper_fills(store)
    held = daily_archive.held_stock_days(fills, DAY, DAY, [DAY])
    wanted = daily_archive._minute_wanted(WANTED.clear(), WANTED, held)
    assert sorted(wanted["symbol"].to_list()) == ["001399.SZ", "600036.SH"]


def test_late_listing_convergence_can_restrict_the_minute_manifest():
    wanted = pl.DataFrame({
        "symbol": ["600036.SH", "920157.BJ", "300001.SZ"],
        "dt": [DAY, DAY, DAY],
    })
    restricted, requested = daily_archive._restrict_minute_symbols(
        wanted, " 920157.BJ,300001.SZ,920157.BJ "
    )
    assert requested == {"920157.BJ", "300001.SZ"}
    assert restricted["symbol"].to_list() == ["920157.BJ", "300001.SZ"]
    unchanged, requested = daily_archive._restrict_minute_symbols(wanted, "")
    assert requested == set()
    assert unchanged.equals(wanted)


def test_missing_paper_store_is_not_an_error(tmp_path):
    assert daily_archive._paper_fills(tmp_path / "absent.sqlite3").height == 0


def test_full_market_stock_days_respect_board_and_listing_boundaries():
    instruments = pl.DataFrame({
        "symbol": ["600001.SH", "300001.SZ", "920001.BJ", "200001.SZ"],
        "board": ["main", "gem", "bse", "b_share"],
        "list_date": [date(2026, 9, 15), date(2026, 9, 17), None, None],
        "delist_date": [None, None, date(2026, 9, 17), None],
    })
    got = daily_archive._full_market_stock_days(
        instruments,
        [date(2026, 9, 16), date(2026, 9, 17)],
        {"main", "gem", "bse"},
    )
    # 920001.BJ 在 delist_date（9-17）当天不交易，不进分钟采集清单。
    assert got.rows() == [
        ("600001.SH", date(2026, 9, 16)),
        ("920001.BJ", date(2026, 9, 16)),
        ("300001.SZ", date(2026, 9, 17)),
        ("600001.SH", date(2026, 9, 17)),
    ]


def test_delist_day_is_excluded_from_minute_manifest():
    """2026-10-19 现场：601059/601198 当日退市，QMT 空结果曾被判为未知空。"""
    instruments = pl.DataFrame({
        "symbol": ["601059.SH", "601198.SH", "600000.SH"],
        "board": ["main", "main", "main"],
        "list_date": [date(2023, 2, 1), date(2015, 2, 26), None],
        "delist_date": [date(2026, 10, 19), date(2026, 10, 19), None],
    })
    got = daily_archive._full_market_stock_days(
        instruments, [date(2026, 10, 16), date(2026, 10, 19)], {"main"},
    )
    assert got.rows() == [
        ("600000.SH", date(2026, 10, 16)),
        ("601059.SH", date(2026, 10, 16)),
        ("601198.SH", date(2026, 10, 16)),
        ("600000.SH", date(2026, 10, 19)),
    ]


def test_no_missing_rerun_republishes_the_whole_wanted_range():
    wanted = pl.DataFrame({
        "symbol": ["600001.SH", "600001.SH"],
        "dt": [date(2026, 9, 21), date(2026, 9, 30)],
    })
    assert daily_archive._wanted_date_range(wanted, DAY) == (
        date(2026, 9, 21), date(2026, 9, 30)
    )


def test_known_minute_difference_does_not_hide_blocking_issues():
    from qsys.data.quality.minute_rules import MinuteIssue

    known = MinuteIssue("920055.BJ", date(2026, 9, 21), "high_vs_daily", "x", "D-24")
    blocking = MinuteIssue("600001.SH", DAY, "high_vs_daily", "y")
    got_blocking, got_known = daily_archive._split_minute_issues([known, blocking])
    assert got_blocking == [blocking]
    assert got_known == [known]


def test_shared_minute_gate_blocks_unknown_but_not_d24(monkeypatch):
    from qsys.data.quality.minute_rules import MinuteIssue

    known = MinuteIssue("920055.BJ", date(2026, 9, 21), "high_vs_daily", "x", "D-24")
    blocking = MinuteIssue("600001.SH", DAY, "high_vs_daily", "y")
    monkeypatch.setattr(
        daily_archive, "check_minute_bars",
        lambda warehouse, day: [known, blocking],
    )

    class Run:
        def __init__(self):
            self.steps = []

        def add_step(self, *args, **kwargs):
            self.steps.append((args, kwargs))

    run = Run()
    assert daily_archive._check_minute_days(None, [DAY], run) == 1
    assert run.steps[0][1]["status"] == daily_archive.FAILED
    assert "已知差异 1" in run.steps[0][1]["detail"]


def test_structured_minute_progress_is_parsed_and_human_readable():
    payload = {
        "total_stock_days": 5572, "completed_stock_days": 2500,
        "downloaded_stock_days": 2490, "empty_stock_days": 10,
        "failed_symbols": 0, "parquet_files": 3,
        "last_progress_at": "2026-10-08T16:01:02+08:00",
        "estimated_remaining_seconds": 720,
    }
    got = daily_archive.parse_minute_progress(
        daily_archive.PROGRESS_PREFIX + json.dumps(payload)
    )
    assert got == payload
    detail = daily_archive.minute_progress_detail(got)
    assert "2,500/5,572" in detail and "预计剩余 12 分钟" in detail
    assert daily_archive.parse_minute_progress("普通日志") is None
    assert daily_archive.parse_minute_progress("QSYS_PROGRESS {") is None


def test_empty_results_are_split_by_authoritative_full_day_suspensions(warehouse):
    import pyarrow as pa

    warehouse.write("suspend_daily", pa.table({
        "symbol": ["600001.SH", "600002.SH", "600003.SH"],
        "dt": [DAY, DAY, DAY],
        "suspend_type": ["S", "S", "R"],
        "suspend_timing": [None, "10:00-10:30", None],
    }, schema=schema.SUSPEND_DAILY), year=DAY.year)
    authoritative, unknown = daily_archive.classify_minute_empties(warehouse, [
        {"symbol": "600001.SH", "dt": "20260916"},
        {"symbol": "600002.SH", "dt": "20260916"},
        {"symbol": "600003.SH", "dt": "20260916"},
        {"symbol": "600004.SH", "dt": "20260916"},
    ])
    assert authoritative == [("600001.SH", DAY)]
    assert unknown == [
        ("600002.SH", DAY), ("600003.SH", DAY), ("600004.SH", DAY),
    ]


def test_streaming_command_forwards_progress_without_waiting_for_exit(tmp_path):
    payload = {
        "total_stock_days": 10, "completed_stock_days": 5,
        "empty_stock_days": 0, "failed_symbols": 0, "parquet_files": 1,
        "last_progress_at": "2026-10-08T16:00:00+08:00",
        "estimated_remaining_seconds": 10,
    }
    seen = []
    result = daily_archive.run_streaming(
        [sys.executable, "-c", (
            "import json; print('QSYS_PROGRESS ' + json.dumps(" + repr(payload) + "), flush=True)"
        )],
        what="test", timeout=10, stall_timeout=5,
        on_line=lambda line: seen.append(daily_archive.parse_minute_progress(line)) or True,
    )
    assert result.returncode == 0
    assert seen == [payload]


def test_streaming_command_distinguishes_a_stall_from_process_failure():
    result = daily_archive.run_streaming(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        what="test", timeout=10, stall_timeout=1,
        on_line=lambda line: False,
    )
    assert result.returncode == 125
    assert "没有进度" in result.error


# #440：整轮编排保留真实交易日历和候选选择器，外部 I/O 用替身。
@pytest.mark.parametrize("as_of,closed", [
    ("2026-10-20T00:45:00", "2026-10-19"),
    ("2026-10-20T09:00:00", "2026-10-19"),
    ("2026-10-20T14:59:59", "2026-10-19"),
    ("2026-10-20T15:00:00", "2026-10-20"),
    ("2026-10-20T16:00:00", "2026-10-20"),
    ("2026-10-24T00:45:00", "2026-10-23"),
])
def test_archive_only_requests_closed_sessions(monkeypatch, tmp_path, as_of, closed):
    import pyarrow as pa
    from qsys.core.calendar import AShareCalendar
    from qsys.data.storage import Warehouse

    now = datetime.fromisoformat(as_of)
    last_closed = date.fromisoformat(closed)
    sessions = [date(2026, 10, d) for d in (16, 19, 20, 21, 22, 23, 26)]

    class Clock:
        @staticmethod
        def now():
            return now

    warehouse = Warehouse(tmp_path / "warehouse")
    # 每个日子都给一个首板，确保上界错误会产生真实的次日候选。
    rows = [{"symbol": "600001.SH", "dt": day, "is_first_board": True}
            for day in sessions]
    warehouse.write("daily_flags", pa.Table.from_pylist(rows, schema=schema.DAILY_FLAGS),
                    year=2026)
    instruments = pl.DataFrame({
        "symbol": ["600001.SH"], "board": ["main"],
        "list_date": [date(2020, 1, 1)],
        "delist_date": pl.Series([None], dtype=pl.Date),
    })
    monkeypatch.setattr(daily_archive, "datetime", Clock)
    monkeypatch.setattr(daily_archive, "load_trading_calendar",
                        lambda _: AShareCalendar(sessions))
    monkeypatch.setattr(daily_archive, "load_tushare_config",
                        lambda _: SimpleNamespace(token="test"))
    monkeypatch.setattr(daily_archive, "sync_premarket_suspensions",
                        lambda *a, **kw: SimpleNamespace(row_count=0, detail="test", accepted=True, unresolved_ids=(), observation_id="fixture"))
    monkeypatch.setattr(daily_archive.WarehouseQuery, "instruments", lambda _: instruments)
    monkeypatch.setattr(daily_archive, "_archive_instruments", lambda *a: instruments)
    monkeypatch.setattr(daily_archive, "_paper_fills", lambda _: pl.DataFrame({
        "account_id": ["test"], "symbol": ["600002.SH"], "side": ["buy"],
        "qty": [100], "filled_at": ["2026-10-16T09:30:00"],
    }))
    # 真实候选/持仓/全市场清单均参与合并；只隔离远端采集与质检发布 I/O。
    monkeypatch.setattr(daily_archive, "drop_suspended", lambda _, wanted: wanted)
    captures = {}

    def auction(args, wh, wanted, *unused):
        captures["auction"] = wanted
        return True

    def missing(wh, wanted):
        captures["minute"] = wanted
        return wanted.clear()

    monkeypatch.setattr(daily_archive, "_archive_auction", auction)
    monkeypatch.setattr(daily_archive, "missing_stock_days", missing)
    monkeypatch.setattr(daily_archive, "_check_minute_days", lambda *a: 0)
    monkeypatch.setattr(daily_archive, "_publish_canonical_minutes",
                        lambda wh, start, end, run: captures.update(publish=(start, end)))
    assert daily_archive.main([
        "--warehouse", str(warehouse.root), "--config", "unused.toml",
        "--record-root", str(tmp_path / "records"),
        "--paper-store", str(tmp_path / "absent.sqlite3"),
    ]) == 0
    for kind in ("auction", "minute"):
        days = captures[kind]["dt"].to_list()
        assert days
        assert max(days) == last_closed
        assert all(day <= last_closed for day in days)
    held_days = captures["minute"].filter(pl.col("symbol") == "600002.SH")["dt"].to_list()
    assert max(held_days) == last_closed
    assert captures["publish"][1] == last_closed


def test_archive_without_closed_session_skips_all_collection(monkeypatch, tmp_path):
    from qsys.core.calendar import AShareCalendar

    class Clock:
        @staticmethod
        def now():
            return datetime(2026, 10, 20, 0, 45)

    monkeypatch.setattr(daily_archive, "datetime", Clock)
    monkeypatch.setattr(daily_archive, "load_trading_calendar",
                        lambda _: AShareCalendar([date(2026, 10, 20)]))
    # 没有已收盘交易日时不得访问数据源或创建仓库分区。
    def unexpected(*args, **kwargs):
        raise AssertionError("不应采集")
    monkeypatch.setattr(daily_archive, "load_tushare_config", unexpected)
    assert daily_archive.main([
        "--warehouse", str(tmp_path / "warehouse"),
        "--record-root", str(tmp_path / "records"),
    ]) == 0
    assert not (tmp_path / "warehouse").exists()


@pytest.mark.parametrize('transfer_fails', [False, True])
def test_gateway_minute_flow_keeps_progress_protocol_and_blocks_bad_transfer(
        monkeypatch, tmp_path, transfer_fails):
    from qsys.core.calendar import AShareCalendar
    day=date(2026,10,21)
    class Clock:
        @staticmethod
        def now():return datetime(2026,10,21,20)
    monkeypatch.setattr(daily_archive,'datetime',Clock)
    monkeypatch.setattr(daily_archive,'load_trading_calendar',lambda _:AShareCalendar([day]))
    monkeypatch.setattr(daily_archive,'load_tushare_config',lambda _:SimpleNamespace(token='test'))
    monkeypatch.setattr(daily_archive,'sync_premarket_suspensions',
                        lambda *a,**kw:SimpleNamespace(row_count=0,detail='test',accepted=True,unresolved_ids=(),observation_id='fixture'))
    instruments=pl.DataFrame({'symbol':['600036.SH'],'board':['main'],
        'list_date':[date(2020,1,1)],'delist_date':pl.Series([None],dtype=pl.Date)})
    wanted=pl.DataFrame({'symbol':['600036.SH'],'dt':[day]})
    monkeypatch.setattr(daily_archive.WarehouseQuery,'instruments',lambda _:instruments)
    monkeypatch.setattr(daily_archive,'_archive_instruments',lambda *a:instruments)
    monkeypatch.setattr(daily_archive,'candidate_stock_days',lambda *a,**k:wanted)
    monkeypatch.setattr(daily_archive,'_paper_fills',lambda _:pl.DataFrame())
    monkeypatch.setattr(daily_archive,'held_stock_days',lambda *a:wanted.clear())
    monkeypatch.setattr(daily_archive,'drop_suspended',lambda q,w:w)
    monkeypatch.setattr(daily_archive,'missing_stock_days',lambda q,w:w)
    monkeypatch.setattr(daily_archive,'run',lambda *a,**k:pytest.fail('legacy transport called'))
    captured={}
    class Transport(daily_archive.WindowsDataTransport):
        def __init__(self,host,key,**kw):
            assert kw=={'component':'tushare-sync','known_hosts':'trusted-hosts'}
            self.component = 'tushare-sync'
        def probe(self):return {'protocol':1,'component':'tushare-sync'}
        def prepare(self,job,manifest):
            assert job=='minute_20261021'
            assert '600036.SH,2026-10-21' in manifest.read_text()
        def download_command(self,job,script,run_id,start,end):
            captured['run_id']=run_id
            assert start==end==day and script.is_file()
            return ['fixed-data-command']
        def receive(self,job,destination):
            if transfer_fails:raise ValueError('output hash mismatch')
            (destination/'result.json').write_text(json.dumps({
                'schema_version':1,'run_id':captured['run_id'],'empty':[],'failed':[],
                'total_stock_days':1,'completed_stock_days':1,'downloaded_stock_days':1,
                'empty_stock_days':0,'failed_symbols':0,'parquet_files':1,
                'last_progress_at':'2026-10-21T20:00:00','estimated_remaining_seconds':0}))
            return 1
    monkeypatch.setattr(daily_archive,'WindowsDataTransport',Transport)
    def stream(command,**kw):
        assert command==['fixed-data-command']
        return daily_archive.StreamResult(0,'download complete')
    monkeypatch.setattr(daily_archive,'run_streaming',stream)
    monkeypatch.setattr(daily_archive,'import_minute_bars',lambda *a,**k:ImportResult(1,241,0))
    monkeypatch.setattr(daily_archive,'_check_minute_days',lambda *a:0)
    published=[]
    monkeypatch.setattr(daily_archive,'_publish_canonical_minutes',lambda *a:published.append(True))
    source=tmp_path/'approved.py';source.write_text('approved')
    result=daily_archive.main(['--warehouse',str(tmp_path/'warehouse'),'--record-root',str(tmp_path/'records'),
        '--work-root',str(tmp_path/'work'),'--config','unused','--lookback-days','0','--skip-auction',
        '--win-transport','gateway','--win-component','tushare-sync','--win-known-hosts','trusted-hosts',
        '--win-script-source',str(source)])
    assert result==(1 if transfer_fails else 0)
    assert bool(published) is not transfer_fails


def _frozen_pool(tmp_path, **overrides):
    from qsys.research.kpl_auction_shadow.io_guard import BJ_TZ, append_premarket_chain, atomic_write_json

    root = tmp_path.resolve() / "shadow"
    frozen = datetime(2026, 9, 16, 9, tzinfo=BJ_TZ)
    payload = {
        "session": DAY.isoformat(), "prev_day": "2026-09-15", "schema_version": 1,
        "frozen_at": frozen.isoformat(), "sentiment": {"n_zt": 1},
        "pools": {"zt_only": ["000001.SZ"], "expanded": ["000001.SZ", "600036.SH"]},
        **overrides,
    }
    atomic_write_json(root, "snapshots/premarket_20260916.json", payload)
    append_premarket_chain(root, session=DAY, frozen_at=frozen, snapshot_payload=payload)
    return root


@pytest.mark.parametrize("changes", [
    {"prev_day": "2026-09-14"}, {"session": "2026-09-15"}, {"sentiment": {"n_zt": 2}},
    {"pools": {"zt_only": ["000001.SZ"], "expanded": ["600036.SH"]}},
    {"pools": {"zt_only": [], "expanded": ["000001.SZ", "000001.SZ"]}},
    {"pools": {"zt_only": ["../evil"], "expanded": ["../evil"]}},
])
def test_snapshot_rejects_inconsistent_signed_payload(tmp_path, changes):
    with pytest.raises(ValueError):
        daily_archive._snapshot_pool(_frozen_pool(tmp_path, **changes), DAY, date(2026, 9, 15), 200)


def test_snapshot_rechecks_hash_and_enforces_limit(tmp_path, monkeypatch):
    from qsys.research.kpl_auction_shadow import io_guard

    root = _frozen_pool(tmp_path)
    previous = date(2026, 9, 15)
    assert daily_archive._parser().parse_args([]).kpl_auction_snapshot_root is None
    with pytest.raises(SystemExit):
        daily_archive._parser().parse_args([
            "--kpl-auction-snapshot-root", str(root), "--include-kpl-hot-candidates",
        ])
    with pytest.raises(ValueError):
        daily_archive._snapshot_pool(root, DAY, previous, 0)
    verified = io_guard.verify_premarket_chain(root, session=DAY)
    assert verified[0]
    monkeypatch.setattr(io_guard, "verify_premarket_chain", lambda *a, **kw: verified)
    io_guard.atomic_write_json(root, "snapshots/premarket_20260916.json", {"changed": True})
    with pytest.raises(ValueError, match="发生变化"):
        daily_archive._snapshot_pool(root, DAY, previous, 200)


@pytest.mark.parametrize("outcome", ["empty", "partial", "exception", "failed"])
def test_snapshot_reports_actual_coverage_after_increment(tmp_path, monkeypatch, outcome):
    root = _frozen_pool(tmp_path, pools={
        "zt_only": ["000001.SZ"], "expanded": ["000001.SZ", "000002.SZ", "000003.SZ", "600036.SH"],
    })
    args = daily_archive._parser().parse_args([
        "--warehouse", str(tmp_path), "--kpl-auction-snapshot-root", str(root),
    ])
    instruments = pl.DataFrame({"symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "600036.SH"],
                                 "list_date": [date(2000, 1, 1)] * 4,
                                 "delist_date": [None, DAY, None, None]})
    monkeypatch.setattr(daily_archive, "drop_suspended",
                        lambda _, days: days.filter(pl.col("symbol") != "000003.SZ"))
    manifests = []

    def download(args, warehouse, wanted, *a):
        manifests.append(wanted.rows())
        if outcome == "exception":
            raise OSError("closed")
        if outcome == "partial":
            path = warehouse.path_for("auction_ticks", DAY.year)
            path.parent.mkdir(parents=True)
            pl.DataFrame({"symbol": ["000001.SZ", "600036.SH"], "bid1": [5.0, 3.0],
                          "ts": [datetime(2026, 9, 16, 9, 20), datetime(2026, 9, 16, 9, 21)]}).write_parquet(path)
        return outcome != "failed"

    monkeypatch.setattr(daily_archive, "_archive_auction", download)
    result = daily_archive._snapshot_increment(
        args, DAY, date(2026, 9, 15), ["000001.SZ"], instruments, [], "key", "fixture",
    )
    assert manifests == [[("600036.SH", DAY)]]
    assert result["warning"]
    progress = result["progress"]
    assert progress["expanded"]["eligible"] == 2
    assert progress["baseline"]["both"] == int(outcome == "partial")
    assert progress["extra"] == {"eligible": 1, "p20": 0, "p24": int(outcome == "partial"), "both": 0}


def test_snapshot_worker_reads_existing_prices_without_download(tmp_path):
    import time
    from qsys.ops.services import ServiceRun

    root = _frozen_pool(tmp_path)
    args = daily_archive._parser().parse_args([
        "--warehouse", str(tmp_path), "--kpl-auction-snapshot-root", str(root),
    ])
    symbols = ["000001.SZ", "600036.SH"]
    instruments = pl.DataFrame({"symbol": symbols, "list_date": [DAY, DAY], "delist_date": [None, None]})
    baseline = pl.DataFrame({"symbol": symbols, "dt": [DAY, DAY]})
    path = tmp_path / "auction_ticks/year=2026/part.parquet"
    path.parent.mkdir(parents=True)
    pl.DataFrame({"symbol": symbols, "ts": [datetime(2026, 9, 16, 9, 20)] * 2,
                  "bid1": [5.0, 2.0], "dt": [DAY, DAY]}).write_parquet(path)
    with ServiceRun.open(None, "daily-archive") as run:
        with run.step("扩大池") as step:
            daily_archive._archive_snapshot(args, step, [date(2026, 9, 15), DAY], baseline,
                                            instruments, [], "key", "fixture", time.monotonic())
    assert run.status == "succeeded", step.detail
    assert step.progress["expanded"]["both"] == 2
    assert step.progress["extra"]["eligible"] == 0


@pytest.mark.parametrize("source, failure", [
    ("raise SystemExit(3)", RuntimeError),
    ("print('invalid')", json.JSONDecodeError),
    ("import time; time.sleep(30)", daily_archive.subprocess.TimeoutExpired),
    ("while True: pass", daily_archive.subprocess.TimeoutExpired),
])
def test_increment_bounds_worker_failures(source, failure):
    import time

    started = time.monotonic()
    with pytest.raises(failure):
        daily_archive._run_increment([sys.executable, "-c", source], b"{}", started + 6)
    assert time.monotonic() - started < 6


def test_increment_kills_descendants_and_skips_exhausted_budget(tmp_path):
    import time

    marker = tmp_path / "late"
    child = f"import time,pathlib; time.sleep(1.6); pathlib.Path({str(marker)!r}).touch()"
    parent = f"import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',{child!r}]); time.sleep(30)"
    with pytest.raises(TimeoutError):
        daily_archive._run_increment(["must-not-start"], b"{}", time.monotonic() + 4)
    with pytest.raises(daily_archive.subprocess.TimeoutExpired):
        daily_archive._run_increment([sys.executable, "-c", parent], b"{}", time.monotonic() + 6)
    time.sleep(1)
    assert not marker.exists()


@pytest.mark.parametrize("base_ok,elapsed", [(False, 10), (True, 10), (True, 800)])
def test_snapshot_failure_preserves_baseline_exit_and_minute_publish(tmp_path, monkeypatch, base_ok, elapsed):
    from qsys.core.calendar import AShareCalendar
    from qsys.ops.services import ServiceRun

    api = daily_archive
    args = api._parser().parse_args([
        "--warehouse", str(tmp_path), "--kpl-auction-snapshot-root", str(tmp_path / "shadow"),
    ])
    monkeypatch.setattr(api, "datetime", SimpleNamespace(now=lambda: datetime(2026, 9, 16, 16)))
    monkeypatch.setattr(api, "load_trading_calendar", lambda _: AShareCalendar([date(2026, 9, 15), DAY]))
    monkeypatch.setattr(api, "load_tushare_config", lambda _: SimpleNamespace(token="test"))
    monkeypatch.setattr(api, "sync_premarket_suspensions", lambda *a, **kw: SimpleNamespace(
        row_count=0, detail="test", accepted=True, unresolved_ids=(), observation_id="fixture"))
    instruments = pl.DataFrame({"symbol": ["000001.SZ"], "board": ["main"],
                                "list_date": [date(1992, 3, 27)], "delist_date": [date(2027, 1, 1)]})
    monkeypatch.setattr(api, "_archive_instruments", lambda *a: instruments)
    days = pl.DataFrame({"symbol": ["000001.SZ"], "dt": [DAY]})
    monkeypatch.setattr(api, "candidate_stock_days", lambda *a, **kw: days)
    monkeypatch.setattr(api, "drop_suspended", lambda _, frame: frame)
    monkeypatch.setattr(api, "_paper_fills", lambda _: pl.DataFrame())
    monkeypatch.setattr(api, "held_stock_days", lambda *a: days.clear())
    monkeypatch.setattr(api, "missing_stock_days", lambda _, frame: frame.clear())
    monkeypatch.setattr(api, "_check_minute_days", lambda *a: 0)
    calls = []
    clock = iter([0, elapsed])
    monkeypatch.setattr(api, "time", SimpleNamespace(monotonic=lambda: next(clock), time=lambda: 0))

    def baseline(args, warehouse, wanted, *a):
        calls.append(wanted.rows())
        return base_ok

    def timeout(command, payload, deadline):
        calls.append((json.loads(payload)["base"], deadline))
        raise TimeoutError("fixture")

    monkeypatch.setattr(api, "_archive_auction", baseline)
    monkeypatch.setattr(api, "_run_increment", timeout)
    monkeypatch.setattr(api, "_publish_canonical_minutes", lambda *a: calls.append("published"))
    with ServiceRun.open(None, "daily-archive") as run:
        rc = api._archive(args, run)
    assert rc == (0 if base_ok else 1)
    assert run.status == ("warning" if base_ok else "failed")
    expected = [(["000001.SZ"], min(elapsed + 300, 900))] if base_ok else []
    assert calls == [days.rows(), *expected, "published"]


@pytest.mark.parametrize("arrived", [[], [0], [1], [0, 1]])
def test_snapshot_baseline_requires_every_missing_stock_day(tmp_path, monkeypatch, arrived):
    from qsys.data.storage import Warehouse

    args = daily_archive._parser().parse_args([
        "--work-root", str(tmp_path / "work"), "--kpl-auction-snapshot-root", str(tmp_path / "shadow"),
    ])
    warehouse = Warehouse(tmp_path / "wh")
    prior = date(2026, 9, 15)
    wanted = pl.DataFrame({"symbol": ["000001.SZ", "600036.SH"], "dt": [prior, DAY]})

    def receive(cmd, **kwargs):
        if cmd[0] == "scp" and "*.parquet" in cmd[-2]:
            rows = [("000002.SZ", DAY)] + [wanted.row(i) for i in arrived]
            ticks = pl.DataFrame({
                "symbol": [s for s, _ in rows], "dt": [d for _, d in rows],
                "ts": [datetime(d.year, d.month, d.day, 9, 20) for _, d in rows],
                **{name: [1] * len(rows) for name in schema.AUCTION_TICKS.names[3:]},
            })
            ticks.write_parquet(cmd[-1] + "/auction_00000.parquet")
        return ""

    monkeypatch.setattr(daily_archive, "run", receive)
    ok = daily_archive._archive_auction(args, warehouse, wanted, ["ssh"], "fixture", "20260916")
    assert ok == (len(arrived) == 2)
    assert daily_archive.missing_auction_days(warehouse, wanted).height == 2 - len(arrived)
