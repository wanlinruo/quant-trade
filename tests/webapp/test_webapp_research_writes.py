"""研究侧写接口（#662 R3）：只在服务启用时注册；请求体 extra=forbid；领域校验返回 422/409/403。"""

from __future__ import annotations

from datetime import date

from fastapi.testclient import TestClient

from qsys.webapp.app import WebappDeps, create_app
from qsys.webapp.config import WebConfig
from qsys.webapp.live_kill_status import LiveKillReader
from tests.webapp.research_helpers import research_console
from tests.webapp.test_webapp_research import SOURCE, env, succeeded_backtest  # noqa: F401

WORKER_KEYS = {"start", "end", "cash", "jq_compat", "params", "entry_fill"}


def test_create_and_save_strategy(env):
    c = env.client()
    r = c.post("/api/app/strategies", json={"name": "新策略", "source": SOURCE})
    assert r.status_code == 201 and r.json()["schema_version"] == 1
    sid = r.json()["id"]
    assert env.wb.strategy(sid).name == "新策略"
    ok = c.put(f"/api/app/strategies/{sid}", json={"name": "改名", "source": SOURCE + "\n# x\n"})
    assert ok.status_code == 200 and ok.json() == {"schema_version": 1, "id": sid}
    bad = c.post("/api/app/strategies", json={"name": "x", "source": "def ("})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "http_422"
    extra = c.post("/api/app/strategies", json={"name": "x", "source": SOURCE, "evil": 1})
    assert extra.status_code == 422 and extra.json()["error"]["code"] == "invalid_request"
    assert c.put("/api/app/strategies/nope", json={"name": "x", "source": SOURCE}).status_code == 404


def test_save_in_use_strategy_is_rejected(env):
    s = env.wb.create_strategy("demo", SOURCE)
    bt = succeeded_backtest(env, s.id)
    env.paper.create(bt, "A", 100000, date(2024, 2, 1))
    r = env.client().put(f"/api/app/strategies/{s.id}", json={"name": "demo", "source": SOURCE + "\n# x\n"})
    assert r.status_code == 409
    message = r.json()["error"]["message"]
    assert r.json()["error"]["code"] == "http_409" and "模拟账户 A" in message and "另存" in message
    assert env.wb.strategy(s.id).draft == SOURCE


def test_import_template_rejects_path(env):
    c = env.client()
    r = c.post("/api/app/strategies/import", json={"filename": "sample.py"})
    assert r.status_code == 201 and env.wb.strategy(r.json()["id"]) is not None
    for name in ("../sample.py", "sample.txt", "", "a/sample.py"):
        assert c.post("/api/app/strategies/import", json={"filename": name}).status_code == 422, name
    assert c.post("/api/app/strategies/import", json={"filename": "nope.py"}).status_code == 404


def _req(sid, **over):
    return {"strategy_id": sid, "start": "2024-01-02", "end": "2024-01-05", "cash": 100000,
            "params": {"window": 20}, **over}


def test_backtest_enqueue_validation(env):
    s = env.wb.create_strategy("demo", SOURCE)
    c = env.client()
    for body in (_req(s.id, evil=1), _req(s.id, start="2024-02-01"), _req(s.id, cash=0),
                 _req(s.id, entry_fill="magic"), _req(s.id, params={"window": 1}), _req(s.id, start="x")):
        r = c.post("/api/app/backtests", json=body)
        assert r.status_code == 422 and set(r.json()) == {"error"}, body
    assert c.post("/api/app/backtests", json=_req("nope")).status_code == 404
    assert env.wb.jobs() == []
    # 未配置 minute_coverage 探针时，需要分钟线的连续竞价默认入场 fail-closed 返回 503 且不入队
    no_cov = c.post("/api/app/backtests", json=_req(s.id))
    assert no_cov.status_code == 503 and env.wb.jobs() == []
    ok = c.post("/api/app/backtests", json=_req(s.id, entry_fill="open"))
    assert ok.status_code == 201
    jid = ok.json()["id"]
    assert c.post(f"/api/app/backtests/{jid}/cancel").json() == {"schema_version": 1, "status": "cancelled"}
    assert c.post(f"/api/app/backtests/{jid}/cancel").status_code == 409


def test_backtest_enqueue_config_matches_worker_contract(env):
    s = env.wb.create_strategy("demo", SOURCE)
    jid = env.client().post("/api/app/backtests", json=_req(s.id, jq_compat=True, entry_fill="open")).json()["id"]
    config = dict(env.wb.job(jid).config)
    assert set(config) == WORKER_KEYS
    assert config == {"start": "2024-01-02", "end": "2024-01-05", "cash": 100000.0, "jq_compat": True,
                      "params": {"window": 20}, "entry_fill": "open"}


def test_research_job_submit_cancel(env, tmp_path):
    env.research = research_console(tmp_path)
    c = env.client()
    r = c.post("/api/app/research-jobs", json={"task": "verify-snapshot", "parameters": {}, "timeout_seconds": 600})
    assert r.status_code == 201
    jid = r.json()["id"]
    assert c.post(f"/api/app/research-jobs/{jid}/cancel").json() == {
        "schema_version": 1, "status": "cancellation-requested"}
    assert c.post("/api/app/research-jobs/nope/cancel").status_code == 404
    assert c.post("/api/app/research-jobs", json={"task": "verify-snapshot", "parameters": []}).status_code == 422


def test_no_write_routes_without_services(warehouse):
    cfg = WebConfig()
    c = TestClient(create_app(WebappDeps(live_kill=LiveKillReader(None, None)), cfg))
    writes = [("post", "/api/app/strategies"), ("put", "/api/app/strategies/x"),
              ("post", "/api/app/strategies/import"), ("post", "/api/app/backtests"),
              ("post", "/api/app/backtests/x/cancel"), ("post", "/api/app/research-jobs"),
              ("post", "/api/app/research-jobs/x/cancel"), ("post", "/api/app/research-jobs/x/resubmit")]
    for method, url in writes:
        assert getattr(c, method)(url, json={}).status_code in (404, 405), url

def test_research_jobs_list_and_resubmit_creates_new_job_and_keeps_failed(env, tmp_path):
    env.research = research_console(tmp_path)
    c = env.client()
    first = c.post("/api/app/research-jobs", json={"task": "verify-snapshot", "parameters": {"purpose": "x"}}).json()["id"]
    claimed = env.research.store.claim_next()
    env.research.store.transition(claimed, "running")
    env.research.store.transition(claimed, "failed")
    body = c.get("/api/app/research-jobs").json()
    assert body["enabled"] and body["submission_enabled"]
    job = body["jobs"][0]
    assert job["id"] == first and job["state"] == "failed" and job["task"] == "verify-snapshot"
    assert job["code_sha"] == "a" * 40 and job["snapshot_id"] == "close-20261013"
    assert job["timeout_seconds"] == 14_400 and job["artifacts"] == []
    r = c.post(f"/api/app/research-jobs/{first}/resubmit")
    assert r.status_code == 201
    new = r.json()["id"]
    assert new != first
    states = {j["id"]: j for j in c.get("/api/app/research-jobs").json()["jobs"]}
    assert states[first]["state"] == "failed"
    assert states[new]["state"] == "queued" and states[new]["parameters"] == {"purpose": "x"}



def test_resubmit_rejected_when_submission_disabled_or_job_active(env, tmp_path):
    env.research = research_console(tmp_path)
    c = env.client()
    active = c.post("/api/app/research-jobs", json={"task": "verify-snapshot", "parameters": {}}).json()["id"]
    assert c.post(f"/api/app/research-jobs/{active}/resubmit").status_code == 409
    assert c.post("/api/app/research-jobs/nope/resubmit").status_code == 404
    from qsys.research.job_console import ResearchJobConsole
    env.research = ResearchJobConsole(env.research.root)
    ro = env.client()
    assert ro.get("/api/app/research-jobs").json()["submission_enabled"] is False
    assert ro.post(f"/api/app/research-jobs/{active}/resubmit").status_code == 403


def test_backtest_enqueue_minute_coverage_preflight_and_non_trading_day(env):
    """#731：提交前校验分钟行情覆盖、区分不需要分钟的策略、空库/超界 422、读取异常 503 与非交易日边界。"""
    from fastapi import FastAPI
    from qsys.backtest.coverage import inspect_backtest_minute_requirement
    from qsys.core.calendar import AShareCalendar
    from qsys.webapp.app import install_error_handlers
    from qsys.webapp.queries.research import ResearchQuery
    from qsys.webapp.routes.research import research_router

    structural_src = (
        "from qsys.strategy.structural.strategy import StructuralStrategy\n"
        "PARAMETERS = {'gate_enabled': {'type': 'bool', 'default': True}}\n"
    )
    ai_src = (
        "from qsys.strategy.ai_limit_up_continuation import AiLimitUpContinuationStrategy\n"
        "PARAMETERS = {'exit_policy': {'type': 'str', 'default': 'next_open', 'choices': ['next_open', '11:25']}}\n"
    )
    ma_src = SOURCE  # 无 checkpoint，无盘中策略导入

    # 1) 静态 AST 探测校验（含 from-import、import 模块别名、from pkg import mod as alias、负例）
    assert inspect_backtest_minute_requirement(structural_src, entry_fill="open").checkpoint_required is True
    assert inspect_backtest_minute_requirement(
        "import qsys.strategy.structural.strategy as mod\nclass X(mod.StructuralStrategy): pass\n",
        entry_fill="open",
    ).checkpoint_required is True
    assert inspect_backtest_minute_requirement(
        "from qsys.strategy.structural import strategy as mod\nclass X(mod.StructuralStrategy): pass\n",
        entry_fill="open",
    ).checkpoint_required is True
    assert inspect_backtest_minute_requirement(
        "import qsys.strategy.structural.strategy\nclass X(qsys.strategy.structural.strategy.StructuralStrategy): pass\n",
        entry_fill="open",
    ).checkpoint_required is True
    assert inspect_backtest_minute_requirement(
        "from qsys.strategy.structural.strategy import *\nclass X(StructuralStrategy): pass\n",
        entry_fill="open",
    ).checkpoint_required is True
    assert inspect_backtest_minute_requirement(
        "import other_pkg as mod\nclass X(mod.StructuralStrategy): pass\n",
        entry_fill="open",
    ).requires_minute is False
    assert inspect_backtest_minute_requirement(ma_src, entry_fill="open").requires_minute is False
    assert inspect_backtest_minute_requirement(ma_src, entry_fill="continuous").entry_minute_required is True
    assert inspect_backtest_minute_requirement(ai_src, params={"exit_policy": "next_open"}, entry_fill="open").requires_minute is False
    assert inspect_backtest_minute_requirement(ai_src, params={"exit_policy": "11:25"}, entry_fill="open").checkpoint_required is True

    s_struct = env.wb.create_strategy("structural", structural_src)
    s_ai = env.wb.create_strategy("ai_cont", ai_src)
    s_ma = env.wb.create_strategy("ma_only", ma_src)

    # 交易日历仅含工作日 2026-11-19(四)、2026-11-20(五)、2026-11-23(一)、2026-11-24(二)
    cal = AShareCalendar([date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 23), date(2026, 11, 24)])
    state: dict[str, object] = {"bounds": (date(2026, 11, 19), date(2026, 11, 20)), "boom": False}

    def provider():
        if state["boom"]:
            raise OSError("duckdb read error")
        return state["bounds"], cal

    app = FastAPI()
    install_error_handlers(app)
    app.include_router(research_router(ResearchQuery(workbench=env.wb, minute_coverage=provider)))
    client = TestClient(app)

    # 2) 策略详情返回适用覆盖范围
    detail = client.get(f"/api/app/strategies/{s_struct.id}").json()
    assert detail["backtest_coverage"] == {
        "checkpoint_requires_minute": True,
        "dynamic_param": None,
        "non_checkpoint_values": [],
        "minute_start": "2026-11-19",
        "minute_end": "2026-11-20",
        "unavailable_reason": None,
    }

    # 3) 当日尚未归档（2026-11-23 > 2026-11-20）：入队前 422 拒绝，不创建 job
    r_over = client.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-23",
        "cash": 100000, "params": {"gate_enabled": True}, "entry_fill": "open",
    })
    assert r_over.status_code == 422
    assert "2026-11-20" in r_over.json()["error"]["message"]
    assert env.wb.jobs() == []

    # 4) 周末非交易日（end=2026-11-22 周日，但区间内最晚交易日为已覆盖的 2026-11-20 周五）：允许入队
    r_weekend = client.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-22",
        "cash": 100000, "params": {"gate_enabled": True}, "entry_fill": "open",
    })
    assert r_weekend.status_code == 201
    assert len(env.wb.jobs()) == 1

    # 5) 连续竞价（continuous）即使策略无 checkpoint 也会触发覆盖校验
    r_cont_over = client.post("/api/app/backtests", json={
        "strategy_id": s_ma.id, "start": "2026-11-19", "end": "2026-11-23",
        "cash": 100000, "params": {"window": 20}, "entry_fill": "continuous",
    })
    assert r_cont_over.status_code == 422
    assert len(env.wb.jobs()) == 1

    # 6) AI 策略随 exit_policy 动态判定：next_open + open 放行，11:25 + open 拦截
    r_ai_ok = client.post("/api/app/backtests", json={
        "strategy_id": s_ai.id, "start": "2026-11-19", "end": "2026-11-23",
        "cash": 100000, "params": {"exit_policy": "next_open"}, "entry_fill": "open",
    })
    assert r_ai_ok.status_code == 201
    r_ai_block = client.post("/api/app/backtests", json={
        "strategy_id": s_ai.id, "start": "2026-11-19", "end": "2026-11-23",
        "cash": 100000, "params": {"exit_policy": "11:25"}, "entry_fill": "open",
    })
    assert r_ai_block.status_code == 422

    # 7) 分钟库为空：需要分钟的策略 422；不需要分钟的策略（ma_cross + open）不被误挡
    state["bounds"] = None
    r_empty = client.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-20",
        "cash": 100000, "params": {"gate_enabled": True}, "entry_fill": "open",
    })
    assert r_empty.status_code == 422 and "没有分钟行情" in r_empty.json()["error"]["message"]
    r_ma_open = client.post("/api/app/backtests", json={
        "strategy_id": s_ma.id, "start": "2026-11-19", "end": "2026-11-23",
        "cash": 100000, "params": {"window": 20}, "entry_fill": "open",
    })
    assert r_ma_open.status_code == 201

    # 8) 覆盖读取异常：fail-closed 返回 503 且不创建 job，详情接口返回 unavailable_reason
    jobs_before = len(env.wb.jobs())
    state["boom"] = True
    r_err = client.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-20",
        "cash": 100000, "params": {"gate_enabled": True}, "entry_fill": "open",
    })
    assert r_err.status_code == 503
    assert len(env.wb.jobs()) == jobs_before
    detail_err = client.get(f"/api/app/strategies/{s_struct.id}").json()
    assert detail_err["backtest_coverage"]["unavailable_reason"] is not None

    # 9) minute_coverage 探针未配置（None）：盘中策略 fail-closed 返回 503 且不入队
    app_no_cov = FastAPI()
    install_error_handlers(app_no_cov)
    app_no_cov.include_router(research_router(ResearchQuery(workbench=env.wb, minute_coverage=None)))
    client_no_cov = TestClient(app_no_cov)
    r_no_cov = client_no_cov.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-20",
        "cash": 100000, "params": {"gate_enabled": True}, "entry_fill": "open",
    })
    assert r_no_cov.status_code == 503
    assert len(env.wb.jobs()) == jobs_before


def test_cutover_market_data_intraday_bounds_canonical(warehouse):
    """#731：canonical 模式下 CutoverMarketData.intraday_bounds() 正确读取 bar_minute_1m 的 ts 列。"""
    from datetime import datetime
    import polars as pl
    import pyarrow.parquet as pq
    from qsys.data import schema
    from qsys.data.cutover import CutoverConfig, CutoverMarketData, FacadeMode
    from qsys.data.query import WarehouseQuery

    market = CutoverMarketData(WarehouseQuery(warehouse), CutoverConfig(mode=FacadeMode.CANONICAL))
    assert market.intraday_bounds() is None

    for day_str, ts in (("20261119", datetime(2026, 11, 19, 9, 31)), ("20261120", datetime(2026, 11, 20, 14, 55))):
        frame = pl.DataFrame({
            "symbol": ["000001.SZ"],
            "ts": [ts],
            "open": [10.0],
            "high": [10.1],
            "low": [9.9],
            "close": [10.05],
            "volume": [100.0],
            "amount": [100500.0],
            "source": ["qmt"],
            "visible_at": [ts],
        })
        part = warehouse.root / "bar_minute_1m" / "year=2026" / f"date={day_str}" / "part.parquet"
        part.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(frame.to_arrow().cast(schema.BAR_MINUTE_1M), part)

    assert market.intraday_bounds() == (date(2026, 11, 19), date(2026, 11, 20))
    assert market.intraday_days() == frozenset({date(2026, 11, 19), date(2026, 11, 20)})


def test_minute_coverage_per_day_gap_and_canonical_etf_union(env, warehouse):
    """#875：按交易日历逐日核验拦住中间缺日、空 parquet/非法目录不误计、calendar=None fail-closed 及 canonical ETF 并集。"""
    from datetime import datetime
    import json
    import polars as pl
    import pyarrow.parquet as pq
    import pytest
    from fastapi import FastAPI
    from qsys.backtest.coverage import validate_minute_coverage
    from qsys.core.calendar import AShareCalendar
    from qsys.data import schema
    from qsys.data.cutover import CutoverConfig, CutoverMarketData, FacadeMode
    from qsys.data.query import WarehouseQuery
    from qsys.webapp.app import install_error_handlers
    from qsys.webapp.queries.research import ResearchQuery
    from qsys.webapp.routes.research import research_router

    # 1) CANONICAL：仅写 etf_minute_bars（2026-11-23）+ bar_minute_1m（2026-11-19），中间 2026-11-20 缺失；
    #    额外放置 0 行空 parquet（2026-11-20）与非法目录名（20260231），均不得误计为已覆盖。
    bm_part = warehouse.root / "bar_minute_1m" / "year=2026" / "date=20261119" / "part.parquet"
    bm_part.parent.mkdir(parents=True, exist_ok=True)
    ts1 = datetime(2026, 11, 19, 9, 31)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "ts": [ts1], "open": [10.0], "high": [10.1], "low": [9.9],
            "close": [10.05], "volume": [100.0], "amount": [100500.0], "source": ["qmt"], "visible_at": [ts1],
        }).to_arrow().cast(schema.BAR_MINUTE_1M),
        bm_part,
    )
    empty_part = warehouse.root / "bar_minute_1m" / "year=2026" / "date=20261120" / "part.parquet"
    empty_part.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(schema.BAR_MINUTE_1M.empty_table(), empty_part)
    bad_dir = warehouse.root / "bar_minute_1m" / "year=2026" / "date=20260231" / "part.parquet"
    bad_dir.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(schema.BAR_MINUTE_1M.empty_table(), bad_dir)

    etf_part = warehouse.root / "etf_minute_bars" / "year=2026" / "date=20261123" / "part.parquet"
    etf_part.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["510300.SH"], "dt": [datetime(2026, 11, 23, 9, 31)],
            "open": [4.0], "high": [4.01], "low": [3.99], "close": [4.0],
            "volume": [1000], "amount": [400000.0],
        }).to_arrow().cast(schema.ETF_MINUTE_BARS),
        etf_part,
    )

    query = WarehouseQuery(warehouse)
    canonical = CutoverMarketData(query, CutoverConfig(mode=FacadeMode.CANONICAL))
    assert query.bar_minute_1m_days() == frozenset({date(2026, 11, 19)})
    assert query.etf_minute_days() == frozenset({date(2026, 11, 23)})
    assert canonical.intraday_days() == frozenset({date(2026, 11, 19), date(2026, 11, 23)})
    assert canonical.intraday_bounds() == (date(2026, 11, 19), date(2026, 11, 23))

    # 2) 同 bounds（11-19 ~ 11-23）但中间交易日 11-20 缺失：validate_minute_coverage 与 Web 入队均拦截并列出缺失日
    cal = AShareCalendar([date(2026, 11, 19), date(2026, 11, 20), date(2026, 11, 23)])
    covered = canonical.intraday_days()
    bounds = canonical.intraday_bounds()
    with pytest.raises(ValueError, match="2026-11-20"):
        validate_minute_coverage(date(2026, 11, 19), date(2026, 11, 23), bounds, calendar=cal, covered_days=covered)
    # calendar=None 时启用逐日核验必须 fail-closed
    with pytest.raises(ValueError, match="交易日历不可用"):
        validate_minute_coverage(date(2026, 11, 19), date(2026, 11, 23), bounds, calendar=None, covered_days=covered)

    s_struct = env.wb.create_strategy(
        "structural_gap",
        "from qsys.strategy.structural.strategy import StructuralStrategy\nPARAMETERS = {}\n",
    )
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(research_router(ResearchQuery(
        workbench=env.wb,
        minute_coverage=lambda: (bounds, cal, covered),
    )))
    client = TestClient(app)
    # 策略详情兼容三元组 provider
    detail = client.get(f"/api/app/strategies/{s_struct.id}").json()
    assert detail["backtest_coverage"]["minute_start"] == "2026-11-19"
    assert detail["backtest_coverage"]["minute_end"] == "2026-11-23"
    # 中间缺 2026-11-20 -> 422 且不创建 job
    r_gap = client.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-23",
        "cash": 100000, "params": {}, "entry_fill": "open",
    })
    assert r_gap.status_code == 422 and "2026-11-20" in r_gap.json()["error"]["message"]
    assert env.wb.jobs() == []
    # 单日 2026-11-19 覆盖完整 -> 201 放行
    r_ok = client.post("/api/app/backtests", json={
        "strategy_id": s_struct.id, "start": "2026-11-19", "end": "2026-11-19",
        "cash": 100000, "params": {}, "entry_fill": "open",
    })
    assert r_ok.status_code == 201

    # 3) LEGACY paid_minute_bars shard 布局：即使 manifest.json 覆盖 11-19~11-23，仍以 shard 实际日期为准，不掩盖中间缺日
    shard_dir = warehouse.root / "paid_minute_bars" / "year=2026"
    (shard_dir / "shard=00").mkdir(parents=True, exist_ok=True)
    (shard_dir / "manifest.json").write_text(json.dumps({"start": "2026-11-19", "end": "2026-11-23"}), encoding="utf-8")
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ", "000001.SZ"],
            "dt": [datetime(2026, 11, 19, 9, 31), datetime(2026, 11, 23, 9, 31)],
            "open": [10.0, 10.1], "high": [10.1, 10.2], "low": [9.9, 10.0], "close": [10.0, 10.1],
            "volume": [100.0, 100.0], "amount": [100000.0, 101000.0], "factor": [1.0, 1.0],
        }).to_arrow().cast(schema.PAID_MINUTE_BARS),
        shard_dir / "shard=00" / "part.parquet",
    )
    legacy = CutoverMarketData(query, CutoverConfig(mode=FacadeMode.LEGACY))
    assert legacy.intraday_days() == frozenset({date(2026, 11, 19), date(2026, 11, 23)})
    assert date(2026, 11, 20) not in legacy.intraday_days()

    # 4) 损坏的 shard 文件局部隔离，不阻断同数据集正常 shard 扫描
    (shard_dir / "shard=01").mkdir(parents=True, exist_ok=True)
    (shard_dir / "shard=01" / "part.parquet").write_bytes(b"corrupt-parquet-bytes")
    assert legacy.intraday_days() == frozenset({date(2026, 11, 19), date(2026, 11, 23)})

    # 5) 矛盾 bounds/covered_days 与空 frozenset() 显式报错
    with pytest.raises(ValueError, match="不一致"):
        validate_minute_coverage(
            date(2026, 11, 19), date(2026, 11, 19),
            (date(2026, 11, 19), date(2026, 11, 20)),
            calendar=cal, covered_days=frozenset({date(2026, 11, 19)}),
        )
    with pytest.raises(ValueError, match="没有分钟行情"):
        validate_minute_coverage(
            date(2026, 11, 19), date(2026, 11, 19),
            (date(2026, 11, 19), date(2026, 11, 19)),
            calendar=cal, covered_days=frozenset(),
        )
    for bad_bounds in ((None, None), (date(2026, 11, 19), None)):
        with pytest.raises(ValueError, match="没有分钟行情"):
            validate_minute_coverage(date(2026, 11, 19), date(2026, 11, 19), bad_bounds, calendar=cal)  # type: ignore[arg-type]


def test_partition_days_rejects_symlink_escape_and_worker_guards_continuous_entry(tmp_path, write_daily_bars):
    """#875：dataset 根/年份目录/目标文件 symlink 越界全部拒绝；Worker 侧对无 checkpoint 的 continuous 入场同样校验分钟覆盖。"""
    from datetime import datetime
    import polars as pl
    import pyarrow.parquet as pq
    import pytest
    from qsys.backtest.runner import execute_backtest
    from qsys.data import schema
    from qsys.data.query import WarehouseQuery
    from qsys.data.storage import Warehouse

    outside = tmp_path / "outside"
    outside_part = outside / "year=2026" / "date=20261119" / "part.parquet"
    outside_part.parent.mkdir(parents=True, exist_ok=True)
    ts1 = datetime(2026, 11, 19, 9, 31)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "ts": [ts1], "open": [10.0], "high": [10.1], "low": [9.9],
            "close": [10.05], "volume": [100.0], "amount": [100500.0], "source": ["qmt"], "visible_at": [ts1],
        }).to_arrow().cast(schema.BAR_MINUTE_1M),
        outside_part,
    )

    wh = Warehouse(tmp_path / "wh")
    wh.root.mkdir(parents=True, exist_ok=True)
    # 1) dataset 根目录自身为指向仓库外的 symlink -> 必须拒绝
    (wh.root / "bar_minute_1m").symlink_to(outside)
    q = WarehouseQuery(wh)
    assert q.bar_minute_1m_days() == frozenset()

    # 2) year 目录 symlink 越界 -> 必须拒绝
    (wh.root / "bar_minute_1m").unlink()
    (wh.root / "bar_minute_1m").mkdir()
    (wh.root / "bar_minute_1m" / "year=2026").symlink_to(outside / "year=2026")
    assert q.bar_minute_1m_days() == frozenset()

    # 3) 目标文件 symlink 越界、symlink 环路、非空缺列、日期错配、跨年错位目录 -> 全部拒绝
    (wh.root / "bar_minute_1m" / "year=2026").unlink()
    d = wh.root / "bar_minute_1m" / "year=2026" / "date=20261119"
    d.mkdir(parents=True)
    (d / "part.parquet").symlink_to(outside_part)
    # 环路 symlink（self-loop）不应抛 RuntimeError
    loop_dir = wh.root / "bar_minute_1m" / "year=2026" / "date=20261124"
    loop_dir.mkdir(parents=True)
    (loop_dir / "part.parquet").symlink_to(loop_dir / "part.parquet")
    # 非空但缺 ts 列
    wrong_col_dir = wh.root / "bar_minute_1m" / "year=2026" / "date=20261121"
    wrong_col_dir.mkdir(parents=True)
    pq.write_table(pl.DataFrame({"symbol": ["000001.SZ"], "x": [1]}).to_arrow(), wrong_col_dir / "part.parquet")
    # 内容日期（11-19）与目录名（11-22）不符
    mismatch_dir = wh.root / "bar_minute_1m" / "year=2026" / "date=20261122"
    mismatch_dir.mkdir(parents=True)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "ts": [ts1], "open": [10.0], "high": [10.1], "low": [9.9],
            "close": [10.05], "volume": [100.0], "amount": [100500.0], "source": ["qmt"], "visible_at": [ts1],
        }).to_arrow().cast(schema.BAR_MINUTE_1M),
        mismatch_dir / "part.parquet",
    )
    # 跨年错位目录 year=2025/date=20261119
    wrong_year = wh.root / "bar_minute_1m" / "year=2025" / "date=20261119"
    wrong_year.mkdir(parents=True)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "ts": [ts1], "open": [10.0], "high": [10.1], "low": [9.9],
            "close": [10.05], "volume": [100.0], "amount": [100500.0], "source": ["qmt"], "visible_at": [ts1],
        }).to_arrow().cast(schema.BAR_MINUTE_1M),
        wrong_year / "part.parquet",
    )
    # 非空但 ts 列全为 null 的分区不得误计覆盖
    all_null_dir = wh.root / "bar_minute_1m" / "year=2026" / "date=20261126"
    all_null_dir.mkdir(parents=True)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "ts": [None], "open": [10.0], "high": [10.1], "low": [9.9],
            "close": [10.05], "volume": [100.0], "amount": [100500.0], "source": ["qmt"], "visible_at": [None],
        }, schema_overrides={"ts": pl.Datetime("us"), "visible_at": pl.Datetime("us")}).to_arrow().cast(schema.BAR_MINUTE_1M),
        all_null_dir / "part.parquet",
    )
    assert q.bar_minute_1m_days() == frozenset()

    # 3b) 缺失 row-group 统计（write_statistics=False）的合法分区不得被误拒
    no_stats_dir = wh.root / "bar_minute_1m" / "year=2026" / "date=20261125"
    no_stats_dir.mkdir(parents=True)
    ts_ns = datetime(2026, 11, 25, 9, 31)
    pq.write_table(
        pl.DataFrame({
            "symbol": ["000001.SZ"], "ts": [ts_ns], "open": [10.0], "high": [10.1], "low": [9.9],
            "close": [10.05], "volume": [100.0], "amount": [100500.0], "source": ["qmt"], "visible_at": [ts_ns],
        }).to_arrow().cast(schema.BAR_MINUTE_1M),
        no_stats_dir / "part.parquet",
        write_statistics=False,
    )
    assert q.bar_minute_1m_days() == frozenset({date(2026, 11, 25)})
    (no_stats_dir / "part.parquet").unlink()

    # 4) Worker 侧 execute_backtest：无 checkpoint 策略 + entry_fill="continuous" 或 EntryFill(CONTINUOUS) 无分钟行情时 fail-closed
    from qsys.backtest.entry_fill import EntryFill, EntryFillMode
    mr_part = wh.root / "market_regime" / "year=2026" / "part.parquet"
    mr_part.parent.mkdir(parents=True, exist_ok=True)
    mr_row = {f.name: ([date(2026, 11, 19)] if f.name == "dt" else [0 if f.type == schema.pa.int64() else 0.0])
              for f in schema.MARKET_REGIME}
    pq.write_table(pl.DataFrame(mr_row).to_arrow().cast(schema.MARKET_REGIME), mr_part)
    strat = tmp_path / "ma_only.py"
    strat.write_text(SOURCE, encoding="utf-8")
    with pytest.raises(ValueError, match="连续竞价入场.*没有分钟行情"):
        execute_backtest(
            strat, start=date(2026, 11, 19), end=date(2026, 11, 19),
            cash=100000.0, warehouse=wh.root, out_dir=tmp_path / "out", entry_fill="continuous",
        )
    with pytest.raises(ValueError, match="连续竞价入场.*没有分钟行情"):
        execute_backtest(
            strat, start=date(2026, 11, 19), end=date(2026, 11, 19),
            cash=100000.0, warehouse=wh.root, out_dir=tmp_path / "out2",
            entry_rule=EntryFill(mode=EntryFillMode.CONTINUOUS),
        )
