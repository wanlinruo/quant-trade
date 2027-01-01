"""#971 合成事件与独立账本。只使用 pytest 的临时 SQLite 文件。"""

from contextlib import closing
from dataclasses import replace
from datetime import date, datetime, time, timezone
import sqlite3

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.research.kpl_auction_shadow import entry_batch as b
from qsys.research.kpl_auction_shadow import entry_ledger as l
from qsys.research.kpl_auction_shadow import entry_store as store

FIRST = date(2024, 12, 31)
NEXT = date(2025, 1, 2)
CAL = AShareCalendar([FIRST, NEXT, date(2025, 1, 3)])
BATCH = b.Batch(FIRST, "test", FIRST, "expanded", 10_000_000, l.VERSION, "X0")
ACCOUNTS = tuple(f"demo-{g}" for g in "ABCDE")
S = Symbol.parse("990001.SH")


def at(clock, day=FIRST):
    return datetime.combine(day, time.fromisoformat(clock), l.BJ_TZ)


def rows(group, day=FIRST):
    result = []
    book = BATCH.book(group)

    def add(clock, key, payload):
        dt = at(clock, session)
        result.append(l.Receipt(book, len(result) + 1, f"{session}-{key}", dt, dt, payload))

    cash, positions = BATCH.capital, ()
    for session in ([FIRST] if day == FIRST else [FIRST, NEXT]):
        add("09:00", "open", l.Open(cash, positions))
        add("09:26", "am", l.Selection("am", "morning", (S,) if session == FIRST else ()))
        if group == "A" and session == FIRST:
            add("09:32", "plan", l.Plan(S, Side.BUY, 200, f"{session}-am", "decision"))
            add("09:32:01", "order", l.Submitted(f"{session}-plan", 201_000))
            for i in range(2):
                add("09:33", f"fill-{i}", l.Execution(f"{session}-order", 100, 1000, 500, 0, (1-i)*100_500))
            cash -= 201_000
            positions = ((S, 200),)
        if group in "CDE":
            add("14:45", "pm", l.Selection("pm", "closing", ()))
        add("15:00", "mark", l.Mark(((S, 1000),) if positions else ()))
        equity = cash + (200_000 if positions else 0)
        add("20:10", "close", l.Settlement(cash, positions, equity, f"settler-{group}"))
    return tuple(result)


def journals(day=FIRST):
    return tuple(b.Journal(a, rows(g, day)) for a, g in zip(ACCOUNTS, "ABCDE"))


def events(group, day=FIRST):
    result = []
    for r in rows(group, day):
        if r.occurred.date() == day:
            shared = isinstance(r.payload, l.Selection)
            key = r.id if shared else f"{group}-{r.id}"
            fingerprint = "input-" + r.payload.window if shared else None
            result.append(b.Evidence(r, "fixture", key, r.occurred, r.available, fingerprint))
    return tuple(result)


def collect(s, day=FIRST, groups="ABCDE"):
    for g in groups:
        for e in events(g, day):
            s.append(f"demo-{g}", e)


def connect(path):
    db = sqlite3.connect(path, timeout=0, isolation_level=None)
    db.execute("PRAGMA synchronous=EXTRA")
    return db


def opened(db):
    return store.Store(db, CAL, BATCH, ACCOUNTS)


@pytest.fixture
def db(tmp_path):
    with closing(connect(tmp_path / "source.sqlite")) as connection:
        yield connection


@pytest.fixture
def archive(db):
    s = opened(db)
    s.initialize()
    return s


def test_durable_independent_fills_and_seal_after_restart(tmp_path):
    path = tmp_path / "test.sqlite"
    with closing(connect(path)) as first:
        s = opened(first)
        s.initialize()
        collect(s)
        pending = s.read()
        assert not pending.seals and len(pending.deliveries) == 27
        fills = [d for d in pending.deliveries if isinstance(d.event.receipt.payload, l.Execution)]
        assert len(fills) == 2 and len({d.event.event_id for d in fills}) == 2
        assert sum(d.event.receipt.payload.qty for d in fills) == 200
        assert fills[0].accepted_at > fills[0].event.receipt.available
    with closing(connect(path)) as second:
        s = opened(second)
        assert s.read() == pending
        first_seal = s.seal(FIRST, journals()[::-1])
        assert first_seal.journals == journals()
        frozen = s.read()
        assert frozen.seals == (first_seal,) and frozen.digest != pending.digest
        collect(s, NEXT)
        s.seal(NEXT, journals(NEXT))
        result = s.read()
        assert [x.day for x in result.seals] == [FIRST, NEXT]
        assert result.seals[1].journals[0].receipts == rows("A", NEXT)[8:]
        assert result.seals[1].journals[0].receipts[0].payload.positions == ((S, 200),)
    with closing(connect(path)) as last:
        s = opened(last)
        previous = last.total_changes
        assert s.read() == result
        assert s.seal(FIRST, journals()) == first_seal
        assert s.append(ACCOUNTS[0], events("A")[4]) == fills[0]
        assert s.read() == result and last.total_changes == previous


def test_retry_utc_and_sequence_conflict(archive):
    e = events("A")[0]
    d = archive.append(ACCOUNTS[0], e)
    assert archive.append(ACCOUNTS[0], replace(e, received=e.received.astimezone(timezone.utc))) == d
    for bad in (replace(e, event_id="changed"), events("A")[2], replace(e, receipt=replace(e.receipt, seq=True))):
        with pytest.raises(ValueError):
            archive.append(ACCOUNTS[0], bad)
    assert archive.read().deliveries == (d,)


@pytest.mark.parametrize("defect", ["wrong_account", "wrong_book", "invisible", "late", "bad_amount", "gap"])
def test_malformed_first_event_does_not_poison_stream(archive, defect):
    e = events("A")[0]
    r = e.receipt
    bad = {"wrong_account": e, "wrong_book": replace(e, receipt=replace(r, book=replace(r.book, pool="zt_only"))),
           "invisible": replace(e, receipt=replace(r, available=at("23:59:59"))),
           "late": replace(e, received=at("09:00:01")),
           "bad_amount": replace(e, receipt=replace(r, payload=l.Open(1, ()))),
           "gap": replace(e, receipt=replace(r, seq=2))}[defect]
    with pytest.raises(ValueError):
        archive.append("demo-B" if defect == "wrong_account" else "demo-A", bad)
    assert not archive.read().deliveries
    assert archive.append("demo-A", e).event == e


def test_reuse_across_groups_and_windows(archive):
    collect(archive, groups="A")
    with pytest.raises(ValueError):
        archive.append("demo-B", replace(events("B")[0], event_id=events("A")[0].event_id))
    archive.append("demo-B", events("B")[0])
    with pytest.raises(ValueError):
        archive.append("demo-B", replace(events("B")[1], fingerprint="other"))
    for e in events("C")[:2]:
        archive.append("demo-C", e)
    with pytest.raises(ValueError):
        archive.append("demo-C", replace(events("C")[2], event_id=events("C")[1].event_id))
    assert len(archive.read().deliveries) == 11


def test_independent_seal_and_old_prefix_are_required(archive):
    collect(archive, groups="ABCD")
    before = archive.read()
    with pytest.raises(ValueError):
        archive.seal(FIRST, journals())
    with pytest.raises(ValueError):
        archive.append("demo-A", events("A", NEXT)[0])
    assert archive.read() == before
    collect(archive, groups="E")
    j = journals()
    altered = replace(j[0].receipts[2], payload=replace(j[0].receipts[2].payload, decision="changed"))
    wrong = replace(j[0], receipts=(*j[0].receipts[:2], altered, *j[0].receipts[3:]))
    with pytest.raises(ValueError):
        archive.seal(FIRST, (wrong, *j[1:]))
    assert not archive.read().seals
    archive.seal(FIRST, j)
    with pytest.raises(ValueError):
        archive.seal(FIRST, (wrong, *j[1:]))
    with pytest.raises(ValueError):
        archive.append("demo-A", replace(events("A", NEXT)[0], event_id=events("A")[0].event_id))
    collect(archive, NEXT)
    j = journals(NEXT)
    frozen = archive.read()
    for index, item in [(2, altered), (0, replace(j[0].receipts[0], payload=l.Open(10_000_000.0, ())))]:
        inputs = list(j[0].receipts)
        inputs[index] = item
        with pytest.raises(ValueError):
            archive.seal(NEXT, (replace(j[0], receipts=tuple(inputs)), *j[1:]))
    assert archive.read() == frozen


@pytest.mark.parametrize("sql", ["CREATE TABLE paper_orders(x)", "CREATE TEMP TABLE probe(x)",
                                 "ATTACH DATABASE ':memory:' AS other", "PRAGMA synchronous=FULL",
                                 "PRAGMA journal_mode=WAL", "PRAGMA writable_schema=ON",
                                 "PRAGMA read_uncommitted=ON"])
def test_refuse_non_dedicated_or_unsafe_connection(db, sql):
    db.execute(sql)
    with pytest.raises(ValueError):
        opened(db).initialize()
    assert not db.in_transaction


def test_no_memory_db_or_borrowed_transaction(db):
    with closing(connect(":memory:")) as memory, pytest.raises(ValueError):
        opened(memory).initialize()
    db.execute("BEGIN")
    with pytest.raises(ValueError):
        opened(db).initialize()
    assert db.in_transaction


def test_configuration_and_identity_checked_after_creation(db, archive):
    with pytest.raises(ValueError):
        archive.initialize()
    for target, accounts in [(replace(BATCH, experiment="other"), ACCOUNTS), (BATCH, ACCOUNTS[::-1])]:
        with pytest.raises(ValueError):
            store.Store(db, CAL, target, accounts).read()
    db.execute("PRAGMA synchronous=NORMAL")
    with pytest.raises(ValueError):
        archive.read()
    db.execute("PRAGMA synchronous=EXTRA")
    db.execute("CREATE TABLE unexpected(x)")
    with pytest.raises(ValueError):
        archive.read()


@pytest.mark.parametrize("sql", ["DELETE FROM entry_v1 WHERE n=2", "DELETE FROM entry_v1 WHERE n=3",
                                 "UPDATE entry_v1 SET body=x'01' WHERE n=2",
                                 "UPDATE entry_head SET digest=zeroblob(32)", "DROP TABLE entry_head"])
def test_tampering_blocks_read_and_append(db, archive, sql):
    for event in events("A")[:2]:
        archive.append("demo-A", event)
    db.execute(sql)
    with pytest.raises(ValueError):
        archive.read()
    with pytest.raises(ValueError):
        archive.append("demo-A", events("A")[2])


def clear_fault(db):
    # SQLite 3.43.2 直接清空回调仍会复用被 IGNORE 的语句。先换回正常回调使缓存失效。
    db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
    db.set_authorizer(None)


def test_competing_writer_and_rollback_between_writes(tmp_path, archive, db):
    before = archive.read()
    with closing(connect(tmp_path / "source.sqlite")) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            archive.append("demo-A", events("A")[0])
        assert writer.in_transaction and not db.in_transaction
    db.set_authorizer(lambda op, table, *args: sqlite3.SQLITE_DENY
                      if op == sqlite3.SQLITE_UPDATE and table == "entry_head" else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError):
        archive.append("demo-A", events("A")[0])
    clear_fault(db)
    assert not db.in_transaction and archive.read() == before
    assert db.execute("SELECT count(*) FROM entry_v1").fetchone() == (1,)


def test_unknown_commit_requires_readback_then_noop_retry(tmp_path):
    class LostAcknowledgement(sqlite3.Connection):
        fail_once = False

        def execute(self, sql, *args):
            cursor = super().execute(sql, *args)
            if self.fail_once and sql == "COMMIT":
                self.fail_once = False
                raise OSError("ack lost")
            return cursor

    path = tmp_path / "uncertain.sqlite"
    with closing(sqlite3.connect(path, factory=LostAcknowledgement)) as db:
        db.execute("PRAGMA synchronous=EXTRA")
        s = opened(db)
        s.initialize()
        db.fail_once = True
        with pytest.raises(OSError, match="ack lost"):
            s.append(ACCOUNTS[0], events("A")[0])
        assert not db.in_transaction
    with closing(connect(path)) as db:
        s = opened(db)
        saved, = s.read().deliveries
        assert saved.event == events("A")[0]
        assert s.append(ACCOUNTS[0], events("A")[0]) == saved
        assert db.total_changes == 0


def test_shared_source_id_not_reusable_next_session(archive):
    collect(archive)
    archive.seal(FIRST, journals())
    opening, am = events("B", NEXT)[:2]
    archive.append("demo-B", opening)
    with pytest.raises(ValueError, match="终筛来源复用"):
        archive.append("demo-B", replace(am, event_id=events("B")[1].event_id))
    assert archive.append("demo-B", am).event == am


def test_reject_unsealable_windows_and_missing_settlement(archive):
    for g in "AC":
        archive.append("demo-" + g, events(g)[0])
    close = replace(events("C")[-2].receipt, seq=2)
    with pytest.raises(ValueError, match="早窗"):
        archive.append("demo-C", replace(events("C")[-2], receipt=close))
    for g in "AC":
        archive.append("demo-" + g, events(g)[1])
    pm = events("C")[2]
    with pytest.raises(ValueError, match="尾窗"):
        archive.append("demo-A", replace(pm, receipt=replace(pm.receipt, book=BATCH.book("A"))))
    with pytest.raises(ValueError, match="尾窗"):
        archive.append("demo-C", replace(events("C")[-2], receipt=replace(close, seq=3)))
    with pytest.raises(ValueError):
        archive.seal(FIRST, journals())
    assert not archive.read().seals


def test_wrong_cash_and_late_suffix_do_not_publish(archive):
    for e in events("A")[:-1]:
        archive.append("demo-A", e)
    settlement = events("A")[-1]
    r = settlement.receipt
    for changed in (replace(r, payload=replace(r.payload, cash=0)), replace(r, available=at("00:00", NEXT))):
        with pytest.raises(ValueError):
            archive.append("demo-A", replace(settlement, receipt=changed))
    assert archive.append("demo-A", settlement).event == settlement


def test_seal_rollback_keeps_all_evidence(db, archive):
    collect(archive)
    pending = archive.read()
    db.set_authorizer(lambda op, table, *args: sqlite3.SQLITE_DENY
                      if op == sqlite3.SQLITE_UPDATE and table == "entry_head" else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError):
        archive.seal(FIRST, journals())
    clear_fault(db)
    assert archive.read() == pending
    assert archive.seal(FIRST, journals()).spans[0] == (1, 8, 8)


@pytest.mark.parametrize("payload", [l.Blocked("p", "risk"), l.CancelRequested("o"),
                                     l.Cancelled("o", 20, "cancel"), l.Mark((), at("15:00"))])
def test_other_ledger_payloads_roundtrip(payload):
    event = events("A")[0]
    data = store.Delivery("demo-A", replace(event, receipt=replace(event.receipt, payload=payload)), at("21:00"))
    assert store._decode(store._encode(data)) == data


@pytest.mark.parametrize("bad", [b'{"Unknown":{}}', b'{"Delivery":1}', b'{"date":false}', b'[]'])
def test_invalid_encoding(bad):
    with pytest.raises(ValueError):
        store._decode(bad)


def test_damaged_sealed_day_refuses_all_operations(db, archive):
    collect(archive)
    archive.seal(FIRST, journals())
    db.execute("DELETE FROM entry_v1 WHERE n=(SELECT max(n) FROM entry_v1)")
    with pytest.raises(ValueError):
        archive.read()
    with pytest.raises(ValueError):
        archive.append("demo-A", events("A", NEXT)[0])
    with pytest.raises(ValueError):
        archive.seal(FIRST, journals())
    assert not db.in_transaction


def test_silently_ignored_insert_never_advances_head(db, archive):
    initial = archive.read()
    db.set_authorizer(lambda op, table, *args: sqlite3.SQLITE_IGNORE
                      if op == sqlite3.SQLITE_INSERT and table == "entry_v1" else sqlite3.SQLITE_OK)
    with pytest.raises(ValueError):
        archive.append("demo-A", events("A")[0])
    clear_fault(db)
    assert archive.read() == initial


@pytest.mark.parametrize("statement", ["BEGIN", "COMMIT"])
def test_silently_ignored_transaction_boundary_is_not_success(db, archive, statement):
    saved = archive.read()
    db.set_authorizer(lambda op, command, *args: sqlite3.SQLITE_IGNORE
                      if op == sqlite3.SQLITE_TRANSACTION and command == statement else sqlite3.SQLITE_OK)
    with pytest.raises(ValueError, match="事务"):
        archive.append("demo-A", events("A")[0])
    clear_fault(db)
    assert not db.in_transaction
    assert archive.read() == saved


def test_same_settlement_source_name_is_not_independent_across_namespaces(archive):
    collect(archive, groups="A")
    for e in events("B")[:-1]:
        archive.append("demo-B", e)
    close = events("B")[-1]
    wrong = replace(close.receipt, payload=replace(close.receipt.payload, source="settler-A"))
    with pytest.raises(ValueError, match="结算来源"):
        archive.append("demo-B", replace(close, receipt=wrong, namespace="other"))
    assert archive.append("demo-B", close).event == close


@pytest.mark.parametrize("window", ["am", "pm"])
@pytest.mark.parametrize("reverse", [False, True])
def test_pending_group_cannot_pass_another_groups_known_window(archive, window, reverse):
    i = 1 if window == "am" else 2
    for e in events("C")[:i]:
        archive.append("demo-C", e)
    for e in events("D")[:i-1]:
        archive.append("demo-D", e)
    if window == "am":
        other = events("D")[0]
        stamp = at("09:27")
        payload = other.receipt.payload
    else:
        archive.append("demo-D", events("D")[1])
        other = events("D")[-2]
        stamp = at("14:45:01")
        payload = l.Mark(())
    late = replace(other, first_seen=stamp, received=stamp,
                   receipt=replace(other.receipt, seq=i if window == "am" else i + 1,
                                   occurred=stamp, available=stamp, payload=payload))
    candidates = [("demo-C", events("C")[i]), ("demo-D", late)]
    if reverse:
        candidates.reverse()
    archive.append(*candidates[0])
    prefix = archive.read()
    with pytest.raises(ValueError, match="共同终筛"):
        archive.append(*candidates[1])
    assert archive.read() == prefix


@pytest.mark.parametrize("has_close", [False, True])
def test_pending_prefix_reserves_whole_seconds_for_close_and_settlement(archive, has_close):
    opening, am, mark, settlement = events("B")
    archive.append("demo-B", opening)
    if has_close:
        archive.append("demo-B", am)
    before = archive.read()
    event = mark if has_close else am
    late = at("23:59:58" if has_close else "23:59:57")
    with pytest.raises(ValueError, match="结算"):
        archive.append("demo-B", replace(event, receipt=replace(event.receipt, available=late)))
    assert archive.read() == before
    if not has_close:
        last = at("23:59:56.999999")
        archive.append("demo-B", replace(am, receipt=replace(am.receipt, available=last)))
        clock = at("23:59:57")
        mark = replace(mark, first_seen=clock, received=clock,
                       receipt=replace(mark.receipt, occurred=clock, payload=l.Mark((), at("15:00"))))
    archive.append("demo-B", replace(mark, receipt=replace(mark.receipt, available=at("23:59:57.999999"))))
    clock = at("23:59:58")
    final = replace(settlement, first_seen=clock, received=clock,
                    receipt=replace(settlement.receipt, occurred=clock, available=clock))
    assert archive.append("demo-B", final).event == final
