"""影子核心/实盘核心跑哪套策略：从模拟账户承袭。

一条链：**回测 → 模拟账户 → 影子盘**。模拟账户已经存档了那次回测的策略源码与
参数，影子盘直接读它，而不是在部署配置里再填一遍——重填就会漂移，而漂移之后
两边的收益没法比较，上线前的观察期也就失去意义。

只读工作台数据库；账户不存在就显式失败，不退回默认参数。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import stat
import sys
from dataclasses import dataclass, field
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from qsys.live.config import RiskConfig, StrategyConfig


class StrategyLineageError(RuntimeError):
    """承袭的模拟账户取不到：宁可不启动，也不用别的参数跑。"""


@dataclass(frozen=True, slots=True)
class StrategySource:
    path: Path
    params: Mapping[str, object] = field(default_factory=dict)
    paper_account_id: str = ""
    paper_account_name: str = ""
    paper_status: str = ""
    backtest_id: str = ""
    version_id: str = ""
    strategy_id: str = ""
    strategy_name: str = ""
    entry_fill: str = ""

    @property
    def follows_paper(self) -> bool:
        return bool(self.paper_account_id)


def paper_lineage(cfg: StrategyConfig) -> StrategySource | None:
    """只查承袭关系，不落源码文件（网页只读展示用）。未配置时返回 None。"""
    if not cfg.follows_paper_account:
        return None
    return _from_paper_account(cfg, workspace=None)


def resolve_strategy(cfg: StrategyConfig, workspace: Path) -> StrategySource:
    """按部署配置确定策略源码与参数。

    配了 `follows_paper_account` 就从该模拟账户承袭：源码写进 `workspace`，
    参数取账户存档的那份。没配则用 `file` 与 `params`（老行为）。
    """
    if not cfg.follows_paper_account:
        return StrategySource(Path(cfg.file), dict(cfg.params))
    return _from_paper_account(cfg, workspace=workspace)


def _from_paper_account(cfg: StrategyConfig, *, workspace: Path | None) -> StrategySource:
    db = Path(cfg.workbench)
    if not db.exists():
        raise StrategyLineageError(f"工作台数据库不存在：{db}")
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
        con.row_factory = sqlite3.Row
        account = con.execute(
            "SELECT id, name, status, backtest_id, strategy_id, strategy_name,"
            " version_id, config_json FROM paper_accounts WHERE id = ?",
            (cfg.follows_paper_account,),
        ).fetchone()
        if account is None:
            raise StrategyLineageError(
                f"承袭的模拟账户不存在：{cfg.follows_paper_account}"
            )
        version = con.execute(
            "SELECT source FROM strategy_versions WHERE id = ?",
            (account["version_id"],),
        ).fetchone()
    if version is None:
        raise StrategyLineageError(
            f"模拟账户 {account['id']} 的策略版本 {account['version_id']} 缺源码"
        )

    config = json.loads(account["config_json"] or "{}")
    path = Path(cfg.file)
    if workspace is not None:
        workspace.mkdir(parents=True, exist_ok=True)
        path = workspace / "strategy.py"
        path.write_text(version["source"], encoding="utf-8")
    return StrategySource(
        path=path,
        params=dict(config.get("params", {})),
        paper_account_id=str(account["id"]),
        paper_account_name=str(account["name"]),
        paper_status=str(account["status"]),
        backtest_id=str(account["backtest_id"]),
        version_id=str(account["version_id"]),
        strategy_id=str(account["strategy_id"]),
        strategy_name=str(account["strategy_name"]),
        entry_fill=str(config.get("entry_fill", "")),
    )


_SENSITIVE_KEY_TOKENS = (
    "token",
    "secret",
    "password",
    "passwd",
    "webhook",
    "account",
    "api_key",
    "apikey",
    "private_key",
    "credential",
)

_RISK_CONFIG_ALLOWLIST = (
    "enabled_capital",
    "max_account_asset",
    "max_position_weight",
    "max_gross_exposure",
    "max_order_value",
    "max_daily_turnover",
    "max_daily_loss",
    "max_price_deviation",
)

_LIVE_CORE_RELEASES_ROOT = Path("/opt/qsys/components/live-core/releases")


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _package_py_fingerprint(pkg_dir: Path) -> str:
    """对指定包目录下全部 .py 源文件按相对路径排序计算规范 SHA-256。"""
    entries: list[list[str]] = []
    for py_file in sorted(pkg_dir.rglob("*.py")):
        if py_file.is_symlink():
            raise ValueError(f"包目录存在软链接：{py_file}")
        rel = py_file.relative_to(pkg_dir).as_posix()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(py_file), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"包内文件非普通文件：{py_file}")
            h = hashlib.sha256()
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                h.update(chunk)
            entries.append([rel, h.hexdigest()])
        finally:
            os.close(fd)
    return hashlib.sha256(_canonical_json(entries).encode("utf-8")).hexdigest()


def structural_code_fingerprint() -> str:
    """唯一共享函数：对 qsys.strategy.structural 核心源码计算规范 SHA-256（PR 2a/2b 同源）。"""
    import qsys.strategy.structural as pkg

    return _package_py_fingerprint(Path(pkg.__file__).resolve().parent)


def live_runtime_code_fingerprint() -> str:
    """对 qsys.live 运行时核心源码计算规范 SHA-256，用于窗口内运行时防漂移。"""
    import qsys.live as pkg

    return _package_py_fingerprint(Path(pkg.__file__).resolve().parent)


def _has_symlink_in_chain(path: Path) -> bool:
    cur = Path(os.path.abspath(str(path)))
    for candidate in (cur, *cur.parents):
        try:
            st = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def read_live_core_release_manifest(
    *,
    sys_prefix: Path | None = None,
    releases_root: Path = _LIVE_CORE_RELEASES_ROOT,
) -> tuple[str | None, str | None]:
    """从当前进程所属精确 release 目录读取 release.json（绝不经 current 软链接）。

    返回 ``(release_wheel_sha256, release_source_sha)``；非组件 release 环境或校验不通过返回 ``(None, None)``。
    """
    try:
        prefix = Path(sys_prefix if sys_prefix is not None else sys.prefix).resolve()
        candidate = prefix.parent / "release.json"
        root_abs = Path(os.path.abspath(str(releases_root)))
        cand_abs = Path(os.path.abspath(str(candidate)))
        try:
            cand_abs.relative_to(root_abs)
        except ValueError:
            return None, None
        if cand_abs == root_abs or _has_symlink_in_chain(cand_abs):
            return None, None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(str(cand_abs), flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > 1_048_576:
                return None, None
            chunks: list[bytes] = []
            while True:
                chunk = os.read(fd, 1 << 20)
                if not chunk:
                    break
                chunks.append(chunk)
            raw = b"".join(chunks).decode("utf-8")
        finally:
            os.close(fd)
        data = json.loads(raw)
        if not isinstance(data, dict):
            return None, None
        if data.get("format") != "qsys-component-release" or data.get("component") != "live-core":
            return None, None
        wheel_sha = str(data.get("wheel_sha256") or "").strip().lower()
        if len(wheel_sha) != 64 or any(c not in "0123456789abcdef" for c in wheel_sha):
            return None, None
        source_sha = str(data.get("source_sha") or "").strip() or None
        return wheel_sha, source_sha
    except (OSError, ValueError, TypeError):
        return None, None


def sanitize_lineage_params(params: Mapping[str, Any]) -> dict[str, Any]:
    """剔除敏感键并校验有限数值，确保落盘 JSON 脱敏且确定性可序列化。"""
    def _clean(val: Any) -> Any:
        if val is None or isinstance(val, (bool, str)):
            return val
        if isinstance(val, int):
            return val
        if isinstance(val, float):
            if not math.isfinite(val):
                raise ValueError(f"谱系参数含非有限浮点数：{val}")
            return val
        if isinstance(val, Mapping):
            out: dict[str, Any] = {}
            for k, v in val.items():
                ks = str(k)
                kl = ks.lower()
                if any(tok in kl for tok in _SENSITIVE_KEY_TOKENS):
                    continue
                out[ks] = _clean(v)
            return out
        if isinstance(val, (list, tuple)):
            return [_clean(x) for x in val]
        return str(val)

    cleaned = _clean(params)
    assert isinstance(cleaned, dict)
    return cleaned


def serialize_risk_config(risk: RiskConfig) -> dict[str, float]:
    """按 RiskConfig 显式 8 字段白名单序列化，绝不混入账号或密钥。"""
    out: dict[str, float] = {}
    for field_name in _RISK_CONFIG_ALLOWLIST:
        raw = getattr(risk, field_name)
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"RiskConfig.{field_name} 非有限数值：{raw}")
        out[field_name] = val
    return out
