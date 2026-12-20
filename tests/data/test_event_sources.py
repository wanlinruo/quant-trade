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
