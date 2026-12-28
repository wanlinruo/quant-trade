"""停机闸解除前核对（#662 计划 05）：结构化判定与只读采集。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from qsys.core.portfolio import Portfolio, Position
from qsys.core.types import Symbol
from qsys.live.kill_review import ITEM_IDS, SHANGHAI, ReviewInputs, review
from qsys.live.messages import AccountSnapshot, Heartbeat, PositionSnapshot

NOW = datetime(2026, 11, 18, 17, 0, tzinfo=SHANGHAI)


def beat(source, age=1.0, **kw):
    return Heartbeat(source=source, at=NOW - timedelta(seconds=age), expected_interval_s=1.0, **kw)


def agent(age=1.0, **over):
    kw = dict(trading_mode="live", orders_enabled=True, account_protected=True, local_kill_engaged=True) | over
    return beat("agent", age, **kw)


def inputs(**over) -> ReviewInputs:
    pf = Portfolio(100_000.0)
    pf.cash = 90_000.0
    pf.positions[Symbol.parse("600000.SH")] = Position(Symbol.parse("600000.SH"), 100, 100, 1000.0)
    account = AccountSnapshot(at=NOW.replace(tzinfo=None) - timedelta(seconds=1), cash=90_000.0,
                              positions={"600000.SH": PositionSnapshot(total_qty=100, available_qty=100, avg_cost=10.0,
                                                                       market_value=1000.0)},
                              total_asset=91_000.0, active_order_count=0)
    base = dict(local_kill_reason="heartbeat timeout: agent", redis_kill_reason="heartbeat timeout: agent",
                redis_ok=True, agent=agent(), market=beat("market"), account=account, portfolio=pf,
                own_pending=0, dispatch_counts={}, state_error=None)
    return ReviewInputs(**(base | over))


def items(r):
    return {i.id: i for i in r.items}


def test_item_ids_stable_and_ordered():
    r = review(inputs(), confirmed_by="维护者", now=NOW)
    assert [i.id for i in r.items] == list(ITEM_IDS) == [
        "gates.state", "trigger.cleared", "link.agent_heartbeat", "link.market_heartbeat", "link.agent_posture",
        "account.snapshot", "reconcile.positions_cash", "orders.own_pending", "orders.broker_vs_own",
        "orders.dispatch_attempts", "maintainer.confirmation"]
    assert r.schema_version == 1 and r.target == "live" and r.reviewed_at == NOW


def test_all_clear_with_confirmation_is_ready():
    r = review(inputs(), confirmed_by="维护者", now=NOW)
    assert r.overall == "ready" and r.engaged is True
    assert all(i.state in ("pass", "info") for i in r.items), [(i.id, i.state) for i in r.items]
    assert len(r.run_id) == 32
    assert len(r.input_fingerprint) == 64


def test_review_run_id_changes_but_input_fingerprint_is_reproducible():
    first = review(inputs(), confirmed_by="维护者", now=NOW)
    second = review(inputs(), confirmed_by="维护者", now=NOW)
    assert first.run_id != second.run_id
    assert first.input_fingerprint == second.input_fingerprint


def test_review_accepts_bound_run_id():
    result = review(inputs(), confirmed_by=None, now=NOW, run_id="issue745-review-r1")
    assert result.run_id == "issue745-review-r1"


def test_without_confirmation_needs_confirmation():
    r = review(inputs(), confirmed_by=None, now=NOW)
    assert r.overall == "needs_confirmation" and items(r)["maintainer.confirmation"].state == "confirm"


def test_gates_state_reports_three_gates():
    g = items(review(inputs(redis_kill_reason=None, agent=agent(local_kill_engaged=None)), confirmed_by="x", now=NOW))
    assert g["gates.state"].state == "info"
    assert g["gates.state"].observed == {"linux_local": True, "redis": False, "windows_gateway": None}
    off = review(inputs(local_kill_reason=None, redis_kill_reason=None, agent=agent(local_kill_engaged=False)),
                 confirmed_by="x", now=NOW)
    assert off.engaged is False


def test_heartbeat_timeout_reason_cleared_by_fresh_heartbeats():
    assert items(review(inputs(), confirmed_by="x", now=NOW))["trigger.cleared"].state == "pass"


def test_heartbeat_timeout_reason_not_cleared_when_stale():
    r = review(inputs(agent=agent(age=120)), confirmed_by="x", now=NOW)
    assert items(r)["trigger.cleared"].state == "fail" and items(r)["link.agent_heartbeat"].state == "fail"
    assert r.overall == "blocked"


def test_reconcile_reason_follows_reconcile_item():
    reason = "实盘账户对账失败：600000.SH 本地 100 远端 200"
    ok = review(inputs(local_kill_reason=reason, redis_kill_reason=reason), confirmed_by="x", now=NOW)
    assert items(ok)["trigger.cleared"].state == "pass"
    bad_account = inputs().account.model_copy(update={"positions": {"600000.SH": PositionSnapshot(total_qty=200, available_qty=200, avg_cost=10.0)}})
    bad = review(inputs(local_kill_reason=reason, redis_kill_reason=reason, account=bad_account), confirmed_by="x", now=NOW)
    assert items(bad)["reconcile.positions_cash"].state == "fail" and items(bad)["trigger.cleared"].state == "fail"


def test_fuse_reason_requires_confirmation():
    for reason in ("连续拒单达到熔断阈值: 3", "core fuse: 3 consecutive tick errors", "manual", ""):
        r = review(inputs(local_kill_reason=reason, redis_kill_reason=reason), confirmed_by="维护者", now=NOW)
        assert items(r)["trigger.cleared"].state == "confirm", reason
        assert r.overall == "needs_confirmation"


def test_broker_vs_own_orders():
    def state(broker, own, *, confirmed_by="x", external_orders_confirmed=False):
        acc = inputs().account.model_copy(update={"active_order_count": broker})
        return items(review(
            inputs(account=acc, own_pending=own),
            confirmed_by=confirmed_by,
            now=NOW,
            external_orders_confirmed=external_orders_confirmed,
        ))["orders.broker_vs_own"]
    assert state(0, 0).state == "pass"
    more = state(1, 0)
    assert more.state == "confirm" and "多 1" in more.detail and "#666" in more.detail
    assert state(0, 1).state == "fail"
    # 维护者显式确认外部委托来源后放行，未传 confirmed_by 或空白不放行
    confirmed = state(1, 0, confirmed_by="维护者", external_orders_confirmed=True)
    assert confirmed.state == "pass" and confirmed.observed["external_orders_confirmed"] is True
    assert state(1, 0, confirmed_by=None, external_orders_confirmed=True).state == "confirm"
    assert state(1, 0, confirmed_by="   ", external_orders_confirmed=True).state == "confirm"
    # 本系统比券商多时绝不因外部委托确认而放行
    assert state(0, 1, confirmed_by="维护者", external_orders_confirmed=True).state == "fail"
    # broker > own_pending > 0 时 own_pending 仍阻断 ready
    acc2 = inputs().account.model_copy(update={"active_order_count": 2})
    r_mixed = review(inputs(account=acc2, own_pending=1), confirmed_by="维护者", now=NOW, external_orders_confirmed=True)
    assert items(r_mixed)["orders.broker_vs_own"].state == "pass"
    assert items(r_mixed)["orders.own_pending"].state == "confirm"
    assert r_mixed.overall == "needs_confirmation"
    assert state(None, 0).state == "unknown" and state(0, None).state == "unknown"
    own = items(review(inputs(own_pending=2, account=inputs().account.model_copy(update={"active_order_count": 2})),
                       confirmed_by="x", now=NOW))["orders.own_pending"]
    assert own.state == "confirm" and own.observed == {"own_pending": 2}


def test_blank_confirmed_by_blocks_all_confirmations():
    r = review(
        inputs(local_kill_reason="manual", redis_kill_reason="manual"),
        confirmed_by="   ",
        now=NOW,
        trigger_cleared_confirmed=True,
        external_orders_confirmed=True,
    )
    assert items(r)["maintainer.confirmation"].state == "confirm"
    assert items(r)["trigger.cleared"].state == "confirm"
    assert r.overall == "needs_confirmation"


def test_external_orders_confirmation_updates_fingerprint_only_when_effective():
    acc1 = inputs().account.model_copy(update={"active_order_count": 1})
    r_unconf = review(inputs(account=acc1, own_pending=0), confirmed_by="维护者", now=NOW)
    r_conf = review(inputs(account=acc1, own_pending=0), confirmed_by="维护者", now=NOW, external_orders_confirmed=True)
    assert r_unconf.input_fingerprint != r_conf.input_fingerprint
    # broker == own_pending 时 external_orders_confirmed 不改变指纹
    r_eq_off = review(inputs(), confirmed_by="维护者", now=NOW, external_orders_confirmed=False)
    r_eq_on = review(inputs(), confirmed_by="维护者", now=NOW, external_orders_confirmed=True)
    assert r_eq_off.input_fingerprint == r_eq_on.input_fingerprint


def test_gather_reads_dispatch_states_including_uncheckpointed_wal(tmp_path):
    import sqlite3
    from qsys.live.kill_review import gather
    from qsys.live.store import LiveStore
    from qsys.live.transport import MemoryTransport

    db = tmp_path / "live-state.sqlite3"
    store = LiveStore(db)
    store.save(Portfolio(100_000.0), {}, {}, at=NOW, initial_value=100_000.0)
    store.pin_reader_sidecars()
    try:
        # 构造未 checkpoint 的 WAL 写入（含 dispatch:unknown / dispatching / transport_received）
        con = sqlite3.connect(db)
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("INSERT INTO live_order_transitions(order_id, state, at) VALUES ('o1', 'dispatch:unknown', '2026-12-28T10:00:00+08:00')")
        con.execute("INSERT INTO live_order_transitions(order_id, state, at) VALUES ('o2', 'dispatch:dispatching', '2026-12-28T10:00:01+08:00')")
        con.execute("INSERT INTO live_order_transitions(order_id, state, at) VALUES ('o3', 'dispatch:transport_received', '2026-12-28T10:00:02+08:00')")
        con.commit()
        con.close()

        assert db.with_name(db.name + "-wal").exists()
        gathered = gather(
            MemoryTransport(), redis_ok=False, heartbeat_prefix="state:heartbeat",
            account_key="state:account", kill_key="control:kill", local_kill=None, state=db,
        )
        assert gathered.dispatch_counts == {"unknown": 1, "dispatching": 1, "transport_received": 1}
        res = review(
            inputs(dispatch_counts=gathered.dispatch_counts),
            confirmed_by="维护者", now=NOW, external_orders_confirmed=True,
        )
        assert items(res)["orders.dispatch_attempts"].state == "fail"
        assert res.overall == "blocked"
    finally:
        store.close()


def test_missing_state_db_is_unknown():
    r = review(inputs(portfolio=None, own_pending=None, state_error="LookupError"), confirmed_by="x", now=NOW)
    i = items(r)
    assert i["reconcile.positions_cash"].state == "unknown" and i["orders.own_pending"].state == "unknown"
    assert "LookupError" in i["reconcile.positions_cash"].detail and r.overall == "blocked"


def test_redis_unavailable_is_blocked_not_crash():
    r = review(inputs(redis_ok=False, redis_kill_reason=None, agent=None, market=None, account=None),
               confirmed_by="x", now=NOW)
    i = items(r)
    assert i["gates.state"].observed["redis"] is None and i["gates.state"].observed["windows_gateway"] is None
    for key in ("link.agent_heartbeat", "link.market_heartbeat", "link.agent_posture", "account.snapshot",
                "reconcile.positions_cash", "orders.broker_vs_own"):
        assert i[key].state == "unknown", key
    assert r.overall == "blocked"


def test_reviewed_at_must_be_aware():
    with pytest.raises(ValueError):
        review(inputs(), confirmed_by="x", now=NOW.replace(tzinfo=None))


# ---- 采集（Task 2）----

def _store(tmp_path, account):
    from qsys.live.store import LiveStore
    path = tmp_path / "live-state.sqlite3"
    store = LiveStore(path)
    store.initialize(account)
    store.close()
    return path


def _transport(account, kill=None):
    from qsys.live.transport import MemoryTransport
    t = MemoryTransport()
    t.set_key("state:heartbeat:agent", agent().model_dump_json())
    t.set_key("state:heartbeat:market", beat("market").model_dump_json())
    t.set_key("state:account", account.model_dump_json())
    if kill:
        t.set_key("control:kill", kill)
    return t


def test_gather_reads_memory_transport_and_state_db(tmp_path):
    from qsys.live.kill_review import gather
    account = inputs().account
    state = _store(tmp_path, account)
    (tmp_path / "KILL").write_text("2026-11-18T09:42:00 heartbeat timeout: agent")
    got = gather(_transport(account, kill="x heartbeat timeout: agent"), redis_ok=True,
                 heartbeat_prefix="state:heartbeat", account_key="state:account", kill_key="control:kill",
                 local_kill=tmp_path / "KILL", state=state)
    assert got.redis_ok and got.local_kill_reason.endswith("heartbeat timeout: agent")
    assert got.redis_kill_reason == "x heartbeat timeout: agent"
    assert got.agent.trading_mode == "live" and got.account.cash == 90_000.0
    assert got.own_pending == 0 and got.portfolio is not None and got.state_error is None
    missing = gather(_transport(account), redis_ok=True, heartbeat_prefix="state:heartbeat",
                     account_key="state:account", kill_key="control:kill", local_kill=tmp_path / "NONE",
                     state=tmp_path / "missing.sqlite3")
    assert missing.portfolio is None and missing.own_pending is None and "不存在" in missing.state_error
    assert missing.local_kill_reason is None and missing.redis_kill_reason is None


def test_gather_redis_read_failure_marks_unavailable(tmp_path):
    from qsys.live.kill_review import gather

    class Down:
        def get_key(self, key):
            raise ConnectionError("timeout")
    got = gather(Down(), redis_ok=True, heartbeat_prefix="state:heartbeat", account_key="state:account",
                 kill_key="control:kill", local_kill=None, state=tmp_path / "missing.sqlite3")
    assert got.redis_ok is False and got.agent is None and got.account is None


def test_review_uses_structured_inputs_only(tmp_path):
    """端到端：真实状态库 + MemoryTransport，判定只用结构化字段（11-16 复核脚本依赖输出列顺序出错）。"""
    from qsys.live.kill_review import gather
    account = inputs().account
    got = gather(_transport(account, kill="heartbeat timeout: agent"), redis_ok=True,
                 heartbeat_prefix="state:heartbeat", account_key="state:account", kill_key="control:kill",
                 local_kill=None, state=_store(tmp_path, account))
    r = review(got, confirmed_by="维护者", now=NOW)
    assert r.overall == "ready", [(i.id, i.state, i.detail) for i in r.items]


def test_non_auto_verifiable_trigger_requires_explicit_confirmation_and_maintainer():
    """连续 loop failures 等无法自动复查的原因：必须同时给出 confirmed_by 与
    trigger_cleared_confirmed 才可放行，且任一技术项失败仍须 blocked（#764）。"""
    fuse_inputs = inputs(local_kill_reason="2026-12-01T11:25:03 three consecutive live-core loop failures")

    by_id = lambda r: {item.id: item for item in r.items}

    # 仅有 confirmed_by，未显式确认触发原因消除 -> 仍需确认
    r_unconfirmed = review(fuse_inputs, confirmed_by="维护者", now=NOW)
    assert r_unconfirmed.overall == "needs_confirmation"
    assert by_id(r_unconfirmed)["trigger.cleared"].state == "confirm"

    # 仅有 trigger_cleared_confirmed，缺少 confirmed_by -> 仍需确认
    r_no_maintainer = review(fuse_inputs, confirmed_by=None, now=NOW, trigger_cleared_confirmed=True)
    assert r_no_maintainer.overall == "needs_confirmation"
    assert by_id(r_no_maintainer)["trigger.cleared"].state == "confirm"
    assert by_id(r_no_maintainer)["maintainer.confirmation"].state == "confirm"

    # 两者同时具备且技术项全部通过 -> ready
    r_ready = review(fuse_inputs, confirmed_by="维护者", now=NOW, trigger_cleared_confirmed=True)
    assert r_ready.overall == "ready", [(i.id, i.state, i.detail) for i in r_ready.items]
    assert by_id(r_ready)["trigger.cleared"].state == "pass"
    assert by_id(r_ready)["trigger.cleared"].observed["confirmed_by"] == "维护者"

    # 技术项不通过时，即使双确认仍须 blocked
    broken_inputs = inputs(
        local_kill_reason="2026-12-01T11:25:03 three consecutive live-core loop failures",
        dispatch_counts={"unknown": 1, "dispatching": 0, "transport_received": 0},
    )
    r_blocked = review(broken_inputs, confirmed_by="维护者", now=NOW, trigger_cleared_confirmed=True)
    assert r_blocked.overall == "blocked"
