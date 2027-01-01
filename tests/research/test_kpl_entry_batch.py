"""#971 只用合成原始流和独立预期，不能作为前向样本。"""

from dataclasses import replace
from datetime import date, datetime, time, timezone

import pytest

from qsys.core.calendar import AShareCalendar
from qsys.core.trading import Side
from qsys.core.types import Symbol
from qsys.research.kpl_auction_shadow import entry_batch as b
from qsys.research.kpl_auction_shadow import entry_ledger as l

D1, D2 = date(2026, 12, 31), date(2027, 1, 4)
CAL = AShareCalendar([D1, D2])
S, T = Symbol.parse("990001.SH"), Symbol.parse("990002.SZ")
TARGET = b.Batch(D1, "trial", D1, "expanded", 10_000_000, l.VERSION, "X0")


def at(clock, day=D1):
    return datetime.combine(day, time.fromisoformat(clock), l.BJ_TZ)


def stream(group, target=TARGET, *, empty=False, trade=False):
    book = l.Book(target.experiment, target.start, target.pool, group, target.capital, target.version, target.exit_rule)
    rows = []

    def add(clock, key, payload):
        dt = at(clock, day)
        rows.append(l.Receipt(book, len(rows) + 1, f"{day}-{key}", dt, dt, payload))

    cash, positions = target.capital, ()
    for day in ([D1] if target.day == D1 else [D1, D2]):
        add("09:00", "open", l.Open(cash, positions))
        add("09:26", "am", l.Selection("am", "morning", () if empty else (S, T)))
        if trade and day == D1:
            add("09:32", "plan", l.Plan(S, Side.BUY, 100, f"{day}-am", "risk"))
            add("09:32:01", "order", l.Submitted(f"{day}-plan", 100_500))
            add("09:33", "fill", l.Execution(f"{day}-order", 100, 1000, 500, 0, 0))
            cash -= 100_500
            positions = ((S, 100),)
        if group in "CDE":
            add("14:45", "pm", l.Selection("pm", "closing", ()))
        add("15:00", "mark", l.Mark(((S, 1000),) if positions else ()))
        add("20:10", "close", l.Settlement(cash, positions, cash + (100_000 if positions else 0), f"close-{group}"))
    return b.Journal(f"account-{group}", tuple(rows))


def proof(journal, day):
    events = []
    for r in journal.receipts:
        if r.occurred.date() != day:
            continue
        shared = isinstance(r.payload, l.Selection)
        key = r.id if shared else f"{journal.account}-{r.id}"
        events.append(b.Evidence(r, "fixture", key, r.occurred, r.available,
                                 f"input-{r.payload.window}" if shared else None))
    return b.Manifest(journal.account, tuple(events))


def sample(target=TARGET, *, empty=False, traded=""):
    def generate():
        return tuple(stream(g, target, empty=empty, trade=g in traded) for g in "ABCDE")

    return generate(), tuple(proof(j, target.day) for j in generate())


def verify(journals, manifests, target=TARGET):
    return b.verify_batch(target, CAL, journals, manifests)


@pytest.mark.parametrize("pool", ["expanded", "zt_only"])
@pytest.mark.parametrize("capital", [10_000_000, 100_000_000])
def test_separate_batches_with_different_execution(pool, capital):
    target = replace(TARGET, pool=pool, capital=capital)
    journals, manifests = sample(target, traded="AE")
    result = verify(journals[::-1], manifests, target)
    assert [r.book.group for r in result] == list("ABCDE")
    assert all(r.book.pool == pool and r.book.capital == capital for r in result)
    assert [r.fills for r in result] == [1, 0, 0, 0, 1]
    assert [r.am_count for r in result] == [2] * 5
    assert [r.pm_count for r in result] == [None, None, 0, 0, 0]


def test_explicit_empty_and_history_without_yesterdays_manifest():
    assert all(r.am_count == 0 and r.fills == 0 for r in verify(*sample(empty=True)))
    target = replace(TARGET, day=D2)
    journals, manifests = sample(target, traded="A")
    assert all(r.fills == 0 and r.settled_at == at("20:10", D2) for r in verify(journals, manifests, target))
    rows = journals[0].receipts
    bad = replace(rows[0], payload=l.Open(99, ()))
    with pytest.raises(ValueError, match="期初"):
        verify((replace(journals[0], receipts=(bad, *rows[1:])), *journals[1:]), manifests, target)


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("change", ["missing", "extra", "duplicate", "account", "wrong_group"])
def test_exact_group_and_account_coverage(side, change):
    inputs = list(sample())
    rows = inputs[side]
    last = {"missing": (), "extra": (rows[-1], rows[-1]), "duplicate": (rows[0],),
            "account": (replace(rows[-1], account="other"),),
            "wrong_group": (replace(rows[0], account=rows[-1].account),)}[change]
    inputs[side] = (*rows[:-1], *last)
    with pytest.raises(ValueError):
        verify(*inputs)


@pytest.mark.parametrize("wrong", [dict(day=D2), dict(pool="zt_only"), dict(start=D2), dict(experiment="other"),
                                   dict(version="other"), dict(capital=100_000_000), dict(exit_rule="X1")])
def test_target_is_not_inferred(wrong):
    with pytest.raises(ValueError):
        verify(*sample(), replace(TARGET, **wrong))


def change_event(manifests, group, index, **changes):
    m = manifests[group]
    events = list(m.events)
    events[index] = replace(events[index], **changes)
    return tuple(replace(m, events=tuple(events)) if i == group else other for i, other in enumerate(manifests))


@pytest.mark.parametrize("changes", [
    dict(namespace=""), dict(event_id=" "), dict(first_seen=at("09:27")),
    dict(received=at("09:26:01")), dict(first_seen=at("09:26").replace(tzinfo=None)),
    dict(fingerprint=None), dict(fingerprint="other"), dict(namespace="other"), dict(event_id="other"),
])
def test_source_identity_and_observation_times(changes):
    journals, manifests = sample()
    with pytest.raises(ValueError):
        verify(journals, change_event(manifests, 4, 1, **changes))


@pytest.mark.parametrize("index", [0, 2, 3, 4, -2, -1])
def test_independent_event_cannot_be_reused(index):
    journals, manifests = sample(traded="AB")
    original = manifests[0].events[index]
    with pytest.raises(ValueError, match="复用"):
        verify(journals, change_event(manifests, 1, index, event_id=original.event_id))


def test_selection_source_must_not_be_reused_by_other_window_or_order():
    journals, manifests = sample(traded="A")
    key = manifests[0].events[1].event_id
    with pytest.raises(ValueError):
        verify(journals, change_event(manifests, 0, 3, event_id=key))
    for i in (2, 3, 4):
        manifests = change_event(manifests, i, 2, event_id=key)
    with pytest.raises(ValueError):
        verify(journals, manifests)


@pytest.mark.parametrize("defect", ["missing_pm", "missing_am", "different_am", "different_pm", "extra_pm",
                                    "shared_close", "bad_cash", "unsettled", "gap", "unread", "last_second"])
def test_even_matching_sources_do_not_override_batch_invariants(defect):
    journals, manifests = sample()
    i = 0 if defect == "extra_pm" else 4
    rows = list(journals[i].receipts)
    if defect == "missing_pm":
        rows.pop(2)
    elif defect == "missing_am":
        rows.pop(1)
    elif defect == "different_am":
        rows[1] = replace(rows[1], payload=replace(rows[1].payload, symbols=(T, S)))
    elif defect == "different_pm":
        rows[2] = replace(rows[2], payload=replace(rows[2].payload, symbols=(S,)))
    elif defect == "extra_pm":
        rows.insert(2, replace(journals[-1].receipts[2], book=rows[0].book))
    elif defect == "shared_close":
        rows[-1] = replace(rows[-1], payload=replace(rows[-1].payload, source="close-A"))
    elif defect == "bad_cash":
        rows[-1] = replace(rows[-1], payload=replace(rows[-1].payload, cash=1))
    elif defect == "unsettled":
        rows.pop()
    elif defect == "gap":
        rows.pop(1)
    elif defect == "unread":
        rows.append(replace(rows[-1], id="late", available=at("00:00", D2)))
    elif defect == "last_second":
        rows[-1] = replace(rows[-1], available=at("23:59:59"))
    if defect != "gap":
        rows = [replace(r, seq=n) for n, r in enumerate(rows, 1)]
    changed = replace(journals[i], receipts=tuple(rows))
    with pytest.raises(ValueError):
        verify((*journals[:i], changed, *journals[i+1:]), (*manifests[:i], proof(changed, D1), *manifests[i+1:]))


def test_strict_source_types_order_and_full_receipt_equality():
    journals, manifests = sample(traded="A")
    m = manifests[0]
    first, fill = m.events[0].receipt, m.events[4].receipt
    for events in (m.events[:-1], m.events[::-1], (*m.events, m.events[-1])):
        with pytest.raises(ValueError):
            verify(journals, (replace(m, events=events), *manifests[1:]))
    for bad in (replace(first, seq=True), replace(first, payload=l.Open(10_000_000.0, ())),
                replace(first, id="other"), replace(first, occurred=at("08:59"))):
        with pytest.raises(ValueError):
            verify(journals, change_event(manifests, 0, 0, receipt=bad))
    for wrong in (0.0, False, 1):
        with pytest.raises(ValueError):
            verify(journals, change_event(manifests, 0, 4, receipt=replace(fill, payload=replace(fill.payload, released=wrong))))


def test_same_instant_in_utc_and_last_visible_microsecond():
    journals, manifests = sample()
    close = manifests[0].events[-1].receipt
    end = at("23:59:58.999999")
    changed = replace(journals[0], receipts=(*journals[0].receipts[:-1], replace(close, available=end)))
    expected = replace(close, occurred=close.occurred.astimezone(timezone.utc), available=end.astimezone(timezone.utc))
    result = verify((changed, *journals[1:]), change_event(manifests, 0, -1, receipt=expected))
    assert result[0].settled_at == end


def test_shared_selection_allows_distinct_delivery_but_never_a_same_second_decision():
    journals, manifests = sample(traded="A")
    journal = journals[0]
    selection = journal.receipts[1]
    for clock in ("09:31:59.999999", "09:32"):
        changed = replace(selection, available=at(clock))
        inputs = (replace(journal, receipts=(journal.receipts[0], changed, *journal.receipts[2:])), *journals[1:])
        evidence = change_event(manifests, 0, 1, receipt=changed, received=at(clock))
        if clock == "09:32":
            with pytest.raises(ValueError, match="尚不可用"):
                verify(inputs, evidence)
        else:
            assert verify(inputs, evidence)[0].fills == 1


def test_wrong_source_book_or_nested_position_type():
    journals, manifests = sample(traded="A")
    close = manifests[0].events[-1].receipt
    for bad in (replace(close, book=journals[1].receipts[0].book),
                replace(close, payload=replace(close.payload, positions=((S, 100.0),)))):
        with pytest.raises(ValueError):
            verify(journals, change_event(manifests, 0, -1, receipt=bad))


def test_internal_gap_and_invalid_delivery_are_rejected_even_with_matching_manifest():
    journals, manifests = sample()
    rows = journals[0].receipts
    missing = replace(journals[0], receipts=(rows[0], *rows[2:]))
    with pytest.raises(ValueError, match="序号不连续"):
        verify((missing, *journals[1:]), (proof(missing, D1), *manifests[1:]))
    with pytest.raises(ValueError, match="首见"):
        verify(journals, change_event(manifests, 0, 1, first_seen=at("09:25")))


@pytest.mark.parametrize(("index", "clock"), [(1, "09:26:01"), (2, "14:45:01")])
def test_shared_event_has_one_first_seen_across_accounts(index, clock):
    journals, manifests = sample()
    rows = list(journals[4].receipts)
    late = at(clock)
    rows[index] = replace(rows[index], available=late)
    inputs = (*journals[:4], replace(journals[4], receipts=tuple(rows)))
    evidence = change_event(manifests, 4, index, receipt=rows[index], received=late)
    assert len(verify(inputs, evidence)) == 5
    with pytest.raises(ValueError, match="同窗"):
        verify(inputs, change_event(evidence, 4, index, first_seen=late))
