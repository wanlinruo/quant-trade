# 实盘分级降级与去抖熔断（#746）

父 Issue：#744。关联事故：#741（11-26）、11-27 11:25 `STALE_QUOTE`、#749（11-27 15:30）。

## 0. 状态（11-28）

- A 部分（整批定价、逐笔落库、重试去重）随 #758 上线；B 部分 `--graded-fuse` 经隔离演练后，于 11-28 在生产启用（#760）。
- 降级告警 `live.core.degraded`、隔离告警 `live.quote.buy_isolated`、故障流记录 `live_degradation_events` 见 `docs/plans/live-channel-resilience.md`。

## 1. 现状与 11-27 11:25 复盘

`core_cli` 主循环对 `runtime.tick()` 的**任何**异常一视同仁：连续 3 次即 `_fuse`（落本地闸与 Redis
闸、`cancel_all`、告警）。主循环每秒一次，所以实际含义是“任意故障持续 3 秒即全局停机”。

11-27 11:25 生产日志（`journalctl -u qsys-live-core`）：

```
11:25:01 live_broker.submitted  002275.SZ sell 200        ← 第一笔已提交
11:25:01 tick_failed 1  STALE_QUOTE: 行情年龄 4.348s      ← 第二笔 300290.SZ 行情超 3s，整事件失败
11:25:03 tick_failed 2  STALE_QUOTE: 行情年龄 3.034s      ← 事件在 120s 宽限内重试
11:25:04 tick_failed 3  → kill_switch.engaged、cancel_all
11:25:06 live.order.rejected position_reservation         ← 重试再次发出 002275 卖单，被持仓预留拦下
11:25:06 tick_failed 4  券商账户快照已过期: 5.1s
11:25:07 live_broker.submitted  300290.SZ sell 600        ← 同一事件 6 秒后本可正常完成
```

暴露出两个问题：

1. **熔断没有分类和去抖**：单标的的一次 1.3 秒行情超龄，在事件仍可重试成功的情况下，3 秒内就扩大成了全局 KILL。
2. **部分提交后重试会重复下单（缺陷）**：`_flush` 逐笔“定价→提交”，中途抛错时前面的委托已经发出，
   但 `record_orders` 在循环结束后才执行，已发委托没有写进 `live_orders`。事件重试时策略重新产生同样的意图，
   又发一遍。卖出这次碰巧被持仓预留拦下，**买入路径没有同等保护**。

## 2. 目标状态

| 状态 | 进入条件 | 允许 | 退出 |
|---|---|---|---|
| `trading` | 默认 | 正常开平仓 | — |
| `quote_degraded` | 本轮故障流只含行情类故障（`STALE_QUOTE`、行情请求超时） | 行情新鲜的标的照常；行情过期的买入意图被隔离丢弃；行情过期的卖出意图等待重试 | 下一次 tick 成功即恢复，不落闸 |
| `account_unconfirmed` | 故障流中出现账户快照缺失或过期 | 不产生任何新委托（事件前置检查已失败关闭） | tick 成功即恢复 |
| `reduce_only` | 行情类故障持续 ≥ 60s | 落闸（与现有 KILL 相同），只允许减仓 | 只能人工 `resume live --review-record` |
| `halted` | 账户不可确认持续 ≥ 15s，或未分类故障连续 3 次（沿用现规则） | 落闸 | 只能人工恢复 |

原则：

- **不放宽任何新鲜度阈值**：行情 3s、账户 5s、心跳 10s 保持不变；任何一笔委托仍必须用新鲜行情定价。去抖只决定“何时把局部、暂时的故障升级为全局闸”，不允许用旧行情下单。
- **未分类故障保持现状**：Redis 异常、代码缺陷（如 #749 的 `AlertBus.info`）等仍是连续 3 次即落闸。
- **不自动解闸**：`quote_degraded` 和 `account_unconfirmed` 本来就没有落闸，可以自动回到 `trading`；一旦落闸，只能走 #745 的人工复核恢复。
- **心跳超时路径不变**：`_preflight` 发现心跳超时时自行落闸，不经过本状态机。
- 任何故障流（不论分类）持续 ≥ 60s 都会落闸，作为兜底。

## 3. 第一阶段实施范围（本 PR）

### A. 委托提交两阶段化与重试去重（缺陷修复，始终启用）

1. `_flush` 先为本批所有意图计算保护价，全部通过后再逐笔提交。行情问题不再导致“提交到一半”。
2. 每笔提交后立即 `record_orders`，不再等循环结束。即使 `broker.submit` 中途失败，已发出的委托也有记录。
3. 事件重试时，按 `(symbol, side)` 多重集合扣除本事件键在 `live_orders` 中已有的委托，避免重复下单。按 `(symbol, side)` 而非数量匹配，是因为买入数量会随价格重算。

### B. 分级熔断（`qsys-live-core --graded-fuse`，缺省关闭）

开关做成命令行参数，不进入部署配置：`src/qsys/live/config.py` 同属 `windows-agent`、`windows-gateway`
两个组件，改它会让生产发布带上 Windows 网关重启；`[safety]` 加新键会让 N-1 组件的
`SafetyConfig(**...)` 报错；新配置段又会被部署契约 `CONFIG_SECTIONS` 拒绝。
生产启用 = 在 `qsys-live-core` unit 的 ExecStart 中显式加上 `--graded-fuse`，作为单独变更审批。


1. 新模块 `qsys.live.degradation`：纯函数分类加上时间窗状态机，时钟由调用方注入，可确定性测试。
2. `core_cli` 主循环改为由状态机决定是否 `_fuse`。落闸原因写明分类，例如
   `live-core fuse[quote]: 行情类故障持续 60s：STALE_QUOTE: ...`。未分类故障沿用
   `three consecutive live-core loop failures`，`infra_watch` / `kill_review` 的现有匹配不受影响；
   新原因在 `kill_review` 中落入“须维护者确认”分支，属于保守结果。
3. `_flush` 在开启后：行情过期的**买入**意图记 `live.stale_quote.buy_isolated` 日志后丢弃（只隔离该标的的本次开仓）；
   行情过期的**卖出**意图先提交其余新鲜意图，再抛出 `QuoteError` 让事件重试，由 A.3 保证不重复。
4. 账户快照错误改为专用异常 `AccountSnapshotError(LivePreflightError)`，以类型分类，不靠匹配消息字符串。

### 不在本阶段

- Web / 页面展示 `quote_degraded`、`halted` 的区分，以及落闸原因分类的结构化字段（M2，需与观察器、`kill_review` 联调）。
- 全市场行情过期的“多数标的”判定（`_refresh_quotes` 目前不做新鲜度判定，留待 #747 时间链证据就绪后再做）。
- 故障注入演练与指标日报（#747）。

## 4. 验收

- 单元测试：分类器；状态机的各条升级路径与恢复；60s 兜底；未分类 3 次。
- runtime 测试：一笔过期时不提交任何委托（A.1）；提交中途失败时已发委托有记录（A.2）；重试不重复（A.3）；开启后过期买入被隔离、新鲜买入照常（B.3）；过期卖出重试后只补发缺失的那笔。
- core_cli 测试：开启后 11-27 时序（行情 3 次、账户 1 次、随后成功）不落闸；关闭时行为与现状完全相同；行情故障持续 60s、账户故障持续 15s、未分类 3 次都会落闸。
- 部署 test 后核对制品与 record。**生产分两步、各自需要维护者授权**：① 发布代码（A 部分立即生效，B 保持关闭）；② 在 unit 中加 `--graded-fuse` 启用 B，事先在非交易时段做隔离演练。
