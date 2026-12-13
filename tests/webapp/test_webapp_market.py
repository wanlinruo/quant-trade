"""市场总览：新契约与查询层（#662，设计文档 §8.8、§10）。"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

import polars as pl
import pytest
from fastapi.testclient import TestClient

from qsys.data import schema
from qsys.live.messages import MarketOverviewSnapshot, MarketSchedule
from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.config import WebConfig
from qsys.webapp.live_kill_status import LiveKillReader
from qsys.webapp.contracts.market import MarketOverview
from qsys.webapp.queries.market import NO_DISTRIBUTION, MarketQuery

NOW = datetime(2026, 11, 17, 10, 42, 20)


def _snapshot(**over) -> MarketOverviewSnapshot:
    base = dict(
        session=date(2026, 11, 17), published_at=datetime(2026, 11, 17, 10, 42),
        indices=[], valid_stock_count=5438, advance_count=3000, decline_count=2000,
        flat_count=438, limit_up_count=54, limit_down_count=3, touched_limit_up_count=70,
        broken_board_count=16, broken_board_rate=0.2286, market_advance_ratio=0.623,
        market_median_return_1d=0.0081, market_total_money=1.2e12)
    return MarketOverviewSnapshot(**{**base, **over})


REPORT = {"session": "2026-11-17", "checked_at": "2026-11-17T09:00:05", "checked": 5441,
          "missing_in_qmt": 2, "mismatched": 1, "unbounded_equivalent": 3,
          "samples": [{"symbol": "600000.SH", "tushare": [11.11, 9.09], "qmt": [11.12, 9.09]}],
          "missing_samples": [{"symbol": "600001.SH", "tushare": [11.0, 9.0], "qmt": None},
                              {"symbol": "200001.SH", "tushare": [5.0, 4.0], "qmt": None}]}


class FakeTransport:
    def __init__(self) -> None:
        self.keys = {
            "state:market_overview": _snapshot().model_dump_json(),
            "state:market_schedule": MarketSchedule(checked_at=NOW, is_trading_day=True, is_open=True).model_dump_json(),
            "state:price_limits_check:20261117": json.dumps(REPORT),
        }
        self.calls = 0
        self.error: Exception | None = None
        self._lock = threading.Lock()

    def get_key(self, key: str):
        with self._lock:
            self.calls += 1
        if self.error:
            raise self.error
        return self.keys.get(key)


def regime_frame(rows: list[dict]) -> pl.DataFrame:
    return pl.DataFrame(rows, schema=pl.from_arrow(schema.MARKET_REGIME.empty_table()).schema)


def row(d: date, slope: float | None = 0.1) -> dict:
    return {"dt": d, "limit_up_count": 50, "index_ma20_slope_5d": slope}


def make(transport=None, rows=None, roster=frozenset({"600001.SH"}), clock=None, health=None) -> MarketQuery:
    frame = regime_frame(rows if rows is not None else [row(date(2026, 11, 17))])
    return MarketQuery(transport if transport is not None else FakeTransport(),
                       regime_source=lambda: frame, roster_source=lambda: roster,
                       now=lambda: NOW, clock=clock or (lambda: 0.0), health=health)


def test_overview_shape_and_snapshot_time_has_offset():
    body = make().overview().model_dump(mode="json")
    assert body["enabled"] is True and body["schema_version"] == 1
    snap = body["live"]["snapshot"]
    assert snap["limit_up_count"] == 54 and snap["published_at"] == "2026-11-17T10:42:00+08:00"
    assert body["live"]["stale"] is False and body["schedule"]["is_open"] is True
    MarketOverview.model_validate(body)


def test_stale_computed_at_read_time():
    q = MarketQuery(FakeTransport(), regime_source=lambda: regime_frame([]), roster_source=frozenset,
                    now=lambda: NOW + timedelta(seconds=60), clock=lambda: 0.0)
    assert q.overview().live.stale is True


def test_limit_check_pairs_and_roster_split():
    lc = make().overview().limit_check
    assert lc.samples[0].tushare.up == 11.11 and lc.samples[0].qmt.up == 11.12
    assert lc.missing_samples[0].qmt is None
    assert lc.missing_in_roster == ["600001.SH"] and lc.missing_outside_roster == ["200001.SH"]
    assert lc.missing_split_complete is True


def test_limit_check_roster_split_only_when_roster_available():
    for roster in (frozenset(), None):
        q = MarketQuery(FakeTransport(), regime_source=lambda: regime_frame([]),
                        roster_source=(lambda r=roster: r), now=lambda: NOW, clock=lambda: 0.0)
        lc = q.overview().limit_check
        assert lc.missing_in_roster is None and lc.missing_split_complete is None


def test_regime_rows_keep_nulls_and_all_columns():
    rows = [row(date(2026, 11, 13)), row(date(2026, 11, 14), None), row(date(2026, 11, 17), 0.2)]
    body = make(rows=rows).overview().model_dump(mode="json")
    assert len(body["regime"]) == 3
    day = body["regime"][1]
    assert day["dt"] == "2026-11-14" and day["index_ma20_slope_5d"] is None
    assert set(day) == set(schema.MARKET_REGIME.names)


def test_regime_sorted_ascending_and_capped_at_60():
    start = date(2026, 1, 1)
    body = make(rows=[row(start + timedelta(days=i), float(i)) for i in range(80)]).overview()
    dts = [r.dt for r in body.regime]
    assert len(dts) == 60 and dts == sorted(dts) and dts[-1] == start + timedelta(days=79)


def test_live_parts_cached_15s_single_flight():
    t, now = FakeTransport(), [0.0]
    q = make(transport=t, clock=lambda: now[0])
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda _: q.overview(), range(16)))
    assert t.calls == 3
    now[0] = 15.01
    q.overview()
    assert t.calls == 6


def test_part_failure_is_isolated_and_not_leaked():
    t = FakeTransport()
    t.error = RuntimeError("/secret/path")
    body = make(transport=t).overview()
    assert body.live is None and body.schedule is None and body.limit_check is None
    assert body.errors == {"live": "读取失败", "schedule": "读取失败", "limit_check": "读取失败"}
    assert len(body.regime) == 1
    assert "secret" not in body.model_dump_json()


def test_old_gateway_snapshot_and_no_health_keep_missing_with_reasons():
    body = make().overview()
    assert body.live.snapshot.return_distribution is None and body.index_intraday is None
    assert body.missing["return_distribution"] == NO_DISTRIBUTION and "#675" in NO_DISTRIBUTION
    assert "未配置" in body.missing["index_intraday"]


def test_distribution_and_intraday_from_gateway_and_health_store(tmp_path):
    """#675：分布直接透出网关快照；分时读观察器留存，不从当前价生成曲线。"""
    from qsys.live.messages import MarketIndexQuote
    from qsys.ops.health import HealthStore, HealthStoreReader, IndexSample
    from qsys.paper.quotes import return_distribution

    dist = return_distribution([0.01, -0.02, 0.0, 0.1], [False, False, False, True], [False] * 4)
    t = FakeTransport()
    t.keys["state:market_overview"] = _snapshot(
        valid_stock_count=4, return_distribution=dist,
        indices=[MarketIndexQuote(symbol="000001.SH", name="上证指数", price=3333.0, change_pct=0.01)],
    ).model_dump_json()
    path = tmp_path / "h.sqlite3"
    store = HealthStore(path)
    for minute, price in ((40, 3300.0), (41, 3310.0)):
        store.record_index_samples([IndexSample(datetime(2026, 11, 17, 10, minute), "000001.SH", "上证指数",
                                                price, price / 3300.0 - 1, 1e9)], now=NOW)
    store.record_index_samples([IndexSample(datetime(2026, 11, 16, 10, 0), "000001.SH", "上证指数",
                                            3200.0, 0.0, 1e9)], now=NOW)   # 前一日，不得混入
    body = make(transport=t, health=HealthStoreReader((path,))).overview()
    got = {b.label: b.count for b in body.live.snapshot.return_distribution.bins}
    assert got["涨停"] == 1 and sum(got.values()) == body.live.snapshot.return_distribution.sample_count == 4
    assert [p.price for p in body.index_intraday.points] == [3300.0, 3310.0]
    assert abs(body.index_intraday.prev_close - 3300.0) < 1e-9 and body.index_intraday.interval_seconds == 60
    assert "index_intraday" not in body.missing and "return_distribution" not in body.missing


@pytest.fixture
def client(warehouse):
    def build(market) -> TestClient:
        cfg = WebConfig()
        deps = WebappDeps(live_kill=LiveKillReader(None, None), market=market)
        return TestClient(create_app(deps, cfg))
    return build


def test_route_disabled_and_no_store(client):
    r = client(None).get("/api/app/market")
    assert r.status_code == 200 and r.json() == {"schema_version": 1, "enabled": False}
    r = client(make()).get("/api/app/market")
    assert r.headers["cache-control"] == "no-store" and r.json()["enabled"] is True


def test_board_schedule_uses_market_query_cache(warehouse, tmp_path):
    from tests.webapp.board_fixtures import build, reader
    t = FakeTransport()
    build(tmp_path)
    cfg = WebConfig()
    deps = WebappDeps(
        live_kill=LiveKillReader(None, None),
        market=make(transport=t),
        board=reader(tmp_path),
    )
    c = TestClient(create_app(deps, cfg))
    for _ in range(3):
        assert c.get("/api/app/board").json()["schedule"]["is_open"] is True
        c.get("/api/app/market")
    assert t.calls == 3


@pytest.mark.parametrize(
    ("label", "limit_up", "touched", "broken", "unknown", "raw_rate", "exp_seal", "exp_broken"),
    [
        # 1) 未曾封住：全部触板未封
        ("never_sealed", 0, 2, 2, 0, 1.0, 0.0, 1.0),
        # 2) 封后打开 + 未知混合：封板率 = 6/10 = 0.6，绝非 1 - 0.3 = 0.7
        ("opened_with_unknown", 6, 10, 3, 1, 0.3, 0.6, 0.3),
        # 3) 状态未知（含旧生产者 unknown=None）：未知不计入封板分子
        ("unknown_only_and_none", 2, 4, 0, None, 0.0, 0.5, 0.0),
        # 4) 零触板：旧快照 broken_board_rate=0.0，Web 必须归 None（不可算）
        ("zero_touched", 0, 0, 0, 0, 0.0, None, None),
        # 5) 异常计数负例：负数、分子大于分母、封+未封超触板 → fail-closed None
        ("negative_count", -1, 5, 1, 0, 0.2, None, None),
        ("sealed_gt_touched", 6, 5, 0, 0, 0.0, None, None),
        ("sum_gt_touched", 4, 5, 2, 0, 0.4, None, None),
    ],
)
def test_limit_up_rates_four_groups_and_invalid_counts(
    label, limit_up, touched, broken, unknown, raw_rate, exp_seal, exp_broken,
):
    """#850：覆盖未曾封住、封后打开、状态未知、零触板及异常计数负例。"""
    t = FakeTransport()
    t.keys["state:market_overview"] = _snapshot(
        limit_up_count=limit_up,
        touched_limit_up_count=touched,
        broken_board_count=broken,
        broken_board_rate=raw_rate,
        limit_up_unknown_count=unknown,
    ).model_dump_json()
    snap = make(transport=t).overview().live.snapshot
    assert snap.limit_up_unknown_count is unknown
    assert snap.seal_rate == pytest.approx(exp_seal) if exp_seal is not None else snap.seal_rate is None
    assert snap.broken_board_rate == pytest.approx(exp_broken) if exp_broken is not None else snap.broken_board_rate is None
