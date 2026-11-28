# 实盘行情与控制通道韧性、演练与稳定性指标（#747）

父 Issue：#744。前置：#746 分级熔断（11-28 生产启用）、#745 恢复门禁与时间链证据。

## 1. 已完成（11-28）

| 项 | 实现 | 位置 |
|---|---|---|
| 行情时间链 | 每次按需请求记录 `request_started_at`、`request_completed_at`、`round_trip_s`、`request_symbols`、`gateway_lag_s`（网关发布 − 请求发出）、`transport_lag_s`（核心读到 − 网关发布，即 Redis/隧道 + 轮询），`feed=qmt-gateway:on-demand`；`live.stale_quote` 日志与隔离告警带上这些字段 | `LiveRuntime._market_get` |
| 告警分级 | `live.core.degraded`（WARNING firing / INFO resolved，subject=quote/account，持续 10s 才发）；`live.quote.buy_isolated`（单标的开仓隔离）；落闸仍为 `live.core.fuse`，心跳超时仍为 `live.heartbeat.timeout` | `core_cli`、`alert_keys` |
| 稳定性数据源 | 每段故障流（两次成功 tick 之间）在恢复或落闸时写一行 `live_degradation_events`（类别、持续、失败次数、结果、原因） | `LiveStore` |
| 日报 | `scripts/live_stability_report.py --state … --day …`：按交易日输出故障流数、分类、落闸次数与原因、持续时间 P50/P95/P99/max、恢复耗时；只读，缺表如实报 unavailable | `qsys.live.stability` |
| 演练入口 | `scripts/drill_live_graded_fuse.py`：用指定 venv 的 `core_cli.main` 做故障注入（11-27 时序、行情超时突发、行情 60s、账户 15s、未分类 3 次、恢复后再过期），开启与关闭开关各跑一遍，输出回执；回执目录必须是新目录 | 受管脚本 + 负例测试 |

说明：网关时间来自 Windows 时钟，`gateway_lag_s` / `transport_lag_s` 受两机时钟偏差影响；只有两段之和（`round_trip_s`）完全由本机测量。

## 2. 未完成及原因

1. **控制流与大快照隔离**：`cancel_all`、kill、心跳与行情请求共用同一条 Redis 隧道。#666 改走内网之后，1.8 MB 快照的传输时间降到 0.03–0.05 秒。是否还需要独立通道或优先级，要看交易日真实负载下的 `transport_lag_s` 分布再定。改动涉及 Windows 网关（`paper/quotes.py`、`live/messages.py` 属于 Windows 组件），需要单独的 Windows 发布窗口。
2. **全市场行情过期判定**：需要先积累一个交易日以上的时间链数据，确定“多数标的同时过期”的判定口径；没有数据前不设阈值。
3. **备用只读行情通道**：只做评估，在只读验收通过之前不切换交易数据源。
4. **故障演练矩阵的实链部分**：Redis 延迟、SSH 中断、QMT 停更、执行器假在线、撤单超时、重启后 unknown 委托。这些演练会触及真实隧道或 Windows 进程，需要在非交易时段逐项单独授权，并按 §2.1（#601）的要求不重启也能跑通；本次只完成 core 侧的离线注入演练。
5. **指标进入每日日报**：`daily-digest` 读取 `live_degradation_events` 并汇总，等首个交易日数据核对后再接入。

## 3. 下一步

- 11-30 收盘后：运行 `live_stability_report.py`，核对 `live_degradation_events` 与日志 `live_core.degraded` 是否一致；导出当日 `live.stale_quote` 的时间链分布（若有）。
- 依据实测结果决定第 1、2 项的方案，并分别开子 Issue。
