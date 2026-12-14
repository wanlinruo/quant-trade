from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import polars as pl
import pytest

from qsys.research.limit_up_v2.arena import (
    ArenaInputsNotReady,
    PromotionGateConfig,
    arena_target_session,
    require_arena_limit_list,
    backfill_arena_outcomes,
    evaluate_challenger_promotion,
    score_arena_day,
)
from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaOutcomeRecord,
    ArenaPickRecord,
    ArenaReader,
    ArenaSnapshotRecord,
    ArenaWriter,
    PromotionProposalRecord,
)
from qsys.research.limit_up_v2.briefing import (
    build_overnight_briefing,
    build_weekly_error_ledger,
    render_briefing_markdown,
)
from qsys.research.limit_up_v2.ensemble import (
    DailyExpertObservation,
    OnlineExpertWeighter,
    blend_expert_predictions,
)


SHANGHAI = ZoneInfo("Asia/Shanghai")


def _sessions(start: date, count: int) -> list[date]:
    days: list[date] = []
    cur = start
    while len(days) < count:
        if cur.weekday() < 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def test_arena_schedule_requires_trading_calendar_and_current_limit_list(tmp_path: Path):
    earlier, today, holiday, later = [date(2026, 12, d) for d in (2, 3, 4, 7)]
    calendar = tmp_path / "trading_calendar/year=2026/part.parquet"
    calendar.parent.mkdir(parents=True)
    pl.DataFrame({
        "dt": [earlier, today, holiday, later],
        "is_open": [True, True, False, True],
    }).write_parquet(calendar)
    assert arena_target_session(tmp_path, today) == later
    assert arena_target_session(tmp_path, holiday) is None
    with pytest.raises(ValueError, match="unambiguous"):
        arena_target_session(tmp_path, date(2026, 12, 8))

    limits = tmp_path / "limit_list_daily/year=2026/part.parquet"
    limits.parent.mkdir(parents=True)
    pl.DataFrame({"dt": [earlier, later], "limit_type": ["U", "U"]}).write_parquet(limits)
    with pytest.raises(ArenaInputsNotReady, match=today.isoformat()):
        require_arena_limit_list(tmp_path, today)
    pl.DataFrame({"dt": [today], "limit_type": ["U"]}).write_parquet(limits)
    require_arena_limit_list(tmp_path, today)


def test_hedge_weighter_rewards_winners_enforces_floor_and_ignores_unsettled():
    days = _sessions(date(2026, 1, 2), 15)
    weighter = OnlineExpertWeighter(eta=4.0, min_weight=0.10, window_days=10)
    obs = {
        "winner": [
            DailyExpertObservation(d, daily_return_contrib=0.015, brier_fill=0.05, brier_close=0.05)
            for d in days
        ],
        "idle": [
            DailyExpertObservation(d, daily_return_contrib=0.0, brier_fill=0.12, brier_close=0.12)
            for d in days
        ],
        "loser": [
            DailyExpertObservation(d, daily_return_contrib=-0.02, brier_fill=0.30, brier_close=0.30)
            for d in days
        ],
    }
    obs["winner"].append(
        DailyExpertObservation(
            days[-1] + timedelta(days=3),
            daily_return_contrib=-0.50, brier_fill=1.0, brier_close=1.0,
            fully_settled=False,
        )
    )
    weights = weighter.compute_weights(["winner", "idle", "loser"], obs)
    assert sum(weights.values()) == pytest.approx(1.0)
    assert weights["winner"] > weights["idle"] > weights["loser"]
    assert weights["loser"] >= 0.10 - 1e-9


def test_blend_expert_predictions_penalises_high_disagreement_and_preserves_identity():
    outputs = {
        "e1": {
            "p_fill": np.array([0.8, 0.8]),
            "expected_net_return": np.array([0.04, 0.08]),
            "q10_return": np.array([-0.03, -0.03]),
            "p_touch": np.array([0.7, 0.7]),
            "p_seal_given_touch": np.array([0.6, 0.6]),
            "utility": np.array([0.03, 0.03]),
        },
        "e2": {
            "p_fill": np.array([0.8, 0.8]),
            "expected_net_return": np.array([0.04, -0.02]),
            "q10_return": np.array([-0.03, -0.03]),
            "p_touch": np.array([0.5, 0.5]),
            "p_seal_given_touch": np.array([0.8, 0.8]),
            "utility": np.array([0.03, 0.03]),
        },
    }
    blended = blend_expert_predictions(outputs, {"e1": 0.5, "e2": 0.5}, uncertainty_penalty=0.5)
    assert blended["uncertainty_level"][0] == "low"
    assert blended["disagreement_std"][0] == pytest.approx(0.0)
    assert blended["utility"][0] == pytest.approx(0.03)
    assert blended["uncertainty_level"][1] == "high"
    assert blended["disagreement_std"][1] == pytest.approx(0.05)
    assert blended["utility"][1] == pytest.approx(0.005)
    assert np.allclose(
        blended["p_close"], blended["p_touch"] * blended["p_seal_given_touch"], atol=1e-9,
    )


def _seed_models(writer: ArenaWriter, *, extra_challenger: bool = False) -> None:
    now = datetime(2026, 1, 2, 19, 30, tzinfo=SHANGHAI)
    specs = [("champ-v1", "champion", "a"), ("chall-v2", "challenger", "b")]
    if extra_challenger:
        specs.append(("chall-v3", "challenger", "c"))
    for mid, role, ch in specs:
        writer.register_model(
            ArenaModelRecord(
                model_id=mid,
                role=role,
                pool="continuation",
                entry_mode="overnight_limit_queue",
                exit_policy="two_stage_limit_hold",
                artifact_path=f"/tmp/{mid}.joblib",
                artifact_sha=ch * 64,
                registered_at=now,
            )
        )


def test_arena_writer_refuses_non_arena_sqlite_database(tmp_path: Path):
    """P0-6: ArenaWriter must refuse touching an existing non-arena SQLite DB (e.g. #212)."""
    shadow_db = tmp_path / "limit-up-shadow.sqlite3"
    with sqlite3.connect(str(shadow_db)) as con:
        con.execute("CREATE TABLE shadow_snapshots (prediction_date TEXT PRIMARY KEY)")
        con.execute("INSERT INTO shadow_snapshots VALUES ('2026-12-01')")
    with pytest.raises(ValueError, match="non-arena SQLite database"):
        ArenaWriter(shadow_db)
    # Verify original DB tables untouched
    with sqlite3.connect(str(shadow_db)) as con:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"shadow_snapshots"}


def test_arena_store_full_immutability_and_readonly_isolation(tmp_path: Path):
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _seed_models(writer)

    snap = ArenaSnapshotRecord(
        prediction_date=date(2026, 1, 5),
        target_session=date(2026, 1, 6),
        model_id="champ-v1",
        model_role="champion",
        generated_at=datetime(2026, 1, 5, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong",
        action="TRADE",
        eligible_count=20,
        data_sha="1" * 64,
        picks=(
            ArenaPickRecord(
                rank=1, symbol="600001.SH", pool_tier="1to2",
                p_fill=0.7, expected_net_return=0.03, q10_return=-0.04,
                p_touch=0.8, p_seal_given_touch=0.75, p_close=0.60,
                utility=0.021, selected_for_trade=True,
                attribution={"positive": [{"feature": "fd_to_amount", "contribution": 0.02}], "negative": []},
            ),
        ),
    )
    assert writer.publish_snapshot(snap) is True
    assert writer.publish_snapshot(snap) is False

    # Mutating pick score even with identical data_sha & action MUST be detected by snapshot_sha
    mutated_pick = snap.picks[0].model_copy(update={"utility": 0.099})
    with pytest.raises(ValueError, match="immutable snapshot conflict"):
        writer.publish_snapshot(snap.model_copy(update={"picks": (mutated_pick,)}))

    outcome = ArenaOutcomeRecord(
        prediction_date=date(2026, 1, 5),
        model_id="champ-v1",
        symbol="600001.SH",
        observed_at=datetime(2026, 1, 7, 18, 0, tzinfo=SHANGHAI),
        outcome_filled=True,
        outcome_fill_reason="filled_at_auction_open",
        outcome_net_return=0.045,
        outcome_exit_date=date(2026, 1, 7),
        outcome_exit_reason="two_stage_1125_exit",
        actual_touch=True,
        actual_close=True,
    )
    assert writer.record_outcomes([outcome]) == 1
    assert writer.record_outcomes([outcome]) == 0
    # Changing exit_reason or fill_reason must also raise conflict
    with pytest.raises(ValueError, match="immutable outcome conflict"):
        writer.record_outcomes([outcome.model_copy(update={"outcome_exit_reason": "next_open_exit"})])

    loaded = reader.get_snapshot(date(2026, 1, 5), "champ-v1")
    assert loaded is not None and loaded.picks[0].symbol == "600001.SH"
    with sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True) as ro:
        ro.execute("PRAGMA query_only=ON")
        with pytest.raises(sqlite3.OperationalError):
            ro.execute("DELETE FROM arena_snapshots")


def test_retrospective_snapshot_rejected_by_score(tmp_path: Path):
    """P0-1: score_arena_day rejects snapshots generated at or after target_session 09:15."""
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    with pytest.raises(ValueError, match="retrospective snapshot rejected"):
        score_arena_day(
            tmp_path, writer, reader,
            prediction_date=date(2026, 1, 5),
            target_session=date(2026, 1, 6),
            generated_at=datetime(2026, 1, 6, 9, 15, tzinfo=SHANGHAI),
        )


def test_promotion_rejects_low_thresholds_zero_evidence_and_double_champion(tmp_path: Path):
    """P0-4 & P0-5: hard 60/30 thresholds, real DB ledger evidence check, and single champion."""
    with pytest.raises(ValueError, match="min_sessions cannot be below 60"):
        PromotionGateConfig(min_sessions=10)
    with pytest.raises(ValueError, match="min_fills cannot be below 30"):
        PromotionGateConfig(min_fills=5)

    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _seed_models(writer, extra_challenger=True)

    # Zero-snapshot proposal MUST be rejected even if self-reported numbers claim 60/35 (P0-4)
    fake_prop = PromotionProposalRecord(
        proposal_id="fake-zero-ledger", challenger_id="chall-v2", champion_id="champ-v1",
        created_at=datetime(2026, 4, 1, 20, 0, tzinfo=SHANGHAI),
        window_sessions=60, challenger_fills=35,
        challenger_cum_return=0.12, champion_cum_return=0.02,
        bootstrap_ci_low=0.002, status="proposed",
        evidence={"checks": {"sufficient_sessions": True}},
    )
    with pytest.raises(ValueError, match="ledger holds only 0 common settled sessions"):
        writer.create_promotion_proposal(fake_prop)

    # Seed 60 real settled prospective sessions for champ-v1, chall-v2, and chall-v3
    days = _sessions(date(2026, 1, 5), 62)
    for idx, day in enumerate(days[:-2]):
        target, exit_d = days[idx + 1], days[idx + 2]
        for mid, role in (("champ-v1", "champion"), ("chall-v2", "challenger"), ("chall-v3", "challenger")):
            writer.publish_snapshot(
                ArenaSnapshotRecord(
                    prediction_date=day, target_session=target,
                    model_id=mid, model_role=role,
                    generated_at=datetime.combine(day, time(19, 35), tzinfo=SHANGHAI),
                    sentiment_regime="strong", action="TRADE", eligible_count=10,
                    data_sha="d" * 64,
                    picks=(
                        ArenaPickRecord(
                            rank=1, symbol="600001.SH", pool_tier="1to2",
                            p_fill=0.8, expected_net_return=0.03, q10_return=-0.02,
                            p_touch=0.8, p_seal_given_touch=0.75, p_close=0.60,
                            utility=0.024, selected_for_trade=True,
                        ),
                    ),
                )
            )
            writer.record_outcomes([
                ArenaOutcomeRecord(
                    prediction_date=day, model_id=mid, symbol="600001.SH",
                    observed_at=datetime.combine(exit_d, time(18, 0), tzinfo=SHANGHAI),
                    outcome_filled=True, outcome_fill_reason="filled_at_auction_open",
                    outcome_net_return=0.04 if role == "challenger" else 0.005,
                    outcome_exit_date=exit_d, outcome_exit_reason="next_open_exit",
                    actual_touch=True, actual_close=True,
                ),
            ])

    # Two valid proposals backed by real ledger evidence: second approval MUST fail
    for pid, cid in (("prop-v2", "chall-v2"), ("prop-v3", "chall-v3")):
        writer.create_promotion_proposal(
            PromotionProposalRecord(
                proposal_id=pid, challenger_id=cid, champion_id="champ-v1",
                created_at=datetime(2026, 4, 1, 20, 0, tzinfo=SHANGHAI),
                window_sessions=60, challenger_fills=60,
                challenger_cum_return=0.20, champion_cum_return=0.02,
                bootstrap_ci_low=0.002, status="proposed",
                evidence={"checks": {"sufficient_sessions": True, "beats": True}},
            )
        )
    writer.approve_promotion(
        "prop-v2", approved_by="maintainer",
        decided_at=datetime(2026, 4, 1, 21, 0, tzinfo=SHANGHAI),
    )
    with pytest.raises(ValueError, match="no longer the active champion"):
        writer.approve_promotion(
            "prop-v3", approved_by="maintainer",
            decided_at=datetime(2026, 4, 1, 21, 5, tzinfo=SHANGHAI),
        )
    assert [m.model_id for m in reader.list_models(role="champion")] == ["chall-v2"]


def test_backfill_skips_missing_flags_and_uses_first_board_label(tmp_path: Path):
    """P0-2: backfill skips symbols missing flags and uses is_first_board for first_board pool."""
    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)

    d_pred = date(2026, 1, 5)
    d_target = date(2026, 1, 6)
    d_exit = date(2026, 1, 7)

    # Minimal warehouse with 2 symbols on d_target; 600002.SH is missing from daily_flags
    for name, df in (
        ("trading_calendar", pl.DataFrame({
            "dt": [d_pred, d_target, d_exit],
            "is_open": [True, True, True],
        })),
        ("market_regime", pl.DataFrame({"dt": [d_pred, d_target, d_exit]})),
        ("daily_flags", pl.DataFrame({
            "dt": [d_target, d_exit], "symbol": ["600001.SH", "600001.SH"],
            "touched_limit_up": [True, False], "is_limit_up": [True, False],
            "is_first_board": [False, False], "is_st": [False, False],
        })),
        ("security_status_daily", pl.DataFrame({
            "dt": [d_target, d_exit], "symbol": ["600001.SH", "600001.SH"],
            "is_suspended": [False, False], "is_delisting": [False, False],
        })),
        ("bar_daily", pl.DataFrame({
            "dt": [d_target, d_exit], "symbol": ["600001.SH", "600001.SH"],
            "open": [10.3, 10.6], "high": [11.0, 10.8], "low": [10.1, 10.5],
            "close": [11.0, 10.7], "pre_close": [10.0, 11.0],
        })),
        ("price_limit_daily", pl.DataFrame({
            "dt": [d_target, d_exit], "symbol": ["600001.SH", "600001.SH"],
            "pre_close": [10.0, 11.0], "limit_up": [11.0, 12.1], "limit_down": [9.0, 9.9],
        })),
    ):
        folder = wh / name / "year=2026"
        folder.mkdir(parents=True, exist_ok=True)
        df.write_parquet(folder / "part.parquet")
    (wh / "corporate_actions").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": pl.Series([], dtype=pl.String),
        "ex_date": pl.Series([], dtype=pl.Date),
        "cash_per_share": pl.Series([], dtype=pl.Float64),
        "stock_per_share": pl.Series([], dtype=pl.Float64),
        "rights_per_share": pl.Series([], dtype=pl.Float64),
        "rights_price": pl.Series([], dtype=pl.Float64),
    }).write_parquet(wh / "corporate_actions" / "part.parquet")

    writer.register_model(
        ArenaModelRecord(
            model_id="fb-champ", role="champion", pool="first_board",
            entry_mode="overnight_limit_queue", exit_policy="next_open",
            artifact_path="/tmp/fb.joblib", artifact_sha="f" * 64,
            registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
        )
    )
    writer.publish_snapshot(
        ArenaSnapshotRecord(
            prediction_date=d_pred, target_session=d_target,
            model_id="fb-champ", model_role="champion",
            generated_at=datetime(2026, 1, 5, 19, 35, tzinfo=SHANGHAI),
            sentiment_regime="strong", action="TRADE", eligible_count=2,
            data_sha="e" * 64,
            picks=(
                ArenaPickRecord(
                    rank=1, symbol="600001.SH", pool_tier="cold_20d",
                    p_fill=0.7, expected_net_return=0.03, q10_return=-0.03,
                    p_touch=0.7, p_seal_given_touch=0.5, p_close=0.35,
                    utility=0.02, selected_for_trade=True,
                ),
                ArenaPickRecord(
                    rank=2, symbol="600002.SH", pool_tier="cold_20d",
                    p_fill=0.6, expected_net_return=0.02, q10_return=-0.03,
                    p_touch=0.6, p_seal_given_touch=0.5, p_close=0.30,
                    utility=0.01, selected_for_trade=False,
                ),
            ),
        )
    )
    recorded = backfill_arena_outcomes(
        wh, writer, reader, observed_at=datetime(2026, 1, 7, 18, 0, tzinfo=SHANGHAI),
    )
    assert recorded == 1  # 600002.SH skipped because daily_flags missing
    joined = {r["symbol"]: r for r in reader.fetch_joined_records(model_id="fb-champ")}
    # For first_board pool, is_limit_up=True but is_first_board=False -> actual_close MUST be False
    assert joined["600001.SH"]["actual_close"] is False
    assert joined["600002.SH"]["outcome_filled"] is None


def test_promotion_gate_requires_human_approval_and_briefing_preserves_history(tmp_path: Path):
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)
    _seed_models(writer)

    days = _sessions(date(2026, 1, 5), 65)
    for idx, day in enumerate(days[:-2]):
        target = days[idx + 1]
        exit_d = days[idx + 2]
        is_freezing = (idx == 62)
        for mid, role, is_chall in (("champ-v1", "champion", False), ("chall-v2", "challenger", True)):
            action = "NO_TRADE" if is_freezing else "TRADE"
            picks = (
                ArenaPickRecord(
                    rank=1, symbol="600001.SH", pool_tier="1to2",
                    p_fill=0.80, expected_net_return=0.04 if is_chall else 0.01,
                    q10_return=-0.03, p_touch=0.8, p_seal_given_touch=0.75, p_close=0.60,
                    utility=0.032 if is_chall else 0.008,
                    selected_for_trade=(not is_freezing),
                    attribution={
                        "positive": [{"feature": "fd_to_amount", "contribution": 0.018}],
                        "negative": [{"feature": "open_times", "contribution": -0.004}],
                    },
                ),
                ArenaPickRecord(
                    rank=2, symbol="600002.SH", pool_tier="2to3",
                    p_fill=0.60, expected_net_return=0.01,
                    q10_return=-0.05, p_touch=0.5, p_seal_given_touch=0.6, p_close=0.30,
                    utility=0.005, selected_for_trade=False,
                    attribution={},
                ),
            )
            writer.publish_snapshot(
                ArenaSnapshotRecord(
                    prediction_date=day,
                    target_session=target,
                    model_id=mid,
                    model_role=role,
                    generated_at=datetime.combine(day, time(19, 35), tzinfo=SHANGHAI),
                    sentiment_regime="freezing" if is_freezing else "strong",
                    action=action,
                    eligible_count=15,
                    data_sha="c" * 64,
                    picks=picks,
                )
            )
            ret1 = -0.06 if is_freezing else (0.045 if is_chall else 0.005)
            ret2 = 0.08 if idx == 10 else -0.02
            writer.record_outcomes([
                ArenaOutcomeRecord(
                    prediction_date=day, model_id=mid, symbol="600001.SH",
                    observed_at=datetime.combine(exit_d, time(18, 0), tzinfo=SHANGHAI),
                    outcome_filled=True, outcome_fill_reason="filled_at_auction_open",
                    outcome_net_return=ret1, outcome_exit_date=exit_d,
                    outcome_exit_reason="two_stage_1125_exit",
                    actual_touch=True, actual_close=True,
                ),
                ArenaOutcomeRecord(
                    prediction_date=day, model_id=mid, symbol="600002.SH",
                    observed_at=datetime.combine(exit_d, time(18, 0), tzinfo=SHANGHAI),
                    outcome_filled=True, outcome_fill_reason="filled_at_auction_open",
                    outcome_net_return=ret2, outcome_exit_date=exit_d,
                    outcome_exit_reason="two_stage_1425_exit",
                    actual_touch=True, actual_close=False,
                ),
            ])

    verdict = evaluate_challenger_promotion(
        writer, reader, "chall-v2",
        config=PromotionGateConfig(min_sessions=60, min_fills=30, bootstrap_samples=400),
        now=datetime(2026, 4, 20, 20, 0, tzinfo=SHANGHAI),
    )
    assert verdict["eligible"] is True
    assert verdict["proposal_id"] is not None
    assert [m.model_id for m in reader.list_models(role="champion")] == ["champ-v1"]

    approved = writer.approve_promotion(
        verdict["proposal_id"],
        approved_by="maintainer",
        decided_at=datetime(2026, 4, 20, 21, 0, tzinfo=SHANGHAI),
    )
    assert approved.status == "approved"
    assert [m.model_id for m in reader.list_models(role="champion")] == ["chall-v2"]

    # Historical briefing for days[61] MUST still show champ-v1 (the champion on that date)
    brief_trade = build_overnight_briefing(reader, days[61])
    assert brief_trade["overall_action"] == "TRADE"
    assert brief_trade["champion_pools"][0]["model_id"] == "champ-v1"
    md = render_briefing_markdown(brief_trade)
    assert "隔夜影子仿真研究简报" in md and "600001.SH" in md and "fd_to_amount" in md

    brief_freeze = build_overnight_briefing(reader, days[62])
    assert brief_freeze["overall_action"] == "NO_TRADE"
    assert brief_freeze["champion_pools"][0]["suggested_position_scale"] == 0.0

    ledger = build_weekly_error_ledger(reader, days[62], lookback_days=20, model_id="chall-v2")
    assert ledger["no_trade_audit"]["no_trade_sessions"] == 1
    assert ledger["no_trade_audit"]["hypothetical_mean_negative"] is True
    assert len(ledger["missed_topk_winners_top5"]) == 0 or ledger["missed_topk_winners_top5"][0]["outcome_net_return"] > 0


def test_hardening_symlink_unknown_policy_atomic_batch_lock_and_positive_return_gate(tmp_path: Path):
    """Verify Codex P0-1..P0-4 & P1 hardening invariants."""
    import fcntl
    from qsys.research.limit_up_v2.arena import _policy_from_metadata, shared_warehouse_lock

    # 1. Unknown gate_policy field (e.g. typo 'min_fill' instead of 'min_fill_prob') MUST fail
    with pytest.raises(ValueError, match="unknown gate_policy fields"):
        _policy_from_metadata({"gate_policy": {"min_fill": 0.20}})

    # 2. Symlink database path MUST be refused
    real_db = tmp_path / "real_arena.sqlite3"
    writer = ArenaWriter(real_db)
    link_db = tmp_path / "link_arena.sqlite3"
    link_db.symlink_to(real_db)
    with pytest.raises(ValueError, match="refusing symlink"):
        ArenaWriter(link_db)

    # 3. Re-registering same model_id with different metadata MUST fail
    _seed_models(writer)
    with pytest.raises(ValueError, match="different artifact_sha or metadata"):
        writer.register_model(
            ArenaModelRecord(
                model_id="champ-v1", role="champion", pool="continuation",
                entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
                artifact_path="/tmp/champ-v1.joblib", artifact_sha="a" * 64,
                registered_at=datetime(2026, 1, 2, 19, 30, tzinfo=SHANGHAI),
                metadata={"gate_policy": {"min_fill_prob": 0.30}},
            )
        )

    # 4. Atomic batch publish rolls back ALL snapshots if the 2nd snapshot conflicts
    day = date(2026, 1, 5)
    target = date(2026, 1, 6)
    s_champ = ArenaSnapshotRecord(
        prediction_date=day, target_session=target,
        model_id="champ-v1", model_role="champion",
        generated_at=datetime(2026, 1, 5, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="NO_TRADE", eligible_count=5,
        data_sha="1" * 64, picks=(),
    )
    s_chall = ArenaSnapshotRecord(
        prediction_date=day, target_session=target,
        model_id="chall-v2", model_role="challenger",
        generated_at=datetime(2026, 1, 5, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="NO_TRADE", eligible_count=5,
        data_sha="1" * 64, picks=(),
    )
    writer.publish_snapshot(s_chall)
    with pytest.raises(ValueError, match="immutable snapshot conflict"):
        writer.publish_snapshots_batch([
            s_champ,
            s_chall.model_copy(update={"data_sha": "2" * 64}),
        ])
    # s_champ must NOT have been committed on partial batch failure
    assert ArenaReader(real_db).get_snapshot(day, "champ-v1") is None

    # 5. Shared warehouse lock times out cleanly when exclusive lock is held
    lock_file = tmp_path / "warehouse-write.lock"
    with lock_file.open("a+") as excl:
        fcntl.flock(excl.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(TimeoutError, match="timed out"):
            with shared_warehouse_lock(lock_file, timeout_s=0.25):
                pass
        fcntl.flock(excl.fileno(), fcntl.LOCK_UN)

    # 6. Negative-return challenger cannot be proposed even if it lost less than champion
    neg_prop = PromotionProposalRecord(
        proposal_id="neg-1", challenger_id="chall-v2", champion_id="champ-v1",
        created_at=datetime(2026, 4, 1, 20, 0, tzinfo=SHANGHAI),
        window_sessions=60, challenger_fills=35,
        challenger_cum_return=-0.02, champion_cum_return=-0.10,
        bootstrap_ci_low=0.001, status="proposed",
        evidence={"checks": {"ok": True}},
    )
    with pytest.raises(ValueError, match="strictly positive"):
        writer.create_promotion_proposal(neg_prop)


def test_frozen_probability_calibrator_joblib_roundtrip_compat(tmp_path: Path) -> None:
    """Protect B3 (#785): frozen artifacts referencing limit_up_ranking._ProbabilityCalibrator still load."""
    import joblib
    import numpy as np
    from qsys.research.limit_up_ranking import _ProbabilityCalibrator

    cal = _ProbabilityCalibrator().fit(
        np.array([0.05, 0.15, 0.3, 0.5, 0.7, 0.9]),
        np.array([0, 0, 0, 1, 1, 1]),
    )
    out = tmp_path / "frozen_calibrator.joblib"
    joblib.dump(cal, out)
    loaded = joblib.load(out)
    probe = np.array([0.1, 0.4, 0.8])
    assert type(loaded).__module__ == "qsys.research.limit_up_ranking"
    assert np.allclose(loaded.predict(probe), cal.predict(probe))


def test_arena_in_tx_0915_cutoff_rejects_under_write_lock_and_allows_idempotent_replay_792(tmp_path: Path) -> None:
    """#792: if BEGIN IMMEDIATE lock wait crosses target_session 09:15:00 Asia/Shanghai, in-tx
    before_insert guard rejects with zero rows in arena_snapshots & arena_picks; exact idempotent
    replay after 09:15 still succeeds without triggering before_insert."""
    import sqlite3
    import threading
    from qsys.research.limit_up_v2.arena import PROSPECTIVE_CUTOFF_TIME

    db = tmp_path / "arena_792.sqlite3"
    writer = ArenaWriter(db)
    day = date(2026, 1, 5)
    target = date(2026, 1, 6)
    writer.register_model(ArenaModelRecord(
        model_id="champ-792", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
        role="champion", artifact_path=str(tmp_path / "m.joblib"),
        artifact_sha="a" * 64, manifest_sha="b" * 64,
        registered_at=datetime(2026, 1, 1, 12, 0, tzinfo=SHANGHAI),
    ))
    snap = ArenaSnapshotRecord(
        prediction_date=day, target_session=target,
        model_id="champ-792", model_role="champion",
        generated_at=datetime(2026, 1, 6, 9, 14, 59, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="TRADE", eligible_count=1,
        data_sha="1" * 64,
        picks=(ArenaPickRecord(
            rank=1, symbol="600001.SH", pool_tier="1to2",
            p_fill=0.8, expected_net_return=0.03, q10_return=-0.02,
            p_touch=0.7, p_seal_given_touch=0.6, p_close=0.42,
            utility=0.02, disagreement_std=0.01, uncertainty_level="low",
            selected_for_trade=True,
        ),),
    )

    cutoff = datetime.combine(target, PROSPECTIVE_CUTOFF_TIME, tzinfo=SHANGHAI)
    current_time = [datetime(2026, 1, 6, 9, 14, 59, tzinfo=SHANGHAI)]

    def _deadline_check() -> None:
        if current_time[0] >= cutoff:
            raise ValueError(f"prospective cutoff crossed: {current_time[0].isoformat()} >= {cutoff.isoformat()}")

    # Test both concurrent WRITE lock (BEGIN IMMEDIATE) and READ lock (BEGIN DEFERRED + SELECT)
    # crossing exact 09:15:00 Asia/Shanghai: BEGIN EXCLUSIVE waits for lock release, then
    # before_insert rejects with zero rows in arena_snapshots & arena_picks.
    for lock_mode in ("write", "read"):
        current_time[0] = datetime(2026, 1, 6, 9, 14, 59, tzinfo=SHANGHAI)
        lock_acquired = threading.Event()
        release_lock = threading.Event()

        def _hold_lock(mode: str = lock_mode) -> None:
            b_con = sqlite3.connect(str(db), isolation_level=None)
            try:
                if mode == "write":
                    b_con.execute("BEGIN IMMEDIATE")
                else:
                    b_con.execute("BEGIN DEFERRED")
                    b_con.execute("SELECT COUNT(*) FROM arena_snapshots").fetchone()
                lock_acquired.set()
                release_lock.wait(timeout=5.0)
                current_time[0] = datetime(2026, 1, 6, 9, 15, 0, tzinfo=SHANGHAI)
                b_con.execute("ROLLBACK")
            finally:
                b_con.close()

        t = threading.Thread(target=_hold_lock)
        t.start()
        assert lock_acquired.wait(timeout=2.0)
        _deadline_check()  # Passes before lock wait at 09:14:59
        threading.Timer(0.15, release_lock.set).start()

        with pytest.raises(ValueError, match="prospective cutoff crossed"):
            writer.publish_snapshots_batch([snap], before_insert=_deadline_check)
        t.join(timeout=3.0)

        con = sqlite3.connect(str(db))
        assert con.execute("SELECT COUNT(*) FROM arena_snapshots").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM arena_picks").fetchone()[0] == 0
        con.close()

    # Now publish legally before 09:15, then verify exact idempotent replay AFTER 09:15 succeeds
    current_time[0] = datetime(2026, 1, 6, 9, 14, 58, tzinfo=SHANGHAI)
    assert writer.publish_snapshots_batch([snap], before_insert=_deadline_check) == {"champ-792": True}
    current_time[0] = datetime(2026, 1, 6, 9, 15, 30, tzinfo=SHANGHAI)
    assert writer.publish_snapshots_batch([snap], before_insert=_deadline_check) == {"champ-792": False}


def test_retire_model_preserves_metadata_rejects_pending_proposals_and_allows_replacement_814(tmp_path: Path):
    """#814: retire_model atomically retires defective models, preserves metadata for PIT briefing,
    auto-rejects only related pending proposals, and allows registering a replacement champion."""
    import importlib.util
    import json
    from qsys.research.limit_up_v2.briefing import build_overnight_briefing

    db = tmp_path / "arena_814.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)

    old_meta = {
        "gate_policy": {
            "min_fill_prob": 0.2,
            "min_utility": 0.002,
            "max_tail_loss": 0.06,
            "allow_freezing": True,
            "max_picks_per_day": 3,
        },
        "drift_reference": {"schema_version": 1, "bin_edges": [0.0, 1.0], "proportions": [1.0]},
    }
    writer.register_model(ArenaModelRecord(
        model_id="champ-old", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
        role="champion", artifact_path=str(tmp_path / "old.joblib"),
        artifact_sha="a" * 64,
        registered_at=datetime(2026, 12, 2, 16, 0, tzinfo=SHANGHAI),
        metadata=old_meta,
    ))
    writer.register_model(ArenaModelRecord(
        model_id="chall-1", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
        role="challenger", artifact_path=str(tmp_path / "chall.joblib"),
        artifact_sha="b" * 64,
        registered_at=datetime(2026, 12, 2, 16, 0, tzinfo=SHANGHAI),
        metadata=old_meta,
    ))
    writer.register_model(ArenaModelRecord(
        model_id="other-champ", pool="first_board",
        entry_mode="auction_limit_gate", exit_policy="next_open",
        role="champion", artifact_path=str(tmp_path / "other_c.joblib"),
        artifact_sha="d" * 64,
        registered_at=datetime(2026, 12, 2, 16, 0, tzinfo=SHANGHAI),
        metadata=old_meta,
    ))
    writer.register_model(ArenaModelRecord(
        model_id="other-chall", pool="first_board",
        entry_mode="auction_limit_gate", exit_policy="next_open",
        role="challenger", artifact_path=str(tmp_path / "other_ch.joblib"),
        artifact_sha="e" * 64,
        registered_at=datetime(2026, 12, 2, 16, 0, tzinfo=SHANGHAI),
        metadata=old_meta,
    ))

    # Historical snapshot for champ-old
    day, target = date(2026, 12, 8), date(2026, 12, 9)
    writer.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=day, target_session=target,
        model_id="champ-old", model_role="champion",
        generated_at=datetime(2026, 12, 8, 19, 36, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="NO_TRADE", eligible_count=10,
        data_sha="1" * 64,
        picks=(ArenaPickRecord(
            rank=1, symbol="600001.SH", pool_tier="1to2",
            p_fill=0.8, expected_net_return=0.01, q10_return=-0.08,
            p_touch=0.7, p_seal_given_touch=0.6, p_close=0.42,
            utility=0.005, disagreement_std=0.0, uncertainty_level="low",
            selected_for_trade=False, gate_passed=False, filter_reason="q10<-6%",
        ),),
    ))

    # Seed proposals directly: (1) proposed on champ-old->chall-1, (2) already approved on champ-old,
    # (3) unrelated proposed on other-champ->other-chall
    ev_json = json.dumps({"checks": {"min_sessions": True, "min_fills": True, "ci_positive": True}})
    with sqlite3.connect(str(db)) as con:
        con.execute(
            """
            INSERT INTO arena_promotions (
                proposal_id, challenger_id, champion_id, created_at, window_sessions,
                challenger_fills, challenger_cum_return, champion_cum_return,
                bootstrap_ci_low, status, evidence_json, decided_by, decided_at
            ) VALUES (?, ?, ?, ?, 60, 35, 0.12, 0.02, 0.01, ?, ?, ?, ?)
            """,
            ("prop-814", "chall-1", "champ-old", "2026-12-09T10:00:00+08:00", "proposed", ev_json, None, None),
        )
        con.execute(
            """
            INSERT INTO arena_promotions (
                proposal_id, challenger_id, champion_id, created_at, window_sessions,
                challenger_fills, challenger_cum_return, champion_cum_return,
                bootstrap_ci_low, status, evidence_json, decided_by, decided_at
            ) VALUES (?, ?, ?, ?, 60, 35, 0.12, 0.02, 0.01, ?, ?, ?, ?)
            """,
            ("prop-approved", "chall-1", "champ-old", "2026-12-08T10:00:00+08:00", "approved", ev_json, "prev-admin", "2026-12-08T11:00:00+08:00"),
        )
        con.execute(
            """
            INSERT INTO arena_promotions (
                proposal_id, challenger_id, champion_id, created_at, window_sessions,
                challenger_fills, challenger_cum_return, champion_cum_return,
                bootstrap_ci_low, status, evidence_json, decided_by, decided_at
            ) VALUES (?, ?, ?, ?, 60, 35, 0.12, 0.02, 0.01, ?, ?, ?, ?)
            """,
            ("prop-unrelated", "other-chall", "other-champ", "2026-12-09T10:00:00+08:00", "proposed", ev_json, None, None),
        )

    now = datetime(2026, 12, 9, 21, 0, tzinfo=SHANGHAI)
    with pytest.raises(ValueError, match="reason"):
        writer.retire_model("champ-old", reason="  ", retired_by="maintainer", retired_at=now)
    with pytest.raises(ValueError, match="retired_by"):
        writer.retire_model("champ-old", reason="bug", retired_by="", retired_at=now)
    with pytest.raises(ValueError, match="timezone"):
        writer.retire_model("champ-old", reason="bug", retired_by="maintainer", retired_at=datetime(2026, 12, 9, 21, 0))
    with pytest.raises(KeyError):
        writer.retire_model("nonexistent", reason="bug", retired_by="maintainer", retired_at=now)

    res = writer.retire_model(
        "champ-old",
        reason="valid_stock_count time-proxy leak (#814)",
        retired_by="maintainer",
        retired_at=now,
    )
    assert res["previous_role"] == "champion"
    assert res["role"] == "retired"
    assert res["rejected_proposals"] == ["prop-814"]

    # Double retire is rejected
    with pytest.raises(ValueError, match="already retired"):
        writer.retire_model("champ-old", reason="again", retired_by="maintainer", retired_at=now)

    # Original gate_policy & drift_reference preserved; only related proposed proposal rejected
    models_by_id = {m.model_id: m for m in reader.list_models()}
    assert models_by_id["champ-old"].role == "retired"
    assert models_by_id["champ-old"].metadata["gate_policy"] == old_meta["gate_policy"]
    assert models_by_id["champ-old"].metadata["drift_reference"] == old_meta["drift_reference"]
    assert models_by_id["champ-old"].metadata["retirement"]["retired_by"] == "maintainer"

    props_by_id = {p.proposal_id: p for p in reader.list_proposals()}
    assert props_by_id["prop-814"].status == "rejected"
    assert props_by_id["prop-814"].decided_by == "maintainer"
    assert props_by_id["prop-814"].evidence["auto_rejected_on_retirement"]["retired_model_id"] == "champ-old"
    assert props_by_id["prop-approved"].status == "approved"
    assert props_by_id["prop-approved"].decided_by == "prev-admin"
    assert props_by_id["prop-unrelated"].status == "proposed"

    # Retiring a challenger via CLI also auto-rejects any proposal where challenger_id matches
    cli_path = Path(__file__).resolve().parents[2] / "scripts" / "limit_up_arena_cli.py"
    spec = importlib.util.spec_from_file_location("limit_up_arena_cli_814", cli_path)
    assert spec is not None and spec.loader is not None
    cli_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli_mod)
    rc = cli_mod.main([
        "--state", str(db),
        "retire-model",
        "--model-id", "other-chall",
        "--reason", "retire defective challenger",
        "--actor", "maintainer-cli",
    ])
    assert rc == 0
    assert {m.model_id: m for m in reader.list_models()}["other-chall"].role == "retired"
    assert {p.proposal_id: p for p in reader.list_proposals()}["prop-unrelated"].status == "rejected"

    # Replacement champion registers cleanly in the same slot
    writer.register_model(ArenaModelRecord(
        model_id="champ-new", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="two_stage_limit_hold",
        role="champion", artifact_path=str(tmp_path / "new.joblib"),
        artifact_sha="c" * 64,
        registered_at=datetime(2026, 12, 9, 21, 5, tzinfo=SHANGHAI),
        metadata=old_meta,
    ))
    active_cont_champs = [m for m in reader.list_models() if m.role == "champion" and m.pool == "continuation"]
    assert [m.model_id for m in active_cont_champs] == ["champ-new"]

    # Historical PIT briefing on 2026-12-08 still works cleanly using champ-old's preserved metadata
    briefing = build_overnight_briefing(reader, day)
    assert len(briefing["champion_pools"]) == 1
    assert briefing["champion_pools"][0]["model_id"] == "champ-old"


def test_backfill_cursor_rotates_past_oversized_incomplete_day_and_wraps(tmp_path: Path):
    """#793：极端单日 > max_rows 永久缺数行下，跨运行游标轮转仍能结算更老日期并自动回卷。"""
    from qsys.research.limit_up_v2.arena import backfill_arena_outcomes_detailed

    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)

    d_old_pred, d_old_target, d_old_exit = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)
    d_new_pred, d_new_target = date(2026, 1, 8), date(2026, 1, 9)

    for name, df in (
        ("trading_calendar", pl.DataFrame({
            "dt": [d_old_pred, d_old_target, d_old_exit, d_new_pred, d_new_target],
            "is_open": [True, True, True, True, True],
        })),
        ("market_regime", pl.DataFrame({"dt": [d_old_pred, d_old_target, d_old_exit, d_new_pred, d_new_target]})),
        ("daily_flags", pl.DataFrame({
            "dt": [d_old_target, d_old_exit, d_old_target, d_old_exit],
            "symbol": ["600001.SH", "600001.SH", "600002.SH", "600002.SH"],
            "touched_limit_up": [True, False, True, False],
            "is_limit_up": [True, False, True, False],
            "is_first_board": [False, False, False, False],
            "is_st": [False, False, False, False],
        })),
        ("security_status_daily", pl.DataFrame({
            "dt": [d_old_target, d_old_exit, d_old_target, d_old_exit],
            "symbol": ["600001.SH", "600001.SH", "600002.SH", "600002.SH"],
            "is_suspended": [False, False, False, False],
            "is_delisting": [False, False, False, False],
        })),
        ("bar_daily", pl.DataFrame({
            "dt": [d_old_target, d_old_exit, d_old_target, d_old_exit],
            "symbol": ["600001.SH", "600001.SH", "600002.SH", "600002.SH"],
            "open": [10.3, 10.6, 20.3, 20.8], "high": [11.0, 10.8, 22.0, 21.0],
            "low": [10.1, 10.5, 20.1, 20.5], "close": [11.0, 10.7, 22.0, 20.9],
            "pre_close": [10.0, 11.0, 20.0, 22.0],
        })),
        ("price_limit_daily", pl.DataFrame({
            "dt": [d_old_target, d_old_exit, d_old_target, d_old_exit],
            "symbol": ["600001.SH", "600001.SH", "600002.SH", "600002.SH"],
            "pre_close": [10.0, 11.0, 20.0, 22.0],
            "limit_up": [11.0, 12.1, 22.0, 24.2],
            "limit_down": [9.0, 9.9, 18.0, 19.8],
        })),
    ):
        folder = wh / name / "year=2026"
        folder.mkdir(parents=True, exist_ok=True)
        df.write_parquet(folder / "part.parquet")
    (wh / "corporate_actions").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "symbol": pl.Series([], dtype=pl.String),
        "ex_date": pl.Series([], dtype=pl.Date),
        "cash_per_share": pl.Series([], dtype=pl.Float64),
        "stock_per_share": pl.Series([], dtype=pl.Float64),
        "rights_per_share": pl.Series([], dtype=pl.Float64),
        "rights_price": pl.Series([], dtype=pl.Float64),
    }).write_parquet(wh / "corporate_actions" / "part.parquet")

    writer.register_model(ArenaModelRecord(
        model_id="m1", role="champion", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="next_open",
        artifact_path="/tmp/m1.joblib", artifact_sha="a" * 64,
        registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
    ))

    def _pick(rank: int, sym: str) -> ArenaPickRecord:
        return ArenaPickRecord(
            rank=rank, symbol=sym, pool_tier="cold_20d",
            p_fill=0.7, expected_net_return=0.03, q10_return=-0.03,
            p_touch=0.7, p_seal_given_touch=0.5, p_close=0.35,
            utility=0.02, selected_for_trade=(rank == 1),
        )

    # 老日 2 只可结算
    writer.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=d_old_pred, target_session=d_old_target,
        model_id="m1", model_role="champion",
        generated_at=datetime(2026, 1, 5, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="TRADE", eligible_count=2, data_sha="b" * 64,
        picks=(_pick(1, "600001.SH"), _pick(2, "600002.SH")),
    ))
    # 新日 6 只永久缺数（> max_rows=4）
    writer.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=d_new_pred, target_session=d_new_target,
        model_id="m1", model_role="champion",
        generated_at=datetime(2026, 1, 8, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="TRADE", eligible_count=6, data_sha="c" * 64,
        picks=tuple(_pick(i, f"60010{i}.SH") for i in range(1, 7)),
    ))

    obs = datetime(2026, 1, 10, 18, 0, tzinfo=SHANGHAI)
    # 对比：不启用游标时，固定降序 LIMIT 4 永远卡在新日前 4 行
    no_cur = backfill_arena_outcomes_detailed(wh, writer, reader, observed_at=obs, max_rows=4, use_cursor=False)
    assert no_cur.recorded == 0 and no_cur.cursor_action == "unchanged"

    # Run 1：初始化游标到新日第 4 行
    s1 = backfill_arena_outcomes_detailed(wh, writer, reader, observed_at=obs, max_rows=4, use_cursor=True)
    assert s1.recorded == 0 and s1.cursor_action == "initialized"
    c1, corrupt1 = reader.read_backfill_cursor()
    assert not corrupt1 and c1 is not None and c1.prediction_date == d_new_pred and c1.rank == 4

    # Run 2：recent(2) + cursor(2) 越过新日第 5..6 行，游标推进到第 6 行
    s2 = backfill_arena_outcomes_detailed(wh, writer, reader, observed_at=obs, max_rows=4, use_cursor=True)
    assert s2.recorded == 0 and s2.cursor_action == "advanced"
    c2, _ = reader.read_backfill_cursor()
    assert c2 is not None and c2.prediction_date == d_new_pred and c2.rank == 6

    # Run 3：recent(2) + cursor(2) 命中老日 2 只可结算股并扫到表尾自然回卷
    s3 = backfill_arena_outcomes_detailed(wh, writer, reader, observed_at=obs, max_rows=4, use_cursor=True)
    assert s3.recorded == 2 and s3.cursor_action == "wrapped" and s3.pending_remaining == 6
    c3, corrupt3 = reader.read_backfill_cursor()
    assert c3 is None and not corrupt3


def test_backfill_cursor_four_tuple_max_rows_one_cas_corrupt_and_budget_guard(tmp_path: Path):
    """#793：验证 4 元组同 rank 不漏行、max_rows=1 推进、未截断不空转、损坏重置、CAS 冲突与预算中断不倒退。"""
    import sqlite3
    from qsys.research.limit_up_v2.arena import backfill_arena_outcomes_detailed
    from qsys.research.limit_up_v2.arena_store import BACKFILL_CURSOR_META_KEY, BackfillCursor

    wh = tmp_path / "wh"
    db = tmp_path / "arena.sqlite3"
    writer = ArenaWriter(db)
    reader = ArenaReader(db)

    writer.register_model(ArenaModelRecord(
        model_id="m1", role="champion", pool="continuation",
        entry_mode="overnight_limit_queue", exit_policy="next_open",
        artifact_path="/tmp/m1.joblib", artifact_sha="a" * 64,
        registered_at=datetime(2026, 1, 2, 19, 0, tzinfo=SHANGHAI),
    ))
    def _pick(rank: int, sym: str) -> ArenaPickRecord:
        return ArenaPickRecord(
            rank=rank, symbol=sym, pool_tier="cold_20d",
            p_fill=0.7, expected_net_return=0.03, q10_return=-0.03,
            p_touch=0.7, p_seal_given_touch=0.5, p_close=0.35,
            utility=0.02, selected_for_trade=(rank == 1),
        )
    writer.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=date(2026, 1, 5), target_session=date(2026, 1, 6),
        model_id="m1", model_role="champion",
        generated_at=datetime(2026, 1, 5, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="TRADE", eligible_count=2, data_sha="b" * 64,
        picks=(_pick(1, "600001.SH"), _pick(2, "600002.SH")),
    ))
    writer.publish_snapshot(ArenaSnapshotRecord(
        prediction_date=date(2026, 1, 8), target_session=date(2026, 1, 9),
        model_id="m1", model_role="champion",
        generated_at=datetime(2026, 1, 8, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="strong", action="TRADE", eligible_count=1, data_sha="c" * 64,
        picks=(_pick(1, "600009.SH"),),
    ))

    # 1) 制造历史脏数据：同日同模型两行 rank 同为 1，验证 4 元组游标在 max_rows=1 下不漏 600002.SH
    con = sqlite3.connect(str(db))
    con.execute("UPDATE arena_picks SET rank = 1 WHERE prediction_date = '2026-01-05' AND symbol = '600002.SH'")
    con.commit()
    con.close()

    w1 = reader.list_pending_outcome_picks_window(max_rows=1, cursor=None)
    assert [(r["prediction_date"], r["symbol"]) for r in w1.rows] == [("2026-01-08", "600009.SH")] and w1.has_more
    cur1 = BackfillCursor.from_row(w1.rows[0])
    w2 = reader.list_pending_outcome_picks_window(max_rows=1, cursor=cur1)
    assert [(r["prediction_date"], r["symbol"]) for r in w2.rows] == [("2026-01-05", "600001.SH")] and w2.has_more
    cur2 = BackfillCursor.from_row(w2.rows[0])
    w3 = reader.list_pending_outcome_picks_window(max_rows=1, cursor=cur2)
    assert [(r["prediction_date"], r["symbol"]) for r in w3.rows] == [("2026-01-05", "600002.SH")] and not w3.has_more
    cur3 = BackfillCursor.from_row(w3.rows[0])
    w4 = reader.list_pending_outcome_picks_window(max_rows=1, cursor=cur3)
    assert [(r["prediction_date"], r["symbol"]) for r in w4.rows] == [("2026-01-08", "600009.SH")] and not w4.has_more

    # 2) 未截断时（max_rows=10 > 3 行）绝不空转写游标
    obs = datetime(2026, 1, 10, 18, 0, tzinfo=SHANGHAI)
    untrunc = backfill_arena_outcomes_detailed(wh, writer, reader, observed_at=obs, max_rows=10, use_cursor=True)
    assert untrunc.cursor_action == "unchanged"
    assert reader.read_backfill_cursor() == (None, False)

    # 3) 损坏游标（含 bool rank、非法 JSON 等）安全识别并在未截断运行时自动清除
    for bad_val in ("{bad json", '{"prediction_date":"2026-01-05","model_id":"m1","rank":true,"symbol":"600001.SH"}', '{"prediction_date":"20260105","model_id":"m1","rank":1,"symbol":"600001.SH"}'):
        con = sqlite3.connect(str(db))
        con.execute("INSERT OR REPLACE INTO arena_meta (key, value) VALUES (?, ?)", (BACKFILL_CURSOR_META_KEY, bad_val))
        con.commit()
        con.close()
        assert reader.read_backfill_cursor() == (None, True)
    fixed = backfill_arena_outcomes_detailed(wh, writer, reader, observed_at=obs, max_rows=10, use_cursor=True)
    assert fixed.cursor_action == "corrupt_reset"
    assert reader.read_backfill_cursor() == (None, False)

    # 4) CAS 并发保护：期望值不匹配时拒绝覆盖
    assert writer.compare_and_set_backfill_cursor(None, cur1) is True
    assert writer.compare_and_set_backfill_cursor(None, cur2) is False
    assert reader.read_backfill_cursor() == (cur1, False)

    # 5) time_budget_s 在跑完 recent(2026-01-08) 后即刻中止，cursor 段(2026-01-05) 0 行完成 -> 绝不倒退游标！
    assert writer.compare_and_set_backfill_cursor(cur1, cur2) is True
    budget_res = backfill_arena_outcomes_detailed(
        wh, writer, reader, observed_at=obs,
        max_rows=2, batch_prediction_days=1, time_budget_s=0.0, use_cursor=True,
    )
    assert budget_res.stopped_by_budget is True
    assert budget_res.cursor_action == "preserved_on_budget"
    assert reader.read_backfill_cursor() == (cur2, False)
