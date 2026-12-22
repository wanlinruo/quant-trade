"""仅供工作台使用的入场模式、任务身份和资格判定。"""

import json
import os
import re
from datetime import time
from typing import Mapping

from qsys.backtest.slippage import DecimalRateSlippage, fixed_rate

RESEARCH = "continuous_0932"
MODEL_0932 = "continuous-canonical-0932-v1"
COMPLETED = "research_completed"
PREFIX = "research0932-"
DECIMAL_PREFIX = "s2-"
MINUTES = {"continuous": time(9, 31), RESEARCH: time(9, 32)}
MODES = ("open", *MINUTES)


def research_enabled() -> bool:
    return os.environ.get("QSYS_WORKBENCH_RESEARCH_0932") == "1"


def check_entry(mode: str) -> None:
    if mode not in MODES:
        raise ValueError(f"未知的竞价入场口径：{mode}")
    if mode in MINUTES and os.environ.get("QSYS_MARKET_DATA_FACADE") != "canonical":
        raise ValueError("工作台连续竞价要求显式启用 canonical 分钟行情")


def decode_config(raw: str) -> dict:
    try:
        config = json.loads(raw)
        if isinstance(config, dict):
            return config
    except (ValueError, TypeError):
        pass
    # 损坏的配置不能按真正缺键的历史任务处理。
    return {"entry_fill": None}


def valid_job_id(ident: str) -> bool:
    bare = ident.removeprefix("r32-")
    if bare.startswith(DECIMAL_PREFIX):
        return bool(re.fullmatch(r"[01][0-9a-f]{15}", bare.removeprefix(DECIMAL_PREFIX)))
    return bool(re.fullmatch(r"[0-9a-f]{16}", bare))


def decimal_job(ident: str) -> bool:
    return ident.removeprefix("r32-").startswith(DECIMAL_PREFIX)


def pricing_prefix(jq_compat: bool) -> str:
    # 首位单独固定档位，防止队列等候期间配置里的档位和比例同时改变。
    return DECIMAL_PREFIX + ("1" if jq_compat else "0")


def valid_pricing(ident: str, config: Mapping) -> bool:
    """只有旧标识可缺省版本，不能靠删除配置键把新任务降级。"""
    if not decimal_job(ident):
        return "slippage_version" not in config and "slippage_rate" not in config
    jq = config.get("jq_compat")
    return (valid_job_id(ident) and config.get("slippage_version") == DecimalRateSlippage.VERSION
            and isinstance(jq, bool) and config.get("slippage_rate") == fixed_rate(jq)
            and ident.removeprefix("r32-").startswith(pricing_prefix(jq)))


def research_job(ident: str) -> bool:
    return valid_job_id(ident) and ident.startswith("r32-")


def ordinary(ident: str, config: Mapping, run_name: str) -> bool:
    """成功记录也必须通过此检查才能用于策略进度或创建模拟账户。"""
    return (valid_pricing(ident, config)
            and (not decimal_job(run_name) or run_name == ident)
            and not ident.startswith(("r32-", PREFIX))
            and not run_name.startswith((PREFIX, "r32-"))
            and config.get("entry_fill", "open") in ("open", "continuous")
            and not any(k in config for k in ("research_only", "entry_fill_mode", "continuous_execution", "execution_model", "model")))
