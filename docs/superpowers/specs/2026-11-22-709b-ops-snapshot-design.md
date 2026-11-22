# #709 B 组与 #697 生产运维快照：合并设计（2026-11-22）

## 目的

原型中仍显示“缺失”的四处（#709 B 组）和 #697 的节点 / 发布页，都缺**生产侧的数据生产者**。
维护者 2026-11-22 决定两者一起做，并尽量在周末（非交易日）完成，避免影响下周交易日。

## 约束（不可跨越）

- 数据铁律：只用直取或纯派生；取不到记 null，页面显示“缺失 + 原因”。观测类时间要标明是“观测到”。
- Web 只读：不获得 systemctl、journal、SSH、Redis 写入或部署权限。
- 不修改 live-core、Paper 的交易判定；不改急停与交易姿态；Redis 只读已有键，且读取频率不高于其发布频率（#666）。
- 每个生产组件单独发布，发布前单独请示维护者；节点 root 级变更（新账号、白名单、systemd 单元）逐项请示并留备份。
- Windows 执行网关只能在非交易时段升级（03b 计划、#601）；不重装 QMT 内执行器。

## 分工

| 项 | 生产者 | 存储 | Web 读取 |
|---|---|---|---|
| B1 急停历史 | health-observer（每轮已读心跳） | 自有库新表 `kill_events` | HealthStoreReader 新方法 |
| B2 当日账户分时 | health-observer | 自有库新表 `account_samples` | 同上 |
| B3 执行器版本 | Windows 执行网关心跳新增字段 | Redis 心跳（已有键） | live 接口透出；运维快照汇总 |
| B4a 今日已到达 / 最晚到达 | 无新生产者 | ServiceRun（已有） | Web 由服务登记表纯派生 |
| B4b 仓库体量 | #697 运维快照（磁盘统计） | `nodes.json` | 已有 `OperationsQuery.nodes()` |
| #697 节点 / 进程 / 发布 | 新组件 `ops-snapshot`（systemd timer，每分钟） | `var/ops-snapshots/{nodes,releases}.json` | 已有读取端与契约 |

## B1 急停历史

- 每轮（交易时段 5 秒，其余 30 秒）读三道闸：Redis 停机键原值、Linux 本地闸文件原值、
  agent 心跳 `local_kill_engaged`。三者都与 `LiveKillReader` 同口径，任一不可读记为 `unknown`。
- 只在任一道闸**状态变化**时写一行：`observed_at_utc, source, state(engaged/clear/unknown), reason, stamp`。
  `stamp` 为停机键 / 本地闸值里写入方自带的时间（直取，落闸时刻）；解除时刻只有“观测到”时间，
  精度为一个观测周期，页面写明。
- 观察器启动时写当前状态作为基线（`baseline=1`），不把启动当作“落闸 / 解除”事件。
- 保留 400 天（数据量极小）。

## B2 当日账户分时

- 交易日 09:15–15:05 每 60 秒读一次 `state:account`（253 字节；发布约 1 秒一次）；快照 `at`
  与上次相同则不写（不重复记录同一观测）。读失败不重试，下一分钟再读。
- 写 `account_samples(sampled_at_utc, snapshot_at_utc, cash, market_value, total_asset)`；不存持仓明细。
- 保留 60 天。页面“今天账户怎么走的？”改为当日分时；非交易日 / 无样本时退回近 30 日收盘观测并标注。

## B3 执行器版本

- 网关心跳新增可选字段 `gateway_release`（网关启动时读本机 `release.json` 的 `source_sha`，读不到为 null）
  与 `executor_source_sha256`（读安装 bundle 回执中的 `executor_default_sha256`，即仓库默认执行器源码指纹，
  不含密钥）。#680 已有的 `executor_epoch / executor_started_at` 标识当前执行器实例。
- 旧读者忽略新字段（N-1 兼容）；读取失败只置空，不影响心跳与交易。
- 页面“执行器版本”显示 `executor_source_sha256` 前 7 位，副标题为网关版本与执行器启动时刻；
  与仓库 main 的执行器源码指纹比较，给出“一致 / 不一致”。
- 升级窗口：周末非交易时段；停守护 → 替换文件 → 起守护 → 核对心跳、执行器重新接入、
  live-core 与急停状态不变。具体命令与回退在执行前另列清单请示。

## B4a 今日已到达 / 最晚到达

- 应到集合 = 数据总览核心表中，被某个 `cadence=daily` 服务的 `writes` 列出的表。
- 某表“已到达” = 所选交易日内，写它的服务有一次 `succeeded` 的 ServiceRun；到达时刻取该次 `finished_at`。
  多个服务写同一张表时取最晚一次成功。
- 非交易日显示上一交易日；未到截止时间（服务 `due`）的不判“迟到”，只计“未到”。

## #697 运维快照组件 `ops-snapshot`

- 独立系统账号 `qsys-ops-snapshot`（仅 `qsys-observers` 组），systemd timer 每分钟一次，`ProtectSystem=strict`，
  只写 `var/ops-snapshots`（目录组 `qsys-observers` 可读，Web 已在该组）。原子写（临时文件 + rename）。
- `nodes.json`：
  - Linux：系统盘与数据盘分别 `statvfs`；CPU / 内存取 `/proc` 最近 60 个采样（快照文件内滚动保留）；
    常驻服务 `systemctl show` 只读属性（ActiveState、MainPID、NRestarts、User、MemoryMax）。
  - Windows / 链路：只用 Redis 已有心跳（agent、market、executor）与观察器 `link_samples`，不 SSH。
  - 仓库体量：数据盘 warehouse 目录的 `du` 由 storage-report 已有统计提供；ops-snapshot 读不到则记缺失，不自行全盘扫描。
    实现（2026-11-22）：Web 尚读不到 storage-report 输出，Hero 该格改为“数据盘已用”（快照直取 `used_bytes`，df 口径），
    不冒充仓库体量；偏离与首装步骤见 `docs/reference/ops-snapshot.md`。
- `releases.json`：各组件 `/opt/qsys/components/<c>/current` 指针、`release.json` 的 `source_sha`、
  最近成功生产 record（`/data/qsys/var-deployments`）与回滚目标；`main_sha` 节点无法访问 GitHub，记缺失。
- 快照含 `captured_at`、`ttl_seconds`、来源身份与缺失原因；读取端已实现过期判定。
- 新组件需：`deploy/deployment.toml` 登记、systemd unit/timer、节点组件白名单更新（从已合并 main 安装可信控制面并备份）、
  账号创建。全部在发布前逐项请示。

## 顺序

1. B4a（只 Web）
2. B1、B2（health-observer，顺带上线 #679/#680/#699 中未发布的观察器改动：link_samples 等）
3. #697 ops-snapshot（新组件，含节点准备）
4. B3（Windows 网关，周末窗口）
5. Web 接入 B1/B2/B3/#697 字段，一次 Web 发布

每步：功能分支 → test → CI → 测试部署 → 发布 PR → 生产发布前请示。
