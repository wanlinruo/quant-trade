"""每个 Linux 侧入口脚本都必须能导入。

2026-09-17 把 `trading_calendar` 从 run_paper 挪到 qsys.paper.calendar 时，
run_shadow / run_live 仍从旧位置导入，影子盘重启后在导入阶段循环崩溃——
没有任何测试导入过这两个脚本。
"""

import importlib
from pathlib import Path

import pytest

# 生产入口：systemd 服务、定时任务与运维命令直接调用的脚本。一次性分析脚本
# （regression_* / reconcile_* 等）在导入时就读数据文件，不在此列。
SCRIPTS = [
    "auction_capture", "install_auction_capture", "archive_auction_native", "auction_transfer",
    "gen_frontend_contracts",
    "replay_public_minute_prefix",
    "replay_kpl_decision",
    "known_warnings_baseline",
    "prune_component_releases",
    "live_stability_report",
    "live_execution_attribution",
    "drill_live_graded_fuse",
    "prepare_qmt_authorized_order",
    "prepare_qmt_signal_executor",
    "run_qmt_agent",
    "run_qmt_gateway_supervisor",
    "send_qmt_validation_intents",
    "prepare_qmt_synthetic_runtime",
    "probe_native_minute_zero",
    "probe_qmt_local_minutes",
    "win_download_dividends",
    "run_live_state_reader",
    "verify_live_state_reader_preproduction",
    "prepare_live_core_release",
    "verify_live_core_preproduction",
    "verify_storage_report_preproduction", "verify_component_rollback_preproduction", "backfill_canonical", "daily_archive", "deployment_contract", "kill",
    "reboot_drill", "live_preflight", "run_agent", "run_backtest",
    "run_health_observer", "run_live", "run_market_gateway", "run_monitor", "run_paper",
    "run_shadow",
    "catalog_verify", "tushare_daily_sync", "tushare_premarket_limits", "sync_kpl_concepts",
    "run_kpl_shadow_prepare", "run_kpl_shadow_settle", "verify_metrics",
    "verify_warehouse_backup", "auction_timing_study", "gate_study", "run_structural_backtest",
    "fetch_etf_study_data", "run_etf_overlay_study", "backfill_etf_data", "research_limit_up_v2",
    "research_first_board_v2", "research_limit_up_intraday", "research_limit_up_stage4",
    "limit_up_arena_cli", "freeze_limit_up_v2_model",
    "publish_joinquant_minute_overrides", "publish_paid_minute_overrides",
    "repair_minute_bars_padding", "repair_paid_minute_overrides", "storage_report",
]


def test_every_listed_entry_script_exists():
    assert all(Path(f"scripts/{name}.py").exists() for name in SCRIPTS)


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_module_imports(name):
    importlib.import_module(f"scripts.{name}")


def test_premarket_legacy_script_delegates_to_packaged_entrypoint():
    legacy = importlib.import_module("scripts.tushare_premarket_limits")
    packaged = importlib.import_module("qsys.data.premarket_limits_cli")

    assert legacy.main is packaged.main


def test_tushare_sync_legacy_script_delegates_to_packaged_entrypoint():
    legacy = importlib.import_module("scripts.tushare_daily_sync")
    packaged = importlib.import_module("qsys.data.tushare_sync_cli")

    assert legacy.main is packaged.main


def test_kpl_concept_sync_script_delegates_to_packaged_entrypoint():
    legacy = importlib.import_module("scripts.sync_kpl_concepts")
    packaged = importlib.import_module("qsys.data.kpl_concepts_cli")

    assert legacy.main is packaged.main


def test_monitor_cannot_host_the_backtest_worker():
    monitor = Path("scripts/run_monitor.py").read_text(encoding="utf-8")
    app = Path("src/qsys/webapp/app.py").read_text(encoding="utf-8")

    assert "BacktestQueue" not in monitor
    assert "BacktestQueue" not in app
    assert "queue.start()" not in app


def test_packaged_monitor_uses_only_the_new_application_factory():
    source = Path("src/qsys/webapp/cli.py").read_text(encoding="utf-8")

    assert "qsys.web." not in source
    for old_service in (
        "MonitorService",
        "DataService",
        "MarketService",
        "CatalogService",
        "DataAssetService",
        "ServiceConsole",
    ):
        assert old_service not in source


def test_monitor_legacy_script_delegates_to_packaged_entrypoint():
    legacy = importlib.import_module("scripts.run_monitor")
    packaged = importlib.import_module("qsys.webapp.cli")

    assert legacy.main is packaged.main
    assert legacy.build_app is packaged.build_app


@pytest.mark.parametrize("name", ["qsys.ops.service_checks_index", "qsys.data.price_limits_publisher", "qsys.ops.windows_reboot_baseline", "qsys.live.core_cli", "qsys.live.redis_readonly_gateway", "qsys.webapp.queries.sector_close"])
def test_packaged_production_entrypoint_imports(name):
    importlib.import_module(name)


@pytest.mark.parametrize("path", ["deploy/windows/data_gateway.py", ".github/scripts/github_api_read.py", ".github/scripts/component_spec_preflight.py"])
def test_fixed_windows_data_entrypoint_imports(path):
    import importlib.util
    spec = importlib.util.spec_from_file_location("qsys_windows_data_gateway", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)


def test_live_legacy_script_uses_packaged_guarded_entrypoint():
    legacy = importlib.import_module("scripts.run_live")
    packaged = importlib.import_module("qsys.live.core_cli")
    assert legacy.main is packaged.main
