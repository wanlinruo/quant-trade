# 文件编码：UTF-8 with BOM + CRLF。Windows PowerShell 5.1 没有 BOM 时按 GBK 读，
# 中文注释会被读乱并导致解析失败（2026-09-18 实测）。改动后请保持这两项。
# 每 5 分钟只检查行情网关。交易执行链由 #601 独立管理。
$ErrorActionPreference = 'Stop'
$log = 'C:\qsys\live_app\var\watchdog.log'

function Write-Line($text) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $text
    Add-Content -Path $log -Value $line -Encoding UTF8
}

try {
    $running = Get-CimInstance Win32_Process -Filter "Name like '%python%'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -like '*run_market_gateway.py*' }
} catch {
    Write-Line 'qsys-market-gateway 进程查询失败，未请求启动'
    exit 1
}

if (-not $running) {
    Write-Line 'run_market_gateway.py 未在运行，触发计划任务'
    try {
        schtasks.exe /run /tn qsys-market-gateway | Out-Null
        $code = $LASTEXITCODE
    } catch {
        Write-Line 'qsys-market-gateway 触发失败'
        exit 1
    }
    if ($code -ne 0) {
        Write-Line ('qsys-market-gateway 触发失败，退出码 {0}' -f $code)
        exit 1
    }
    Write-Line 'qsys-market-gateway 启动请求已受理'
}
exit 0
