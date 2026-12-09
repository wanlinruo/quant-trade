"""#804 阶段二 PR 2b：live-core 运行谱系与事件身份采证全套单测与负例。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from qsys.live.config import RiskConfig
from qsys.live.core_cli import _record_startup_lineage
from qsys.live.lineage import (
    StrategySource,
    live_runtime_code_fingerprint,
    read_live_core_release_manifest,
    sanitize_lineage_params,
    serialize_risk_config,
    structural_code_fingerprint,
)
from qsys.live.store import LiveStore
from qsys.strategy.loader import load_strategy_with_sha256

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_script(rel_path: str, mod_name: str):
    spec = importlib.util.spec_from_file_location(mod_name, REPO_ROOT / rel_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


lea = _load_script("scripts/live_execution_attribution.py", "live_execution_attribution_pr2b_test")
vpre = _load_script("scripts/verify_live_core_preproduction.py", "verify_live_core_preproduction_test")


def test_preproduction_state_fingerprint_unchanged_without_lineage_writes(tmp_path: Path):
    """F5：仅初始化 LiveStore（不调用 record_*_lineage）绝不改变旧库 schema_sha256 与表行。"""
    db = tmp_path / "live-state.sqlite3"
    store1 = LiveStore(db)
    store1.close()
    before = vpre.state_fingerprint(db)

    store2 = LiveStore(db)
    assert store2.list_strategy_lineage() == []
    assert store2.list_event_lineage() == []
    store2.close()
    after = vpre.state_fingerprint(db)
    assert after == before
    assert "live_strategy_lineage" not in after["tables"]
    assert "live_event_lineage" not in after["tables"]

    # read_only 模式禁止写谱系
    ro_store = LiveStore(db, read_only=True)
    with pytest.raises(RuntimeError, match="read-only"):
        ro_store.record_strategy_lineage(
            run_instance_id="r1",
            recorded_at=datetime(2026, 12, 9, 9, 0, tzinfo=timezone.utc),
            session=date(2026, 12, 9),
            strategy_sha256="a" * 64,
            structural_code_sha256="b" * 64,
            runtime_code_sha256="c" * 64,
            release_wheel_sha256=None,
            release_source_sha=None,
        )
    with pytest.raises(RuntimeError, match="read-only"):
        ro_store.record_event_lineage(
            event_key="2026-12-09:auction:09:25:10",
            run_instance_id="r1",
            recorded_at=datetime(2026, 12, 9, 9, 25, tzinfo=timezone.utc),
            session=date(2026, 12, 9),
            phase="auction",
            day_start_value=100000.0,
            enabled_capital=10000.0,
            max_position_value=5000.0,
        )


def test_load_strategy_with_sha256_and_shared_fingerprints(tmp_path: Path):
    """H3 单份字节防 TOCTOU + B2 共享 structural_code_fingerprint 同源核验。"""
    strat_file = tmp_path / "dummy_strat.py"
    src = (
        "# -*- coding: utf-8 -*-\n"
        "from qsys.strategy.base import Strategy\n"
        "class Dummy(Strategy):\n"
        "    pass\n"
    )
    strat_file.write_text(src, encoding="utf-8")
    inst, digest = load_strategy_with_sha256(strat_file)
    assert type(inst).__name__ == "Dummy"
    assert digest == hashlib.sha256(src.encode("utf-8")).hexdigest()

    assert structural_code_fingerprint() == lea._structural_code_fingerprint()
    assert len(live_runtime_code_fingerprint()) == 64


def test_release_manifest_security_and_sanitization(tmp_path: Path):
    """B3 release.json 防软链/越界校验 + H2 风险 8 字段白名单与敏感键过滤。"""
    releases_root = tmp_path / "releases"
    rel_dir = releases_root / "20261209-r1"
    venv_dir = rel_dir / "venv"
    venv_dir.mkdir(parents=True)
    manifest = rel_dir / "release.json"
    manifest.write_text(
        json.dumps({
            "format": "qsys-component-release",
            "component": "live-core",
            "wheel_sha256": "deadbeef" * 8,
            "source_sha": "7dcd8268",
        }),
        encoding="utf-8",
    )
    wheel, src_sha = read_live_core_release_manifest(
        sys_prefix=venv_dir, releases_root=releases_root
    )
    assert wheel == "deadbeef" * 8
    assert src_sha == "7dcd8268"

    # 错误 component 拒绝
    manifest.write_text(
        json.dumps({
            "format": "qsys-component-release",
            "component": "web",
            "wheel_sha256": "deadbeef" * 8,
        }),
        encoding="utf-8",
    )
    assert read_live_core_release_manifest(
        sys_prefix=venv_dir, releases_root=releases_root
    ) == (None, None)

    # 软链接 release.json 拒绝
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps({
            "format": "qsys-component-release",
            "component": "live-core",
            "wheel_sha256": "deadbeef" * 8,
        }),
        encoding="utf-8",
    )
    manifest.unlink()
    manifest.symlink_to(outside)
    assert read_live_core_release_manifest(
        sys_prefix=venv_dir, releases_root=releases_root
    ) == (None, None)

    # 敏感键过滤 + 有限数校验
    cleaned = sanitize_lineage_params({
        "entry_price_buffer": 0.03,
        "webhook_url": "https://secret",
        "account_id": "123456",
        "api_token": "tok",
        "nested": {"ok": 1, "secret_key": "xxx"},
    })
    assert cleaned == {"entry_price_buffer": 0.03, "nested": {"ok": 1}}
    with pytest.raises(ValueError, match="非有限"):
        sanitize_lineage_params({"bad": float("nan")})

    # RiskConfig 精确 8 字段白名单
    risk_dict = serialize_risk_config(RiskConfig())
    assert set(risk_dict.keys()) == {
        "enabled_capital",
        "max_account_asset",
        "max_position_weight",
        "max_gross_exposure",
        "max_order_value",
        "max_daily_turnover",
        "max_daily_loss",
        "max_price_deviation",
    }


def test_startup_lineage_failure_is_isolated_and_alerts(tmp_path: Path):
    """M3：启动谱系写入失败不阻断启动，不绑定 run_instance_id，且发出 live.lineage.record_failed 告警。"""
    db = tmp_path / "fail.sqlite3"
    store = LiveStore(db)
    store.record_strategy_lineage = Mock(side_effect=sqlite3.OperationalError("disk busy"))  # type: ignore[method-assign]
    emit = Mock()
    attached: list[str] = []
    runtime = SimpleNamespace(
        strategy_sha256="a" * 64,
        attach_run_instance=lambda rid: attached.append(rid),
        alerts=SimpleNamespace(emit=emit),
    )
    source = StrategySource(tmp_path / "strategy.py", params={"entry_price_buffer": 0.03})
    cfg = SimpleNamespace(
        risk=RiskConfig(),
        safety=SimpleNamespace(dispatch_tracking=True),
    )
    rid = _record_startup_lineage(store, runtime, source, cfg, graded_fuse=True)  # type: ignore[arg-type]
    assert rid is None
    assert attached == []
    emit.assert_called_once()
    assert emit.call_args.args[0] == "live.lineage.record_failed"
    store.close()


def test_attribution_lineage_verification_positive_and_negative_cases(tmp_path: Path):
    """F1/B1/H1/M1/M2：跨周常驻启动正例、空窗口/回滚空档/漂移/as_of 截断负例与快照摘要。"""
    db = tmp_path / "lineage_attr.sqlite3"
    store = LiveStore(db)
    struct_sha = structural_code_fingerprint()
    rt_sha = live_runtime_code_fingerprint()
    ref_params = {
        "require_auction_volume": True,
        "gate_enabled": True,
        "auction_at": "09:25:10",
        "entry_price_buffer": 0.03,
        "sizing_price_buffer": 0.005,
    }

    # 跨周常驻进程：上周五 12-04 启动（session < window start 12-07）
    store.record_strategy_lineage(
        run_instance_id="run_week_prev",
        recorded_at=datetime(2026, 12, 4, 1, 0, tzinfo=timezone.utc),
        session=date(2026, 12, 4),
        strategy_sha256="f" * 64,
        structural_code_sha256=struct_sha,
        runtime_code_sha256=rt_sha,
        release_wheel_sha256="w" * 64,
        release_source_sha="7dcd8268",
        strategy_id="structural_v1_2",
        params=ref_params,
        risk_config=serialize_risk_config(RiskConfig()),
        graded_fuse=True,
        dispatch_tracking=True,
    )

    # 12-07 09:25:10 发出 2 笔委托（模拟宽限重试分两次落盘 order_ids 并集，且 max_position_value 动态变化）
    with sqlite3.connect(db) as con:
        ev_key = "2026-12-07:auction:09:25:10"
        con.execute(
            "INSERT INTO live_orders VALUES ('o1',?,'600001.SH','buy',100,0,'limit',10.0,'filled','2026-12-07T09:25:10','2026-12-07T09:30:00')",
            (ev_key,),
        )
        con.execute(
            "INSERT INTO live_orders VALUES ('o2',?,'600002.SH','buy',100,0,'limit',10.0,'filled','2026-12-07T09:25:10','2026-12-07T09:30:00')",
            (ev_key,),
        )
        con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o1','created','','2026-12-07T09:25:10')")
        con.execute("INSERT INTO live_order_transitions(order_id,state,detail,at) VALUES ('o2','created','','2026-12-07T09:25:10')")
        con.execute(
            "INSERT INTO live_strategy_runs(event_key,session,phase,started_at,finished_at,duration_ms,cash,market_value,total_value,position_count,orders,rejects,summary) "
            "VALUES (?,'2026-12-07','auction','2026-12-07T09:25:10','2026-12-07T09:25:12',2000,90000,10000,100000,1,2,0,'ok')",
            (ev_key,),
        )
        con.commit()

    store.record_event_lineage(
        event_key="2026-12-07:auction:09:25:10",
        run_instance_id="run_week_prev",
        recorded_at=datetime(2026, 12, 7, 1, 25, 11, tzinfo=timezone.utc),
        session=date(2026, 12, 7),
        phase="auction",
        day_start_value=100000.0,
        enabled_capital=10000.0,
        max_position_value=5000.0,
        effective_params={**ref_params, "max_position_value": 5000.0},
        order_ids=["o1"],
    )
    store.record_event_lineage(
        event_key="2026-12-07:auction:09:25:10",
        run_instance_id="run_week_prev",
        recorded_at=datetime(2026, 12, 7, 1, 25, 13, tzinfo=timezone.utc),
        session=date(2026, 12, 7),
        phase="auction",
        day_start_value=100000.0,
        enabled_capital=10000.0,
        max_position_value=4800.0,  # 动态风控变化不触发策略参数漂移
        effective_params={**ref_params, "max_position_value": 4800.0},
        order_ids=["o2"],
    )
    store.close()

    # M2 快照回执包含 lineage_table_digests 且不破坏 table_digests v1 键集
    snap_out = tmp_path / "offline-snap.sqlite3"
    receipt = lea.snapshot_sqlite_with_row_digests(db, snap_out)
    assert "live_strategy_lineage" not in receipt["table_digests"]
    assert receipt["lineage_table_digests"]["live_strategy_lineage"]["row_count"] == 1
    assert receipt["lineage_table_digests"]["live_event_lineage"]["row_count"] == 2

    snap, err, _ = lea.load_live_snapshot(db)
    assert err is None and snap is not None

    # 1) 正例：跨周常驻启动 + 宽限重试并集 + 动态 max_position_value -> lineage_verified=True
    ok = lea._evaluate_lineage_verification(
        snap,
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        as_of=datetime(2026, 12, 7, 16, 0, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params=ref_params,
    )
    assert ok["lineage_verified"] is True, ok
    assert ok["referenced_run_instance_ids"] == ["run_week_prev"]
    assert ok["covered_orders_count"] == 2

    # 2) 负例：空窗口假阳性拦截（H1）
    empty_res = lea._evaluate_lineage_verification(
        snap,
        start=date(2026, 12, 8),
        end=date(2026, 12, 8),
        as_of=datetime(2026, 12, 8, 16, 0, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params=ref_params,
    )
    assert empty_res["lineage_verified"] is False
    assert "empty_window_no_live_activity" in empty_res["unverified_reasons"]

    # 3) 负例：as_of 截断早于第二条 event_lineage（09:25:12 < 09:25:13）-> o2 未覆盖
    cut_res = lea._evaluate_lineage_verification(
        snap,
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        as_of=datetime(2026, 12, 7, 9, 25, 12, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params=ref_params,
    )
    assert cut_res["lineage_verified"] is False
    assert any(r.startswith("uncovered_order_ids:") for r in cut_res["unverified_reasons"])

    # 4) 负例：核心参数与参考回测不一致 -> lineage_verified=False
    mismatch_res = lea._evaluate_lineage_verification(
        snap,
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        as_of=datetime(2026, 12, 7, 16, 0, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params={**ref_params, "entry_price_buffer": 0.002},
    )
    assert mismatch_res["lineage_verified"] is False
    assert "core_strategy_params_mismatch_with_reference" in mismatch_res["unverified_reasons"]

    # 5) 负例：模拟 N -> N-1 -> N 回滚空档（新增 12-08 事件无 live_event_lineage 行）
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO live_strategy_runs(event_key,session,phase,started_at,finished_at,duration_ms,cash,market_value,total_value,position_count,orders,rejects,summary) "
            "VALUES ('2026-12-08:auction:09:25:10','2026-12-08','auction','2026-12-08T09:25:10','2026-12-08T09:25:11',1000,90000,10000,100000,1,0,0,'ok')"
        )
        con.commit()
    snap2, err2, _ = lea.load_live_snapshot(db)
    assert err2 is None and snap2 is not None
    gap_res = lea._evaluate_lineage_verification(
        snap2,
        start=date(2026, 12, 7),
        end=date(2026, 12, 8),
        as_of=datetime(2026, 12, 8, 16, 0, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params=ref_params,
    )
    assert gap_res["lineage_verified"] is False
    assert "uncovered_event_keys:1" in gap_res["unverified_reasons"]

    # 6) 负例（H1）：alignment_available=False 必须强制 lineage_verified=False
    unavail_res = lea._evaluate_lineage_verification(
        snap,
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        as_of=datetime(2026, 12, 7, 16, 0, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params=ref_params,
        alignment_available=False,
    )
    assert unavail_res["lineage_verified"] is False
    assert "reference_alignment_unavailable" in unavail_res["unverified_reasons"]

    # 7) 负例（H2/M2）：空 run_instance_id、非 list order_ids_json、session_start 事件缺失与畸形时间戳
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO live_events(event_key,scheduled_at,phase,status,detail,completed_at) "
            "VALUES ('2026-12-07:session_start:09:15:00','2026-12-07T09:15:00','session_start','completed','','2026-12-07T09:15:05')"
        )
        con.execute(
            "INSERT INTO live_event_lineage(event_key,run_instance_id,recorded_at_utc,session,phase,"
            "day_start_value,enabled_capital,max_position_value,effective_params_json,order_ids_json) "
            "VALUES ('2026-12-07:auction:09:25:10','','2026-12-07T01:25:14.000000Z','2026-12-07','auction',"
            "100000,10000,5000,'{}','{\"bad\":1}')"
        )
        con.commit()
    snap3, err3, _ = lea.load_live_snapshot(db)
    assert err3 is None and snap3 is not None
    bad_res = lea._evaluate_lineage_verification(
        snap3,
        start=date(2026, 12, 7),
        end=date(2026, 12, 7),
        as_of=datetime(2026, 12, 7, 16, 0, tzinfo=lea.SHANGHAI),
        reference_structural_sha256=struct_sha,
        reference_params=ref_params,
    )
    assert bad_res["lineage_verified"] is False
    assert any(r.startswith("empty_run_instance_id:") for r in bad_res["unverified_reasons"])
    assert any(r.startswith("malformed_event_lineage_order_ids:") for r in bad_res["unverified_reasons"])
    assert "uncovered_event_keys:1" in bad_res["unverified_reasons"]
