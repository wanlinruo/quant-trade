"""Tests for strictly read-only /api/app/ailu/arena/* endpoints and ArenaReader sentinel."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from qsys.research.limit_up_v2.arena_store import (
    ArenaModelRecord,
    ArenaOutcomeRecord,
    ArenaPickRecord,
    ArenaReader,
    ArenaSnapshotRecord,
    ArenaWriter,
    arena_replay_path,
)
from qsys.webapp.app import WebappDeps, create_app

SHANGHAI = ZoneInfo("Asia/Shanghai")


class _StubKill:
    def status(self):
        return None


def _make_client(arena=None, name_lookup=None) -> TestClient:
    app = create_app(WebappDeps(live_kill=_StubKill(), arena=arena, name_lookup=name_lookup))
    return TestClient(app)


def _seed_arena_db(db_path: Path) -> ArenaReader:
    writer = ArenaWriter(db_path)
    reg_at = datetime(2026, 11, 1, 18, 0, tzinfo=SHANGHAI)
    gate = {
        "min_fill_prob": 0.20,
        "min_utility": 0.002,
        "max_tail_loss": 0.06,
        "allow_freezing": True,
        "max_picks_per_day": 3,
    }
    writer.register_model(ArenaModelRecord(
        model_id="cont_h120",
        role="champion",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path="/secret/internal/cont_h120.joblib",
        artifact_sha="a" * 64,
        registered_at=reg_at,
        metadata={"gate_policy": gate},
    ))
    writer.register_model(ArenaModelRecord(
        model_id="fb_h120",
        role="champion",
        pool="first_board",
        entry_mode="auction_limit_gate",
        exit_policy="two_stage_limit_hold",
        artifact_path="/secret/internal/fb_h120.joblib",
        artifact_sha="b" * 64,
        registered_at=reg_at,
        metadata={"gate_policy": gate},
    ))

    # Day 1: TRADE on both pools overlapping in "半导体"
    d1, t1 = date(2026, 12, 1), date(2026, 12, 2)
    gen1 = datetime(2026, 12, 1, 19, 0, tzinfo=SHANGHAI)
    writer.publish_snapshots_batch([
        ArenaSnapshotRecord(
            prediction_date=d1,
            target_session=t1,
            model_id="cont_h120",
            model_role="champion",
            generated_at=gen1,
            sentiment_regime="neutral",
            action="TRADE",
            eligible_count=68,
            drift_psi=0.084,
            data_sha="1" * 16,
            expert_weights={"cont_h120": 1.0},
            picks=(
                ArenaPickRecord(
                    rank=1, symbol="002156.SZ", pool_tier="1to2",
                    p_fill=0.64, expected_net_return=0.024, q10_return=-0.031,
                    p_touch=0.80, p_seal_given_touch=0.65, p_close=0.52,
                    utility=0.014, disagreement_std=0.004, uncertainty_level="low",
                    selected_for_trade=True, sw_l1_name="半导体",
                    gate_passed=True, filter_reason="", attribution_method="lightgbm_treeshap",
                    attribution={
                        "positive": [{"feature": "seal_to_float_ratio", "contribution": 0.011}],
                        "negative": [{"feature": "open_times", "contribution": -0.003}],
                    },
                ),
                ArenaPickRecord(
                    rank=2, symbol="000001.SZ", pool_tier="3plus",
                    p_fill=0.12, expected_net_return=0.015, q10_return=-0.04,
                    p_touch=0.50, p_seal_given_touch=0.50, p_close=0.25,
                    utility=0.001, disagreement_std=0.009, uncertainty_level="medium",
                    selected_for_trade=False, sw_l1_name="银行",
                    gate_passed=False, filter_reason="p_fill<20%", attribution_method="",
                    attribution={},
                ),
            ),
        ),
        ArenaSnapshotRecord(
            prediction_date=d1,
            target_session=t1,
            model_id="fb_h120",
            model_role="champion",
            generated_at=gen1,
            sentiment_regime="neutral",
            action="TRADE",
            eligible_count=4820,
            drift_psi=0.106,
            data_sha="2" * 16,
            expert_weights={"fb_h120": 1.0},
            picks=(
                ArenaPickRecord(
                    rank=1, symbol="002371.SZ", pool_tier="recent_pullback",
                    p_fill=0.72, expected_net_return=0.018, q10_return=-0.026,
                    p_touch=0.60, p_seal_given_touch=0.55, p_close=0.33,
                    utility=0.010, disagreement_std=0.003, uncertainty_level="low",
                    selected_for_trade=True, sw_l1_name="半导体",
                    gate_passed=True, filter_reason="", attribution_method="lightgbm_treeshap",
                    attribution={"positive": [{"feature": "vol_ratio", "contribution": 0.008}], "negative": []},
                ),
            ),
        ),
    ])
    writer.record_outcomes([
        ArenaOutcomeRecord(
            prediction_date=d1, model_id="cont_h120", symbol="002156.SZ",
            observed_at=datetime(2026, 12, 2, 17, 30, tzinfo=SHANGHAI),
            outcome_filled=True, outcome_fill_reason="filled",
            outcome_net_return=-0.032, outcome_exit_date=t1,
            outcome_exit_reason="next_open", outcome_sell_blocked=False,
            actual_touch=True, actual_close=False,
        ),
        ArenaOutcomeRecord(
            prediction_date=d1, model_id="cont_h120", symbol="000001.SZ",
            observed_at=datetime(2026, 12, 2, 17, 30, tzinfo=SHANGHAI),
            outcome_filled=True, outcome_fill_reason="filled",
            outcome_net_return=0.055, outcome_exit_date=t1,
            outcome_exit_reason="next_open", outcome_sell_blocked=False,
            actual_touch=True, actual_close=True,
        ),
        ArenaOutcomeRecord(
            prediction_date=d1, model_id="fb_h120", symbol="002371.SZ",
            observed_at=datetime(2026, 12, 2, 17, 30, tzinfo=SHANGHAI),
            outcome_filled=True, outcome_fill_reason="filled",
            outcome_net_return=0.041, outcome_exit_date=t1,
            outcome_exit_reason="next_open", outcome_sell_blocked=False,
            actual_touch=True, actual_close=True,
        ),
    ])
    return ArenaReader(db_path)


def test_arena_unavailable_when_disabled():
    client = _make_client(arena=None)
    r = client.get("/api/app/ailu/arena/briefing")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "unavailable"
    assert body["overall_action"] is None
    assert client.get("/api/app/ailu/arena/error-ledger").json()["state"] == "unavailable"


def test_arena_briefing_dual_pool_whitelist_and_strict_readonly(tmp_path: Path):
    reader = _seed_arena_db(tmp_path / "arena.sqlite3")
    names = {"002156.SZ": "通富微电", "002371.SZ": "北方华创", "000001.SZ": "平安银行"}
    client = _make_client(arena=reader, name_lookup=lambda sym, _d: names.get(sym, ""))

    r = client.get("/api/app/ailu/arena/briefing")
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"
    raw_text = r.text
    # Strict DTO whitelist: never leak internal artifact_path or artifact_sha.
    assert "/secret/internal" not in raw_text
    assert ("a" * 64) not in raw_text
    assert ("b" * 64) not in raw_text

    body = r.json()
    assert body["state"] == "ready"
    assert body["overall_action"] == "TRADE"
    assert len(body["champion_pools"]) == 2
    assert len(body["sector_overlaps"]) == 1
    assert body["sector_overlaps"][0]["sw_l1_name"] == "半导体"

    cont = next(p for p in body["champion_pools"] if p["pool"] == "continuation")
    assert cont["selected_cards"][0]["name"] == "通富微电"
    assert cont["selected_cards"][0]["sw_l1_name"] == "半导体"
    assert cont["candidate_points"][1]["filter_reason"] == "p_fill<20%"
    assert len(body["equity_series"]) == 2
    assert len(body["monitor_series"]) == 2

    # Error ledger with TRADE side stats and slot_key filter.
    le = client.get(
        "/api/app/ailu/arena/error-ledger",
        params={"slot_key": "continuation:overnight_limit_queue:two_stage_limit_hold"},
    )
    assert le.status_code == 200
    lbody = le.json()
    assert lbody["state"] == "ready"
    assert len(lbody["worst_selected_losses_top5"]) == 1
    assert len(lbody["missed_topk_winners_top5"]) == 1
    assert lbody["missed_topk_winners_top5"][0]["filter_reason"] == "p_fill<20%"
    assert lbody["no_trade_audit"]["trade_day_filled_count"] == 1
    assert lbody["no_trade_audit"]["trade_day_mean_return"] == -0.032

    # Strictly read-only: write verbs return 405.
    assert client.post("/api/app/ailu/arena/briefing").status_code == 405
    assert client.put("/api/app/ailu/arena/briefing").status_code == 405
    assert client.delete("/api/app/ailu/arena/briefing").status_code == 405


def test_replayed_briefing_preserves_prospective_statistics(tmp_path: Path):
    reader = _seed_arena_db(tmp_path / "arena.sqlite3")
    day = date(2026, 12, 1)
    replayed_at = datetime(2026, 12, 3, 22, 0, tzinfo=SHANGHAI)
    client = _make_client(arena=reader)
    url = f"/api/app/ailu/arena/briefing?day={day}"
    before = client.get(url).json()
    source_bytes = reader.path.read_bytes()
    writer = ArenaWriter(arena_replay_path(reader.path, day))
    snapshots = []
    for model in reader.list_models():
        original = reader.get_snapshot(day, model.model_id)
        assert original is not None
        writer.register_model(model)
        snapshots.append(ArenaSnapshotRecord.model_validate({
            **original.model_dump(),
            "generated_at": replayed_at,
            "action": "NO_TRADE",
            "picks": (),
        }))
    writer.publish_snapshots_batch(snapshots)

    after = client.get(url).json()
    assert after["replayed_at"] == replayed_at.isoformat()
    assert after["overall_action"] == "NO_TRADE"
    assert all(not pool["selected_cards"] for pool in after["champion_pools"])
    for key in ("history", "standings", "equity_series", "monitor_series"):
        assert after[key] == before[key]
    assert reader.path.read_bytes() == source_bytes


def test_arena_reader_refuses_symlink_and_non_arena_db_fail_closed(tmp_path: Path):
    # 1. Symlink refusal -> fail-closed state="failed" (no 500)
    real_db = tmp_path / "real.sqlite3"
    _seed_arena_db(real_db)
    link_db = tmp_path / "link.sqlite3"
    link_db.symlink_to(real_db)
    client_link = _make_client(arena=ArenaReader(link_db))
    r_link = client_link.get("/api/app/ailu/arena/briefing")
    assert r_link.status_code == 200
    assert r_link.json()["state"] == "failed"

    # 2. Non-arena SQLite DB -> fail-closed state="failed" (no 500)
    other_db = tmp_path / "other.sqlite3"
    con = sqlite3.connect(str(other_db))
    con.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY)")
    con.commit()
    con.close()
    client_other = _make_client(arena=ArenaReader(other_db))
    r_other = client_other.get("/api/app/ailu/arena/briefing")
    assert r_other.status_code == 200
    assert r_other.json()["state"] == "failed"

    # 3. Hardlinked DB -> refused fail-closed (no 500)
    hard_db = tmp_path / "hard.sqlite3"
    os.link(real_db, hard_db)
    client_hard = _make_client(arena=ArenaReader(hard_db))
    r_hard = client_hard.get("/api/app/ailu/arena/briefing")
    assert r_hard.status_code == 200
    assert r_hard.json()["state"] == "failed"


def test_arena_error_ledger_min_date_and_non_finite_fail_closed(tmp_path: Path):
    db_path = tmp_path / "edge.sqlite3"
    reader = _seed_arena_db(db_path)
    client = _make_client(arena=reader)

    # Lower-bound date must not raise OverflowError 500.
    r_min = client.get("/api/app/ailu/arena/error-ledger", params={"day": "0001-01-01", "lookback": 20})
    assert r_min.status_code == 200
    assert r_min.json()["state"] in ("empty", "ready")

    # Non-finite float (Inf) in SQLite must fail closed (HTTP 200 state="failed", never 500).
    con = sqlite3.connect(str(db_path))
    con.execute("UPDATE arena_snapshots SET drift_psi = 1e999 WHERE prediction_date = '2026-12-01'")
    con.commit()
    con.close()
    r_inf = client.get("/api/app/ailu/arena/briefing")
    assert r_inf.status_code == 200
    assert r_inf.json()["state"] == "failed"


def test_arena_reader_tolerates_partial_v3_columns_and_v2_readonly(tmp_path: Path):
    db_path = tmp_path / "partial_v2.sqlite3"
    _seed_arena_db(db_path)
    # Simulate a legacy v2 DB that only has sw_l1_name (missing gate_passed/filter_reason/attribution_method).
    con = sqlite3.connect(str(db_path))
    con.execute("UPDATE arena_meta SET value = '2' WHERE key = 'schema_version'")
    con.execute("ALTER TABLE arena_picks DROP COLUMN gate_passed")
    con.execute("ALTER TABLE arena_picks DROP COLUMN filter_reason")
    con.execute("ALTER TABLE arena_picks DROP COLUMN attribution_method")
    con.commit()
    con.close()

    client = _make_client(arena=ArenaReader(db_path))
    r = client.get("/api/app/ailu/arena/briefing")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] == "ready"
    assert len(body["champion_pools"]) == 2


def test_arena_comparable_window_and_no_live_order_wording(tmp_path: Path):
    from qsys.research.limit_up_v2.briefing import render_briefing_markdown

    db_path = tmp_path / "comp.sqlite3"
    reader = _seed_arena_db(db_path)
    # 同槽位加入 0 日新 Challenger，验证全员共同可比区间不静默排除 0 日模型，也不掩盖 Champion 已有样本
    writer = ArenaWriter(db_path)
    writer.register_model(ArenaModelRecord(
        model_id="cont_challenger_new",
        role="challenger",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path="/secret/internal/cont_challenger_new.joblib",
        artifact_sha="c" * 64,
        registered_at=datetime(2026, 12, 2, 18, 0, tzinfo=SHANGHAI),
        metadata={},
    ))

    client = _make_client(arena=reader)
    r = client.get("/api/app/ailu/arena/briefing")
    assert r.status_code == 200
    assert ("c" * 64) not in r.text
    assert "/secret/internal" not in r.text
    body = r.json()

    cont_pool = next(p for p in body["champion_pools"] if p["pool"] == "continuation")
    assert cont_pool["active_model_count"] == 2
    assert cont_pool["comparable_sessions"] == 0
    assert cont_pool["comparable_window_start"] is None
    assert cont_pool["comparable_window_end"] is None

    fb_pool = next(p for p in body["champion_pools"] if p["pool"] == "first_board")
    assert fb_pool["active_model_count"] == 1
    assert fb_pool["comparable_sessions"] == 1
    assert fb_pool["comparable_window_start"] == "2026-12-01"
    assert fb_pool["comparable_window_end"] == "2026-12-01"

    standings = {s["model_id"]: s for s in body["standings"]}
    assert standings["cont_h120"]["settled_sessions"] == 1
    assert standings["cont_h120"]["settled_start"] == "2026-12-01"
    assert standings["cont_h120"]["settled_end"] == "2026-12-01"
    assert standings["cont_h120"]["comparable_sessions_vs_champion"] is None
    assert standings["cont_challenger_new"]["settled_sessions"] == 0
    assert standings["cont_challenger_new"]["settled_start"] is None
    assert standings["cont_challenger_new"]["comparable_sessions_vs_champion"] == 0

    # checklist 与 Markdown 简报不得含实盘指令或账户仓位上限措辞
    all_checklist = "\n".join(item for p in body["champion_pools"] for item in p["checklist"])
    md = render_briefing_markdown({
        "prediction_date": "2026-12-01",
        "overall_action": "NO_TRADE",
        "sentiment_regime": "weak",
        "champion_pools": [{**cont_pool, "action": "NO_TRADE", "selected_cards": []}],
        "post_close_checklist": cont_pool["checklist"],
    })
    for forbidden in ("建议空仓", "建议仓位", "放弃跟风排板", "触发介入", "综合行动建议"):
        assert forbidden not in all_checklist
        assert forbidden not in md


def test_arena_briefing_model_id_switch_retired_and_missing_snapshot(tmp_path: Path):
    """#839: 支持 ?model_id 切换查看任意已登记模型、无快照保留排行榜、已退役标注与 fail-closed。"""
    db_path = tmp_path / "arena.sqlite3"
    reader = _seed_arena_db(db_path)
    writer = ArenaWriter(db_path)

    # 1) 注册一个有更新日期（2026-12-02）快照的 Challenger，以及一个尚无快照的新 Challenger
    writer.register_model(ArenaModelRecord(
        model_id="cont_challenger_active",
        role="challenger",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path="/models/cont_challenger_active.joblib",
        artifact_sha="d" * 64,
        registered_at=datetime(2026, 12, 1, 18, 0, tzinfo=SHANGHAI),
        metadata={},
    ))
    writer.register_model(ArenaModelRecord(
        model_id="cont_challenger_empty",
        role="challenger",
        pool="continuation",
        entry_mode="overnight_limit_queue",
        exit_policy="two_stage_limit_hold",
        artifact_path="/models/cont_challenger_empty.joblib",
        artifact_sha="e" * 64,
        registered_at=datetime(2026, 12, 2, 18, 0, tzinfo=SHANGHAI),
        metadata={},
    ))
    writer.publish_snapshots_batch([ArenaSnapshotRecord(
        prediction_date=date(2026, 12, 2),
        target_session=date(2026, 12, 3),
        model_id="cont_challenger_active",
        model_role="challenger",
        generated_at=datetime(2026, 12, 2, 19, 35, tzinfo=SHANGHAI),
        sentiment_regime="neutral",
        action="TRADE",
        eligible_count=12,
        drift_psi=0.11,
        data_sha="f" * 64,
        expert_weights={"h120": 1.0},
        picks=(
            ArenaPickRecord(
                rank=1, symbol="000001.SZ", pool_tier="main",
                p_fill=0.72, expected_net_return=0.042, q10_return=-0.025,
                p_touch=0.80, p_seal_given_touch=0.75, p_close=0.60,
                utility=0.026, disagreement_std=0.01, uncertainty_level="low",
                selected_for_trade=True,
                attribution={"positive": [{"feature": "seal_ratio", "contribution": 0.02}], "negative": []},
                sw_l1_name="银行", gate_passed=True, filter_reason="",
                attribution_method="lightgbm_treeshap",
            ),
        ),
    )])
    # 2) 将原 cont_h120 标记为 retired，验证历史快照透出 model_role="retired"
    writer.retire_model(
        "cont_h120",
        reason="replaced by route B",
        retired_by="test",
        retired_at=datetime(2026, 12, 2, 18, 0, tzinfo=SHANGHAI),
    )

    client = _make_client(arena=reader)

    # 默认视图：cont_h120 虽已退役，但 2026-12-01 历史快照仍可查看且透出 model_role="retired"
    r_def = client.get("/api/app/ailu/arena/briefing")
    assert r_def.status_code == 200
    body_def = r_def.json()
    cont_def = next(p for p in body_def["champion_pools"] if p["model_id"] == "cont_h120")
    assert cont_def["model_role"] == "retired"
    assert body_def["selected_model_id"] is None

    # 切换到有 2026-12-02 快照的 Challenger：自动落到该模型最新日 2026-12-02，且 monitor/history 按该模型生成
    r_ch = client.get("/api/app/ailu/arena/briefing?model_id=cont_challenger_active")
    assert r_ch.status_code == 200
    body_ch = r_ch.json()
    assert body_ch["state"] == "ready"
    assert body_ch["prediction_date"] == "2026-12-02"
    assert body_ch["selected_model_id"] == "cont_challenger_active"
    assert body_ch["selected_model_role"] == "challenger"
    assert body_ch["selected_model_missing_reason"] is None
    assert len(body_ch["champion_pools"]) == 1
    assert body_ch["champion_pools"][0]["model_id"] == "cont_challenger_active"
    assert body_ch["champion_pools"][0]["model_role"] == "challenger"
    assert [m["model_id"] for m in body_ch["monitor_series"]] == ["cont_challenger_active"]
    assert [h["prediction_date"] for h in body_ch["history"]] == ["2026-12-02"]

    # 切换到已登记但尚无快照的 Challenger：返回 state="ready" + 空池 + 缺失说明，同时保留 standings
    r_empty = client.get("/api/app/ailu/arena/briefing?model_id=cont_challenger_empty")
    assert r_empty.status_code == 200
    body_empty = r_empty.json()
    assert body_empty["state"] == "ready"
    assert body_empty["champion_pools"] == []
    assert body_empty["selected_model_id"] == "cont_challenger_empty"
    assert body_empty["selected_model_role"] == "challenger"
    assert "尚未产生首份预测快照" in (body_empty["selected_model_missing_reason"] or "")
    assert len(body_empty["standings"]) >= 2

    # 切换到已退役模型：返回 retired 角色及其只读历史净值/监控
    r_ret = client.get("/api/app/ailu/arena/briefing?model_id=cont_h120")
    assert r_ret.status_code == 200
    body_ret = r_ret.json()
    assert body_ret["state"] == "ready"
    assert body_ret["selected_model_role"] == "retired"
    assert body_ret["champion_pools"][0]["model_role"] == "retired"
    assert any(pt["model_id"] == "cont_h120" for pt in body_ret["equity_series"])

    # day + model_id 组合：命中快照日 vs 该模型当日无快照
    r_day_hit = client.get("/api/app/ailu/arena/briefing?day=2026-12-02&model_id=cont_challenger_active")
    assert r_day_hit.status_code == 200
    assert r_day_hit.json()["state"] == "ready"
    assert len(r_day_hit.json()["champion_pools"]) == 1

    r_day_miss = client.get("/api/app/ailu/arena/briefing?day=2026-12-01&model_id=cont_challenger_active")
    assert r_day_miss.status_code == 200
    b_miss = r_day_miss.json()
    assert b_miss["state"] == "ready"
    assert b_miss["champion_pools"] == []
    assert "2026-12-01" in (b_miss["selected_model_missing_reason"] or "")
    assert len(b_miss["standings"]) >= 2

    # error-ledger 指定已登记模型（无结算样本返回 empty，且不混入其他模型）
    r_led_ch = client.get("/api/app/ailu/arena/error-ledger?model_id=cont_challenger_active")
    assert r_led_ch.status_code == 200
    assert r_led_ch.json()["state"] == "empty"

    # 未登记、非法或带首尾空白的 model_id：fail-closed 返回 empty，不静默改写或回退 Champion
    for bad in ("nonexistent_model", "bad/model", "%20cont_h120%20"):
        r_bad = client.get(f"/api/app/ailu/arena/briefing?model_id={bad}")
        assert r_bad.status_code == 200
        b = r_bad.json()
        assert b["state"] == "empty"
        assert b["champion_pools"] == []
        r_led = client.get(f"/api/app/ailu/arena/error-ledger?model_id={bad}")
        assert r_led.status_code == 200
        assert r_led.json()["state"] == "empty"
