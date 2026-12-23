from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from qsys.data.events.sources import Unavailable, collect_batches, fetch, group


def test_no_aggregation_or_holder_disclosure():
    row = dict(ts_code="603373.SH", ann_date="20261216", float_date="20261221", holder_name="甲")
    items, rejected = group("share_float", "20261216", [row, row, dict(row, ts_code="874347")])
    assert rejected == 1 and len(items) == 1 and items[0]["count"] == 2
    assert "甲" not in str(items) and items[0]["action"] == "2026-12-21"
    with pytest.raises(Unavailable):
        group("share_float", "20261215", [row])
    items, rejected = group("repurchase", "20261216", [dict(row, proc="预案", end_date=None)])
    assert not rejected and items[0]["period"] is None


def test_revision_late_failure_and_absence():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    rows = []

    def query(name, params, fields, cap):
        if name == "stk_holdertrade" and params["ann_date"] == "20261220":
            if rows is None:
                raise Unavailable("访问失败")
            return rows
        return []

    def scan(old):
        return list(collect_batches(query, now.date(), old, lambda: now))

    empty = scan([])
    assert len(empty) == 35 and empty[0].revision == 1 and not empty[0].error
    row = dict(ts_code="920299.BJ", ann_date="20261220", in_de="DE", cur_stage="实施", close_date=None)
    rows = [row, dict(row, cur_stage="预案")]
    late = scan(empty)
    assert late[0].revision == 2 and len(late[0].items) == 2
    rows.reverse()
    assert scan(late)[0].revision == 2
    rows = None
    failed = scan(late)
    assert failed[0].items == late[0].items and failed[0].error
    rows = []
    gone = scan(failed)
    assert gone[0].revision == 3 and not gone[0].items and not gone[0].error


@pytest.mark.parametrize("changes", [{"has_more": True}, {"items": [[1], [2]]},
                                     {"items": [[]]}, {"fields": ["b"]}])
def test_fail_closed(changes):
    session = MagicMock()
    response = session.post.return_value.__enter__.return_value
    response.status_code = 200
    response.json.return_value = dict(code=0, data={"items": [[1]], "fields": ["a"],
                                                   "has_more": False, **changes})
    with pytest.raises(Unavailable):
        fetch(session, "secret", "daily", {}, "a", 2)
    assert session.post.call_args.kwargs["allow_redirects"] is False


def test_rejected_batch_and_unknown_reason():
    now = datetime(2026, 12, 20, tzinfo=UTC)
    row = dict(ts_code="920299.BJ", ann_date="20261220", in_de="DE", cur_stage="实施",
               begin_date="20261215", close_date="20261216")

    def first(old):
        return next(collect_batches(lambda *args: [row], now.date(), old, lambda: now))

    good = first([])
    row["begin_date"] = "20261217"
    assert first([]).rejected == 1 and first([]).error
    assert first([good]).items == good.items and first([good]).error
    assert group("repurchase", "20261220", [dict(row, proc="张三", end_date=None)]) == ([], 1)

    def fail(*args):
        raise Unavailable("secret")

    assert "secret" not in next(collect_batches(fail, now.date(), [], lambda: now)).model_dump_json()


@pytest.mark.parametrize("bad", [False, 0, []])
def test_invalid_empty_values(bad):
    row = dict(ts_code="920299.BJ", ann_date="20261220", in_de="DE", cur_stage="实施",
               begin_date=bad, close_date=None, proc="预案", end_date=bad)
    for source in ["stk_holdertrade", "repurchase"]:
        assert group(source, "20261220", [row]) == ([], 1)


def test_unexpected_failure_isolated():
    now = datetime(2026, 12, 20, tzinfo=UTC)

    def query(name, *args):
        if name == "forecast":
            raise RuntimeError("secret")
        return []

    results = list(collect_batches(query, now.date(), [], lambda: now))
    assert len(results) == 35 and sum(bool(b.error) for b in results) == 7
    assert "secret" not in repr(results)


def test_all_quarantined_fails_even_on_first_run():
    from qsys.data.events.__main__ import failed_batch
    now = datetime(2026, 12, 20, tzinfo=UTC)
    rows = [dict(ts_code="bad", ann_date="20261220")]

    def first():
        return next(collect_batches(lambda *args: rows, now.date(), [], lambda: now))

    assert failed_batch(first())
    rows.append(dict(ts_code="920299.BJ", ann_date="20261220", in_de="DE", cur_stage="实施", close_date=None))
    assert first().rejected == 1 and not failed_batch(first())


def _mock_pages(pages):
    session = MagicMock()
    responses = []
    for payload in pages:
        cm = MagicMock()
        resp = cm.__enter__.return_value
        resp.status_code = 200
        resp.json.return_value = dict(code=0, data=payload)
        responses.append(cm)
    session.post.side_effect = responses
    return session


def test_fetch_paginates_bounded_pages_and_pauses():
    session = _mock_pages([
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[3]], "fields": ["a"], "has_more": False},
    ])
    pauses = []
    params = {"ann_date": "20261222"}
    rows = fetch(session, "secret", "share_float", params, "a", 2, max_pages=3, pause=lambda: pauses.append(1))
    assert rows == [{"a": 1}, {"a": 2}, {"a": 3}]
    assert pauses == [1]
    assert params == {"ann_date": "20261222"}
    calls = [c.kwargs["json"]["params"] for c in session.post.call_args_list]
    assert calls == [
        {"ann_date": "20261222", "limit": 2, "offset": 0},
        {"ann_date": "20261222", "limit": 2, "offset": 2},
    ]


def test_fetch_paginated_allows_empty_first_page_and_in_page_duplicates():
    session = _mock_pages([
        {"items": [], "fields": ["a"], "has_more": False},
    ])
    assert fetch(session, "secret", "share_float", {"ann_date": "20261220"}, "a", 2, max_pages=3) == []
    # 单页内允许合法重复行并保留重数
    dup_session = _mock_pages([
        {"items": [[1], [1]], "fields": ["a"], "has_more": True},
        {"items": [[2]], "fields": ["a"], "has_more": False},
    ])
    assert fetch(dup_session, "secret", "share_float", {"ann_date": "20261222"}, "a", 2, max_pages=3) == [
        {"a": 1}, {"a": 1}, {"a": 2},
    ]


@pytest.mark.parametrize("pages", [
    # 达到 max_pages 仍有更多数据
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[3], [4]], "fields": ["a"], "has_more": True},
        {"items": [[5], [6]], "fields": ["a"], "has_more": True},
    ],
    # has_more=True 但返回空页，防止死循环
    [{"items": [], "fields": ["a"], "has_more": True}],
    # H1: 后续空终页，防止截断并覆盖历史批次
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [], "fields": ["a"], "has_more": False},
    ],
    # H2: 上游忽略 offset 重放整页 / 逆序重放
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[3]], "fields": ["a"], "has_more": False},
    ],
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[2], [1]], "fields": ["a"], "has_more": True},
        {"items": [[3]], "fields": ["a"], "has_more": False},
    ],
    # H2: 跨页部分重叠（相邻短终页 / 相邻满页 / 非相邻页）
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[2]], "fields": ["a"], "has_more": False},
    ],
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[2], [3]], "fields": ["a"], "has_more": True},
        {"items": [[4]], "fields": ["a"], "has_more": False},
    ],
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[3], [4]], "fields": ["a"], "has_more": True},
        {"items": [[1]], "fields": ["a"], "has_more": False},
    ],
    # has_more=True 但单页超过 cap
    [{"items": [[1], [2], [3]], "fields": ["a"], "has_more": True}],
    # 末页 has_more=False 但打满 cap，保守视为可能静默截断
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[3], [4]], "fields": ["a"], "has_more": False},
    ],
    # 非有限浮点值在分页序列化时统一 fail-closed 拒绝
    [{"items": [[float("nan")]], "fields": ["a"], "has_more": False}],
    # has_more 非布尔值或缺失
    [{"items": [[1]], "fields": ["a"], "has_more": None}],
    [{"items": [[1]], "fields": ["a"], "has_more": 0}],
    [{"items": [[1]], "fields": ["a"], "has_more": 1}],
    [{"items": [[1]], "fields": ["a"], "has_more": "false"}],
    [{"items": [[1]], "fields": ["a"]}],
    # 后续页行宽异常或字段错位
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[]], "fields": ["a"], "has_more": False},
    ],
    [
        {"items": [[1], [2]], "fields": ["a"], "has_more": True},
        {"items": [[3]], "fields": ["b"], "has_more": False},
    ],
])
def test_fetch_paginated_fail_closed(pages):
    session = _mock_pages(pages)
    with pytest.raises(Unavailable):
        fetch(session, "secret", "share_float", {"ann_date": "20261222"}, "a", 2, max_pages=3)


def test_fetch_paginated_second_page_errors_and_preserves_previous_batch():
    import requests
    from qsys.data.events.__main__ import failed_batch

    # 模拟后续页 HTTP 非 200、错误 code、缺 data、JSON 异常、RequestException
    def make_session(second_resp_setup):
        session = MagicMock()
        cm1 = MagicMock()
        r1 = cm1.__enter__.return_value
        r1.status_code = 200
        r1.json.return_value = dict(code=0, data={"items": [[1], [2]], "fields": ["a"], "has_more": True})
        cm2 = MagicMock()
        r2 = cm2.__enter__.return_value
        second_resp_setup(r2)
        session.post.side_effect = [cm1, cm2]
        return session

    for setup, expected in [
        (lambda r: setattr(r, "status_code", 502), "网络异常"),
        (lambda r: (setattr(r, "status_code", 200), setattr(r.json, "return_value", {"code": 40203})), "权限不足"),
        (lambda r: (setattr(r, "status_code", 200), setattr(r.json, "return_value", {"code": 0})), "字段不符"),
        (lambda r: (setattr(r, "status_code", 200), setattr(r.json, "side_effect", ValueError("bad json"))), "访问失败"),
        (lambda r: (setattr(r, "status_code", 200), setattr(r.json, "side_effect", requests.Timeout("boom"))), "访问失败"),
    ]:
        with pytest.raises(Unavailable, match=expected):
            fetch(make_session(setup), "secret", "share_float", {"ann_date": "20261222"}, "a", 2, max_pages=3)

    # 后续空终页或跨页部分重叠失败时，collect_batches 完整保留历史批次元数据且 failed_batch 为 True
    now = datetime(2026, 12, 23, tzinfo=UTC)
    row_a = dict(ts_code="301639.SZ", ann_date="20261222", float_date="20270623",
                 float_share=100.0, holder_name="甲", share_type="首发原股东限售股份")
    row_b = dict(ts_code="688809.SH", ann_date="20261222", float_date="20261230",
                 float_share=200.0, holder_name="乙", share_type="首发原股东限售股份")
    initial = list(collect_batches(
        lambda name, params, fields, cap: [row_a, row_b] if name == "share_float" and params["ann_date"] == "20261222" else [],
        now.date(), [], lambda: now,
    ))
    old_batch = next(b for b in initial if b.source == "share_float" and b.announced.isoformat() == "2026-12-22")
    assert len(old_batch.items) == 2 and old_batch.revision == 1 and old_batch.fingerprint is not None

    fields_list = ["ts_code", "ann_date", "float_date", "float_share", "holder_name", "share_type"]
    raw_a = [row_a[k] for k in fields_list]
    raw_b = [row_b[k] for k in fields_list]
    for bad_pages in [
        [
            {"items": [raw_a, raw_b], "fields": fields_list, "has_more": True},
            {"items": [], "fields": fields_list, "has_more": False},
        ],
        [
            {"items": [raw_a, raw_b], "fields": fields_list, "has_more": True},
            {"items": [raw_b], "fields": fields_list, "has_more": False},
        ],
    ]:
        session = _mock_pages(bad_pages)

        def query(name, params, fields, cap, _s=session):
            if name == "share_float" and params["ann_date"] == "20261222":
                return fetch(_s, "secret", name, params, fields, 2, max_pages=3)
            return []

        updated = list(collect_batches(query, now.date(), initial, lambda: now))
        new_batch = next(b for b in updated if b.source == "share_float" and b.announced.isoformat() == "2026-12-22")
        assert new_batch.items == old_batch.items
        assert new_batch.revision == old_batch.revision
        assert new_batch.fingerprint == old_batch.fingerprint
        assert new_batch.received == old_batch.received
        assert new_batch.changed == old_batch.changed
        assert new_batch.error == "缺失或可能截断"
        assert failed_batch(new_batch)


@pytest.mark.parametrize("params,cap,max_pages", [
    ({"ann_date": "20261222", "offset": 0}, 2, 2),
    ({"ann_date": "20261222", "limit": 2}, 2, 2),
    ({"ann_date": "20261222"}, 0, 2),
    ({"ann_date": "20261222"}, -1, 2),
    ({"ann_date": "20261222"}, True, 2),
    ({"ann_date": "20261222"}, 2.0, 2),
    ({"ann_date": "20261222"}, 2, 0),
    ({"ann_date": "20261222"}, 2, -1),
    ({"ann_date": "20261222"}, 2, True),
    ({"ann_date": "20261222"}, 2, 2.0),
])
def test_fetch_paginated_rejects_conflicting_params_and_invalid_bounds(params, cap, max_pages):
    session = MagicMock()
    with pytest.raises(Unavailable):
        fetch(session, "secret", "share_float", params, "a", cap, max_pages=max_pages)
    assert session.post.call_count == 0


def test_collect_passes_paged_max_pages_only_for_share_float(monkeypatch, tmp_path):
    from collections import Counter
    from qsys.data.events import __main__ as events_main
    from qsys.data.events.sources import SOURCES

    seen = []

    def fake_fetch(session, token, name, params, fields, cap, *, max_pages=1, pause=None):
        seen.append((name, params.get("ann_date") or params.get("trade_date"), cap, max_pages, callable(pause)))
        return []

    def fake_scan(query, anchor):
        query("daily", {"trade_date": anchor.strftime("%Y%m%d")}, "ts_code,trade_date,close,pre_close", 6000)
        raise Unavailable("无完整行情窗口")

    monkeypatch.setattr(events_main, "fetch", fake_fetch)
    monkeypatch.setattr(events_main, "scan", fake_scan)
    monkeypatch.setattr(events_main.time, "sleep", lambda _: None)
    events_main.collect(tmp_path, MagicMock(), "token")
    assert len(seen) == 36
    event_calls = seen[:35]
    scan_call = seen[35]
    by_pair = Counter((name, stamp) for name, stamp, _, _, _ in event_calls)
    assert len(by_pair) == 35 and set(by_pair.values()) == {1}
    assert Counter(name for name, _, _, _, _ in event_calls) == {src: 7 for src in SOURCES}
    for name, _, cap, mp, has_pause in event_calls:
        assert cap == SOURCES[name][2]
        assert mp == (5 if name == "share_float" else 1)
        assert has_pause is True
    assert scan_call[0] == "daily" and scan_call[2] == 6000 and scan_call[3] == 1 and scan_call[4] is True
