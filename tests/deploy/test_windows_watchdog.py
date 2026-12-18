"""Windows 看门狗只恢复行情网关（#906）。

编码那条是 2026-09-18 实际栽过的：PowerShell 5.1 读没有 BOM 的 .ps1 时按 GBK
解码，中文注释会被读乱并导致整个脚本解析失败——而脚本解析失败时看门狗什么都
不做，且没人会知道。
"""

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/windows/qsys_watchdog.ps1"


@pytest.fixture(scope="module")
def raw() -> bytes:
    return SCRIPT.read_bytes()


def test_the_script_keeps_its_utf8_bom(raw):
    assert raw.startswith(b"\xef\xbb\xbf"), (
        "缺 BOM：PowerShell 5.1 会按 GBK 读中文注释，脚本解析失败而看门狗静默停摆"
    )


def test_the_script_keeps_crlf_line_endings(raw):
    body = raw[3:]
    assert b"\r\n" in body
    assert body.replace(b"\r\n", b"").count(b"\n") == 0, "混有裸 LF 行尾"


def test_it_still_restarts_a_missing_process(raw):
    """行情网关进程缺失时仍须请求恢复。"""
    text = raw.decode("utf-8-sig")
    assert "if (-not $running) {" in text
    assert "未在运行" in text


def test_only_the_market_gateway_can_be_requested(raw):
    text = raw.decode("utf-8-sig")
    assert "qsys-agent-shadow" not in text
    assert "run_agent.py" not in text
    assert text.count("schtasks.exe /run") == 1
    assert "schtasks.exe /run /tn qsys-market-gateway" in text


def test_no_retired_agent_runtime_dependency(raw):
    text = raw.decode("utf-8-sig")
    for token in ("check_agent_alive.py", "PYTHONPATH", "deploy.local.toml", "Heartbeat"):
        assert token not in text


def test_process_query_failure_stops_before_launch(raw):
    text = raw.decode("utf-8-sig")
    query = text.index("Get-CimInstance Win32_Process")
    failure = text.index("catch", query)
    assert query < failure < text.index("exit 1", failure) < text.index("schtasks.exe")


def test_existing_gateway_is_never_killed(raw):
    text = raw.decode("utf-8-sig")
    assert "run_market_gateway.py" in text
    assert "Stop-Process" not in text
    assert "taskkill" not in text.lower()


def test_launch_result_checked_before_reporting_acceptance(raw):
    text = raw.decode("utf-8-sig")
    launch = text.index("schtasks.exe /run")
    check = text.index("$LASTEXITCODE", launch)
    assert launch < check < text.index("exit 1", check) < text.index("请求已受理")


@pytest.mark.parametrize(
    "scenario, expected_code, expected_log",
    [
        ("running", 0, ""),
        ("query_error", 1, "查询失败"),
        ("missing", 0, "请求已受理"),
        ("rejected", 1, "退出码 7"),
        ("exception", 1, "触发失败"),
    ],
)
def test_isolated_gateway_recovery(tmp_path, scenario, expected_code, expected_log):
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("动态验证需要 PowerShell")
    # 在单独进程中替代系统调用，禁止触碰真实计划任务和日志。
    harness = tmp_path / "probe.ps1"
    harness.write_text(
        r"""
param($ScriptPath, $Scenario)
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$env:PATH = $PSScriptRoot
function Get-CimInstance {
    if ($Scenario -eq 'query_error') { throw 'CIM' }
    [pscustomobject]@{ CommandLine = 'python unrelated.py' }
    if ($Scenario -eq 'running') {
        [pscustomobject]@{ CommandLine = 'python run_market_gateway.py' }
    }
}
function Add-Content { param($Path, $Value, $Encoding) Write-Output "LOG $Value" }
function schtasks.exe {
    [Console]::WriteLine("CALL $args")
    if ($Scenario -eq 'exception') { throw 'launch' }
    $global:LASTEXITCODE = if ($Scenario -eq 'rejected') { 7 } else { 0 }
}
& $ScriptPath
exit $LASTEXITCODE
""",
        encoding="utf-8-sig",
    )
    result = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(harness), str(SCRIPT), scenario],
        capture_output=True, timeout=20, cwd=tmp_path,
    )
    assert result.returncode == expected_code, result.stderr
    output = result.stdout.decode("utf-8")
    calls = [line for line in output.splitlines() if line.startswith("CALL ")]
    if scenario in ("running", "query_error"):
        assert calls == []
    else:
        assert calls == ["CALL /run /tn qsys-market-gateway"]
    if scenario == "running":
        assert output == ""
    else:
        assert expected_log in output
    assert ("请求已受理" in output) == (scenario == "missing")
