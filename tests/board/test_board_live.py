from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from qsys.data.board.concepts import ConceptSnapshot
from qsys.data.board.live import (
    BELOW, NO_LIMIT, OPEN, SEALED, UNKNOWN, BoardDay, is_call_auction,
    is_non_continuous_auction, limit_up_price, resolve_card_status, seal_state,
)
from qsys.live.messages import MarketQuote

DAY = date(2026, 11, 13)


def q(symbol, hhmmss, price, *, high=None, prev=10.0, bid1=None, bidv=0, askv=0):
    h, m, s = (int(x) for x in hhmmss.split(":"))
    at = datetime(2026, 11, 13, h, m, s)
    return MarketQuote(symbol=symbol, at=at, price=price, open=prev, high=high or price,
                       low=prev, prev_close=prev, bid1=price if bid1 is None else bid1,
                       bid1_volume=bidv, ask1_volume=askv)


def t(hhmmss):
    h, m, s = (int(x) for x in hhmmss.split(":"))
    return datetime(2026, 11, 13, h, m, s)


LIMITS = {"A.SH": (11.0, 9.0), "B.SZ": (11.0, 9.0), "C.SZ": (11.0, 9.0),
          "N.SH": (1_000_000.0, 0.01), "X.BJ": (13.0, 7.0)}


def test_seal_state_requires_bid_queue_at_limit_and_no_ask():
    assert seal_state(q("A.SH", "09:31:00", 11.0, bidv=500, askv=0), 11.0) == SEALED
    assert seal_state(q("A.SH", "09:31:00", 11.0, bidv=500, askv=3), 11.0) == OPEN
    # 盘口两侧都为 0：无法区分字段缺失与真实为 0（#647），不判封板
    assert seal_state(q("A.SH", "09:31:00", 11.0, bidv=0, askv=0), 11.0) == UNKNOWN
    assert seal_state(q("A.SH", "09:31:00", 10.9, bidv=500), 11.0) == BELOW
    assert seal_state(q("A.SH", "09:31:00", 11.0, bidv=500), None) == NO_LIMIT


def test_unbounded_sentinel_is_no_limit():
    assert limit_up_price(LIMITS, "N.SH") is None
    assert limit_up_price(LIMITS, "MISSING.SZ") is None
    assert limit_up_price(LIMITS, "A.SH") == 11.0


def test_first_seal_open_and_reseal_sequence():
    board = BoardDay(DAY, LIMITS, {"A.SH": 1}, None)
    events, s1 = board.ingest(t("09:31:00"), {"A.SH": q("A.SH", "09:30:57", 11.0, bidv=900)})
    assert [e.kind for e in events] == ["enter", "seal"]
    assert board.tracked["A.SH"].first_seal == datetime(2026, 11, 13, 9, 30, 57)
    assert s1.sealed == 1 and s1.max_height == 2 and s1.promote_1_2 == (1, 1)
    events, s2 = board.ingest(t("09:31:15"), {"A.SH": q("A.SH", "09:31:12", 10.95, high=11.0)})
    assert [e.kind for e in events] == ["open"] and s2.broken == 1 and s2.sealed == 0
    events, _ = board.ingest(t("09:31:30"), {"A.SH": q("A.SH", "09:31:27", 11.0, bidv=100)})
    assert [e.kind for e in events] == ["reseal"]
    assert board.tracked["A.SH"].open_times == 1
    assert board.tracked["A.SH"].first_seal == datetime(2026, 11, 13, 9, 30, 57)


def test_unknown_book_neither_opens_nor_reseals():
    board = BoardDay(DAY, LIMITS, {}, None)
    board.ingest(t("09:31:00"), {"A.SH": q("A.SH", "09:31:00", 11.0, bidv=900)})
    events, s = board.ingest(t("09:31:15"), {"A.SH": q("A.SH", "09:31:15", 11.0)})
    assert events == [] and s.seal_unknown == 1 and s.sealed == 0
    events, _ = board.ingest(t("09:31:30"), {"A.SH": q("A.SH", "09:31:30", 11.0, bidv=5)})
    assert events == [] and board.tracked["A.SH"].open_times == 0


def test_unknown_book_never_counts_as_first_seal():
    board = BoardDay(DAY, LIMITS, {}, None)
    events, s = board.ingest(t("09:31:00"), {"A.SH": q("A.SH", "09:31:00", 11.0)})
    assert [e.kind for e in events] == ["enter"]
    assert board.tracked["A.SH"].first_seal is None and board.ever_sealed == set()


def test_duplicate_and_older_published_at_are_ignored():
    board = BoardDay(DAY, LIMITS, {}, None)
    snap = {"A.SH": q("A.SH", "09:31:00", 11.0, bidv=1)}
    assert board.ingest(t("09:31:00"), snap) is not None
    assert board.ingest(t("09:31:00"), snap) is None
    assert board.ingest(t("09:30:45"), snap) is None
    assert board.ingest(datetime(2026, 11, 12, 15, 0), snap) is None


def test_gap_over_45s_is_recorded_not_filled():
    board = BoardDay(DAY, LIMITS, {}, None)
    board.ingest(t("09:31:00"), {})
    events, _ = board.ingest(t("09:32:00"), {})
    assert [(e.kind, e.detail) for e in events] == [("gap", "09:31:00→09:32:00")]


def test_rush_enters_and_stays_after_falling_back():
    board = BoardDay(DAY, LIMITS, {}, None)
    events, s = board.ingest(t("09:40:00"), {"B.SZ": q("B.SZ", "09:40:00", 10.75)})
    assert [(e.kind, e.detail) for e in events] == [("enter", "rush")] and s.rushing == 1
    board.ingest(t("09:40:15"), {"B.SZ": q("B.SZ", "09:40:15", 10.1, high=10.75)})
    assert "B.SZ" in board.tracked


def test_missing_limit_and_stale_quotes():
    board = BoardDay(DAY, LIMITS, {}, None)
    stale = q("C.SZ", "09:31:00", 11.0, bidv=1).model_copy(
        update={"at": datetime(2026, 11, 12, 15, 0)})
    _, s = board.ingest(t("09:31:00"), {"N.SH": q("N.SH", "09:31:00", 30.0, prev=10.0),
                                        "C.SZ": stale})
    assert s.missing_limit == 1 and s.quotes == 1 and "C.SZ" not in board.tracked


def test_unknown_previous_height_gives_unknown_today_height():
    board = BoardDay(DAY, LIMITS, {"A.SH": None}, None)
    _, s = board.ingest(t("09:31:00"), {"A.SH": q("A.SH", "09:31:00", 11.0, bidv=1)})
    assert board.height("A.SH") is None and s.max_height is None


def test_columns_follow_cumulative_sealed_counts_and_bj_excluded():
    snap = ConceptSnapshot(DAY, datetime(2026, 11, 13, 8, 40),
                           {"885001.TI": frozenset({"A.SH", "B.SZ", "X.BJ"}),
                            "885002.TI": frozenset({"A.SH", "C.SZ"})},
                           {"885001.TI": 3, "885002.TI": 2}, "s" * 64)
    board = BoardDay(DAY, LIMITS, {}, snap)
    board.ingest(t("09:31:00"), {"C.SZ": q("C.SZ", "09:31:00", 11.0, bidv=1),
                                 "X.BJ": q("X.BJ", "09:31:00", 13.0, bidv=1)})
    assert board.tracked["C.SZ"].column == "885002.TI"
    assert board.tracked["X.BJ"].column == "其他"
    board.ingest(t("09:31:15"), {"A.SH": q("A.SH", "09:31:15", 11.0, bidv=1)})
    assert board.tracked["A.SH"].column == "885002.TI"  # 885002 有 2 家（含 A），885001 仅 1 家


def test_call_auction_boundaries_and_timezone_normalization():
    # 左闭右开：[09:15:00, 09:25:00) 和 [14:57:00, 15:00:00)
    assert is_call_auction(t("09:14:59")) is False
    assert is_call_auction(t("09:15:00")) is True
    assert is_call_auction(t("09:24:59")) is True
    assert is_call_auction(t("09:25:00")) is False
    assert is_call_auction(t("14:56:59")) is False
    assert is_call_auction(t("14:57:00")) is True
    assert is_call_auction(t("14:59:59")) is True
    assert is_call_auction(t("15:00:00")) is False
    # 盘前 < 09:25 也纳入非连续竞价保护
    assert is_non_continuous_auction(t("09:14:47")) is True
    assert is_non_continuous_auction(t("09:25:00")) is False
    # aware UTC / +08:00 自动按北京时间归一化（06:57 UTC == 14:57 CST）
    utc_1457 = datetime(2026, 11, 13, 6, 57, 18, tzinfo=timezone.utc)
    cst_1500 = datetime(2026, 11, 13, 15, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert is_call_auction(utc_1457) is True
    assert is_call_auction(cst_1500) is False

    # 集合竞价期间无论虚拟价等于还是低于涨停价，seal_state 均返回 UNKNOWN（除停牌与无涨停价）
    for sym, up in (("A.SH", 11.0), ("B.SZ", 11.0), ("X.BJ", 13.0)):
        assert seal_state(q(sym, "14:57:18", up, bidv=21, askv=21), up) == UNKNOWN
        assert seal_state(q(sym, "14:58:00", up - 0.5, bidv=21, askv=21), up) == UNKNOWN
        assert seal_state(q(sym, "09:15:09", up, bidv=200, askv=200), up) == UNKNOWN
        assert seal_state(q(sym, "09:25:00", up, bidv=500, askv=0), up) == SEALED
        assert seal_state(q(sym, "15:00:00", up, bidv=500, askv=0), up) == SEALED
        assert seal_state(q(sym, "15:00:00", up, bidv=100, askv=5), up) == OPEN
    assert seal_state(q("A.SH", "14:57:18", 11.0, bidv=21, askv=21), None) == NO_LIMIT


def test_closing_auction_freezes_state_without_false_open_or_sentiment_drop():
    """#674：14:57-14:59 集合竞价虚拟盘口不计开板、情绪连续；15:00 仍封死无虚假 reseal，真砸开准确 +1。"""
    board = BoardDay(DAY, LIMITS, {"A.SH": 1, "B.SZ": 1, "C.SZ": 2}, None)
    # 14:56:48：A.SH 封死，B.SZ 曾封后炸板，C.SZ 跌停未入选
    board.ingest(t("14:55:00"), {
        "A.SH": q("A.SH", "14:55:00", 11.0, bidv=100000, askv=0),
        "B.SZ": q("B.SZ", "14:55:00", 11.0, bidv=50000, askv=0),
    })
    _, s_pre = board.ingest(t("14:56:48"), {
        "A.SH": q("A.SH", "14:56:48", 11.0, bidv=114731, askv=0),
        "B.SZ": q("B.SZ", "14:56:48", 10.8, high=11.0, bidv=200, askv=100),
        "C.SZ": q("C.SZ", "14:56:48", 9.0, bidv=0, askv=500),
    })
    assert (s_pre.sealed, s_pre.broken, s_pre.limit_down, s_pre.seal_unknown) == (1, 1, 1, 0)
    assert s_pre.max_height == 2 and s_pre.promote_1_2 == (2, 1)

    # 14:57:18 收盘集合竞价：A.SH 虚拟等量(21/21)，B.SZ 虚拟价回升，C.SZ 虚拟跌停；不应产生 open、不归零、不拉爆 seal_unknown
    ev_auc1, s_auc1 = board.ingest(t("14:57:18"), {
        "A.SH": q("A.SH", "14:57:18", 11.0, bidv=21, askv=21),
        "B.SZ": q("B.SZ", "14:57:18", 11.0, high=11.0, bidv=50, askv=50),
        "C.SZ": q("C.SZ", "14:57:18", 9.0, bidv=10, askv=10),
    })
    assert ev_auc1 == []
    assert board.tracked["A.SH"].open_times == 0
    assert (s_auc1.sealed, s_auc1.broken, s_auc1.limit_down, s_auc1.seal_unknown) == (1, 1, 0, 0)
    assert s_auc1.max_height == 2 and s_auc1.promote_1_2 == (2, 1)

    # 14:57:33 收盘集合竞价：A.SH 虚拟参考价短暂低于涨停价，仍冻结不误计开板且 touched/rushing 不变
    ev_auc2, s_auc2 = board.ingest(t("14:57:33"), {
        "A.SH": q("A.SH", "14:57:33", 10.5, high=11.0, bidv=30, askv=30),
        "B.SZ": q("B.SZ", "14:57:33", 10.8, high=11.0, bidv=40, askv=40),
    })
    assert ev_auc2 == []
    assert board.tracked["A.SH"].open_times == 0 and s_auc2.sealed == 1 and s_auc2.broken == 1
    assert s_auc2.touched == s_pre.touched and s_auc2.rushing == 0

    # 15:00:00 撮合完成：A.SH 恢复封单（无虚假 open/reseal），B.SZ 保持炸板
    ev_close, s_close = board.ingest(t("15:00:06"), {
        "A.SH": q("A.SH", "15:00:00", 11.0, bidv=114139, askv=0),
        "B.SZ": q("B.SZ", "15:00:00", 10.8, high=11.0, bidv=100, askv=200),
    })
    assert [e for e in ev_close if e.kind != "gap"] == []
    assert board.tracked["A.SH"].open_times == 0 and s_close.sealed == 1 and s_close.broken == 1

    # 另测：14:56 封死 -> 14:57 竞价冻结 -> 15:00 真实被砸开，准确记 open_times == 1
    board2 = BoardDay(DAY, LIMITS, {}, None)
    board2.ingest(t("14:56:48"), {"A.SH": q("A.SH", "14:56:48", 11.0, bidv=1000, askv=0)})
    board2.ingest(t("14:57:18"), {"A.SH": q("A.SH", "14:57:18", 11.0, bidv=21, askv=21)})
    ev_break, s_break = board2.ingest(t("15:00:06"), {"A.SH": q("A.SH", "15:00:00", 10.95, high=11.0, bidv=100, askv=50)})
    assert [e.kind for e in ev_break if e.kind != "gap"] == ["open"]
    assert board2.tracked["A.SH"].open_times == 1 and s_break.broken == 1 and s_break.sealed == 0


def test_pre_open_and_open_auction_do_not_pollute_tracked_until_0925():
    """09:14 盘前与 09:15-09:24 开盘集合竞价虚拟价不触发 enter/seal/rushing；09:25:00 正常首封。"""
    board = BoardDay(DAY, LIMITS, {}, None)
    ev0, s0 = board.ingest(t("09:14:47"), {"A.SH": q("A.SH", "00:00:00", 11.0, high=11.0, bidv=0, askv=0)})
    assert ev0 == [] and board.tracked == {} and s0.sealed == 0 and s0.seal_unknown == 0
    ev1, s1 = board.ingest(t("09:15:17"), {
        "A.SH": q("A.SH", "09:15:09", 11.0, high=0.0, bidv=26577, askv=26577),
        "C.SZ": q("C.SZ", "09:15:09", 9.0, high=0.0, bidv=500, askv=500),
    })
    assert ev1 == [] and board.tracked == {} and s1.rushing == 0 and s1.limit_down == 0 and s1.seal_unknown == 0
    # 09:25:00 开盘撮合完成：一字板正常首封（忽略中间超过 45s 的 gap 事件）
    ev2, s2 = board.ingest(t("09:25:05"), {"A.SH": q("A.SH", "09:25:00", 11.0, high=11.0, bidv=80000, askv=0)})
    assert [e.kind for e in ev2 if e.kind != "gap"] == ["enter", "seal"]
    assert board.tracked["A.SH"].first_seal == t("09:25:00") and s2.sealed == 1
    assert resolve_card_status(None, 11.0, ever_sealed=True, last_sealed=True) == "unknown"
    assert resolve_card_status(q("A.SH", "14:57:18", 11.0, bidv=21, askv=21), 11.0, ever_sealed=True, last_sealed=True) == "sealed"
    assert resolve_card_status(q("A.SH", "14:57:18", 10.8, high=11.0, bidv=21, askv=21), 11.0, ever_sealed=True, last_sealed=False) == "broken"
    assert resolve_card_status(q("A.SH", "14:57:18", 10.8, high=11.0, bidv=21, askv=21), 11.0, ever_sealed=False, last_sealed=False) == "touched"
    assert resolve_card_status(q("A.SH", "14:57:18", 10.8, high=10.8, bidv=21, askv=21), 11.0, ever_sealed=False, last_sealed=False) == "rush"
    assert resolve_card_status(q("A.SH", "14:57:18", 10.8, high=11.0, bidv=21, askv=21), None, ever_sealed=False, last_sealed=False) == "rush"
