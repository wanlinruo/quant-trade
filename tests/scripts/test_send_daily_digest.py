"""日报投递的取数部分。

汇报内容本身在 `tests/ops/test_digest.py`（纯函数）；这里守的是「报哪一天」
和「休市日怎么算」——两个都是 2026-10-01 国庆期间踩出来的。
"""

from datetime import date
from pathlib import Path

from scripts.send_daily_digest import EXPECTED_SERVICES, checks_and_missing
from qsys.ops.daily_digest_cli import _parser

EMPTY = Path("/nonexistent/service-runs")
DAY = date(2026, 10, 1)


def test_a_trading_day_names_every_job_that_left_no_record():
    _, missing = checks_and_missing(EMPTY, DAY, True)

    assert missing == list(EXPECTED_SERVICES)


def test_a_closed_day_does_not_expect_those_jobs_to_have_run():
    """休市日盘前取价、归档、同步、验证、质检本来就不排。

    照交易日的清单去点名，会在国庆七天里天天报五项「没有运行记录」。
    """
    _, missing = checks_and_missing(EMPTY, DAY, False)

    assert missing == []


def test_the_digest_reports_today_not_the_last_closed_session():
    """定时器按 Mon..Fri 触发、不认节假日；取「最近已收盘交易日」会在假期里
    把节前那封日报原样重发（国庆能发五遍）。"""
    source = Path("src/qsys/ops/daily_digest_cli.py").read_text(encoding="utf-8")

    assert "last_closed_session" not in source
    assert "datetime.now().date()" in source


def test_component_can_separate_read_protocol_from_its_write_namespace(tmp_path):
    shared = tmp_path / "runs"
    owned = shared / "daily-digest"

    args = _parser().parse_args([
        "--service-runs", str(shared), "--record-root", str(owned),
        "--alert-ledger", str(tmp_path / "alerts"),
    ])

    assert args.service_runs == shared
    assert args.record_root == owned
    assert args.alert_ledger == tmp_path / "alerts"


def test_component_writes_its_run_only_to_the_owned_namespace(monkeypatch, tmp_path):
    from qsys.ops import daily_digest_cli

    class Calendar:
        @staticmethod
        def is_trading_day(day):
            return False

    shared = tmp_path / "runs"
    owned = shared / "daily-digest"
    monkeypatch.setattr(daily_digest_cli, "load_trading_calendar", lambda config: Calendar())
    monkeypatch.setattr(daily_digest_cli, "_run", lambda args, day, trading, run: 0)

    assert daily_digest_cli.main([
        "--service-runs", str(shared),
        "--record-root", str(owned),
        "--day", DAY.isoformat(),
        "--print",
    ]) == 0

    records = list(owned.rglob("daily-digest-*.json"))
    assert len(records) == 1
    assert not list((shared / str(DAY.year)).rglob("*.json"))


# ---- 连续零错误：不用手填起点，每天都能重算 ----

import sqlite3  # noqa: E402

from scripts.send_daily_digest import clean_streak  # noqa: E402


def _runs(tmp_path, rows):
    path = tmp_path / "state.sqlite3"
    with sqlite3.connect(path) as con:
        con.execute("CREATE TABLE live_strategy_runs (session TEXT, error TEXT)")
        con.executemany("INSERT INTO live_strategy_runs VALUES (?, ?)", rows)
    return path


def test_the_streak_counts_back_to_the_last_bad_day(tmp_path):
    path = _runs(tmp_path, [
        ("2026-09-25", "reconcile: INCONSISTENT"),
        ("2026-09-28", None), ("2026-09-29", None), ("2026-09-30", None),
    ])

    assert clean_streak(path, "live_strategy_runs", date(2026, 9, 30)) == 3


def test_a_bad_day_today_resets_it_to_zero(tmp_path):
    path = _runs(tmp_path, [("2026-09-29", None), ("2026-09-30", "炸了")])

    assert clean_streak(path, "live_strategy_runs", date(2026, 9, 30)) == 0


def test_one_bad_event_spoils_the_whole_day(tmp_path):
    """同一天里只要有一条出错，这天就不算干净。"""
    path = _runs(tmp_path, [("2026-09-30", None), ("2026-09-30", "炸了")])

    assert clean_streak(path, "live_strategy_runs", date(2026, 9, 30)) == 0


def test_days_after_the_reporting_day_do_not_count(tmp_path):
    """补发历史日报时不能把后面的日子算进去。"""
    path = _runs(tmp_path, [("2026-09-29", None), ("2026-09-30", None)])

    assert clean_streak(path, "live_strategy_runs", date(2026, 9, 29)) == 1


def test_a_missing_state_database_is_a_zero_streak(tmp_path):
    assert clean_streak(tmp_path / "absent", "live_strategy_runs", DAY) == 0


# ---- systemd 时间戳（2026-10-01 首次实跑，日报上显示成 11:09:0）----

from scripts.send_daily_digest import _since  # noqa: E402


def test_a_systemd_timestamp_is_trimmed_to_the_minute():
    assert _since("Wed 2026-09-30 11:09:00 CST") == "2026-09-30 11:09"


def test_an_absent_timestamp_is_blank_not_a_crash():
    assert _since(None) == "" and _since("") == "" and _since("n/a") == ""


# ---- 运行记录按「它检查的那一天」归属，不按文件落在哪天 ----

import json  # noqa: E402


def _write_run(root: Path, started: str, session: str | None, steps):
    day = started[:10].replace("-", "/")
    folder = root / day
    folder.mkdir(parents=True, exist_ok=True)
    run = {"service": "service-checks", "started_at": started, "steps": steps}
    if session is not None:
        run["session"] = session
    (folder / f"service-checks-{started[11:].replace(':', '')}.json").write_text(
        json.dumps(run), encoding="utf-8")


def test_a_recheck_of_an_older_day_does_not_pollute_todays_digest(tmp_path):
    """在 10-01 复查 09-30，那次执行属于 09-30。

    按文件日期取会让休市日的日报一边说「不安排验证」、一边报出 09-30 的
    验证结论——同一封信自相矛盾（2026-10-01 实际发生）。
    """
    _write_run(tmp_path, "2026-10-01T20:00:00", "2026-09-30",
               [{"name": "catalog-verify｜阻断级规则全部通过", "status": "warning",
                 "detail": "1 条规则未通过"}])

    checks, _ = checks_and_missing(tmp_path, date(2026, 10, 1), False)

    assert checks == []


def test_a_next_morning_catch_up_counts_for_the_day_it_checked(tmp_path):
    """次日补跑的活属于它补的那个交易日，不属于启动那天。"""
    _write_run(tmp_path, "2026-10-02T00:30:00", "2026-10-01",
               [{"name": "tushare-sync｜日线到货", "status": "succeeded", "detail": "到齐"}])

    checks, _ = checks_and_missing(tmp_path, date(2026, 10, 1), True)

    assert [c["name"] for c in checks] == ["tushare-sync｜日线到货"]


def test_a_run_without_a_session_falls_back_to_its_start_date(tmp_path):
    _write_run(tmp_path, "2026-10-01T20:00:00", None,
               [{"name": "甲", "status": "succeeded", "detail": ""}])

    checks, _ = checks_and_missing(tmp_path, date(2026, 10, 1), False)

    assert [c["name"] for c in checks] == ["甲"]


def test_a_skipped_check_run_is_not_counted_as_a_check(tmp_path):
    """跳过的那次只留下一条「确定交易日」的记账步骤。

    把它算成「质检 1 项，失败 0，告警 0」，休市日的日报看起来就像查过了。
    """
    day = tmp_path / "2026/10/01"
    day.mkdir(parents=True)
    (day / "service-checks-200000.json").write_text(json.dumps({
        "service": "service-checks", "started_at": "2026-10-01T20:00:00",
        "session": "2026-10-01", "status": "skipped",
        "steps": [{"name": "确定交易日", "status": "succeeded", "detail": "不是交易日"}],
    }), encoding="utf-8")

    checks, _ = checks_and_missing(tmp_path, date(2026, 10, 1), False)

    assert checks == []


def test_digest_run_reads_structured_events_and_legacy_ledger(monkeypatch, tmp_path):
    """日报入口按真实告警目录读取：结构化事件与旧账本合并成投递记录（#662 计划 03）。"""
    import json
    from datetime import datetime
    from types import SimpleNamespace

    from qsys.ops import daily_digest_cli
    from qsys.ops.alert_events import SHANGHAI
    from qsys.ops.alerts import AlertBus, RecordingAlertSink, ledger

    alerts = tmp_path / "alerts"
    at = datetime.combine(DAY, datetime.min.time()).replace(hour=10, tzinfo=SHANGHAI)
    AlertBus([RecordingAlertSink()], ledger(alerts), source="live-core", clock=lambda: at).emit("live.core.fuse")
    (alerts / f"{DAY:%Y-%m-%d}.jsonl").write_text(json.dumps(
        {"at": "x", "severity": "INFO", "title": "旧", "delivered": 1, "failed": []}) + "\n", encoding="utf-8")
    captured = {}
    monkeypatch.setattr("qsys.live.config.load_deploy_config",
                        lambda _: SimpleNamespace(safety=SimpleNamespace(mode="shadow")))
    monkeypatch.setattr(daily_digest_cli, "checks_and_missing", lambda *a: ([], []))
    monkeypatch.setattr(daily_digest_cli, "quality", lambda *a: {})
    monkeypatch.setattr(daily_digest_cli, "infrastructure", lambda *a, **k: {})
    monkeypatch.setattr(daily_digest_cli, "readiness", lambda *a, **k: {})

    def build(day, **kw):
        captured.update(kw)
        return SimpleNamespace(subject=lambda: "s", problems=[], as_text=lambda: "t")
    monkeypatch.setattr(daily_digest_cli, "build_digest", build)
    step = SimpleNamespace(detail="", rows=0)
    class Step:
        def __enter__(self):
            return step

        def __exit__(self, *exc):
            return False
    run = SimpleNamespace(step=lambda *a, **k: Step())
    args = SimpleNamespace(config="c", shadow_state=None, live_state=None, service_runs=tmp_path, workbench=None,
                           warehouse=tmp_path, storage_base=tmp_path, tls_site=None, tls_port=443,
                           alert_ledger=alerts, print=True)
    assert daily_digest_cli._run(args, DAY, False, run) == 0
    records = captured["deliveries"]
    assert all(isinstance(r, dict) for r in records)
    assert sorted(r["title"] for r in records) == ["实盘核心连续故障熔断", "旧"]


# ---- #747 Live 专用绑定 fail-closed、域值校验与 _run 端到端投递 ----

def _make_degradation_db(path: Path, rows: list[tuple]) -> Path:
    with sqlite3.connect(path) as con:
        con.execute("""
            CREATE TABLE live_degradation_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL, failure_class TEXT NOT NULL,
                held_s REAL NOT NULL, failures INTEGER NOT NULL,
                outcome TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                last_error TEXT NOT NULL DEFAULT ''
            )
        """)
        con.execute("""
            CREATE TABLE live_strategy_runs (
                event_key TEXT PRIMARY KEY, session TEXT NOT NULL,
                phase TEXT NOT NULL, summary TEXT NOT NULL DEFAULT '',
                orders INTEGER NOT NULL DEFAULT 0, rejects INTEGER NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT ''
            )
        """)
        con.executemany(
            "INSERT INTO live_degradation_events "
            "(started_at, ended_at, failure_class, held_s, failures, outcome, reason, last_error) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return path


def test_live_stability_binding_missing_fails_closed_even_if_legacy_db_exists(monkeypatch, tmp_path):
    from qsys.ops import daily_digest_cli
    from qsys.live import state_binding

    legacy = tmp_path / "legacy.sqlite3"
    _make_degradation_db(legacy, [])
    monkeypatch.setattr(daily_digest_cli, "_LEGACY_LIVE_PATHS", frozenset({legacy.resolve()}))
    monkeypatch.setattr(state_binding, "current_binding", lambda: None)

    res = daily_digest_cli.live_stability(legacy, date(2026, 12, 2), require_binding=True)
    assert res["available"] is False
    assert res["error_kind"] == "binding_missing"


def test_live_stability_handles_utc_cross_day_malformed_and_preserves_fused(tmp_path):
    from qsys.ops import daily_digest_cli

    db = _make_degradation_db(tmp_path / "live.sqlite3", [
        # 有效 fused（12-02 上海时间）
        ("2026-12-02T14:57:52+08:00", "2026-12-02T14:58:56", "quote", 63.6, 4, "fused", "超时", ""),
        # 12-02 16:15 UTC = 12-03 00:15 上海时间 -> 不应归入 12-02！
        ("2026-12-02T16:15:00+00:00", "2026-12-02T16:15:10+00:00", "quote", 10.0, 1, "recovered", "", ""),
        # 坏行 1: failures=0
        ("2026-12-02T10:00:00", "2026-12-02T10:00:05", "quote", 5.0, 0, "recovered", "", ""),
        # 坏行 2: ended_at < started_at（混杂 offset 与 naive，绝不抛 TypeError）
        ("2026-12-02T11:00:00+08:00", "2026-12-02T10:59:00", "quote", 1.0, 1, "recovered", "", ""),
        # 坏行 3: held_s="NaN"
        ("2026-12-02T11:25:00", "2026-12-02T11:25:02", "quote", "NaN", 1, "recovered", "", ""),
    ])
    # 坏行 4: 非法 UTF-8 字节（不能让 SELECT 抛 OperationalError 吞掉同日有效 fused！）
    with sqlite3.connect(db) as con:
        con.execute(
            "INSERT INTO live_degradation_events "
            "(started_at, ended_at, failure_class, held_s, failures, outcome, reason, last_error) "
            "VALUES ('2026-12-02T11:30:00', '2026-12-02T11:30:05', 'quote', 5.0, 1, 'recovered', CAST(X'FF' AS TEXT), '')"
        )
    res = daily_digest_cli.live_stability(db, date(2026, 12, 2), require_binding=False)
    assert res["available"] is True
    assert res["fused"] == 1
    assert res["streaks"] == 1
    assert res["malformed_count"] == 4


def test_live_stability_rejects_unbound_custom_path_and_symlink_escape(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from qsys.ops import daily_digest_cli
    from qsys.live import state_binding

    custom_db = _make_degradation_db(tmp_path / "custom.sqlite3", [])
    # 1) require_binding=True 时，即使传自定义路径也必须核验 current_binding()
    monkeypatch.setattr(state_binding, "current_binding", lambda: None)
    r1 = daily_digest_cli.live_stability(custom_db, date(2026, 12, 2), require_binding=True)
    assert r1["available"] is False and r1["error_kind"] == "binding_missing"

    # 2) binding 目标指向软链越出受管根时必须拒绝
    managed_root = tmp_path / "managed"
    (managed_root / "var").mkdir(parents=True)
    link_target = managed_root / "var" / "live-state.sqlite3"
    link_target.symlink_to(custom_db)
    monkeypatch.setattr(state_binding, "STATE_ROOT", managed_root)
    monkeypatch.setattr(state_binding, "current_binding", lambda: SimpleNamespace(state=link_target))
    r2 = daily_digest_cli.live_stability(link_target, date(2026, 12, 2), require_binding=True)
    assert r2["available"] is False and r2["error_kind"] == "invalid_binding"


def test_live_stability_dangling_symlink_and_missing_table(tmp_path):
    from qsys.ops import daily_digest_cli

    dangling = tmp_path / "dangling.sqlite3"
    dangling.symlink_to(tmp_path / "absent.sqlite3")
    res_d = daily_digest_cli.live_stability(dangling, date(2026, 12, 2), require_binding=False)
    assert res_d["available"] is False and res_d["error_kind"] == "dangling_symlink"

    n_minus_1 = tmp_path / "n1.sqlite3"
    sqlite3.connect(n_minus_1).close()
    res_t = daily_digest_cli.live_stability(n_minus_1, date(2026, 12, 2), require_binding=False)
    assert res_t["available"] is False and res_t["error_kind"] == "missing_table"


def test_run_still_sends_email_when_live_binding_is_invalid(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from qsys.ops import daily_digest_cli
    from qsys.live import state_binding

    legacy = tmp_path / "legacy-live.sqlite3"
    monkeypatch.setattr(daily_digest_cli, "_LEGACY_LIVE_PATHS", frozenset({legacy.resolve()}))
    monkeypatch.setattr(
        state_binding, "current_binding",
        lambda: (_ for _ in ()).throw(ValueError("bad marker")),
    )
    sent = []
    email_cfg = SimpleNamespace(configured=True, recipients=["ops@example.com"])
    cfg = SimpleNamespace(
        safety=SimpleNamespace(mode="live", orders_enabled=True),
        email=email_cfg,
    )
    monkeypatch.setattr("qsys.live.config.load_deploy_config", lambda _: cfg)
    monkeypatch.setattr("qsys.ops.alerts.send_email", lambda cfg, subj, txt, html: sent.append((subj, txt)))
    monkeypatch.setattr(daily_digest_cli, "checks_and_missing", lambda *a: ([{"name": "ok", "status": "succeeded"}], []))
    monkeypatch.setattr(daily_digest_cli, "quality", lambda *a: {})
    monkeypatch.setattr(daily_digest_cli, "infrastructure", lambda *a, **k: {})
    monkeypatch.setattr(daily_digest_cli, "_kill_reason", lambda _: None)
    monkeypatch.setattr(daily_digest_cli, "_agent_beat", lambda _: {"state": "fresh", "age_s": 1.0})

    class Step:
        def __enter__(self):
            return SimpleNamespace(detail="", rows=0)

        def __exit__(self, *exc):
            return False

    run = SimpleNamespace(step=lambda *a, **k: Step(), skip=lambda *a: None)
    args = SimpleNamespace(
        config="c", shadow_state=tmp_path / "s.db", live_state=legacy,
        service_runs=tmp_path, workbench=tmp_path / "wb.db",
        warehouse=None, storage_base=tmp_path, tls_site=None, tls_port=443,
        alert_ledger=tmp_path / "alerts", print=False, allow_unbound_live_state=False,
    )
    assert daily_digest_cli._run(args, date(2026, 12, 2), True, run) == 0
    assert len(sent) == 1
    assert "状态绑定 marker 无效" in sent[0][1]
