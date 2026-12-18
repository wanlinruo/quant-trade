"""D-19 第一步：盘前把当日 stk_limit 写进仓库并发布给盘中进程。

Tushare 文档：stk_limit「每个交易日 9 点左右更新当日股票涨跌停价格」。
"""

import json
from datetime import date, datetime, timedelta

import polars as pl
import pytest

from qsys.data import schema
from qsys.data.pipeline.premarket import (
    publish_key,
    run_premarket_limits,
    sync_premarket_limits,
)
from qsys.data.pipeline.premarket_suspensions import sync_premarket_suspensions
from qsys.data.query import WarehouseQuery
from qsys.live.config import StreamConfig
from qsys.live.transport import MemoryTransport

DAY = date(2026, 9, 17)
PREV = date(2026, 9, 16)


def _limits(codes, day=DAY, *, pre_close=None):
    data = {
        "trade_date": [day.strftime("%Y%m%d")] * len(codes), "ts_code": codes,
        "up_limit": [10.01] * len(codes), "down_limit": [8.19] * len(codes),
    }
    if pre_close is not None:
        data["pre_close"] = pre_close
    return pl.DataFrame(data)


class Provider:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def stk_limit(self, trade_date):
        self.calls += 1
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


class SuspensionProvider:
    def __init__(self, response=None, error=None):
        self.response, self.error = response, error

    def suspend_d(self, trade_date):
        if self.error:
            raise self.error
        return self.response if self.response is not None else pl.DataFrame()


def _seed_previous(warehouse, n):
    warehouse.write("price_limits_daily", pl.DataFrame({
        "symbol": [f"{i:06d}.SZ" for i in range(n)], "dt": [PREV] * n,
        "pre_close": [9.1] * n, "limit_up": [10.01] * n, "limit_down": [8.19] * n,
    }).to_arrow().cast(schema.PRICE_LIMITS_DAILY), year=2026)


def test_complete_response_is_written_and_published(warehouse):
    _seed_previous(warehouse, 4)
    transport, streams = MemoryTransport(), StreamConfig()
    codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000010.SZ"]
    assert sync_premarket_limits(
        Provider(_limits(codes, pre_close=[9.10, 9.10, 9.10, 9.10])),
        warehouse, transport, streams, DAY,
    )

    got = WarehouseQuery(warehouse).price_limits(None, DAY, DAY).sort("symbol")
    assert got["symbol"].to_list() == codes
    assert got["limit_up"].to_list() == [10.01] * 4
    assert got["pre_close"].to_list() == [9.10] * 4

    published = json.loads(transport.get_key(publish_key(streams, DAY)))
    assert published["000010.SZ"] == [10.01, 8.19]


def test_missing_pre_close_column_does_not_block_limit_band_publish(warehouse):
    """pre_close 缺列时保留 null，不阻断涨跌停价落库与 Redis 发布 (#867)。"""
    _seed_previous(warehouse, 4)
    transport, streams = MemoryTransport(), StreamConfig()
    codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000010.SZ"]
    assert sync_premarket_limits(Provider(_limits(codes)), warehouse, transport, streams, DAY)

    got = WarehouseQuery(warehouse).price_limits(None, DAY, DAY).sort("symbol")
    assert got["pre_close"].null_count() == 4
    published = json.loads(transport.get_key(publish_key(streams, DAY)))
    assert published["000010.SZ"] == [10.01, 8.19]


def test_partial_or_invalid_pre_close_sanitizes_to_null_without_blocking_limits(warehouse):
    """部分 null / NaN / inf / <=0 的 pre_close 清洗为 null，绝不猜值也不阻断限价发布 (#867)。"""
    _seed_previous(warehouse, 4)
    transport, streams = MemoryTransport(), StreamConfig()
    codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000010.SZ"]
    raw = _limits(codes, pre_close=[9.10, None, float("nan"), -1.0])
    assert sync_premarket_limits(Provider(raw), warehouse, transport, streams, DAY)

    got = WarehouseQuery(warehouse).price_limits(None, DAY, DAY).sort("symbol")
    assert got["pre_close"].to_list() == [9.10, None, None, None]
    assert json.loads(transport.get_key(publish_key(streams, DAY)))["000001.SZ"] == [10.01, 8.19]


def test_invalid_limit_bands_fail_closed_and_do_not_publish(warehouse):
    """limit_up / limit_down 缺失或非法时必须 fail-closed 拒写拒发 (#867)。"""
    _seed_previous(warehouse, 2)
    transport, streams = MemoryTransport(), StreamConfig()
    bad_raw = pl.DataFrame({
        "trade_date": [DAY.strftime("%Y%m%d")] * 2,
        "ts_code": ["000001.SZ", "000002.SZ"],
        "pre_close": [9.10, 9.10],
        "up_limit": [10.01, 8.00],
        "down_limit": [8.19, 9.00],  # down_limit >= up_limit
    })
    assert not sync_premarket_limits(Provider(bad_raw), warehouse, transport, streams, DAY)
    assert WarehouseQuery(warehouse).price_limits(None, DAY, DAY).height == 0
    assert transport.get_key(publish_key(streams, DAY)) is None


def test_wrong_date_or_mixed_date_response_fails_closed_without_clobbering(warehouse):
    """过滤 dt == day 后空帧或行数不足时必须 fail-closed，不得清空当日已有记录或发空 Redis (#867)。"""
    _seed_previous(warehouse, 4)
    transport, streams = MemoryTransport(), StreamConfig()
    codes = ["000001.SZ", "000002.SZ", "000003.SZ", "000010.SZ"]
    assert sync_premarket_limits(
        Provider(_limits(codes, pre_close=[9.10] * 4)), warehouse, transport, streams, DAY
    )

    # 全错日期：raw.height == 4 >= 4 * 0.9，但过滤 dt == DAY 后为空帧
    wrong_day_raw = _limits(codes, day=PREV, pre_close=[9.10] * 4)
    assert not sync_premarket_limits(Provider(wrong_day_raw), warehouse, transport, streams, DAY)
    # 混日期：仅 1 行属于 DAY，低于 COMPLETE_RATIO
    mixed_raw = pl.concat([
        _limits(codes[:1], day=DAY, pre_close=[9.10]),
        _limits(codes[1:], day=PREV, pre_close=[9.10] * 3),
    ])
    assert not sync_premarket_limits(Provider(mixed_raw), warehouse, transport, streams, DAY)

    # 原有当日数据与 Redis 均完好未受污染
    got = WarehouseQuery(warehouse).price_limits(None, DAY, DAY).sort("symbol")
    assert got["symbol"].to_list() == codes
    assert len(json.loads(transport.get_key(publish_key(streams, DAY)))) == 4


def test_duplicate_symbols_in_premarket_response_fail_closed(warehouse):
    """盘前响应含重复 symbol 时必须 fail-closed 拒写拒发 (#867)。"""
    _seed_previous(warehouse, 2)
    transport, streams = MemoryTransport(), StreamConfig()
    dup_raw = _limits(["000001.SZ", "000001.SZ"], pre_close=[9.10, 9.20])
    assert not sync_premarket_limits(Provider(dup_raw), warehouse, transport, streams, DAY)
    assert WarehouseQuery(warehouse).price_limits(None, DAY, DAY).height == 0
    assert transport.get_key(publish_key(streams, DAY)) is None


def test_an_incomplete_response_is_neither_written_nor_published(warehouse):
    """条数不到上一交易日的 90%，视为尚未发布完整——不写半张表。"""
    _seed_previous(warehouse, 100)
    transport, streams = MemoryTransport(), StreamConfig()
    assert not sync_premarket_limits(
        Provider(_limits(["000001.SZ"])), warehouse, transport, streams, DAY)
    assert WarehouseQuery(warehouse).price_limits(None, DAY, DAY).height == 0
    assert transport.get_key(publish_key(streams, DAY)) is None


def test_retries_until_published_then_stops(warehouse):
    _seed_previous(warehouse, 2)
    transport, streams = MemoryTransport(), StreamConfig()
    provider = Provider(pl.DataFrame(), _limits(["000001.SZ", "000002.SZ"]))
    clock = [datetime(2026, 9, 17, 8, 58)]
    code = run_premarket_limits(
        provider, warehouse, transport, streams, DAY,
        deadline=datetime(2026, 9, 17, 9, 25), interval=timedelta(minutes=1),
        now=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)),
    )
    assert code == 0 and provider.calls == 2


def test_gives_up_with_failure_after_the_deadline(warehouse):
    _seed_previous(warehouse, 2)
    transport, streams = MemoryTransport(), StreamConfig()
    provider = Provider(pl.DataFrame())
    clock = [datetime(2026, 9, 17, 9, 20)]
    code = run_premarket_limits(
        provider, warehouse, transport, streams, DAY,
        deadline=datetime(2026, 9, 17, 9, 25), interval=timedelta(minutes=1),
        now=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + timedelta(seconds=s)),
    )
    assert code == 1
    assert WarehouseQuery(warehouse).price_limits(None, DAY, DAY).height == 0


def test_suspension_snapshot_keeps_type_timing_hash_and_observation(warehouse):
    observed = datetime(2026, 9, 17, 8, 58)
    raw = pl.DataFrame({
        "ts_code": ["000001.SZ", "000002.SZ"],
        "trade_date": ["20260917", "20260917"],
        "suspend_type": ["S", "R"],
        "suspend_timing": [None, "09:30-10:00"],
    })

    snapshot = sync_premarket_suspensions(
        SuspensionProvider(raw), warehouse, DAY, observed_at=observed,
    )

    assert snapshot.observed_at == observed
    assert snapshot.row_count == 2 and snapshot.accepted
    assert len(snapshot.content_hash) == 64
    assert "query_status=success" in snapshot.detail
    got = WarehouseQuery(warehouse).suspensions(None, DAY, DAY).sort("symbol")
    assert got["suspend_type"].to_list() == ["S", "R"]
    assert got["suspend_timing"].to_list() == [None, "09:30-10:00"]


def test_successful_empty_suspension_snapshot_is_not_a_query_failure(warehouse):
    snapshot = sync_premarket_suspensions(
        SuspensionProvider(pl.DataFrame()), warehouse, DAY,
    )
    assert snapshot.row_count == 0 and snapshot.accepted
    assert WarehouseQuery(warehouse).suspensions(None, DAY, DAY).height == 0


def test_smaller_later_suspension_response_does_not_erase_existing_truth(warehouse):
    full = pl.DataFrame({
        "ts_code": ["000001.SZ", "000002.SZ"],
        "trade_date": ["20260917", "20260917"],
        "suspend_type": ["S", "S"],
        "suspend_timing": [None, None],
    })
    sync_premarket_suspensions(SuspensionProvider(full), warehouse, DAY)

    snapshot = sync_premarket_suspensions(
        SuspensionProvider(full.head(1)), warehouse, DAY,
    )

    assert not snapshot.accepted and snapshot.previous_rows == 2
    assert WarehouseQuery(warehouse).suspensions(None, DAY, DAY).height == 2


def test_suspension_query_failure_is_not_written_as_an_empty_snapshot(warehouse):
    with pytest.raises(TimeoutError):
        sync_premarket_suspensions(
            SuspensionProvider(error=TimeoutError("slow source")), warehouse, DAY,
        )
    assert WarehouseQuery(warehouse).suspensions(None, DAY, DAY).height == 0


class ListingProvider(Provider):
    def __init__(self, codes, *, dates=("20260917",), upper=99999.99, lower=0.0):
        raw = _limits(codes, pre_close=[9.10] * len(codes)).with_columns(
            pl.Series("up_limit", [10.01] * (len(codes) - 1) + [upper]),
            pl.Series("down_limit", [8.19] * (len(codes) - 1) + [lower]),
        )
        super().__init__(raw)
        self.basic = pl.DataFrame({"ts_code": [codes[-1]] * len(dates), "list_date": dates})

    def stock_basic(self, list_status):
        assert list_status == "L"
        return self.basic


def test_bj_listing_excludes_only_verified_sentinel(warehouse):
    from qsys.data.pipeline.canonical_publish import publish_premarket

    _seed_previous(warehouse, 1)
    transport, streams = MemoryTransport(), StreamConfig()
    progress = {}
    code = run_premarket_limits(
        ListingProvider(["000001.SZ", "920097.BJ"]), warehouse, transport, streams, DAY,
        deadline=datetime.combine(DAY, datetime.min.time()), progress=progress,
    )
    assert code == 0
    assert progress == {"source_rows": 2, "excluded_bj_listings": ["920097.BJ"]}
    assert json.loads(transport.get_key(publish_key(streams, DAY))) == {"000001.SZ": [10.01, 8.19]}
    assert publish_premarket(warehouse, DAY).counts["price_limit_daily"] == 1
    query = WarehouseQuery(warehouse)
    for read in (query.price_limits, query.price_limit_daily):
        assert read(None, DAY, DAY).select("symbol", "limit_up", "limit_down").rows() == [
            ("000001.SZ", 10.01, 8.19)
        ]


@pytest.mark.parametrize(("codes", "kwargs", "previous"), [
    (["000001.SZ", None, "920097.BJ"], {}, 1),
    (["000001.SZ", "123.BJ", "920097.BJ"], {}, 1),
    (["000001.SZ", "920097.SH"], {}, 1),
    (["000001.SZ", "920097.BJ"], {"upper": 99999.98}, 1),
    (["000001.SZ", "920097.BJ"], {"lower": -0.01}, 1),
    (["000001.SZ", "920097.BJ"], {"dates": ()}, 1),
    (["000001.SZ", "920097.BJ"], {"dates": ("20260916",)}, 1),
    (["000001.SZ", "920097.BJ"], {"dates": ("20260917", "20260917")}, 1),
    (["920097.BJ"], {}, 0),
    (["000001.SZ", "920097.BJ"], {}, 2),
    (["920097.BJ", "920097.BJ"], {}, 1),
])
def test_unverified_or_incomplete_bands_never_publish(warehouse, codes, kwargs, previous):
    if previous:
        _seed_previous(warehouse, previous)
    transport, streams = MemoryTransport(), StreamConfig()
    provider = ListingProvider(codes, **kwargs)
    assert not sync_premarket_limits(provider, warehouse, transport, streams, DAY)
    assert WarehouseQuery(warehouse).price_limits(None, DAY, DAY).height == 0
    assert transport.get_key(publish_key(streams, DAY)) is None


def test_bj_exclusion_cannot_remove_existing_valid_band(warehouse):
    transport, streams = MemoryTransport(), StreamConfig()
    codes = ["000001.SZ", "920097.BJ"]
    assert sync_premarket_limits(Provider(_limits(codes)), warehouse, transport, streams, DAY)
    before = transport.get_key(publish_key(streams, DAY))
    assert not sync_premarket_limits(ListingProvider(codes), warehouse, transport, streams, DAY)
    assert WarehouseQuery(warehouse).price_limits(None, DAY, DAY).height == 2
    assert transport.get_key(publish_key(streams, DAY)) == before
