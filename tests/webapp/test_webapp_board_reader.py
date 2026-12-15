import sqlite3
from datetime import date

from qsys.data.board.reconcile import Mismatch
from tests.webapp.board_fixtures import DAY, PREV, build, reader, shadow, t


def test_latest_view_builds_ladder_columns_and_compare(tmp_path):
    build(tmp_path)
    sh = shadow()
    v = reader(tmp_path, sh=sh).view()
    assert v.available and v.mode == "live" and v.at == t("09:31:30")
    assert v.sentiment.sealed == 2 and v.sentiment.limit_down == 1
    a, b = v.cards["A.SH"], v.cards["B.SZ"]
    assert (a.status, a.height, a.open_times, a.resealed) == ("sealed", 2, 1, True)
    assert a.first_seal == t("09:30:58") and a.name == "甲科技" and a.is_st is False
    assert (b.status, b.height, b.column) == ("sealed", 1, "885001.TI")
    assert [(c.code, c.name, c.sealed_count) for c in v.columns] == [("885001.TI", "机器人", 2)]
    rows = {r.key: r for r in v.rows}
    assert rows["2"].cells["885001.TI"] == ["A.SH"] and rows["2"].yesterday == 1
    assert rows["1"].cells["885001.TI"] == ["B.SZ"]
    groups = {g.level: g for g in v.compare}
    assert [(i.symbol, i.status, i.prediction) for i in groups[1].items] == [
        ("A.SH", "promoted", 0.42)]
    c = groups[2].items[0]
    assert (c.symbol, c.status, round(c.pct, 4)) == ("C.SZ", "limit_down", -0.1)
    assert sh.calls == [PREV] and v.shadow.hits == 1
    assert [e.kind for e in v.timeline] == ["reseal", "seal", "open", "seal"]


def test_replay_uses_only_records_up_to_t(tmp_path):
    build(tmp_path)
    v = reader(tmp_path).view(DAY, t("09:31:20"))
    assert v.at == t("09:31:15")
    a = v.cards["A.SH"]
    assert (a.status, a.open_times, a.resealed, a.height) == ("broken", 1, False, None)
    assert v.cards["B.SZ"].status == "sealed"
    assert [e.kind for e in v.timeline] == ["seal", "open", "seal"]
    early = reader(tmp_path).view(DAY, t("09:31:05"))
    assert set(early.cards) == {"A.SH", "B.SZ"} and early.cards["B.SZ"].status == "rush"


def test_after_compaction_reads_series_including_yesterday_list(tmp_path):
    store = build(tmp_path)
    assert store.compact(DAY, t("15:10:00")) is None
    assert not store.raw_path(DAY).exists()
    v = reader(tmp_path).view()
    groups = {g.level: g for g in v.compare}
    assert groups[2].items[0].status == "limit_down"  # C 未入选，但序列里保留了它
    s = reader(tmp_path).series(DAY, "A.SH")
    assert s.available and s.limit_up == 11.0 and s.prev_close == 10.0
    assert [p.volume for p in s.points] == [None, 80, 20]
    assert not reader(tmp_path).series(DAY, "Z.SZ").available


def test_final_mode_marks_direct_mismatches_and_uses_today_prediction(tmp_path):
    store = build(tmp_path)
    store.save_reconcile(DAY, [Mismatch("A.SH", "open_times", 1, 2)], t("17:30:00"))
    sh = shadow()
    v = reader(tmp_path, sh=sh).view()
    assert v.mode == "final" and v.mismatch_count == 1
    assert v.cards["A.SH"].diffs == {"open_times": 2}
    assert sh.calls == [DAY] and v.shadow.hits is None
    assert reader(tmp_path, today=date(2026, 11, 14)).view().mode == "history"


def test_unknown_inputs_stay_unknown(tmp_path):
    build(tmp_path, concepts=False, heights=False)
    v = reader(tmp_path).view()
    assert [c.name for c in v.columns] == ["全部（题材不可用）"]
    assert all(c.height is None for c in v.cards.values())
    assert {r.key for r in v.rows} == {"1", "unknown", "other"}
    assert v.compare == [] and v.curves == []


def test_missing_store_and_unknown_day(tmp_path):
    assert not reader(tmp_path).view().available
    build(tmp_path)
    v = reader(tmp_path).view(date(2026, 10, 1))
    assert not v.available and v.days == [DAY]


def test_reader_never_writes(tmp_path):
    build(tmp_path)
    before = (tmp_path / "board.sqlite3").read_bytes()
    reader(tmp_path).view()
    reader(tmp_path).series(DAY, "A.SH")
    assert (tmp_path / "board.sqlite3").read_bytes() == before
    con = sqlite3.connect(tmp_path / "board.sqlite3")
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"


def test_board_reader_uses_limit_up_v2_arena_predictions(tmp_path):
    from datetime import datetime, timezone
    from qsys.research.limit_up_v2.arena_store import (
        ArenaModelRecord, ArenaPickRecord, ArenaReader, ArenaSnapshotRecord, ArenaWriter,
    )
    from qsys.webapp.queries.board_reader import LimitUpBoardReader

    build(tmp_path)
    arena_db = tmp_path / "arena.sqlite3"
    store = ArenaWriter(arena_db)
    store.register_model(ArenaModelRecord(
        model_id="cont_v2_champ",
        role="champion",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path="/tmp/model.joblib",
        artifact_sha="a" * 64,
        config_sha="b" * 64,
        registered_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    ))
    store.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=PREV,
        target_session=DAY,
        model_id="cont_v2_champ",
        model_role="champion",
        generated_at=datetime(2026, 11, 11, 19, 35, tzinfo=timezone.utc),
        sentiment_regime="neutral",
        action="TRADE",
        eligible_count=10,
        drift_psi=0.05,
        data_sha="c" * 64,
        expert_weights={"lgb": 1.0},
        picks=(
            ArenaPickRecord(
                rank=1, symbol="A.SH", pool_tier="main",
                p_fill=0.5, expected_net_return=0.02, q10_return=-0.03,
                p_touch=0.6, p_seal_given_touch=0.7, p_close=0.42,
                utility=0.015, disagreement_std=0.01, uncertainty_level="low",
                selected_for_trade=True, attribution={},
            ),
        ),
    ))

    r = LimitUpBoardReader(tmp_path, arena=ArenaReader(arena_db), today=lambda: DAY)
    v = r.view()
    assert v.shadow is not None
    assert v.shadow.state == "ready"
    assert v.shadow.model_version == "cont_v2_champ"
    assert v.shadow.prediction_date == PREV
    assert v.shadow.scored == 1
    assert v.shadow.hits == 1
    by_sym = {i.symbol: i for g in v.compare for i in g.items}
    assert by_sym["A.SH"].prediction == 0.42

    # 历史/盘后查 DAY 尚无评分时，如实返回 empty
    v_post = LimitUpBoardReader(tmp_path, arena=ArenaReader(arena_db), today=lambda: date(2026, 11, 14)).view()
    assert v_post.shadow is not None
    assert v_post.shadow.state == "empty"
    assert v_post.shadow.prediction_date == DAY


def test_board_compare_arena_shadow_requires_continuation_champion(tmp_path):
    """#785 PR2 回归：打板看板只消费 continuation champion，不跨池匹配 first_board 也不回退 challenger/retired。"""
    from datetime import datetime, timezone
    from qsys.research.limit_up_v2.arena_store import (
        ArenaModelRecord, ArenaPickRecord, ArenaReader, ArenaSnapshotRecord, ArenaWriter,
    )
    from qsys.webapp.queries.board_reader import LimitUpBoardReader

    build(tmp_path)
    arena_db = tmp_path / "arena_other.sqlite3"
    store = ArenaWriter(arena_db)
    store.register_model(ArenaModelRecord(
        model_id="fb_champ", role="champion", pool="first_board",
        entry_mode="auction_limit_gate", exit_policy="two_stage_limit_hold",
        artifact_path="/tmp/fb.joblib", artifact_sha="a" * 64, config_sha="b" * 64,
        registered_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    ))
    store.register_model(ArenaModelRecord(
        model_id="cont_chal", role="challenger", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
        artifact_path="/tmp/chal.joblib", artifact_sha="a" * 64, config_sha="b" * 64,
        registered_at=datetime(2026, 11, 1, 1, tzinfo=timezone.utc),
    ))
    store.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=PREV, target_session=DAY, model_id="fb_champ", model_role="champion",
        generated_at=datetime(2026, 11, 11, 19, 35, tzinfo=timezone.utc),
        sentiment_regime="neutral", action="TRADE", eligible_count=10, drift_psi=0.05,
        data_sha="c" * 64, expert_weights={"lgb": 1.0},
        picks=(ArenaPickRecord(
            rank=1, symbol="A.SH", pool_tier="main",
            p_fill=0.5, expected_net_return=0.02, q10_return=-0.03,
            p_touch=0.7, p_seal_given_touch=0.8, p_close=0.56,
            utility=0.015, disagreement_std=0.01, uncertainty_level="low",
            selected_for_trade=True, attribution={},
        ),),
    ))

    r = LimitUpBoardReader(tmp_path, arena=ArenaReader(arena_db), today=lambda: DAY)
    v_empty = r.view()
    assert v_empty.shadow is not None
    assert v_empty.shadow.state == "empty"
    assert v_empty.shadow.model_version is None

    # 注册 continuation champion 后，即使 first_board champion 排在前面也必须选用 continuation champion
    store.register_model(ArenaModelRecord(
        model_id="cont_champ", role="champion", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
        artifact_path="/tmp/cont.joblib", artifact_sha="a" * 64, config_sha="b" * 64,
        registered_at=datetime(2026, 11, 1, 2, tzinfo=timezone.utc),
    ))
    store.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=PREV, target_session=DAY, model_id="cont_champ", model_role="champion",
        generated_at=datetime(2026, 11, 11, 19, 36, tzinfo=timezone.utc),
        sentiment_regime="neutral", action="TRADE", eligible_count=10, drift_psi=0.05,
        data_sha="c" * 64, expert_weights={"lgb": 1.0},
        picks=(ArenaPickRecord(
            rank=1, symbol="A.SH", pool_tier="main",
            p_fill=0.5, expected_net_return=0.02, q10_return=-0.03,
            p_touch=0.6, p_seal_given_touch=0.7, p_close=0.42,
            utility=0.015, disagreement_std=0.01, uncertainty_level="low",
            selected_for_trade=True, attribution={},
        ),),
    ))
    v_ready = r.view()
    assert v_ready.shadow is not None
    assert v_ready.shadow.state == "ready"
    assert v_ready.shadow.model_version == "cont_champ"


def test_closing_auction_replay_preserves_sealed_broken_ladder_and_compare(tmp_path):
    """#674：14:56 -> 14:58（收盘集合竞价）-> 15:00 跨帧回放中，封板/炸板卡片、梯队与昨日连板对照连续不掉线。"""
    from qsys.data.board.concepts import ConceptSnapshot
    from qsys.data.board.live import BoardDay
    from qsys.data.board.store import BoardStore
    from qsys.live.messages import MarketQuote

    limits = {"A.SH": (11.0, 9.0), "B.SZ": (11.0, 9.0), "C.SZ": (11.0, 9.0)}
    concepts = ConceptSnapshot(
        DAY, t("08:40:00"),
        {"885001.TI": frozenset({"A.SH", "B.SZ"}), "885002.TI": frozenset({"C.SZ"})},
        {"885001.TI": 2, "885002.TI": 1}, "s" * 64,
    )

    def _q(sym: str, hhmmss: str, price: float, *, high: float | None = None, bidv: int = 0, askv: int = 0):
        return MarketQuote(
            symbol=sym, at=t(hhmmss), price=price, open=10.0, high=high if high is not None else price,
            low=10.0, prev_close=10.0, bid1=price, bid1_volume=bidv, ask1_volume=askv,
        )

    store = BoardStore(tmp_path)
    store.save_preparation(
        DAY, prev_day=PREV, limits=limits,
        prev_heights={"A.SH": 1, "B.SZ": 1, "C.SZ": 2},
        heights_error=None, st_symbols=[], concepts=concepts,
        concept_names={"885001.TI": "机器人", "885002.TI": "固态电池"},
        concept_error=None, prepared_at=t("08:58:00"),
    )
    board = store.load_board_day(DAY)

    frames = [
        ("14:55:00", {
            "A.SH": _q("A.SH", "14:55:00", 11.0, bidv=100000, askv=0),
            "B.SZ": _q("B.SZ", "14:55:00", 11.0, bidv=50000, askv=0),
        }),
        ("14:56:48", {
            "A.SH": _q("A.SH", "14:56:48", 11.0, bidv=114731, askv=0),
            "B.SZ": _q("B.SZ", "14:56:48", 10.8, high=11.0, bidv=200, askv=100),
            "C.SZ": _q("C.SZ", "14:56:48", 9.0, bidv=0, askv=500),
        }),
        ("14:58:06", {
            "A.SH": _q("A.SH", "14:58:03", 11.0, bidv=50, askv=50),
            "B.SZ": _q("B.SZ", "14:58:03", 10.8, high=11.0, bidv=30, askv=30),
            "C.SZ": _q("C.SZ", "14:58:03", 9.0, bidv=10, askv=10),
        }),
        ("15:00:06", {
            "A.SH": _q("A.SH", "15:00:00", 11.0, bidv=114139, askv=0),
            "B.SZ": _q("B.SZ", "15:00:00", 10.8, high=11.0, bidv=100, askv=200),
            "C.SZ": _q("C.SZ", "15:00:00", 9.0, bidv=0, askv=500),
        }),
    ]
    for pub, quotes in frames:
        store.append_raw(DAY, t(pub), quotes)
        res = board.ingest(t(pub), quotes)
        assert res is not None
        events, sent = res
        store.save_step(DAY, t(pub), events, sent, board.tracked)

    r = reader(tmp_path)
    v_1458 = r.view(DAY, t("14:58:10"))
    assert v_1458.at == t("14:58:06")
    assert (v_1458.cards["A.SH"].status, v_1458.cards["A.SH"].height, v_1458.cards["A.SH"].open_times) == ("sealed", 2, 0)
    assert (v_1458.cards["B.SZ"].status, v_1458.cards["B.SZ"].height, v_1458.cards["B.SZ"].open_times) == ("broken", None, 1)
    rows_1458 = {row.key: row for row in v_1458.rows}
    assert rows_1458["2"].cells["885001.TI"] == ["A.SH"]
    assert v_1458.sentiment.sealed == 1 and v_1458.sentiment.broken == 1 and v_1458.sentiment.seal_unknown == 0
    cmp_1458 = {g.level: {i.symbol: i.status for i in g.items} for g in v_1458.compare}
    assert cmp_1458[1] == {"A.SH": "promoted", "B.SZ": "broken"}
    assert cmp_1458[2]["C.SZ"] != "limit_down"  # 集合竞价虚拟跌停价不误标 limit_down

    v_1500 = r.view(DAY, t("15:00:10"))
    assert (v_1500.cards["A.SH"].status, v_1500.cards["A.SH"].open_times, v_1500.cards["A.SH"].resealed) == ("sealed", 0, False)
    assert (v_1500.cards["B.SZ"].status, v_1500.cards["B.SZ"].open_times) == ("broken", 1)
    cmp_1500 = {g.level: {i.symbol: i.status for i in g.items} for g in v_1500.compare}
    assert cmp_1500[2]["C.SZ"] == "limit_down"
