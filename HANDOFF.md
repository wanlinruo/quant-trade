# 项目交接入口

## 2026-12-24 · 打板研究交接（离线）

[研究快照、数据摘要与恢复说明](docs/reference/limit-up-research-handoff.md)记录了 6.9 归因结案、
V2.0 压力实验失败和观察池核对。接手先读本机研究目录的《里程碑》和《讨论与决策》。
下一项是固定 20 个名额检查小仓漏选。未授权接入模拟或实盘，不改变下方产品主线和生产边界。

## 2026-12-19 上海时间 · 产品主线交接

**维护者已确认先做 [#881 盘后概念广度](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7846697833)。**
以 [#877 主线顺序](https://github.com/wanlinruo/quant-trade/issues/877#issuecomment-7846690799) 和
[#877 仿真确认](https://github.com/wanlinruo/quant-trade/issues/877#issuecomment-7862054589) 为准，
此前交接中优先做 #879 或继续扩展写入核验的顺序已调整。沿用现有数据权限，暂不采购。

1. 先按 [#878 首期口径](https://github.com/wanlinruo/quant-trade/issues/878#issuecomment-7812089866)
   离线计算上涨占比、涨停和炸板家数、最高板、相邻交易日共同有效成员的成交额变化，分别排名。
   用[三日样本](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7810616862)核对 12-15 并列第一、
   12-17 机器人 675/1157 上涨、17 涨停、11 炸板、最高 2 板及三概念 45 次归属去重为 29 只。
   [#912](https://github.com/wanlinruo/quant-trade/pull/912) 离线排名和
   [#913](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7862111301) 离线个股下钻与去重已合并，
   12-19 14:08 后 main 与 test 对齐至 `0a25d403`，未发布生产。
   只用各日实际成分，缺失说明原因，历史研究结果不得转作正式榜单。
2. **[维护者已认可方案 C 的视觉与交互](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7862052884)**。
   以本机 `~/Downloads/qsys-881-preview/qsys-sector.html` 为参考，文件指纹见上方记录。
   沿用 qsys 顶栏、明暗主题、四项指标栏及个股和重叠名单抽屉。离线提示与固定日期仅用于仿真。
   「行情」下独立设置「板块复盘」页，打板看板和市场总览保持原状。桌面并排展示排行与个股明细，
   窄屏可返回列表，保留筛选、全榜名次与滚动位置。涨停与炸板分别去重。切日清除旧结果，盘中回放
   不展示盘后事实。正式数据资格与页面结构仍待验收，正式 Web 尚未接入或发布。
3. #909 已发布，仍需核对新版自然运行。#910、[#911](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7846540553)
   仅合入离线核验。全量写入口失效、失败及恢复验证暂缓至正式上线前。正式排名须核实最终批次及版本、
   当日盘前概念指纹、日线、ST、质检和涨停炸板对账，缺证不排名。保留 11-13 晚取、11-16 缺对账、
   12-16 对账早于补跑等反例。未授权生产变更、交易或新采购。
4. [临时仓库回读实验](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7862175236)确认，名单未变时，
   成交额或有效 ST 改动仍会改变复盘结果。按原同步批次核对日线、有效 ST 和质检，质检绑定原
   `verification_run_id`，不能改用最新一轮。实验尚未接入正式核验。新盘前快照还需按
   [原观察条件](https://github.com/wanlinruo/quant-trade/issues/881#issuecomment-7846882333)复核 .NQ 成员与指纹。

以下按日期保留历史记录。接手先查看对应 Issue 最新进度，生产操作前重新核实现场和授权。

## 12-10（周四）：#804 谱系实盘核验通过、#817 审计闭环待发 PR 与系统盘容量观察（以本节为准）

- **代码与分支**：`main` 对齐于 `5860ad25`（已合入 `#812` / `#813` / `#815` / `#821`）；`test` 含 `#817` 盘中因果信号状态机、1 分钟回测与看板回放对账及独立只读审计全部 Blocker/High 收敛修复（Codex CLI 最终复核 **0 Blocker / 0 High**；历史 `outcomes.py` 退出引擎局限已按规范单开 `#824` 跟踪）。生产 checkout `/home/ubuntu/qsys` 为 `e4a7342`（clean）。
- **#804 阶段二生产验收通过**：`live-core`（`81a5db23`，12-09 20:54 发布）在 12-10 首个自然交易日 7/7 事件全部完成（0 持仓、0 下单，总资产 `99,964.56`），`live_event_lineage` 完整落盘 7/7 条；生产只读执行 `scripts/live_execution_attribution.py --backtest-mode reference` 验证 **`lineage_verified=true`**（`unverified_reasons=[]`，`calibration_ready=false`，冻结参数不变，checkout 与 `uv.lock` 零污染），状态已切为 `status:monitoring` 进入长期样本积累。
- **#814 / #816 / #780 赛马场**：`#814`（PR `#815`）已注册 80 维 Challenger，`#816`（PR `#821`）09:25 竞价 7 维 PIT 特征已合入关闭；今晚 12-10 19:35 起自动并行赛马对比（1 Champion + 3 Challengers）。`#780`、`#814` 均已降噪为 `P2 / monitoring`。
- **数据与服务（12-10 17:17 只读实测）**：18/18 活跃服务/探针 `healthy`，常驻进程 `NRestarts=0`；12-10 `premarket-limits`、`daily-archive`（1,344,780 行，0 阻断 0 差异）、`tushare-sync`（刚完成）全部 `success`，`board.sqlite3` 稳定在 **2.03 GiB**；`live_degradation_events` 自 12-04 至今 0 新增。12-09 20:30 `daily-digest` 自然发送成功（`#747` 持续 `P2 / monitoring`）。
- **边际风险与噪音**：
  - 系统盘 `/` 剩 **21 GiB**（83%），今日 17:05 曾短暂触碰 `19.9 GiB` 触发 WARNING（`/opt/qsys/components` 共 34G，各组件均 ≤2 release；`/opt` 总计 55G，另有约 21G 非组件目录待 `#126` 观察）；`/data/qsys` 剩 **12 GiB**（88%）。
  - 今早 `08:58` `market-gateway` 盘前核对阻塞 2 分 38 秒报 `observer.process.down`（`#823`），`09:01` 恢复但因 `ProcessAlertTracker` 经由 `degraded` 恢复漏发 `resolved`（`#822`），告警面板残留假 `firing`。
- **下一步**：待 `#817` 在 `test` 的 CI 与 `Deploy test` 绿后发起 `test -> main` 发布 PR 提请审批；同步推进 `#822`（告警恢复漏发修复）与 `#823`。

## 12-09（周三）：#747 Linux 侧双组件发布、#804 阶段一合入与赛马场静默积累（历史，现状见上节）

- **代码与分支**：`main` 与 `test` 对齐于 `4ce550c3`（PR `#808` 已合入，0 个开放 PR）；生产 checkout `/home/ubuntu/qsys` 为 `e4a7342`（clean）。
- **#747 双组件生产发布（维护者 12-09 授权）**：PR `#808` 修复线上 `live.core.degraded` 告警缺 `subject` 参数的 Bug，并将 `live_degradation_events` 只读接入 `daily-digest`；基于 6 日实测 `transport_lag_s=31~36ms` 暂缓 Windows 通道改造。按独立组件流程在非交易时段完成发布：
  - `daily-digest`（`issue747-daily-digest-20261209-r1`）：dry-run `48114891255`、正式 `48115061335`、Deployment `8385582144` 三方一致；待 **12-09 20:30** 自然日报验收首份 `live_stability` 区块。
  - `live-core`（`issue747-live-core-20261209-r1`）：dry-run `48115680932`、正式 `48115890058`、Deployment `8385689563` 三方一致；发布后受管只读复核 `Review production live`（run `48116540895`，`issue747-post-release-review-20261209-r1`）确认三道急停闸 clear、执行端 `live/orders_enabled`、对账 `consistent`、未终结委托与异常派发均为 0。
- **#804 阶段一（PR #807，`4804703b`）**：已合入 `main`，新增只读执行归因脚本 `scripts/live_execution_attribution.py` 并产出首份实盘执行基线（16 笔有效委托、决策滑点 `+14.49 bps`、5 元最低佣金占总费 84%，`calibration_ready=false`，冻结参数不变）；阶段二（策略谱系持久化 + 同区间回测信号对齐）为当前唯一活跃 P1 主线。
- **#780 赛马场与分支裁决**：旧 `qsys-limit-up-shadow` 已彻底退役（`#785`）；新 `qsys-limit-up-arena.service` 于 12-07 19:35 首次自然触发自动回填与前瞻评分闭环通过；`#795`（首板）、`#801`（龙虎榜 8 维消融不通过，不上线 Phase B3）、`#803`（三支柱与防御 ETF 叠加 No-Go）均已归档。12-03~12-08 连续 4 日 `NO_TRADE` 经核查系正常数据与现役 Champion 冻结门控（`utility >= +0.20%` 且 `q10 >= -6.0%`）拦截所致，保持静默积累 60 日前瞻样本。
- **容量与服务（12-09 01:26 只读实测）**：`/` 剩 **22 GiB**（81%，12-04 受管清理释放 16.26 GiB），`/data/qsys` 剩 **12 GiB**（88%，`#757` 14 天保留策略生效后增速平稳）；9 个核心服务/timer 全部 `active`。
- **Issue 降噪**：已关闭 `#767`，将 `#780` 调为 `monitoring`，`#747`/`#126`/`#304`/`#123` 降为 `P2`；接下来优先推进 **`#804` 阶段二** 与 **`#806`**（Structural V1.2 外层动态回撤控仓离线研究）。

## 12-01（周二）：#767/#768 三层ETF策略上线 main，回测与模拟盘暂缓（以本节为准）

- **授权与发布**：维护者授权合并 PR #769，并授权 4 次生产发布（main `f4b6fc1`）：Linux 控制面
  `46616935493`、web `46617243737`、paper `46617856608`、backtest-worker `46617868222`，均为 success。现役
  live-core 和 `strategies/structural_v1_2.py` 没有改动。
- **19:40 只读复核**：生产 checkout `f4b6fc1` clean。策略库新增 `Structural V1.2 三层ETF叠加`（id `3150a175…`，
  draft，还没有回测）。研究产物在 `/data/qsys/research/etf-beta-study/`（parquet 截至 20261130，
  sha256 `8a04c012…`）。`/` 剩 24 GiB，`/data/qsys` 剩 13 GiB。
- **#770**：`etf-overlay-study` 依赖 `scripts` 包和 Runner 沙箱外的路径，在 Runner 中不可运行。生产没有
  `/data/qsys/research-jobs` 和 Runner release，Runner 是 inactive/disabled。Web 参数是 `--research-jobs`
  （不是 `--research-jobs-dir`）；**不要手工往 `jobs/` 写产物**。
- **#771**：仓库没有 ETF 分钟线，路线 A 在回测和 Paper 中不会触发；复权口径混用，基线没有新鲜度校验。
  ETF 数据的真值源要等维护者裁决。**#771 修复前不发起回测，也不开模拟盘账户。**

## 11-28（周六）：#746 上线并启用分级熔断，#757 保留策略、`/opt` 清理（以本节为准）

全部由维护者 11-28 授权、Claude Code 代行；每一步的证据在对应 Issue 评论里。

- **`/opt` 旧制品清理（#126）**：按确认清单 `409506cd…` 删除 10 个（live-core 4、web 6），系统盘实际释放
  8.13 GiB，`identity unchanged`。记录在 `/data/qsys/var-deployments/issue126-prune-20261128-r1/`。数据盘
  暂不扩容（维护者裁决，先观察）。
- **#757**：打板看板 `series` 只保留 14 个自然日。limit-up-board 与 web 组件已发布 `147c3e2`。首次清理在
  11-30 15:10 收盘压缩之后，会删除 11-16 的分时。库文件不会立刻变小，会稳定在约两周的体量。
- **live-core（#746 A 部分）**：PR #758、#759，发布前遇到两道门禁，都已按规则修复，没有绕过：
  1. `prepare_live_core_release.py --check-only` 把私有配置缺少的默认关闭新字段判为不一致（#603 类缺陷）；
     私有策略停在 `b858804` 版（缺 #740 的诊断 trace）。修复后：未显式配置的默认关闭项不纳入预期；私有策略
     只接受已提交的历史版本，并在停机绑定时同步、备份。实盘实际加载的是承袭 Paper 的策略快照，不是这份私有文件。
  2. Linux 控制面发布报“当前 SHA 不是已记录的成功回退目标”：11-27 的 bootstrap 把 checkout 切到 `22f66e1`，
     没有留下 Linux record。#757 的组件 record 写入 `after.linux=22f66e1` 后，满足门禁原有条件，用新 run-id
     r3 发布成功。**以后用 bootstrap 改动 checkout 时要注意：它不会产生回退记录。**
- **分级熔断已启用（#746 B 部分）**：隔离演练回执在
  `/data/qsys/var-deployments/issue746-graded-fuse-drill-20261128-r3/`（r1、r2 两次失败记录保留）。PR #760 在
  白名单的 live-core ExecStart 中加上 `--graded-fuse`。随后从精确 main `3c4fa9d` 做控制面 bootstrap：
  文件放在 `issue746-control-plane-bootstrap-20261128-r2/`，备份在
  `bootstrap-backups/production-entrypoint-20261128T115226Z`。live-core 发布后，PID `880471` 的命令行
  带有该参数。**回退**：从白名单中去掉该参数，按同样流程 bootstrap 并发布组件即可。
- **#745 / #747 增量**（随本节同一次发布）：stale 证据加入行情时间链；新增降级告警 `live.core.degraded`
  （持续 10s 才发，恢复时 resolved）和隔离告警 `live.quote.buy_isolated`；每段故障流写入
  `live_degradation_events`。新增只读日报 `scripts/live_stability_report.py` 和受管演练
  `scripts/drill_live_graded_fuse.py`。未完成项及原因见 `docs/plans/live-channel-resilience.md`。
- **11-30（周一）重点**：在 #745 观察清单之外再核对：降级告警是否只在持续 10s 以上时出现；
  `live_stability_report.py` 的输出与日志是否一致；15:10 之后看板清理（#757）是否执行。

## 11-26～11-28：三次实盘停机均已恢复，`review live` 受管入口已上线（main `22f66e1`，以本节为准）

- **当前状态（11-28 01:15 只读核对）**：`qsys-live-core` active，PID `493847`，NRestarts=0。11-28 00:50
  受管只读复核 `issue745-review-20261128-r3`：三道闸 clear、执行端 live/orders_enabled，资金持仓一致，
  未终结委托与券商活动委托均为 0，`unknown/dispatching/transport_received` 为 0。生产 checkout `22f66e1` clean。
- **三次停机**（都是 live-core 连续 3 次 loop failure 触发全局 KILL，进入 reduce_only）：
  1. 11-26 16:00（#741）：15:30 收盘后仍每秒请求 QMT 行情，QMT 停止响应后超时。已修复为 15:30 后不再请求，
     live-core `e06e866`，当晚恢复。
  2. 11-27 11:25（#744）：行情快照短时过期，连续 3 次 `STALE_QUOTE`，QMT 并未离线。经核对后 12:00:02 恢复。
     根本改进是把“任意 3 次失败即全局 KILL”改成分级状态机，由 #746 承接。
  3. 11-27 15:30（#749）：收盘日报调用不存在的 `AlertBus.info`。已修复为 `emit` 并隔离日报失败，
     release `live-core-20261127-urgent-05`；维护者确认后 21:57 恢复。
- **#745 恢复门禁**：`resume live` 必须带 ready 的 `--review-record`（不超过 5 分钟）。回执含 `run_id`、
  `input_fingerprint` 和派发三态。生产 dispatcher 新增 `review-live` 能力，通过 `Review production live`
  workflow 只读执行；控制面 bootstrap 备份在
  `bootstrap-backups/production-entrypoint-20261127T164956Z`。生产只读 `uv` 命令一律
  `uv run --locked --no-sync`（AGENTS §2.1）。
- **Actions 制品配额**：账号 Actions storage 在 11-27 用满（0.5 GB），12-01 重置。仓库只保留每个组件最近两份
  制品。12-01 前如果 package 上传失败，不要用旧制品或离线制品替代（#751 结论：不绕过生产门禁）。
- **test 分支被误删已恢复**：11-27 16:49 合并发布 PR 时 `test` 被删，`Align test after main` 失败。11-28 先按精确
  旧 SHA `033972d` 恢复，再重跑对齐，run `46036827294` 成功，`test` 与 `main` 均为 `22f66e1`。
  以后合并发布 PR 时**不要勾选删除分支**。
- **容量（#126 / #757）**：`/data` 空闲 12.86 GiB，距 10 GiB 失败线约 2.9 GiB。主要增量是打板看板
  `board.sqlite3`：没有保留策略，11-27 单日约 0.6 GiB。保留策略等维护者裁决（#757）。旧制品清理计划
  `plan_sha256=409506cd…` 可释放 8.09 GiB，但全部在 `/opt` 系统盘，等确认后才 apply。盘点记录在
  `/data/qsys/var-deployments/issue126-capacity-20261128-r1/`。
- **11-30（周一）待核**：按 #745 观察清单逐项取证（09:25 派发链路、tick_failed、15:30 session_end 与日报、
  15:30 后无行情请求），通过后由维护者确认结案。#746 分级熔断在 test 推进，生产发布等维护者指示。

## 11-23 晚：数据补跑与 #697 第三步上生产（main `8503035`，以本节为准）

- **数据**：19:00 tushare-sync 在 QMT 送配写入 Windows 时 SSH 被丢（Windows sshd 被公网扫描占满，#723），
  未重算涨停标志，catalog-verify / service-checks 失败。21:03 补跑成功并按序补跑下游；剩 920289.BJ 分钟 vs 日线
  1 条阻断（#724，保留红项）。影子榜单为不可变快照未重写，688787 不在前 20。记录
  `/data/qsys/var-deployments/issue723-rerun-20261123-r1/`。
- **发布**（维护者授权“全部发布”）：控制面 v42（`attest` 三方回执）、health-observer、ops-snapshot、Web 均为
  `8503035`，四方回执 success；root 定时任务 `qsys-security-snapshot` 已启用（每小时 :07，只出结论与计数）；
  Windows 执行网关 `c087a1d`→`8503035`（心跳带主机观测），回退副本 `code.bak-c087a1d-20261123-215329`，
  派发库无 unknown。live-core、Paper 全程未重启。记录 `/data/qsys/var-deployments/issue697-pages-release-20261123-r1/`。
- **11-24 待核**：17:00 tushare-sync 仍可能被 #723 打断（未处理前注意补跑）；09:25 买入不被拦（#718）；
  涨跌幅分布与指数分时首个交易日数据（#675）；隧道 tick_failed（#666，11-23 为 2 次、最多连续 2 次）。

## 11-23 收盘后：#718 执行网关、#697 第二步、#675 已发布生产（main `5cf8870`，以本节为准）

- **范围**（维护者 11-23 授权收盘后执行，Claude Code 代行）：Windows 执行网关 `976791f`→`c087a1d`（#718）；可信控制面重装；
  ops-snapshot、health-observer、Web → `5cf8870`；Redis 只读代理给 UID 987 追加 `state:market_overview`；Windows 行情网关
  `paper_app` `3bb6a46`→`5cf8870`。live-core、Paper、backtest-worker 全程 PID/NRestarts 不变，三道闸 clear。
- **证据**：Deployment ops-snapshot `7993076551`、health-observer `7993166511`、Web `7993246491`、Windows `7993377550`
  均 success。执行记录 `/data/qsys/var-deployments/issue697-675-release-20261123-r1/`；执行网关日志与回退副本
  `f5-edc5d4fc\c718-gateway-swap-20261123-153419.log`、`code.bak-976791f-20261123-153419`。
- **控制面修复**（PR #721）：#662 删除旧 Web 包时丢了 `src/qsys/web/**` 的分类，Windows 发布被判 unknown；已恢复。
  退役 `live_app` 的版本记录停在 `43f3f81`，会把 `windows-control` 带进计划，Windows 发布需同时列出该组件（实际只切换 `paper_app`）。
- **派发库**：执行网关切换后 unknown/dispatching 为 0。活动委托 1 笔为维护者手工申购新债。
- **11-24 待核**：09:25 买入不被拦（#718）；分时采样与涨跌幅分布合计（#675）；账户分时与隧道超时（#666，15:10 汇总在
  `issue666-tunnel-private-20261123-r1/intraday-summary-2026-11-23.txt`）。

## 11-23 06:35：Redis 隧道改走内网（#666 根因修复，以本节为准）

- **根因**：`qsys-redis-tunnel` 原来连 Windows 公网地址，带宽约 12 Mbps，读一次 1.8 MB 行情快照要 1.2–1.5 秒，
  同隧道的小命令因此排队超时。两机同在内网（Linux `10.0.0.16`，Windows `10.0.4.9`），内网读同一键只要 0.03–0.05 秒。
- **已执行**（维护者确认）：unit 目标改为 `Administrator@10.0.4.9`，known_hosts 增加同一把已核对的主机密钥；
  中断 0.51 秒，live-core、Paper 没有重启，0 报错，三道闸 clear。执行记录与原 unit 备份在
  `/data/qsys/var-deployments/issue666-tunnel-private-20261123-r1/`。回退方法：恢复 `.orig` 后重启隧道。
- **待验证**：11-23 盘中超时数；15:10 节点自动写 `intraday-summary-2026-11-23.txt`。其他 Linux→Windows 的 SSH 通道
  （daily-archive、观察器 key 带 `from=`）仍走公网，另行处理。

## 11-23：#709 B 组与 ops-snapshot 已发布生产（#714 / #697）——main `788bdc6`（以本节为准）

- **发布范围**（维护者 11-23 批量授权，Claude Code 代行）：health-observer `ddfdb33`→`788bdc6`；
  ops-snapshot 首装（新账号 `qsys-ops-snapshot`，timer 每分钟运行）；Web `b529839`→`788bdc6`；
  Redis 只读代理策略给观察器 UID 987 追加 `state:account`；可信控制面和白名单从 `788bdc6`
  重新安装。live-core、Paper、backtest-worker 不在发布范围，PID、启动时刻和 NRestarts 在发布前后相同，
  急停为 clear。
- **证据**：Deployment health-observer `7981824621`、ops-snapshot `7981885796`、Web `7981976942`
  均为 success，节点 record 都绑定 `788bdc6`。节点执行记录与备份在
  `/data/qsys/var-deployments/issue709-ops-snapshot-20261123-r1/`（含 `backup-redis-reader/policy.json.orig`）；
  控制面备份在 `bootstrap-backups/production-entrypoint-20261122T164309Z`。#714 改了 `ci.yml`，
  自动对齐按预判失败关闭，之后按 §2.1 用 exact lease 人工对齐 test，新控制器下的证据为 Deployment `7981793321`。
- **未完成 / 待验证**：账户分时要到交易日 09:15 后才有第一批样本；急停事件只有启动基线，还没有观测到真实的
  落闸或解除；运维快照的 main_sha、回滚目标、安全核验、Windows 指标仍为缺失（#697 第二步）。
  Hero“数据盘已用”偏离原型的“仓库体量”（#709）。
- **今日页热修复**：观察器开始写 `link_samples` 后，今日页因把 ISO 字符串当 datetime 使用而返回 500。PR #716
  修复后，Web 于 01:28 发布 `976791f`（Deployment `7982320275`），全部 32 个页面和接口复验正常。
- **发布后实盘巡检（01:30，只读）**：三道闸 clear，姿态 trading，心跳新鲜，网关 orders_enabled，11-20 对账一致。
  执行器链路当时为 unknown；**06:25 已发布 Windows 执行网关 `976791f`（B3）**：只重启网关进程约 30 秒，
  回退副本 `code.bak-ddfdb33-20261123-062520`，执行器链路已 fresh（详见 #709 评论）；#666 隧道单次超时依旧
  （11-20 tick_failed 16 次，都在下一 tick 恢复）。**11-23 是新观察器的首个交易日**，09:15 后要核对账户分时
  是否落库，并核对当天 tick_failed 是否异常增加。
- **新问题**：观察器升级后，#679 的巡检首次上线，把 11 个历史临时 unit 的 failed 终态报为 CRITICAL，
  由 #715 承接，没有 reset-failed。

## 11-21：页面原型一致性增量已发布生产（#662 / #694）——Web `699791b`（以本节为准）

- **生产 Web 已升级**：维护者明确授权 Web-only 发布后，生产 `qsys-monitor` 已从
  `998dc8b` 升级至 main `699791b`（PR #694）；生产仓库 checkout 没有整体切换，live-core、
  Paper、backtest-worker、Redis、Windows/QMT、急停和账户配置均不在发布范围。
- **发布证据**：dry-run `44877391351`、正式发布 `44877835168`、GitHub Deployment
  `7959950145` 均成功；release `issue662-web-fidelity-20261121-r1`，节点 record 为
  `github/issue662-web-fidelity-20261121-r1-web`，制品 SHA-256
  `4d478f1a2ec98d1b29c8fde13906482f4351ca549a2dc1c219301bfb21d7b9c7`。上一成功 Web
  `998dc8b` 是本次代码回滚目标。
- **生产验收**：19/19 页面及各自主 API 为 HTTP 200；真实 Chrome 已验证搜索、历史回看、
  数据质量抽屉、Live 链路拓扑、委托生命周期泳道和运行计划/实绩图。遍历期间没有
  POST/PUT/PATCH/DELETE。`qsys-monitor`、live-core、Paper、backtest-worker 均 active/running、
  NRestarts=0；三条非 Web 进程在本次发布前后 PID 与 `ExecMainStartTimestampMonotonic` 相同，
  停机闸保持 clear、实盘姿态保持 trading。该证据证明发布期间未观察到进程或姿态变化，
  **不等同于交易日自然事件、委托、回报和对账链路复验**。
- **结案边界**：#662 已关闭，范围限于页面原型一致性第一批、Web-only 发布和生产只读验收。
  未完成项独立承接：#693 服务页慢查询；#695 favicon；#696 委托泳道标签防碰撞；#675 市场
  分时/分布；#676 AI 校准/漂移；#697 生产只读运维快照（nodes/releases、QMT/节点/链路摘要）。
  `nodes/releases` 当前仍可能显示 disabled，不得以页面/API 200 表述为该数据能力已完成。
- **交接注意**：Web 自正式切换后的短时观察未见 warning；这不是长期稳定性或交易日验证。
  后续 Web 发布继续走标准组件入口并另行取得生产授权，不因 #662 关闭夹带上述独立 Issue。

## 11-20：页面改版与测试数据快照（#662 / #683）——历史，现状见上节

- **生产状态未变**：03–05、03b 和 19 个新页面都**没有发布到任何生产组件**；生产现状仍以
  下方 11-17 一节及 #137 / #670 / #677 / #666 最新评论为准。生产发布仍逐组件另行请示。
- **当前分支**：main `e0c55a4`；测试运行时代码已部署到 `deab276`（tree `e42b303`），test 后续只追加
  本节交接文档。PR #684 是唯一 `test -> main` 发布 PR，包含页面改版与 #683 第一阶段测试数据快照；
  等待维护者逐文件自审，尚未合并。
- **页面改版**：19/19 页面及新契约、查询层、前端均完成；唯一入口已切到 `qsys.webapp`，旧页面
  GET/HEAD 只做固定 308，旧写接口不重定向，整个 `qsys.web` 已删除。领域模块已分别迁到
  `qsys.backtest`、`qsys.research`、`qsys.ops`，真实消费者和组件路径已同步。
- **测试部署证据**：CI `44708796944` 全绿；测试部署 `44709070265`、Deployment `7937846326`、
  节点 record `github-44709070265-1` 成功，`qsys-web-test` 已到 `deab276`。PR CI `44709621469`
  全绿。此前真实 Chrome 已逐页加载 6 组 19 页，全部 HTTP 200、已渲染且无 4xx/5xx。
- **测试数据面现状**：部署成功不等于业务数据验收。warehouse 仍是主要截至 2026-09-18 的旧隔离快照；
  paper 0 账户，ServiceRun/health/board/alerts 空或未接线，nodes/releases 无生产者；live/委托/对账按
  隔离设计保持 disabled。不能据此批准生产页面切换。
- **#683 第一阶段已实现但未执行刷新**：生产 warehouse、近 35 天 ServiceRun、health SQLite backup、
  board 长期库/status、alerts 可生成测试专用不可变快照；manifest 绑定逐文件 hash，失败恢复旧指针。
  明确排除 live/orders/fills/reconciliation/paper/board raw。手工 workflow 默认 dry-run，正式运行须
  `REFRESH_TEST_WEB_DATA`。本轮测试部署没有读取或修改生产数据。
- **当前门槛**：维护者自审并确认合并 PR #684 → 核对 Align / Direct push audit → 从精确 main 安装
  新固定测试入口并确认 `web-data-refresh-v1` → 收盘后先 dry-run、再正式刷新 → 重做 19 页数据矩阵。
  paper 与 nodes/releases 仍需后续阶段；#675/#676 独立承接。生产 Web 发布继续逐组件另行请示。
- **生产发布顺序（每步另行请示）**：先 daily-digest → health-observer / service-checks / reboot-drill / paper
  → live-core 收盘后（按 #670 先解闸后发布）；03b 的 Windows 执行网关只能收盘后发布。发布 Web 前须用真实
  账号实测：Web 对各告警目录只读、对 `var/web` 可写（AGENTS.md §2.2）。
- **待维护者决定**：`resume live` 是否以 `review` 结论为硬门槛（当前未改）；03–05 发布后用
  `scripts/known_warnings_baseline.py` 在节点只读生成 #594 已知警告候选。
- 计划文档：最终集成见 `2026-11-19-web-redesign-10-final-integration.md`，测试制品闭环见
  `2026-11-20-web-redesign-02-test-artifact.md`；逐份完成记录见 #662 评论。

## 11-17：竞价熔断（#670）——两处修复已发布，急停已解除（以本节为准）

- **现状（18:18）**：live-core current `d540c86`（release `issue670-live-core-20261117-r3`，
  workflow 44063133176 / Deployment 7850298699 / 节点 record 三方一致，e6966ba→d540c86），
  PID 3583595、NRestarts 0，盘前检查 16/0。三道闸全部解除（`kill.py status` 运行中、
  `control:kill` 为空、网关 `local_kill_engaged=False`）。账户现金 100,011.98，无持仓，0 活动委托。
- **原因**：09:25 竞价首个买入意图组装约束时，`_constraint_context` 仍按 09-16 的旧写法传
  已在 09-17（355a1b5）删除的 `prev_close`，连续 3 次 tick 异常熔断落闸。模拟盘不走这条路径。
  修复（PR #671，main `9511d43`）改为取当日直取 `stk_limit` 涨跌停价，拿不到为 None（拒买放卖）。
- **发布时的死锁**（PR #672，main `d540c86`）：网关在 LIVE 模式下核心心跳超 10 秒即撤单并落本地闸，
  而 live-core 的 ExecStartPre 要求本地闸已解除——live-core 一旦停下就无法再启动。修复：网关收到
  resume 后给停止的核心 30 秒启动宽限，超时照旧落闸。网关 bundle 37 文件按 LF 规范化 blob 哈希逐一
  核对后替换（17:47，只重启网关进程，未动 QMT/Windows），旧代码留存 `code.bak-9cfee31-20261117-174700`。
- **执行顺序失误（如实记录）**：首次发布 r1 在急停仍落闸时执行，preflight 拒绝、live-core 停在
  failed，组件发布又拒绝非 active 目标，才进入上述死锁。**正确顺序**：旧版 live-core 仍运行时先
  解除急停（复核后），再走组件发布。失败记录 `github/issue670-live-core-20261117-r1-live-core`、
  节点 `issue670-kill-release-20261117-*`、`issue670-start-20261117-*` 均保留，未 reset-failed。
- **待验证**：修复后的实盘下单路径尚未在生产跑过。11-18 首个下单事件后核对：意图进入 orders 流、
  网关发出、券商回报、账本对账一致。#670 为 status:monitoring。
- **隧道**（#666）：11-17 盘中 `tick_failed` 12 次，均为单次 socket 超时、无连续，未熔断；采集器
  取数 1.2 s 未退避。节流有效；压缩/限流跟进项待维护者决定。
- **看板对账（#669，19:48 已发布）**：`first_time` 9 点为 5 位无前导零，旧解析按 6 位切片报错。
  PR #673（main `b6ac913`）发布到 limit-up-board（r3，三方一致；r1 dry-run 因 main CI 未完成被拒，
  记录保留），11-17 对账 19:48:12 成功、34 条差异由 #674 跟进；11-16 未补（采集器只对当日）。
- **Windows 清理（19:22，维护者逐项确认）**：已删 `exec-666`、12 个已禁用 `qsys-issue666-c666-*`
  计划任务、今晚上传件与回退副本 `code.bak-9cfee31-*`；删前 SHA-256 清单在
  `f5-edc5d4fc\c670-cleanup-20261117.log`，`c666-*` 安装回执保留。
- **待维护者定**：#666 隧道压缩/限流；#137 观察期 11-16/11-17 是否计入；11-16 看板是否补对账。

## 11-16：盘中 Redis 隧道拥塞、实盘熔断；修复已发布，急停已解除（历史，现状见上节，#666）

- **现状（17:22）**：实盘三道闸（Linux 本地 KILL、Redis `control:kill`、Windows 网关 `AGENT_KILL`）
  已于 17:21:53 按维护者授权解除并通过复核：盘前检查 16/16（含本地闸解除要求）、`kill.py status`
  为运行中、live-core PID 2128485 / NRestarts 0 未变。下一个策略事件是 11-17 09:15。
- **当日实盘**：7/7 事件 completed，0 委托，净值 100,011.98，无持仓。13:17、13:20 两次连续故障熔断。
- **原因**：limit-up-board 首个盘中运行日每 5 秒经只读代理拉 1.8 MB 全市场快照（网关 15 秒才
  发布一次），占满 Linux↔Windows 的单条 SSH 隧道。实测一次读取期间同隧道 PING 由 2 ms 升到
  1.1 秒。当日 live-core `tick_failed` 191 次、健康观察器心跳读取失败 773 次，运维告警 11 条。
- **已发布**（PR #667，main `7f0652b`，release `issue666-limit-up-board-20261116-r1`，三方一致）：
  采集器按 15 秒发布间隔取数，失败或单次超过 3 秒退避 30→60→120 秒。
  **效果只能盘中验证**：11-17 开盘后看 `status.json` 的 `fetch_seconds` / `fetch_backoff_s`、
  live-core `tick_failed` 与健康观察器失败计数；再次超时会再次熔断落闸。维护者已授权必要时
  暂停采集器（`qsys-limit-up-board`），目前未暂停。
- **解除过程如实记录**：r1（17:21:14）解除成功后，复核脚本自身缺陷（`systemctl show --value`
  的字段顺序与预期不同）误判 live-core 状态，按设计于 17:21:19 重新落闸，解除约 5 秒；收盘后无
  事件、无委托。修正后 r2（17:21:53）通过。记录在节点
  `/data/qsys/var-deployments/issue666-kill-release-20261116-r1`、`-r2`。
- **人工委托与 cancel_all**：券商快照 `active_order_count = 1` 是维护者当日手工申购的新债。
  执行器 `cancel_all` 会对账户内**全部**非终态委托发撤单，不区分是否本系统委托；当日熔断两次、
  15:30 收盘和 r1 回落各触发一次，该笔仍为活动状态，撤单结果未单独核对。维护者当晚裁决只撤本系统
  委托：PR #668（main `27d1a1a`）已于 19:26–19:30 安装到 QMT 第 5 行执行器（#666 评论有回执）。
- **未查清**：16:04:01 Windows 行情网关进程重启的原因；`live-core-failure-fuse.md` 仍写
  “熔断后不再 tick”，与现行代码（进程存活继续 tick）不符，待更新。
- **后续项**（#666）：隧道压缩（快照可压 6.7 倍）、只读代理对大键的并发与总耗时限制、
  健康观察器把“只读入口超时”与“Redis 不可达”分开告警。#137 观察期 11-16 是否计入待维护者定。

## 11-14：生产状态与 Issue 盘点（历史，现状见上节）

- **实盘已上线**（#137 / #601）：11-11 17:01 起运行。链路为 Linux live-core（e1d0fc1）→ Redis →
  Windows 生产网关 → QMT 第 5 行真实下单执行器（DRY_RUN=False，市价单禁用）。限额：启用 1 万，
  单笔 ≤1 万，单票 ≤5%，总敞口 ≤10%，日亏损 ≤2%。11-12、11-13 两个完整交易日 7/7 个事件都完成，
  0 笔委托，eod 对账一致，权益 100,011.98，无持仓。观察期至少 5 个交易日，还差 11-16~11-18。
  live-core unit 刻意保持 disabled；dispatch_tracking 暂缓；盘中不重启 Windows 和隧道。
- **模拟**：账户 3c33f0fa 持续运行。**数据**：每日同步、派生和质检正常。上游自相矛盾的规则
  只记 warning（#653，catalog-verify 10dce77）。
- **组件**：11-12 全部 Linux 组件升级到 e1d0fc1（#644）；windows-agent 已退役（#655）；
  打板看板 limit-up-board 11-13 首次安装（#648），11-16 才有首份盘中数据。
- **容量**：11-15 系统盘约 32 GiB、数据盘约 16 GiB；旧 release 清理走受管入口
  `scripts/prune_component_releases.py`，#126 已关闭，数据盘暂不扩容，日常由容量告警监控。
- **SSH（#122，11-15）**：Linux 新增 `/etc/ssh/sshd_config.d/40-qsys-hardening.conf`
  （PermitRootLogin no / MaxAuthTries 3 / X11Forwarding no，密码与公钥登录不变）；Windows
  observer key 加 `from=` 限制。Windows sshd 常因扫描报 `Exceeded MaxStartups`，处理方式待维护者定。
- **QMT**：维护者 11-11 关闭了“每日自动重新初始化”，保留开机自启和自动初始化。
- **11-14 Issue 盘点**：开放 Issue 从 39 降到 19，每个关闭的 Issue 都写有理由和重开条件。
  维护者裁决：退市当日停复牌以收盘后为准（#551，已写入 AGENTS.md §3.1）；#123、#304 继续冻结；
  #230 11-15 关闭（向前样本为 0、开发期信号弱，冻结成果与哈希保留在 Issue 结案评论，可重开）；
  #535、#600 已于 11-14 处理关闭。
- **11-14 下午已发布**（PR #661，main `e6966ba`）：#551 退市当日停复牌按收盘后为准
  （premarket-limits / daily-archive / tushare-sync），#142 live_recon 只在交易日写入（live-core，
  16:48 重启，盘前 16/0）。两轮旧 release 清理（#126）共释放系统盘约 13.8 GiB，现约 28 GiB；
  组件只保留 current + rollback target。页面改版问题清单见 #662。
- **下一步（11-16）**：按 #648 / #657 / #137 / #551 / #142 评论中的清单逐项核对
  （10:00 后与 20:30 后两轮），通过即关闭；之后进入页面改版设计（#662）。

## 11-09 下午：Linux 信号接入大 QMT 执行器——代码合入、F0 部分、F2 通过

- 维护者决定：原系统设计不变，信号由原系统下发；大 QMT 只保留执行器。设计、计划与运行手册见
  `docs/superpowers/specs/2026-11-09-qmt-linux-signal-integration-design.md`、
  `docs/superpowers/plans/2026-11-09-qmt-linux-signal-integration.md`、
  `docs/reference/qmt-signal-executor.md`。PR #626/#627/#628/#629 已合入，新能力全部默认关闭
  （Linux `[safety] dispatch_tracking` 缺省 false；执行器仓库版 `ENABLED=False`、`DRY_RUN=True`）；
  未发布 `windows-agent` 生产组件，未启动 Live Core。
- F0（授权）：22 字节委托号原样回传；最新价 `prType=5` 在柜台为限价单（`m_nOrderPriceType=50`）；
  卖出 `m_nOffsetFlag=49`；废单原因经回调返回且不含账户号。最新价卖出成交待 11-10 10:00–11:00
  （11-09 买入的 510300×100 当日 T+1 不可卖，柜台拒单；为安排失误）。
- `C:\self\qsys-qmt-2.1.33.0\python`（QMT 策略源码明文目录）已收紧为 SYSTEM+Administrators，
  收据在 `C:\qsys\acl-receipts\issue601-qmt-python-*`；QMT 为内置 Administrator 非拆分提升令牌。
- F2（验证命名空间、DRY_RUN、零委托）通过：新 QMT 策略 `QSYS601_SIGNAL_EXECUTOR`（第 5 行模拟实例，
  已勾选自动运行，当前停止）；接受/拒绝/网关重启转 unknown 不重发/unknown 阻止开仓/执行器重启。
  证据在 Windows `f2-1f9b8471` 审计根与 #601。
- 待办：F4（11-10 下午，含一次整机重启，已授权）——“确认未下单”自动释放与 QMT 客户端重建后自启；
  F5 需维护者按日期/资金/改动清单另行授权（改承袭 `3c33f0fa…`、开 dispatch_tracking、发布
  windows-agent、安装 `--live-orders` 执行器）。`C:\qsys` 整体收紧仍待授权。

## 11-09：#601授权单笔真实委托窗口通过

- 维护者授权窗口10:00–11:00、唯一股票账户、510300.SH买100份。run `c192db15`（main `126404f`）：
  挂单A 4.029→已报→撤单→54已撤；B 4.157→56已成，1笔415.70元。order_error 0、unknown 0、无重发。
- 仅新建的`QSYS601_ORDER_EXECUTOR`实例在窗口内切实盘，收尾已停止、切回模拟并恢复默认关闭源码。
  QMT 08:53自行重建后验证实例（模拟）自动恢复运行，按授权未动。
- 持仓新增510300 100份，卖出须另行授权；Linux意图流接入、unknown真实对账、#137激活仍未授权。
  证据见[11-09摘要](docs/reference/qmt-authorized-order-20261109-live.json)。

## 11-08：#601 Windows整机重启后端到端合成闭环通过（r10）

- 按维护者三项授权（修复PR合并、不重启彩排、彩排通过后单次整机重启）推进。复盘见#601：
  r1~r6每次只暴露下一层故障，根因是重启前只核静态产物；规则已写入AGENTS.md §2.1。
- PR #621（main `8a8d439`）：协调器纳入仓库并先于driver写6144标记，消除driver冷启动与模型
  自动运行的竞态；门文件原子发布。`stage-reboot --run-id --validation-mode reboot|rehearsal`
  一次性生成`coordinate.ps1`与`fixture.json`。
- 不重启彩排r1在发送门前暴露文件发布竞态（发送0），修复后彩排r2返回`validated_synthetic`。
- r10单次整机重启：boot 17:23:08；协调器登录即启并先写标记；QMT自动恢复PID3812；driver冷启动
  36秒就绪；验证模型**自动**运行后47秒发布scheduled marker；发送门原子发布；固定合成意图发送1、
  `validated_synthetic/ok`、`executed=false`、`broker_calls=0`；账本重开后同attempt转`unknown`，
  无重放。收尾停止实例、恢复默认关闭源码`f0264c7a…`，0/0/0，382个#601任务disabled，Shadow
  disabled。证据见[r10摘要](docs/reference/qmt-windows-reboot-probe-20261108-r10.json)。
- 本层通过不代表券商受理或真实闭环；第4阶段原生回报、unknown真实对账、最小真实闭环和#137激活
  仍须逐层另行授权。

## 11-08：#601整机r6跨过ACL冷启动门，scheduled证据门发送前失败并安全收尾

- 维护者明确授权的单次Windows整机重启已执行；boot time前进到12:33:29，受信QMT 2.1.33.0
  自动恢复为PID4876/session1，验证模型于12:35:13自动运行。driver于12:34:27写出first-ready，
  证明r5两级ACL修复在真实冷启动路径生效；正式父目录/状态根均为当前SID+SYSTEM受保护DACL、
  owner当前SID、无reparse，三项状态文件单硬链接。
- 协调器在`wait_model_scheduled`记录`QMT lost readiness`，driver随后按自身300秒上限以
  `No verified model run; not sent`退出。发送门、结果和成功收据均不存在；只读SQLite副本
  `dispatch_attempts=0`，发送0、响应0、无重放，账户/交易/撤单调用0。
- 离线定位确认协调器查错日志根：`userdata_mini`匹配0，FormulaOutput实际位于`userdata/log`，且
  活动日志拒绝并发ReadAllText；UI自动运行不能替代scheduled证据。单次Responding/MainWindowHandle
  漂移也不能作为进程退出。修复候选改为QMT在`schedule_run`成功后向共享内存保留区发布run-bound
  marker，外部受审driver有界只读等待并写绑定收据，之后才允许协调器创建发送门；不再依赖日志/UI。
- 安全收尾已精确停止唯一验证实例，恢复默认关闭源码并回读canonical SHA一致；最终委托/任务/策略
  0/0/0，335个#601任务全部disabled，Shadow disabled，QMT保持Responding。脱敏摘要见
  [qmt-windows-reboot-probe-20261108.json](docs/reference/qmt-windows-reboot-probe-20261108.json)。r6授权
  已消费；本地修复不构成整机闭环通过，再次重启必须从最终main生成新run-id并取得新的单次明确授权。

## 11-08：#601整机r5在状态根ACL契约处发送前拒绝，安全收尾完成

- 维护者明确授权的单次Windows整机重启已执行；boot time前进到10:52:14，受信QMT 2.1.33.0
  自动恢复为PID2888/session1，验证模型也自动运行。r4的精确runtime文件缺失已修复，driver实际
  导入成功，但这仍只完成自动恢复/导入层。
- driver在创建状态根和`first-ready`/发送门之前报`unexpected NTFS trustee`。现场当前身份SID为
  `S-1-5-21-1739205241-896119819-1972179975-500`，审计根受保护DACL精确为SYSTEM与
  Administrators；原状态根入口精确要求SYSTEM与当前SID。状态根不存在，发送0、响应0且无重放；
  账户、交易、撤单调用均为0。
- 重启后Windows `OpenWith.exe`因`.disabled-20261004`对话框占据前台；两次QMT焦点探针均在输入前
  拒绝。按进程/句柄/截图/几何精确关闭该对话框，未改文件关联。随后停止唯一验证实例，编辑器原文
  SHA先匹配r5启用候选，再恢复默认关闭版，保存、编译且未运行；最终委托/任务/策略0/0/0，全部
  317个#601辅助任务disabled，Shadow disabled，QMT保持Responding。
- 修复不能放宽状态根给Administrators。候选新增两级准备：已受保护的精确Administrators/SYSTEM
  根只作为bootstrap且要求当前token实际为管理员；其下不覆盖地新建并回读当前SID/SYSTEM专属空父
  目录，再沿用原严格状态根创建与验证。候选已在Windows隔离新目录实测通过：父目录/状态根owner
  均为当前SID、protected、精确SID+SYSTEM且非reparse，三个状态文件单硬链接并通过原验证器；未重启、
  未接QMT或账户/交易。专项103项及全量4657项通过、7项条件跳过、3项既有弃用警告，secret scan、
  `py_compile`和diff检查通过；test SHA `47cf3a3e`的CI `42442234437`全绿，测试部署
  `42442373914`、节点record `github-42442373914-1`与Deployment `7630764426`三方成功。r5授权
  已消费，再次整机重启必须从最终main生成新run-id并取得新的单次明确授权。

## 11-08：#601整机r4通过自动恢复层，合成闭环在发送门前失败并完成收尾

- 维护者明确授权的单次Windows整机重启已执行；系统于00:48:07启动，受信QMT 2.1.33.0于
  00:48:38自动恢复为PID4640/session1，验证模型也按既有配置自动进入运行中。这只证明自动恢复层，
  不证明合成闭环。
- 协调器在创建状态根、driver-ready和发送门之前失败：bundle提供了相同协议内容的
  `candidate-default.py`，却遗漏端口按精确名称加载的`qmt-synthetic-intent-protocol.py`。
  `send_gate_created=false`、发送0、响应0且无重放；bundle verifier此前没有在最终目录形状下真实
  导入port，原通过收据不能作为可启动证明。
- 已精确停止唯一验证实例，编辑器启用版规范化SHA核对一致后恢复默认关闭版，保存、编译且未运行；
  最终委托/任务/策略为0/0/0，QMT保持PID4640且Responding，全部#601任务disabled。另有独立路径的
  `XtMiniQmt.exe`自动启动，不属于本授权范围，未修改或终止。
- 新离线准备工具必须以不覆盖方式携带两个精确运行时文件，并在最终目录真实导入port、确认protocol
  来自同目录；缺精确文件名和仅有改名副本均须失败。再次整机闭环仍需新run-id及维护者新的单次明确
  重启授权，本轮授权已消费。

## 11-07：#601重启后安全检查超时完成离线修复候选

- 现场失败绑定到状态根创建前的首个只读父目录检查：`_powershell()`固定15秒，重启后首次检查
  耗尽窗口并触发`TimeoutExpired`，与进程/安全提供程序冷启动相容但未取得更细内部耗时；目录、
  ACL、SQLite和发送门均尚未创建。
- 候选只把每个进程首个只读安全检查改为单次45秒有界窗口，不重试；ACL写入及其他检查仍为15秒，
  写入超时保留新空目录且不重放。owner、精确DACL、NTFS、reparse、硬链接和文件白名单未放宽。
- 新增冷启动窗口、超时不重试及写入仍单次短窗口回归；Windows验证与异步/恢复专项通过。
  下次现场协调器的driver-ready门须大于45秒加Python导入余量，并使用新run-id和新的明确重启授权；
  本地通过不冒称整机重启合成闭环已经修复。

## 11-07 16:57：#601 Windows整机重启验证完成自动启动层，合成闭环未通过

- 维护者明确授权单次Windows整机重启及固定`validation-only`合成意图；账户查询、原生回调、
  下单/撤单、Live/Shadow和KILL修改仍排除。重启前发现`qsys-qmt`登录任务误指向独立2.1.19.0，
  已备份原任务并只把命令与工作目录修正为受信2.1.33.0，登录触发器、20秒延迟和其他属性保持。
- Windows于14:21:18启动，受信QMT 2.1.33.0于14:21:59自动启动为PID2272/session1；验证模型
  `QSYS601_THIN_VALIDATION`也自动进入运行中，列表记录开始时间14:23:24。这证明整机重启后的
  QMT与模型自动恢复，不证明端到端合成闭环。
- 协调器虽自动启动，但驱动在`prepare_windows_validation_root()`的Windows安全检查处超时；
  `send_gate_created=false`、固定合成意图发送0、无响应收据且不自动重放。失败记录原样保留，
  整机重启阶段仍为部分完成，下一步先离线定位安全检查超时，再用新授权和新run-id重验。
- 安全收尾已精确停止唯一验证实例，恢复默认关闭源码并以规范化SHA回读一致后保存、编译且未运行；
  主窗口恢复1024×728，执行中委托/任务/策略均为0。全部本轮辅助任务disabled、无残留辅助进程，
  Shadow保持disabled，Windows Temp临时脚本已精确删除，审计根与失败证据保留。脱敏摘要见
  [qmt-windows-reboot-probe-20261107.json](docs/reference/qmt-windows-reboot-probe-20261107.json)。
- 本次重启授权已消费，不授权再次重启、真实意图、账户/回调读取、下单/撤单或Live/Shadow激活。

## 11-07 11:31：#601 callback-only入口完成现场启动/停止，未观察到自然回调

- 维护者另行授权安装并运行无交易函数的原生回调模式，绑定当前账户且仅记录脱敏回调；明确排除
  当前查询、下单/撤单、Windows重启、Live/Shadow和KILL修改。修正候选以独立run-id安装编译，
  `QUERIES_ENABLED=False`、`CALLBACKS_ENABLED=True`，编辑器回读SHA一致。
- 正式模拟实例经QMT修改确认后实际进入运行中约12秒；`configuration=accepted`且请求回调订阅，
  当前查询、账户读取、历史读取、交易和撤单调用均为0。窗口内没有自然账户/持仓/委托/成交事件，
  `callback_observations=0`，所以只证明独立入口可配置、绑定和启动/停止，不证明回调字段形状或稳定映射。
- 计划停止前QMT UI短暂不响应，保护分支只执行一次停止点击；独立复核确认实例终止、执行中策略为0，
  原PID5316/session1/start保持且恢复Responding。没有重启客户端或Windows。
- 收尾已将目标源码恢复仓库默认关闭版：文件SHA与编辑器规范化回读SHA绑定，保存、编译成功且未运行；
  窗口恢复1024×728，80个本路线辅助任务全部disabled。脱敏摘要见
  [qmt-native-callback-probe-20261107.json](docs/reference/qmt-native-callback-probe-20261107.json)。
- 本次回调授权已消费。下一步仍须在新的明确授权下取得自然非空回调字段形状；不得为造样本下单，
  Windows整机重启仍是独立生产故障注入门禁。

## 11-06 22:56：#601查询与回调授权模式完成离线互斥

- 合并后的探针虽已阻止查询模式调用`set_account`，但开启回调模式仍会顺带执行四类当前查询，
  与两层授权独立的目标不一致。候选新增严格布尔`QUERIES_ENABLED`，要求查询/回调恰好启用一种；
  查询模式只接受`READ_REAL_ACCOUNT_FACTS_WITHOUT_TRADING`，回调模式只接受
  `OBSERVE_NATIVE_CALLBACKS_WITHOUT_TRADING`，交叉或残留确认串均在绑定/查询前拒绝。
- 回调模式现在只调用`set_account`并等待自然回调，`query_calls=account_reads=0`；查询模式仍不绑定
  账户且忽略回调。新增组合模式、缺模式、非布尔值及确认串交叉的零副作用回归。
- 本地专项及全量测试通过（4643 passed、7项Linux凭据条件跳过、3项既有弃用警告），`py_compile`
  与`git diff --check`通过。当前仅为本地离线候选；未复制或安装到Windows/QMT，未读取账户、观察
  回调、重启Windows、下单/撤单、启动Live/Shadow或改KILL。

## 11-06 16:56：#601真实账户当前查询完成，模拟实例意外触发账户回调

- 维护者明确授权只读真实账户查询，并明确排除实盘回调、下单、撤单和Windows重启。默认关闭候选
  以独立`QSYS601_REPORT_READONLY`模型安装编译，源码回读SHA一致；正式实例为模拟模式、自动运行
  关闭，启动前执行中策略为0。
- `get_trade_detail_data`对`ACCOUNT/POSITION/ORDER/DEAL`各调用一次：ACCOUNT取得非空
  `AccountDetail`脱敏形状且账号匹配；其余三类均为`empty_unverified`，不解释成柜台完整空仓或无
  委托/成交。`account_reads=4`，历史读取、交易、撤单调用均为0，未输出账户或交易原值。
- 查询scope之后模拟实例自然收到1次`account_callback`。它没有由委托触发，但超出本次授权，不能
  作为回调层通过。模型已在有界窗口停止；现场候选缺陷是查询模式无条件`set_account`，现修正为
  查询模式不绑定/不处理回调，回调模式须独立开关及`OBSERVE_NATIVE_CALLBACKS_WITHOUT_TRADING`确认。
- 收尾时QMT仍为PID3272且Responding，模型停止、窗口恢复1024×728，辅助任务disabled/idle；未重启
  Windows、未启动Live/Shadow、未改KILL。脱敏证据见
  [qmt-native-report-readonly-probe-20261106.json](docs/reference/qmt-native-report-readonly-probe-20261106.json)。
  本次查询授权已消费；再次查询或原生回调均须维护者分别重新明确授权。
- 修正候选严格要求`CALLBACKS_ENABLED`为布尔值，关闭时拒绝残留回调确认串；本地QMT/异步执行
  专项及全量测试通过（4639 passed、7项Linux凭据条件跳过、3项既有弃用警告），`py_compile`与
  `git diff --check`通过。当前仅为本地修复，不冒称已安装到QMT或取得新的现场证据。

## 11-06 15:48：#601第4阶段只读账户/原生回报候选完成离线准备

- 官方接口复核确认当前查询入口为`get_trade_detail_data(account,type,datatype)`；原生账户、委托、
  成交和持仓回调只在实盘运行模式且`ContextInfo.set_account(account)`后生效。模拟实例或函数存在
  不能替代回调证据，因此现场验收拆为“当前查询”和“无交易函数实盘回调”两个独立授权层级。
- 新增默认关闭的`qmt-native-report-readonly-probe.py`，只准备一次性查询`ACCOUNT/POSITION/ORDER/
  DEAL`和有界回调形状。输出仅含字段覆盖状态、Python类型和账号匹配布尔值，不输出行数、账号、证券、
  委托/成交号、备注、金额、价格、数量或状态值；空值/缺字段不补、不推断，三种手续费拼写分别
  保留。异常不换签名、不重试，发生过的查询尝试仍计入account_reads。
- 离线专项覆盖默认关闭零调用、精确查询、脱敏、缺字段、回调上限、异常计数和源码禁用交易调用。
  本轮未复制候选到Windows、未安装/运行QMT模型、未读取真实账户，也未重启Windows或调用任何
  下单/撤单接口。边界与下一门禁见
  [qmt-native-report-readonly-probe.md](docs/reference/qmt-native-report-readonly-probe.md)：现场查询须维护者
  明确授权；回调的实盘模式探针还需单独明确授权。

## 11-06 15:27：#601完成QMT客户端重建与自动运行验收

- 收盘后、VNC保持断开且执行中委托/任务/策略均为0时，对QMT客户端做优雅重建；未重启Windows、
  未强杀进程。首次r5在退出确认与协调器时限衔接处失败：旧客户端正常退出，但恢复脚本错误地在
  退出后读取已失效的`Process.Path`，随后协调器到期；三段失败记录原样保留，发送门从未创建、
  合成意图发送0。客户端使用先前核验的固定路径恢复为PID4692，未复用r5。
- 全新r6先建立私有IPC和新合成意图，再将PID4692优雅退出并重建为PID3272。没有人工点击模型
  启动，已配置的“终端启动后自动运行”实际生效；正式模拟实例返回`validated_synthetic/ok`，
  `executed=false`、`authorizes_trading=false`、券商调用0、账户绑定false。发送器重建后原意图
  转`unknown/gateway_restart_requires_reconciliation`且重发0。
- 验收后验证实例已停止，窗口恢复1024×728；委托/任务/策略均为0，IPC释放，两个辅助任务
  disabled/idle且last result 0，新QMT进程保持Responding。脱敏摘要更新在
  [qmt-mainline-runtime-probe-20261106.json](docs/reference/qmt-mainline-runtime-probe-20261106.json)。
  第3阶段仅剩Windows整机重启；这仍是生产故障注入，必须另行取得维护者明确确认。只读账户/
  原生回报、真实委托及Live/Shadow仍未授权。

## 11-06 14:13：#601正式模拟薄执行器完成VNC断开运行验收

- PR#609已合入`main` `89017b5`。`QSYS601_THIN_VALIDATION`在QMT 2.1.33.0编辑器完成源码
  粘贴后回读、编译、保存后再次回读；两次明文均与绑定候选逐字相同。QMT磁盘文件是其自身
  opaque封装，只记录SHA，不再错误地与明文源码按字节比较。
- 正式“模型交易”实例绑定维护者已授权的当前股票账户，运行模式核验为“模拟”，已勾选
  “终端启动后自动运行”。本轮没有调用账户、行情或交易API，没有`passorder`、撤单或真实意图。
- 13:25前台现场先完成一轮固定合成意图：QMT返回`validated_synthetic/reason=ok`，明确
  `executed=false`、`authorizes_trading=false`、`broker_calls=0`；外部发送器重建后原意图
  保持`unknown`且重发0。策略随后人工停止，执行中策略回到0。
- 维护者14点后关闭VNC但不注销/锁屏；`console`仍为Administrator/session1，QMT原PID4936、
  start=08:53:51及Responding保持。14:11在VNC断开状态使用全新状态根和新合成意图重复正式
  模拟闭环，结果再次为`validated_synthetic`，旧意图重发0；随后停止实例、恢复1024×728，
  辅助任务禁用。该证据证明本机交互session保持时无需打开VNC窗口，不等于客户端/Windows
  重启后自动恢复已经通过。
- 脱敏摘要见
  [qmt-mainline-runtime-probe-20261106.json](docs/reference/qmt-mainline-runtime-probe-20261106.json)。
  第3阶段下一安全门禁是QMT客户端重建后自动运行；Windows整机重启仍属生产故障注入，必须
  另行取得维护者明确确认。只读账户/原生回报、真实委托和Live/Shadow继续未授权。

## 11-06 09:50：#601进入无人值守门禁，默认关闭候选完成本地验证

- 数据侧新发现的大宗交易/竞价OHLC口径假阻断已单独登记#608，明确不改11-05市场值、后续用
  直取大宗事实修正规则；不插入当前唯一执行主线。
- #601正式“模型交易”模拟容器和券商许可已于11-05完成。11-06 08:53 QMT按既有交易日前配置
  自然重新初始化：旧PID5480退出，`XtItClient.exe reboot`于08:54重新登录成功，行情模型持续
  更新。昨晚合成模型未勾自动运行，故本次没有恢复；这是已知配置结果，不冒充无人值守通过。
- `qmt-synthetic-intent-protocol.py`本地候选已移除单日日期绑定，新增默认关闭、精确客户端版本和
  `validation-only`显式门禁；仍固定合成内容、公开诊断key、账户/行情/交易调用0。专项45项及
  全量测试通过后才可安装。下一步仅做首次编辑器安装/编译、正式模拟实例自动运行及VNC断开验收；
  不接真实意图、不调用`passorder`。Windows整机重启仍须另行明确确认。

## 11-05 17点后：正式采用外部决策与大QMT薄执行器，停止完整内置迁移

- 维护者再次确认江海新版停用外部`xtquant`/独立交易入口：唯一主线不是让Windows进程直接
  使用仓库旧`XtQuantAdapter`，而是Linux外部决策→Windows持久执行网关→受控本机IPC→
  **QMT内置薄执行器**→`passorder`/原生回报。编辑器只用于薄执行器安装、编译和正式运行配置，
  最终运行不得依赖RDP或编辑器模拟模式。完整职责、状态机和验收顺序见
  [唯一主线方案](docs/reference/qmt-external-execution-mainline.md)。
- 已有QMT内标准共享内存双向通信、
  正式`schedule_run`有界回调、有效期内跨接收会话零重发、Windows私有NTFS账本及默认关闭
  应用接线证据，足以完成架构裁决；#599按评估完成关闭，#601成为唯一实现主线。
- 原完整内置策略迁移#533及仅服务该路线的#536/#537/#538/#541/#542/#546均按不再计划关闭；
  历史原生接口、差异和失败事实保持，不改市场值。#535故障安全、#589执行边界、#137真实
  激活门禁仍保留，关闭旧Issue不代表实盘恢复。
- #602已关闭，不再作为独立路线；其完整固定合成指令QMT非执行收据已并入#601并于17:46完成。
  新批次源码回读、17:44:21编译成功，正式`schedule_run`实际消费完整固定OrderCommand并返回
  `validated_synthetic`；`executed=false`、`authorizes_trading=false`、券商调用0、账户绑定false。
  冷恢复保持`unknown`且旧意图重发0；映射释放，四个辅助任务均disabled/idle、last_result=0，
  QMT原身份保持并Responding。脱敏摘要见
  [主线合成证据](docs/reference/qmt-mainline-synthetic-probe-20261105.json)。
- 首次runtime-r1因PowerShell 5写出的fixture带BOM、Python按普通UTF-8读取，在创建IPC/发送前
  退出；原失败保留且未重放。另一次准备因沿用旧paste-r2目录名在路径守卫处停止，随后使用
  #601独立新目录和run-id完成，不覆盖历史记录。
- 上述结果仍是编辑器模拟环境，不是正式策略运行模式、券商许可、无RDP启动或真实回报证明。
  当前下一门禁只推进正式运行模式与券商许可，不扩大其他事项。
- 本轮未重启客户端、接真实账户/意图/委托，未清KILL或
  启动Live/Shadow。PR#605已合入main 340636e；其原CI/测试部署成功，自动Align的inactive
  证据误判作为非阻断旁支#606保留事实后关闭，不再分散当前路线。

## 11-05 14:19：完整合成指令QMT调度候选完成，现场因会话断开暂未执行（#602）

- `qmt-synthetic-intent-protocol.py`在既有完整固定OrderCommand校验器上补齐QMT模型入口：
  只打开协调器预先创建的`Local\\qsys_synthetic_intent_<run-id>`，使用正式`schedule_run`
  最多24次有界回调、只处理1包并主动cancel；回执继续固定`executed=false`、
  `authorizes_trading=false`。入口不含账户、行情、网络或交易API，日期、客户端版本、run-id、
  单包上限及协调器marker任一不符均在调度前失败。
- 新增内存双端集成回归，实际`SyntheticIntentPort`发送完整规范意图，QMT包装器校验并返回
  绑定原attempt/nonce/SHA的非执行ACK；同时覆盖marker缺失拒绝和源码禁用接口扫描。
  协议/异步账本/Core流联合专项通过；全量4624通过、7项Linux凭据条件跳过、3项既有弃用警告，
  `py_compile`与`git diff --check`通过。
- 14:18对Windows只读预检：QMT 2.1.33.0为PID2764/session1、Responding=true，但session1
  当前Disconnected，交互console在session3；不满足既有前台UI安装/编译守卫，因此没有复制源码、
  创建辅助任务、点击编译/运行或重放旧操作。C盘只余约5.2GiB，本轮未清理或修改任何文件。
- 当前仍缺Windows/QMT源码回读、编译、正式schedule_run和完整指令响应收据；待session1恢复
  可交互后使用新run-id取得独立证据。此候选不是正式模式/账户许可、券商受理或生产激活证明，
  未接真实意图/账户/委托，未清KILL或启动Live/Shadow。

## 11-05 13:17：测试部署发现N-1私有配置兼容缺陷并前进修复（#603）

- #602集成SHA`025f5e9`的CI 41972799066全绿；测试部署41972979833以可信main控制器运行，
  目标SHA核对正确，但节点N-1 `deploy.local.toml`缺少新`dispatch_status`字段，加载后的生产
  默认`evt:dispatch_status`触发测试前缀门禁。run-id`github-41972979833-1`已rolled_back，
  GitHub Deployment标失败；未重跑或修改节点私有配置，原失败记录保留。
- #603修复只把未显式出现的默认关闭`dispatch_status`排除出配置契约；显式配置后仍完整
  检查测试前缀、唯一性和跨环境碰撞，其他既有流不放宽。新增N-1正例及未加前缀/碰撞负例。
- 全量4621通过、7项Linux凭据条件跳过、3项既有弃用警告；secret scan、策略和diff检查通过。
  集成SHA`8e2754a`的CI 41973969725全绿；测试部署41974151636使用新run-id
  `github-41974151636-1`成功，节点record绑定source tree`bc962a4c`且实际`validate_record()`通过；
  GitHub Deployment 7566032206为success，三方一致。#603已关闭。
- 原失败workflow/Deployment/run-id及rolled_back记录保持；本项不启用异步通道，不接账户/
  委托，不改变Live/Shadow、KILL或生产配置。此测试部署不等于QMT现场或生产组件激活。

## 11-05 13:12：GitHub test对齐恢复，#598完成

- 写操作前重新核验远端`main=b82bd88`、`test=a2ffd4a`且tree同为`50ad9c4`，PR#597直接记录
  `merged=true/merge_commit_sha=b82bd88`，原push/PR CI与测试部署成功；随后只对test执行一次
  exact `--force-with-lease`，expected a2ffd4a、target b82bd88，main未写入或force-push。
- 后验main/test均为b82bd88；新test push CI 41972310297绑定该SHA，policy、secret scan、
  package与full suite全部成功。`commits/b82bd88/pulls`仍空，未补生成历史Align/Direct push
  audit；以PR直接绑定、exact lease收据、双ref一致和新SHA CI作为明确人工对账，不冒称自动事件。
- #598已按completed关闭；当前功能分支已从同树旧基线重放到最新test，尚未集成或取得候选CI。
  此恢复不授权生产部署、交易激活、真实账户/委托、清KILL或Live/Shadow启动。

## 11-05：完整合成指令校验与非执行回执本地候选（#602）

- 新增独立固定协议与共享内存端口，只接受`synthetic-session/diagnostic-only`、固定测试证券/
  方向/数量/价格和`synthetic-qsys-*`身份；逐项绑定规范意图、SHA、attempt、nonce、run、
  sequence与双层有效期。错签、乱序、过期、字段/类型变化、真实身份形状及北交所样本均拒绝。
- QMT侧标准库Receiver没有账户、Broker、交易函数或可注入codec/authenticator；回执固定
  `executed=false`、`authorizes_trading=false`，外部端口同时核对回执签名及原尝试绑定。
  回执只表示固定合成内容通过校验，不是券商受理、成交或交易授权。
- 实际`AsyncOrderDispatcher`账本专项确认：诊断ACK保存后冷启动转unknown，保留原收据且
  不再次发送；现有pending/预留和真实回报边界不变。相关专项86项通过；全量4618通过、
  7项Linux凭据条件跳过、3项既有弃用警告；secret scan、提交策略和diff检查通过。
- 当前仅为本地候选，尚未取得Windows/QMT现场源码回读、编译、正式schedule_run与响应收据，
  也没有客户端重启、正式身份/模式、券商许可或原生回报证据。未接真实意图/账户/委托，
  未清KILL或恢复Live/Shadow；#598已完成，但本候选尚无CI、测试部署或发布证据。

## 11-05 11:00：实际应用账本接通QMT诊断端口，补齐有效期内ACK恢复（#601 / #599）

- 新诊断端口仅允许固定合成意图，向QMT只发固定ping文本与关联ID，不发证券/价格/数量/
  账户或意图JSON。ping ACK不代表收到交易信号；无生产CLI或正式交易接口，公开HMAC
  fixture不作生产身份。实际运行是Windows工厂直调，Core/Agent消费集成仍是本地测试证据。
- QMT编辑器模拟环境两段源码回读/SHA一致并编译成功：A接收1条后提交ACK；B新wire
  会话及新Receiver空缓存，10:58:24恢复旧意图（11:04:07才到期）转unknown且帧头零发布，
  原attempt/nonce/ACK保持。另起独立账本的新对照ping成功，B仅收到该对照1条。
- 两段正式schedule_run组均主动cancel=true，最终callback_bound最大约5.7446/1.0682ms，
  不是性能承诺；两组响应SHA/HMAC独立重建一致。11:00在session1查两映射已释放，
  两账本锁可独占打开；所有新辅助任务disabled/idle，四业务任务XML/客户端身份保持。
- 辅助失败保留：r4/r7界面守卫拒绝；r9长命令未送达（目录/任务/源码收据均无），新r10
  改文件载入；首次协调器ACL构造失败且驱动未启动，新first-r2使用既有AccessRuleFactory；
  r12在业务成功后截图辅助变量冲突失败，独立收据/日志复核且未重跑业务。无清失败历史。
- 新增15项端口测试，全量4580通过、7项Linux凭据条件跳过、3项既有弃用警告。
  [接线说明](docs/reference/qmt-async-dispatch.md)与
  [机器摘要](docs/reference/qmt-async-qmt-probe-20261105.json)记录源码绑定和实际验收层级。
- 本轮仅补齐ACK后的有效期内跨会话组合，未重启QMT/Windows、未接真实意图/账户/委托、
  未清KILL或恢复Live/Shadow。正式执行身份、运行模式/券商许可、客户端重启、原生交易
  回报及unknown对账仍待验；#598关联API仍空，整体Issue不关闭，不将本地/诊断通过冒称CI/发布完成。

## 11-05 10:18：Windows NTFS私有根与异步隔离工厂实测通过（#601）

- 新增`windows_validation.py`：默认关闭，只在已私有父目录新建夹具；不覆盖已有根或改父ACL。
  核验当前SID/root owner、受保护DACL及SID/SYSTEM精确权限、本地固定NTFS、祖先reparse、
  状态文件硬链接和文件白名单。Windows工厂改为检查真实NTFS后允许隔离使用，仍无生产CLI。
- 使用现有外部Python3.11.9和绑定SHA的候选ZIP，在新私有目录运行实际异步工厂。
  合成意图仅发送一次，重开SQLite后unknown保持原attempt/nonce/收据；没有调用QMT接口。
  Users可读负例在状态/端口初始化前被拒、空库SHA保持；硬链接拒绝。负例临时Users权限
  已恢复，独立复核三根均protected且无额外受托人，四业务任务XML/本轮QMT进程身份保持。
- r1后台启动返回PID后未产出启动标记、状态目录或输出，进程已退出，具体原因未捕获；
  保留该记录。确认现场后，r2使用新根同步执行，真实exit0和验收收据齐全，不重放r1。
  维护SID/外部会话夹具通过不证明正式执行身份、QMT桌面会话或无人值守启动通过。
- 本地专项初轮51项通过；补充既有目录/不可信父目录零变更测试后，全量4565通过、
  7项Linux凭据条件跳过、3项既有弃用警告。secret scan、提交规范与可信main/候选路径分类通过。
  [设计与实测范围](docs/reference/qmt-async-dispatch.md)及
  [机器摘要](docs/reference/qmt-async-ntfs-probe-20261105.json)已落盘。
- 仍未接真实意图/账户、下单/撤单、清KILL或启动Live/Shadow；#598关联API仍空，远端
  main=b82bd88/test=a2ffd4a保持，本地候选不冒称CI/测试部署/生产发布。下一步为无账户
  QMT诊断端口接线、有效期内跨会话与客户端重启，正式回报/unknown对账和执行身份另验。

## 11-05：外部决策路线首阶段异步应用接线（#601）

- 按维护者“按照这个方向继续进行改造与推进”的新指示，实现默认关闭的隔离候选，
  [设计与边界](docs/reference/qmt-async-dispatch.md)。ExecutionAgent增加异步发送端口，
  首次发送前持久领取；真实传输ACK独立于券商受理，无券商单号时不伪造OrderStatusEvent。
- SQLite独立账本保存原意图/attempt/nonce/收据；重投先查历史，超时及恢复unknown不重发，
  不因后来过期/急停改判拒单；发送前拒绝也持久化防重。unknown阻止本作用域新开仓。
  Core同事务保存发送事实后才ACK，提交/ACK失败保留证据；unknown和撤单请求不释放预留，
  冷启动保留pending。保留北交所禁止新开仓，数据源和冻结阈值不变。
- 工厂仅接受ValidationTransport、显式validation作用域及专属私有状态根，先锁后初始化。
  没有生产CLI开关或正式QMT下单实现；Windows应用工厂仍拒绝激活，待真实NTFS安装契约。
  Windows仅完成精确临时锁专项：同进程/子进程抢锁均拒绝，释放后可重获，锁文件1字节。
  r1辅助探针引号失败保留，确认零执行/无锁后，r2独立文件探针通过；未调用业务Runtime。
- 全量4546通过、7项Linux凭据条件跳过；随后补充两项真实子进程退出测试，最终专项36项通过。
  实际在发送标记提交后/ACK提交后退出，重开均保留原尝试并转unknown且零重发。首次全量仅
  旧测试配置缺新流前缀失败，已同时补齐模板、夹具和演练流，保持配置隔离校验。
  未接真实意图/账户、下单/撤单、清KILL或启动Live/Shadow。
- 可信main和候选manifest均覆盖新增路径，无unknown路径；#598的main提交关联API仍为空，
  本地候选尚未完成CI、测试部署或生产发布，不绕过该前置，不关闭#599/#533等接入任务。
  下一阶段：Windows身份/ACL安装、无账户端口接入QMT诊断、有效期内跨会话与完整重启，
  再补正式回报关联和unknown对账；当前代码没有解除unknown的生产入口。

## 11-05：外部决策与大QMT薄执行器可行性报告已完成（#599）

- 维护者授权继续完成分析并要求报告，已形成[完整报告](docs/reference/qmt-external-signal-feasibility-report-20261105.md)：
  建议有条件采用外部决策+薄执行器作为下一阶段主线，暂缓扩大完整原生移植；不代表实盘可恢复。
- 新审查明确两个接入缺口：passorder不返回券商单号，不能直接接同步BrokerAdapter；
  尚无单号的发送unknown不能伪造OrderStatusEvent.broker_order_id，也不能变成会释放pending的拒单。
  建议增加异步发送状态事件，保留unknown的资金/数量预留，依真实回报对账。
- 报告区分session1/Local对象、前台诊断控制面与无人值守运行，给出Issue范围调整建议及
  正式模式/账户许可、生产身份、完整重启/回报和正常发布的剩余门禁。未联系券商或替用户确认权限。
  #599报告里程碑完成，整体接入尚未验收；其他Issue不据此关闭，真实账户/委托/交易姿态保持。

## 11-05：Windows持久账本与QMT接收器两阶段恢复接线（#599）

- 使用已有Python3.12.10/SQLite3.49.1，Windows私有NTFS夹具持久库与编辑器诊断接收器
  已接通。真实fixture独占锁被第二次打开拒绝（错误32），结束后释放；不是生产全局锁验收。
- 第一阶段：A正常诊断完成；B发布后子进程退出、C提交传输ACK后退出、E在接收器结束后
  未获回报，冷打开均保留unknown。三次有效期内重领被阻止；ACK不当柜台受理。
- 第二阶段重建独立接收模型/新wire会话，内存缓存为空，原账本A/B/C/E逐行保持且未重发，
  只处理新D；最终A/D诊断完成、B/C/E unknown。旧消息第二阶段已过期，不单独证明
  有效期内跨接收会话防重；这一组合仍待补验。未重启QMT/Windows或生产故障注入。
- Qt两段处理3/1条，主动取消均true，最终回调最大约1.2955/2.5620ms；独立重建4组
  响应HMAC/SHA一致。签名仅公开fixture key，生产身份及正式实盘模式/券商许可仍待验。
- 01:20两映射不存在、锁释放、驱动exit0、q0~q10全exit0/disabled/idle；q11审计随后同样
  禁用。四业务任务XML、QMT5480同启动身份/Responding=true保持。103新文件权限符合私有
  DACL；冷库quick_check=ok/delete模式、5行与收据一致，核验前后SHA保持。#600旧权限仍开放。
- [恢复接线](docs/reference/qmt-external-dispatch-recovery.md)与[机器证据](docs/reference/qmt-external-recovery-probe-20261105.json)
  已更新，专项65项通过。首次建库辅助汇总失败保留，独立冷读核对且未重跑；两阶段新记录成功。
  未接真实意图、绑定账户、下单/撤单、清KILL或启动Live/Shadow；#533/#541/#542未关闭。
  候选仍本地，#598关联/对齐前置未恢复，不能宣称CI/测试部署或生产发布完成。

## 11-04 23:20：有界回调、多消息守卫与离线恢复原型（#599）

- 新独立QUEUE模型在编辑器模拟环境调用正式schedule_run：实际8次回调处理8条固定
  合成消息，3条不同有效消息被接受；重复返回原字节，错签/乱序/过期/ID冲突拒绝。
  主动取消本组成功，最大回调约3.5119ms；只是一轮样本，不是实盘运行或性能承诺。
- 外部5740/session1核验8组响应签名，维护端独立重建HMAC/SHA一致。测试key公开固定，
  不代表生产身份认证。原生内存去重非持久；无账户/交易/市场数据输入，Live未恢复。
  [机器证据](docs/reference/qmt-external-queue-probe-20261104.json)。
- [发送状态原型](docs/reference/qmt-external-dispatch-recovery.md)以私有临时SQLite验证
  原子单次领取、两处提交后进程退出→unknown、保留尝试/ACK且禁止重领；尚未接QMT
  或生产网关，transport ACK不当券商受理。三项新增准备件无生产入口。专项共62项通过。
- 23:25映射释放/外部退出，q1~q5全exit0/disabled/idle，审计q6随后同样正常禁用；
  四业务任务XML、QMT5480同启动身份/Responding=true保持。新目录35文件仅当前SID/
  SYSTEM允许访问，旧审计继承Users读取的问题新开#600，未递归改旧权限或删历史。
- 下一步仍是隔离双端恢复接线、实际身份/租约与正式运行模式/券商许可。#533/#541/#542
  不关闭，未接真实意图流、绑定账户、下单/撤单或清KILL。候选仍本地，#598前置未解除。

## 11-04 22:24：QMT内标准共享内存双向诊断通过（#599）

- 实际2.1.33.0编辑器模拟运行Python3.12.10；json/socket/ctypes/mmap导入成功，
  WinDLL属性存在，win32pipe/win32file未安装。未调用DLL、文件或网络。旧批次编译
  日志已确认成功；旧运行辅助失败保留，新批次独立采证，不重放送达未知操作。
- 外部session1进程2792与QMT独立模型QSYS599_MMAP_20261104_A，经标准mmap命名
  共享内存完成固定合成文本ping/echo：QMT读取248字节、写回216字节；双方编号、
  字段及独立重建响应SHA一致。[分层机器证据](docs/reference/qmt-external-signal-probe-20261104.json)。
- 可继续推进外部策略+大QMT薄执行器原型；这不是正式运行回调、账户许可、应用认证
  或持久去重/重连验收。未传市场数据/订单/账户，未启动Live/Shadow、清KILL或真实交易。
- 22:26同session1只读确认映射释放、2792退出、14辅助任务disabled/idle、四业务任务
  XML保持、QMT5480同启动身份/Responding=true；审计a24随后也正常禁用。m1的.NET
  规则类错误及a21就绪拒绝保留，修正AccessRuleFactory后用m2成功，未降低DACL要求。
- 两组专项共41项通过。下一步是无交易正式回调/有界队列与恢复协议原型，再独立确认
  券商许可和真实受理回报；#533/#541/#542仍开放，候选本地准备不等于已发布。

## 11-04晚间：外部决策与大QMT执行可行性（#599）

- 维护者授权继续评估新路线；AGENTS§3.3.1精确记录诊断范围，原内置策略规则保留。
  [分层证据与下一步](docs/reference/qmt-external-signal-feasibility.md)区分OS、QMT与账户许可。
- Windows两独立外部进程命名管道5帧/5181字节逐字节双向通过、对端PID互证；
  外层汇总失败保留，另取独立收据对账成功，原因未证实，不重发已完成消息。
  这不是QMT内通道验证。离线诊断协议28项专项通过，无交易/账户调用。
- QMT20:54自然换新PID5480，按新身份重验桌面，正常关闭公告并新建独立模型
  QSYS599_CAP_20261104_A，源码回读一致且已保存。未取得编译/运行输出；运行辅助任务
  failed且精确步骤不明，送达未知先查本批次输出，不盲目再次点击运行。最新前台句柄0，
  已请维护者保持活跃RDP后继续采证；模型不含任何账户/交易/I/O调用。
- 尚未证明模块能力、QMT内IPC、当前账户许可或异步回报闭环；#533/#541/#542不关闭，
  Live/Shadow、KILL、真实委托流及账户保持。#598的GitHub合并关联/写入故障独立保留，
  本地候选不能宣称CI/测试部署/生产发布成功。

## 11-04傍晚：Issue收口与实盘恢复评估

- 全量37项逐一复核后，按实际已完成范围关闭#550（正式本地分钟读取）和#478（显式参数
  与原值保留），余35：7推进、3待验收、1就绪、24阻塞/阶段冻结。完整逐项原因及顺序见
  [#540审计矩阵](https://github.com/wanlinruo/quant-trade/issues/540#issuecomment-6627396544)。
- 今日自然daily-archive-154107-1342779：15:41:07–15:58:52 succeeded，真实
  get_local_data/fill_data=false下载5572/5572股日、7文件/1342852行，空/失败0；
  分钟校验0阻断/0已知差异、canonical写后逐键逐字段对账通过。实际业务PID1342779/UID982
  与Invocation fc49009cc64e4ee49b412b5ce3863a52的journal绑定；外层flock PID1342776
  单独记录，unit success/exit0/PID0，不把二者相等或父子关系当作已证明。
- 17:00:35–17:05:53自然tushare-sync-170035-1367079已succeeded；两项关闭不宣称
  全历史/独立真值已过，#583仍等待19:40 catalog/20点checks与19点补同步分层采证，
  #580盘前审计未发布，#586数量差异、#594的28字段warning及D-23回测源禁令保留。
  关闭依据和输入文件身份/SHA见两Issue评论，未重放业务、改市场值或旧失败。
- 真实Web UID990只读SQLite聚合：1运行/3结束模拟账户，11-04当日7事件全部completed。
  Paper/Web/observer PID3298434/2975679/3282489、NRestarts0保持；Live/Shadow inactive/PID0。
- 16:43根盘29243408384 bytes（27.24GiB）、数据盘16994512896 bytes（15.83GiB）；
  16:50 Windows C5453557760（5.08GiB）、E103288426496 bytes，QMT4968从08:53启动、
  Responding=true。当前供数与容量缓解不替代长期稳定/历史崩溃归因。
- 实盘只读恢复评估已完成；可做必需能力核验与离线准备，正式激活仍缺#541业务状态恢复、
  #542最小原生输入、#533完整运行适配/#537调度、#535未知撤单/故障安全及#589生产拦截。
  不必等所有研究/非消费历史Issue关闭，但必须有实际消费/当前版本/时效的必要证据。
  #588实际接线与#589生产联合安装均未完成，容量障碍解除不豁免维护门禁。
- [实盘检查清单](docs/reference/live-readiness.md)已纠正原“当前=10-13实盘运行中”表述，
  历史券商验证保留并明确不代表新版就绪。未启动Live/Shadow、清KILL、恢复账户、运行新
  原生交易模型、发委托/撤单或改变资金上限；本轮询问不当作正式激活授权。

## 11-04 12:40：获批21个旧制品已清理，根盘恢复至约27.30GiB

- 维护者本轮明确回复“确认”，授权固定清单21目录；清单SHA256保持
  `55294c7694c5a6e262786081accfaf42db06ab64d88e9f0fad0994491b4ddf3f`。
  执行前重盘59版本：21候选、38保护、扫描错误0，21项manifest/元数据均无漂移。
- 正式清理21项全部成功、跳过0；逐项保留requested/deleted收据；使用防符号链接攻击的
  fd相对删除，业务路径只读，38个保护版本额外只读挂载。UID0/PID1244297、
  Invocation `3bdcffef96a5407491553958e18baf4b`与journal/实际资源及终态success绑定。
- 根盘可用11064283136→29318385664 bytes，实际增加18254102528 bytes（17.000458GiB）；
  数据盘可用17033863168 bytes（约15.86GiB），其容量warning继续保留。不外推耗尽时间。
- 保留38个release完整元数据（nlink允许获批unlink自然变化）及manifest，全部current、
  最近成功补偿目标、12peer、Live主库/KILL/锁绑定前后保持。Paper/Web/observer仍为
  3298434/2975679/3282489、NRestarts0；Live/Shadow inactive/PID0，/services HTTP200。
  四个数据timer active/enabled，未停timer、未启动交易/采集、未安装新生产组件。
- 额外并行只读引用检查未取得有效证据，保留其exit1/journal/失败记录，不用于验收；
  清理执行器完整后验成功，另一次独立只读对账确认剩余38版本、获批剩余0、扫描错误0。
  全部辅助unit已停止，未reset-failed或清旧失败；详见[执行方案及验收](docs/plans/component-release-storage-review-20261104.md)。
- 永久节点审计`/data/qsys/var-deployments/issue126-release-cleanup-20261104-r1/acceptance.json`。
  容量这一直接障碍已解除，#126长期趋势治理仍开放。#588/#589源码已随PR#595合入
  ca3ca96，原始CI/测试部署/PR CI/Align/审计/最终CI均成功，生产尚未激活。
  后续仍独立满足组件维护门禁；Paper有运行账户，不能使用仅supervisor升级例外。
  28历史质量warning及今天收盘自然验收仍保留，不因清理判全系统全绿。

## 11-04：北交所边界与行情覆盖完成本地集成，容量清理待明确审批

- #589：订单、Paper/Shadow/Live及Windows执行边界统一禁止北交所新开仓；合法历史
  风险处置、撤单、回报与已受理命令去重保持。账户权限未改变，未启动停用交易组件。
- #588：网关保留全A含北交所请求集合，沪深京分别展示覆盖及源时间；旧快照显示待核验。
  空响应/全部无效/仅指数时拒绝刷新概览，保留旧字节和发布时间，由Web按原TTL提示过期。
  消费输入核对器绑定显式字段/频率/范围/证券/日期/版本/时效；仅离线诊断，不授权交易。
  实际消费者接线及自然证据尚未完成，#588/#589均不因代码合入提前关闭。
- 本地全量4449 passed、7既有skipped、2依赖warning；专项与secret scan/diff检查通过。
  现网Web current d50592a的旧协议读取器，以真实UID990、现有venv与资源/沙箱约束读取
  两组合成新快照，原字段逐值相同；未发布生产消息、未启动业务。辅助unit已停止。
  审计`/data/qsys/var-deployments/issue588-reader-compat-20261104-r1/verified.json`；
  首次环境文件守卫/错误venv路径均在启动前拒绝，修正后的r2使用独立Invocation采证。
- #126：只读盘点59个release，保留38个，候选21个；current、最近成功补偿、进程、
  unit、cron、外部软链接与挂载均核验，扫描错误0。扣除外部硬链接后预计释放17.000835GiB。
  [精确审批方案](docs/plans/component-release-storage-review-20261104.md)及机器清单已固定；
  清单SHA256为`55294c7694c5a6e262786081accfaf42db06ab64d88e9f0fad0994491b4ddf3f`。
  **尚未删除，维护者“继续推进”不是删除许可。** 执行前须重新核对引用及元数据，漂移项退出。
- 系统盘约10.31GiB、数据盘约15.86GiB；批准清理全部候选后的根盘静态预计27.31GiB。
  容量解决前不安装新生产制品；之后仍须独立满足各组件的账户/活动实例等发布门禁。
  Paper有运行账户，不能据此使用仅supervisor停用态升级例外。
- 生产数据组件仍5c2037f、Web仍d50592a；Live/Shadow inactive，Paper/Web/observer活动。
  今日盘前三次任务成功；归档15:40、同步17点/19点、catalog19:40及质检20点仍待自然运行，
  本轮不提前重放。28既有字段warning与#594分组修复计划保留。
- 本节记录代码准备与只读验收；CI、测试部署及后续合入证据以#588/#589最新评论为准，
  不能将测试部署当作上述全部生产组件已激活。

## 11-03 23:25：服务管理实际复验通过，容量失败解除

- 维护者复核发现看板仍“质检未过”和“启动/执行失败”。实际20点服务质检已执行29项，
  因旧前导零量/旧catalog结果返回1；不是没有启动。上轮只重跑catalog，旧20点质检仍会
  覆盖新catalog页面状态，遗漏了整条用户页面验收。本轮已补齐，旧记录保持。
- 同时发现/opt系统盘实际约8.0 GiB、低于既有10 GiB失败线；三组件新制品占用预算不足。
  不降阈值、不删除旧制品/回退副本。#126按#540直接依赖恢复最小容量处理。
- 仅将`/home/ubuntu/.cache/uv`、`.cache/pip`、`.npm`、`scratch`、`node-sync-backup`
  可恢复迁至`/data/qsys/var-prod/host-maintenance-20261103-r2/retained/`，原路径保留软链接。
  85518条文件/目录基线及字节SHA、owner/group/mode/ACL/mtime逐项核验，11个旧Git工作树
  HEAD/status保持；安装制品/current/补偿目标、4558个仓库Parquet版本及KILL/主库/12peer保持。
  root空闲8591892480→11061198848 bytes，实际回收2469306368 bytes；数据盘余
  17035988992 bytes。Ubuntu真实uv cache/pip list及离线idna安装探针通过，无业务启动。
- r1因浏览器正在使用`.cache/ms-playwright`被引用守卫拒绝、零迁移；r2缩小到明确空闲路径，
  新Invocation成功，未重放r1/停其他应用。审计`issue126-system-space-20261103-r2`的
  requested/actual-running/terminal/journal/verified齐全，辅助unit已停止，旧失败保留。
- 实际`qsys-service-checks.service`重跑新记录`service-checks-232553-967304`：29检查、
  数据失败0、unit success/exit0/PID0，ServiceRun warning；实际UID993/PID967304与
  Invocation=`fb0bcaa6005e4449a69fe2bee6e551c8`的journal绑定核验。4558个仓库/QA文件、
  其他11peer、KILL/主库与旧ServiceRun字节保持，未重放采集或恢复交易。
- 本次人工验收用临时只读配置绑定仅关闭对外通知；逐项证明其他配置值与原件相同、原件SHA
  不变，并提前设置节点恢复保护。运行结束已移除临时绑定、恢复原通知，保护timer inactive；
  三个业务timer仍active/enabled。原始私有配置/副本不入Git/Issue/公开日志。
- 真实生产`/services`页面：今日归档“成功”，catalog与service-checks“有警告×2”，
  三项进程均“正常”，本日启动/执行失败提示消失。28既有字段warning、两盘容量warning及
  留存策略warning保留；Live事件1条failed属于策略域/affects_run=false，主动停用告警
  语义由#482承接，不伪报交易恢复或全部全绿。Live/Shadow保持停用。
- 系统盘仅约10.3 GiB，下一次独立制品安装前必须先核算新增物理空间；不得再连续发布使其
  跌破10 GiB。缓存/工作区新绑定属于永久保留运行资产，不按旧路径/目录名删除。
  展示名称的历史修复关联和启动/执行失败精度另由[#592](https://github.com/wanlinruo/quant-trade/issues/592)
  承接，不夹带新组件发布。#583继续等待自然任务验收；#588/#589候选仍独立保存。
  服务验收收据`/data/qsys/var-deployments/issue583-service-management-20261103-r1/verified.json`。

## 11-03 22点：指标字典修复已发布并实际通过，既有warning保留

- PR [#590](https://github.com/wanlinruo/quant-trade/pull/590)合入`5c2037fdd4afd427e7d43594d2f09026177c68fa`，
  原始CI41634877096、测试部署41635091913/Deployment7518565556/节点github-41635091913-1、
  PR CI41650280489、Align41650433043、审计41650432974、最终CI41650505269均success；
  测试节点实际validate_record及SHA/tree/run-id核验，Codex代行自审已如实记PR正文。
- catalog-verify/service-checks正式安装同一5c2037f：workflow41651261215/41651795823、
  Deployment7521021097/7521102439及节点record实际validate_record三方success。
  两timer恢复active/enabled，节点侧恢复保护收尾；未启动/恢复交易或重放采集。
- 按维护者明确要求启动实际`qsys-catalog-verify.service`，新ServiceRun
  `catalog-verify-221822-942857`：638结果，610 passed/0 blocking/28既有warning；
  B2的10字段全部passed、检查5570标的日、违规0。表11绿1黄、关系7绿且缺证据0；
  实际unit Result=success/exit0/PID0，InvocationID=`53d635ca136d413c82bf416f197c7995`。
  ServiceRun如实warning，不能宣称全历史或整个页面全绿，也未重跑20点service-checks任务。
- QA三表原65773/1140/126行逐值保持，分别新增638/60/7行；旧ServiceRun字节保持。
  4555个市场Parquet物理版本、KILL/Live主库、其他11个peer及current绑定保持。
  事实与反例见[一致性契约](docs/reference/minute-zero-consistency.md)，实测回执在
  `/data/qsys/var-deployments/issue583-zero-consistency-20261103-r1/task-verified.json`。
- 必要消费者tushare-sync也正式安装5c2037f：workflow41653138392/Deployment7521307183/
  节点record实际validate_record三方success。原timer恢复active/enabled，原19点unit终态、
  12peer、全部4558个Parquet版本及KILL/主库保持；未运行收盘采集。实际UID983的
  安装模块正反夹具及增量摘要探针通过（仅内存，不代表自然同步完成）。
  #583等待自然任务采证，#586数量差异、D-23历史禁令及28警告保持。
  #588/#589未发布候选单独保留，不夹带本次修复；Live/Shadow继续停用。

## 11-03晚：当日原生对照通过，成交快照量差由#586承接

- #583当天12个异常样本及3个正对照完成45次原生缓存只读调用，15组False/True
  各241行相同；15组tick缓存为空，不能推定没有成交。QMT288身份保持，未下载/订阅/交易。
  原生与raw/canonical的09:30–09:40片段30组逐值相同、两分区SHA前后保持，
  不外推全日独立市场真值。取回结果SCP超时后按原执行SHA独立只读取回，没有重跑探针。
- 腾讯沪深成交快照给出首正量窗口观察，300205/300555/600107量额原样相同；
  688089.SH 09:32这根原生/仓库volume151，腾讯09:31:01及09:31:46快照量115+37=152，
  金额均115795，差异保留由[#586](https://github.com/wanlinruo/quant-trade/issues/586)核验。
  不按快照最新价重建分钟OHLC，不换单位/舍入放行；北交所公开成交证据仍不足。
- 本轮候选修复同步警告只显示字段总数的问题：新ServiceRun将绑定实际增量批次，分别列
  blocking字段数、规则数、每规则原始违规/检查数和样本路径，不相乘或求和冒充独立问题数。
  质量判据、失败结果及同步warning/exit0契约保持。候选尚未生产安装，Tushare仍7d5e2c4，
  catalog/checks仍072240f；不能称当日数据质量通过或#583完成。
- 证据、辅助首次边界聚合失败及临时元数据覆盖限制见
  [成交快照核验](docs/reference/native-minute-trades-review-20261103.md)。
  #583继续in-progress，#586 blocked等数量/快照语义证据；不启动Live/Shadow或重放生产任务。

## 11-03 17点：收盘同步完成，增量质检命中12个前导零量标的日

- 本节覆盖下文“catalog/checks尚未发布”和“模拟待11-02验收”的历史状态。
  当前主线仍是[数据→模拟→实盘 #540](https://github.com/wanlinruo/quant-trade/issues/540)，
  分钟质量裁决由[#583](https://github.com/wanlinruo/quant-trade/issues/583)承接。
- 今天17点自然运行`tushare-sync-170128-843932`：17:01:28–17:06:41，
  ServiceRun为warning，20步骤中19成功、仅“增量质检”warning；实际unit于17:06:45
  结束，Result=success/exit0。日线5570、限价5655、停牌9、ST记录5570、送配4，
  派生刷新及canonical 11张表写后对账通过，晚到新股分钟收敛步骤成功。
  停牌本入口未决观测0；不外推消除#551历史差异。涨停列表本次返回0行，步骤成功
  仅代表执行完成，不在本次只读排查中判定该空响应的市场完整性。
- 精确增量批次`20261103T170558441444`共558条字段结果：548 passed、10 blocking。
  10条都是`B2.canonical_qmt_leading_padding`映射到canonical分钟表的10列，
  共用同一份12行样本；不是10个独立问题，也不是沿用昨天603828.SH的一个案例。
  本次检查5570个标的日：300205.SZ、300555.SZ、600107.SH、688089.SH、
  920008.BJ、920030.BJ、920055.BJ、920066.BJ、920204.BJ、920405.BJ、
  920931.BJ、920950.BJ在09:30起连续2–5根零量，首根正量标签09:32–09:35。
  样本`artifacts/metric_checks/20261103T170558441444/B2.canonical_qmt_leading_padding.parquet`，
  SHA256=`98264372edecc8b3c3752f5dc070d42e78cfb993f67be6847a3f3d17bd6e3833`。
- Tushare当前仍7d5e2c4，内置旧诊断写“前导零填充”；这不是市场成因已证实。
  今早发布仅升级catalog/checks，未升级数据写入器。同步exit0只证明采集发布完成，
  ServiceRun warning明确保留质量未通过；不把548条passed称为全历史或表级/关系级健康。
  未重跑同步、改数据、清失败或放宽规则。19点同步及19:40/20:00自然检查尚待发生。
- 11-03早已将catalog-verify/service-checks正式安装到main/test基线
  `072240f22c94cf327eb60ccf2f2b611b2c2c1a19`：workflow41548559796/41548722964、
  Deployment7506459175/7506479664及实际节点record/validate_record三方success；
  原timer已恢复active/enabled。正式发布详见[#583记录](https://github.com/wanlinruo/quant-trade/issues/583#issuecomment-6592017562)。
  新代码仅纠正未经证实的填充诊断，质量判据仍保持；本轮17点增量运行由旧Tushare组件执行。
- #539/#579已按精确范围关闭：11-02起盘/竞价/收盘自然报告全部accepted，
  7个要求事件completed、旧254事件保持，20点Paper步骤succeeded，账户1 running/3 ended。
  全天模拟通过不替代独立行情质量与实盘验收，也不证明历史CANTOPEN唯一成因。
- 本次17:35后只读现场：Paper3298434/Web2975679/observer3282489均active/NRestarts0，
  Live inactive/PID0；没有账户恢复或业务重放。Shadow停用、原KILL/主库保持的最近
  精确审计为今早#583发布收尾，本次未重新计算其字节指纹，不能以进程状态代替该证据。
- #550/#478继续validation，#580仍缺premarket覆盖；#543/#545继续QMT更替与容量
  长期观察，#482继续维护/停用告警语义。#541/#542/#535等实盘门禁未解除，
  不启动Live/Shadow或扩研究。下一步核验当日竞价/分钟边界事实，并读取后续自然质量
  记录；不依据零量形状删行、不平移分钟标签、不以诊断发布或同源一致自动放行。

## 11-03：公开分钟观察已取得，正对照不支持直接放行

- #583恢复in-progress：腾讯五日分钟与新浪1分钟共64份重放响应，29例首笔正量
  标签均与raw一致；但三个沪深京正对照腾讯09:30已正量，新浪均首标09:31。
  不能把新浪缺09:30行当竞价无成交，不能按命中样本的一致率裁定规则误报。
- 新增纯离线重放与反例，v2实际结果requires_review=true/非零退出，明确
  production_quality_pass=false；不联网、不写warehouse、不接现有质量放行。
  北交所腾讯缺金额保留null；没有数量单位换算、时间偏移、容差或值填充。
- 603828.SH的09:35新浪与QMT/Tencent价格也不同，未归因；底层供数链独立性
  未证明。公开逐笔页索引不是成交，历史明细入口没有交付可用数据，不用HTTP200
  或空表证明无交易。原始响应/首版及v2审计在Mac持久r1/r2目录保留并核SHA，
  说明见docs/reference/public-minute-prefix-review.md。
- 本轮代码/CI/PR状态以#583最新评论为准，不关闭#583/#550/#478，不改生产
  失败记录、数据源或交易姿态。生产catalog仍ae29、checks/归档/主同步仍7d5，
  上轮#584虽合入但未生产发布；Live继续inactive/disabled，原KILL/主库保持。

## 11-02晚：全天模拟通过，数据新质量阻断由#583承接

- #579/#539/#508已按各自精确范围关闭：自然模拟起盘/竞价/收盘7事件及旧254事件保持、
  连接释放修复与有限重试的自然传输证据通过；历史CANTOPEN唯一触发与10-26认证前
  断开仍未直接归因，不因关闭抹去。当前1 running/3 ended，不恢复旧账户。
- 自然归档5571股日/1342611行及canonical逐键对账成功；但17/19点主同步warning、
  19:40 catalog/20:00 checks真实failed。29只首根零量中28只单根，603828.SH四根；
  10个blocking字段结果均来自同一B2规则/该一个标的日。新#583是#540直接依赖，
  不按形状删除市场行，不用协议accepted覆盖质量失败。
- #583五组原生False/True结果及raw/canonical逐值相等；tick缓存为空，既有Tushare
  stk_auction_o单次实测code40203/permission_denied，尚缺独立市场事实。参考
  docs/reference/native-minute-zero-review.md及同目录结构化摘要。候选只修正诊断断言、
  保留全部判据/阻断/失败传播；代码/CI合入与生产安装分别记，以Issue最新记录为准。
- #580两轮自然审计协议通过但premarket未覆盖，#550/#478受#583质量门禁仍validation。
  当前32开放（5推进/3验收/24依赖或阶段冻结）。Live inactive/disabled/PID0、Shadow
  inactive，KILL/主库原绑定保持；数据三组件仍7d5，Paper2e59。QMT23:17为2044、
  20:54新更替后响应正常，本次退出状态未取证。没有新发布、业务重放或删除副本。


## 11-01晚：#580三组件正式发布，周一自然验收待执行

- 维护者明确确认后，按service-checks → daily-archive → tushare-sync串行发布到
  `7d5e2c41c0eca38c4d8ac3f2815c8674c028a6e0`。正式workflow分别41308083182 /
  41308382815 / 41308602922，Deployment7473199470 / 7473240749 / 7473271210，
  节点`issue580-production-20261101-r1-<组件>/record.json`均经实际validate_record，
  三方success后才推进下一项；安装UID993读取新warning夹具正确，UID982/983模块读取通过。
- 本项增加停复牌写前完整旧新观测/物理版本、写后独立收据、跨入口未决差异与warning传播，
  不裁定#551的历史8/7行哪版正确，不恢复/删除市场行。归档前拒绝较小响应与主同步整日
  替换的既有策略保持；accepted仅指本入口本次接受，后次成功不自动消除历史差异。
- premarket-limits仍`37bb3c4313dbebabe6e2f486eca99b00cce74561`。停用Live时没有其维护
  例外，本轮不发布、不扩门禁；不能称全部生产者均已启用审计。#580仍validation，#551仍blocked。
- 三个业务timer已恢复原active/enabled，oneshot终态、12个业务/数据peer身份、4554个
  Parquet物理版本、原KILL/Live主库保持。Live inactive/disabled/PID0、Paper3298434保持；
  未人工运行采集、恢复账户、启动Shadow/Live或改变QMT恢复配置。未用物理版本冒充逐值质检。
- 11-02数据自然只读观察迁到`issue550-natural-download-20261101-r4`，16:30/19:20两timer
  active；绑定SHA `5e9bb87125c2cef411d2a202b1597482f8e5133a8bb93e87543bb784a0c2e530`，
  verifier仍`0543aff6b68860aa660da0c775907758e0b6be161e647ad56544501c1c372dac`。
  新生产current venv/UID982/实际执行契约的只读预检通过；accepted=false明确不是自然通过。
  旧r3两个timer inactive，定义/绑定/失败证据保留；#579的09:20/10:00/16:00三个Paper
  timer不改。模拟账户快照以#579最新绑定与节点事实为准，不按历史“两账户恢复”记录重启账户。
- 准备时四个真实身份unit夹具通过，当前Web/日报读取器兼容warning/progress及去重；
  三个正式dry-run全部success。首次只读workflow GET断连与timer最终审计过严失败均保留，
  后者因既有2/3分钟随机延迟重算NextElapse导致；独立对账、不重放start。规则已补入AGENTS。
- 发布审计`/data/qsys/var-deployments/issue580-production-20261101-r1/`；候选与unit沙箱
  `issue580-sandbox-20261101-r1/`。原制品/审计/市场事实保持，不清失败历史。
  下一步等周一实际分钟下载与新观测、模拟起盘/竞价/收盘；代码/安装成功不能替代自然验收。


## 10-30 23:43：数据自然同步通过；模拟已恢复待11-02生效

- **当前生产**：归档/Tushare=a132，Web=d505，catalog=ae29，checks=0a67，observer=868b50a，
  Paper=2e59dacef9e48a6dc432980a213a991e04cb71e1，可信controller v41；共享checkout505保持。
  Live inactive/disabled/PID0、原KILL/主库保持，Shadow不启动。下文“候选/未安装”为历史快照。
- #549经PR#576正式安装，workflow41073410855/Deployment7440999417/实际record三方success，
  真实观察器已能将error账户判down；本项关闭不代表账户恢复。#482首阶段已生产，完整语义仍待。
- #539经PR#577正式安装，稳定本地4269 passed/7既有skipped、CI/test/PR/Align/最终CI通过；
  正式workflow41079514822/Deployment7441920545/实际validate_record三方success。
  确定性关闭事务连接、无事务WAL/SHM锚点，真实UID/只读沙箱和完整执行契约下4次Runtime/
  8次tick通过；禁用GC2万次现场FD保持8，仍不附会历史两次CANTOPEN的唯一触发原因。
- 23:31使用既有resume接口，只恢复两个error为scheduled/2026-11-02（Tushare正式日历）；
  原1 ended保持，原资金/配置/状态快照及八张历史表逐值保持，17订单/60成交/254事件/
  249策略run/547945权益等不变，无pending/持仓，不重放旧事件。私有原始一致性备份0600保留。
- 新supervisor3298434、workers3302390/3302391均2e59，FD8/11/11；23:43 HTTP页面2待生效/
  1已结束，原十peer身份/KILL/主库保持。当前正常心跳仅证明未来生效准备，不是周一业务已通过。
- 节点只读timer已安排11-02 09:20起盘、10:00竞价、16:00收盘；绑定精确Paper2e59、原254事件
  指纹、实际事件状态及Live停用。节点重启或Paper版本变化须复核临时timer；Mac休眠不影响节点执行。
  #539保持status:validation开放，原错误历史保留；#550/#478等新分钟自然实际下载，不能据无缺口跳过关闭。
- 审计根 `/data/qsys/var-deployments/issue539-paper-release-20261030/`：
  runtime-preproduction-verified、post-publication-verified、resume-final-verified、
  natural-observers-scheduled.json；备份/原失败/恢复收据在私有resume-output各目录。
  r1审计Row序列化、r2静态WAL冷读均拒绝于状态写前（transition=0），r3用tuple和SHA相同
  私有可写缓存验证原备份后成功；原件/失败记录不动，无immutable/放宽权限/业务写重放。
- 19点a132同步/19:25独立报告accepted；19:40字典638/0阻断/28警告、表11绿1黄/关系7绿，
  20点checks warning含停用Live无事件、系统盘16.2GiB与9到期副本，均不清理或改历史转绿。
- QMT22:14/22:21为PID704，自20:54更替、父字段5340，原因未定，C约3.64GiB；#543/#545仅
  数据/模拟连续性支持。下一重点是自然模拟/分钟验收，不启动实盘、扩研究或大架构。

## 10-30 22:41后：观察器修复完成，继续Paper连接生命周期

- #549已PR#576/main868b50a正式发布，workflow41073410855/Deployment7440999417/实际
  record三方success；新observer3282489记录Paper process healthy/business down、
  strategy_account_error。#549已关闭，#482仅首阶段已安装，完整维护语义仍未完成。
- 全部模拟表逐值/数量、其他十服务身份与原KILL/Live主库保持；两个error账户未恢复。
- #539候选确定性关闭事务连接，单个无事务锚点保持只读WAL/SHM。关闭GC/1024描述符
  离线对照旧代码509次CANTOPEN、候选2万次FD稳定7；正常GC2万次未复现，不能判历史唯一根因。
- v41候选仅允许已安装active且无running/scheduled账户、cgroup只有supervisor的Paper
  升级；九表逐值指纹/九peer/KILL/主库保持。不恢复账户或实盘，不放宽其他组件门禁。
  生产仍v40/Paper987175e；候选不是已安装，最新CI/发布进展以#539最新评论为准。

## 10-30晚：数据自然同步通过，推进模拟健康修复

- a132两个数据组件已17:43正式发布，三方证据及原timer恢复见#550最新评论；
  19点同步与19:25独立观察accepted=true，19:40字典638/0阻断/28警告、表11绿1黄/关系7绿，
  20点checks warning含停用Live无事件、系统盘及到期副本；不称全历史健康。
- #550/#478保持validation，新分钟下载器尚无实际自然下载证据；下一归档11-02。
- 维护者要求继续后，#539/#549解除排期冻结。Paper仍2 error/1 ended，PID2408585/重启2，
  observer34c7仍误报healthy；未恢复账户、未重放事件、Live仍inactive/KILL保持。
- 找到#549旧候选bce8d70仅在本地分支，本轮从最新test承接必要代码/回归，正常CI/test/PR；
  v40候选仅允许已安装active observer在停用Live态升级，九peer/KILL/主库保持。
  当前生产仍v39，候选不是已安装；发布与实际验收进度以#549最新记录为准。
- #539两次自然CANTOPEN，当前真实ACL存在但故障根因未证明，不作猜测性权限修复。
- QMT22:14为PID704，自20:54更替；C约3.64GiB，原因未明，#543/#545仅直接连续性支持。


## 10-30下午：#558已正式启用；#550/#478本地分钟读取修复推进中

- 维护者明确要求尽快恢复数据链路和模拟链路，保持数据→模拟→实盘；允许本次修复在
  非交易时段按正常门禁尝试生产发布。不开实盘、研究或其他扩展线，不清KILL或历史副本。
- #558维护者具体确认后，Tushare/Web均已正式d50592a；workflow40987795073/40988038793、
  Deployment7428619734/7428653987与节点实际record三方success。独立Tushare现金策略
  绑定已生效，历史61087条和4552业务文件保持，原timer active/enabled；现金页面验收通过。
  10-30 17:25精确d505/Tushare只读观察保留，结果未产生前不关闭或声称自然通过。
  审计根issue558-cash-activation-20261030；早期下文“尚未启用”为历史快照。
- 全部34开放Issue于10:04–10:14核验并更新11个关键项，矩阵在#540评论6513262104。
  后续#550/#478作为直接数据依赖进入in-progress，不把blocked当成全部当前生产故障。
- #550/#478固定已收盘样本只读探针：14:29/15:11在实际Python3.11.9、QMT5340/58610
  完成；5组有缓存样本各482行，单日/区间一致，8组True/False相同，仅证明所查缓存。
  301139.SZ RPC仍零价、本地真实；普通股两API存在精确Float64差别，volume逐值相同。
  详见docs/reference/qmt-local-minute-reads.md及两份JSON，未把小差异舍入成相同。
- 候选下载后只读get_local_data，显式count=-1/dividend_type=none/fill_data=False；
  校验真实容器、双时间、整数精度，保留零量和null，不回退RPC。专项/全量、实际Windows
  候选与正常CI/test/PR及生产证据以#550最新记录为准，尚不能当作生产已安装。
- 可信controller v39候选仅增已安装daily-archive的停用Live维护路径：timer inactive、
  任务终态/PID0、原KILL/状态绑定及九peer身份精确保持，不开放其他组件维护。
- Windows Gateway单minute hash与两个消费者必须联合编排；不在自然归档/同步运行时
  改白名单，不使旧消费者新旧hash失配。C盘约3.8–4 GiB，避免大备份/下载；不改QMT恢复。
- 当前Paper2408585/NRestarts2，2 error/1 ended且旧observer仍误报healthy；Live仍停用。
  数据阶段后联合#539/#549，不能因行情fresh或本次软件发布宣布模拟账户恢复。

## 10-30零时：#558兼容基线已生产安装，二阶段选源候选准备中

- PR#573/main2d2d25b正常合并：本地4203 passed/7既有skipped，push CI40901320700、
  test部署40901675631/Deployment7416547828/实际record、PR CI40901985965、Align/
  审计40902213655/40902213646、最终CI40902285908全部通过。
- Tushare current已2d2d25b。正式workflow40904678994、Deployment7417003176、实际
  github/issue558-baseline-20261029-tushare-sync/record.json validate_record三方success。
  ZIP artifact12909577877/digest b136c6fb...一致。规范/控制器v38完全不变，无白名单更新。
- 实际UID983/PID2774543/Invocation6d2333f8...的受限探针捕获运行中MainPID、资源、
  完整环境（含QSYS_CATALOG_SOURCE_ROOT）与UMask0027；真实文件0640、7事件全列相同/
  Arrow schema及CLI守卫先于API/原始同步通过。只写独立审计shadow，真实API/生产写0。
- 23:51验收4552个业务Parquet物理版本、全部受保护unit身份、生产检查点字节完全保持，
  cash-source-policy生产文件不存在，unit仍QMT默认；未人工跑全日任务。timer恢复active/
  enabled，下一自然10-30 17点。代码安装不等于新源已启用或新版本自然验收已发生。
- 辅助准备首次Git archive缺Git元数据被verifier拒绝，改精确main worktree；环境复制白名单
  初漏Catalog source-root在启动前拒绝。原记录/旧目录保留，不重跑CI/业务，不放松验证或
  私有shadow权限。timer暂停后is-active exit3只是已inactive，已读真实属性核验，无重放。
- 二阶段仅准备Tushare显式cash-source参数和Web增量血缘；运行代码/lock不变，N/N-1均为
  已识别独立策略绑定的基线。实际节点unit/选源仍未改，启用前按AGENTS.md §4提交具体
  未来现金范围确认；不再请求已完成八条历史修复授权。模拟/实盘及原KILL保持。
  审计根/data/qsys/var-deployments/issue558-cash-baseline-20261029/。

## 10-29 22:57自然验收完成；#558未来现金候选准备中

- 19:00 Tushare自然run190050-2691078 succeeded，19:40 catalog自然run194003-2702538
  warning/exit0：638字段/0阻断/28既有warning，表10绿2黄、关系7绿。19:55报告所有
  版本/三层绑定/当前输入/真实timer及Invocation检查passed；原13:23失败与关系red保留。
- 20:00 checks自然run200003-2708253 warning/exit0，正确识别638字段已执行且有warning；
  20:10目标消费者报告passed。停用Live无事件及9项到期副本提醒仍存在，不称全业务健康。
  20:30日报自然succeeded。22:57实际两个unit inactive/dead/Resultsuccess/exit0，HTTP
  服务详情/精确自然Run页和关系页200，最新run可见、关系green。
- #561/#562/#568/#570自然验收完成后关闭，开放34项；#540继续剩余数据工作，
  #558现in-progress。#482第一阶段PR#572已合并main ab02992，本地4179/全部CI/test/
  PR/Align/最终CI通过，但生产observer仍34c7b7b/PID3933655，未发布，完整维护语义未完。
- #558新增现金选源候选：QMT原始快照/送转配股保持，Tushare唯一实施cash_div_tax直取；
  缺证据/null/冲突/超时保留候选并拒绝发布。先发布独立策略守卫兼容基线，unit/QMT
  默认保持；二阶段才准备显式flag与增量血缘，避免补偿回不认识新策略的3fac旧代码。
  当前7事件全与Tushare相等；Mac真实收据复放全列相同、append0，原61087行/物理schema/
  b99c9dff字节保持。候选尚未生产安装或启用，最新CI/审查及具体授权以#558记录为准。
  稳定基线全量4203 passed/7既有skipped/2既有依赖warnings，真实installer失败补偿
  控制流程+实际临时文件验证绑定保留（不冒充生产权限/补偿演练）。
  详细候选边界与下一步门禁见docs/plans/dividend-data-recovery.md首节。
- catalog/Web仍ae29a7e、checks0a67a68、Tushare3facceb、controller v38；当前#558候选
  第一阶段节点规格保持；二阶段新增flag前须按精确main审查/备份白名单，不绕校验。
  Paper PID2408585/NRestarts2、Live PID0/原KILL保持；不因软件或自然数据验收解除交易门禁。

## 10-29 17:20自然采证通过；#482告警文案第一阶段候选

- 今天自然Tushare run `tushare-sync-170041-2653775`于17:00:41–17:05:42
  succeeded，20步骤全部成功。17:20只读报告accepted=true，真实UID983、业务Invocation
  ebdd00e36f3d4bcaa481ff2f13385f00；5942证券完整响应、7事件/新增2，5935 empty/7 done。
  报告`issue555-dividend-scope-20261028/next-natural-output/report.json`，business_starts/
  warehouse_writes/api_calls均0。只证明本次自然数据链，19:40/20:00尚待各自验收。
- service-checks已正式安装0a67a68，controller v38，workflow40833203866、Deployment
  7406190491及节点实际validate_record三方成功；真实UID993兼容读取通过，未人工运行
  全日检查。20:00业务/20:10只读观察保持。下文“候选未安装”均为较早快照。
- catalog/Web仍ae29a7e，Tushare3facceb、共享checkout505d7e8保持；原13:23关系批次
  red与failed历史保留。新自然数据改变输入后须重新取绑定证据，不拿17点增量替代三层
  全量验收。19:40业务/19:55只读采证保持，不重跑或reset-failed。
- 维护者认可全系统审计建议后，#482只先准备事实文案：区分timer未启用、任务执行失败、
  临时维护/验收失败；重跑启动和failed列表消失不称业务恢复，午夜未到事件时间不称实盘
  恢复。保持严重级别/边沿去重，未实现有界维护窗口或停用Live完整语义；本项不关闭。
  本地全量4179 passed/7既有skipped/2既有依赖warnings；CI/发布以Issue最新记录为准。
  生产observer尚未改动，先完成代码审查与正常集成，不干扰今晚观察中的实际进程基线。
- #545只读目录扫描发现旧userdata_mini有两条75,497,752字节队列分别10-28/29 15:10
  更新，不能再说目录完全静止；旧agent仍disabled/最后运行10-27，当前Python为现存
  市场进程，具体文件使用者未证实，不因此重启或清理。QMT PID2512/10-29 08:53:54，
  Responding=true；C约3.99GiB/E约98.75GiB，不能把逻辑长度作为可释放物理空间。
- 全部40项Issue已审计更新，#475原迁移natural_acceptance_passed=true和#548安全措施
  完成后关闭；余38项保留独立门禁。#482进入候选实施，其余排期详见#540审计矩阵。
  #539/#549模拟问题和实盘原KILL/停用姿态保持，未清理备份或覆盖数据。

## 10-29 13:42：#561/#568已生产发布，保留一条批次红项；#570消费兼容候选中

- 最终main/test ae29a7e经#565/#567/#569正常合并及全部CI/test/PR/Align/最终CI通过，
  本地4158 passed/7既有skipped。catalog/Web current均ae29a7e；正式workflow分别
  40822371810/40823805986、Deployment7404678256/7404883582及节点实际validate_record
  三方success。controller v37、共享checkout505d7e8、Tushare3facceb及原KILL/Live主库保持。
- 生产人工run catalog-verify-132210-2546373，UID984/PID2546373/Invocation4aa555b4...，
  实际运行中完整unit契约绑定。字段638/0阻断/28既有warning、表10绿2黄、关系6绿1红；
  关系独立failed，任务failed/exit1，MemoryPeak2147901440。60+7绑定有效，旧QA列和
  重复次数全部保留；业务Parquet版本/配置/baseline/KILL/Live主库SHA保持。
- 这验证软件正确拦截已知批次红项，**数据质量尚未全部通过**。限价09:24与昨天市场标记
  20:06不同批次，旧代码同输入同red；不放宽约束、不伪造发布时间或重写业务仅为变绿。
  HTTP估值green/关系red/服务精确Run独立失败步骤均核验；两次页面探针选错列表页已改用
  真实Run URL，没有改产品或重复部署。#566已关闭；#561/#568转monitoring，#540仍in-progress。
- catalog timer恢复active/enabled，19:40自然运行；原17:20 Tushare观察保持，19:55新增
  精确版本/三层绑定/timer触发与invocation只读采证。原绑定8d的#562 19:50辅助timer明确
  被替代，原脚本/请求/失败保留。尚未发生自然结果，不算自然成功。
- 审计根/data/qsys/var-deployments/issue561-versions-r3-20261029/；前两候选失败/拒绝、
  副本与旧制品全保留。r3隔离未捕获live/proc，已以仍loaded精确unit属性+唯一invocation
  journal PID2530575/UID984绑定，无GC默认值或缺失MemoryPeak冒充，未重跑。
- 旧日报UID988读取638/28/0正常。旧service-checks UID993覆盖454/字段读取均通过，但将
  已完成warning误报未执行；#570作为必要数据消费者兼容项实施。候选区分已执行warning与
  真正failed/中断/失败步骤，controller v38候选只允许已安装idle service-checks停用Live
  升级，暂停自身timer并保护九peer；未安装生产。模拟/实盘不恢复，Paper问题仍冻结。

## 10-29 #568关系失败传播修复中，第二候选未激活

- #567/main b215c39经全部CI/test/PR/Align/最终CI通过，复用未变controller v37；
  r2隔离run catalog-verify-115709-2509955字段638/阻断0/既有warning28，表10绿2黄，
  但原始关系是6绿1红，整体仍warning/exit0，后置验收已拒绝激活。此前会话曾未核对原始
  关系而报7绿，已明确更正，不作为证据。60+7版本绑定全部有效，三类旧QA列/重复次数
  保留、生产全部Parquet物理版本保持。catalog timer恢复active/enabled。
- 红项price_limit_daily→market_flags_daily为现有同批次约束：源文件10-29 09:24更新，
  下游10-28 20:06；5653/5570行，matched5570/orphan0/重复0/null0，只有downstream_stale。
  当前生产8d8307e实际函数只读同输入同样red，两函数源码与候选逐字相同，非本轮回归。
  不放宽约束，不伪造按日发布时间，也不为变绿重写业务数据或采未收盘当日。
- #568候选显式返回关系摘要，CLI独立关系步骤，red/gray/必需关系缺失均failed/exit1，
  yellow warning；五类实际CLI/ServiceRun回归和全量4158 passed/7既有skipped通过。
  新制品/新审计根/新run-id验证“正确拦截已知红项”，不把软件验收算数据全通过；正常
  收盘批次仍需自然重验。生产仍catalog8d8307e/Web9727d80，Tushare3facceb、Live/KILL保持。
- r2审计根/data/qsys/var-deployments/issue561-versions-r2-20261029/，candidate-rejected.json
  和old-production-relation-baseline.json留存。#566结果推断已合入但未生产生效，原失败保留。

## 10-29 10:43：#561首次隔离失败，生产未激活，前进兼容修复中

- PR#565/main b112c93经CI/test/PR/Align/最终CI全部success；controller v37已可信安装，
  原v36完整备份、私有控制配置/dispatcher/节点catalog和Web规格未变。两个候选只staging，
  catalog/web dry-run40807820654/40807992728通过，生产仍catalog8d8307e/Web9727d80。
- 真实隔离run catalog-verify-104222-2470972，UID984/PID2470972/Invocationabb992f6...，
  完整unit契约绑定，10:43:05 failed/exit1。旧QA缺新元数据列触发C6异常，随后runner在
  第100行后首次样本路径字符串出现而Polars推断失败。原失败/样本/记录全部留存；生产
  所有Parquet物理版本保持。catalog timer已恢复active/enabled，19:40正常旧版本运行。
- 审计根/data/qsys/var-deployments/issue561-versions-20261029/。前进候选只兼容两QA表的
  精确旧Arrow schema缺input_version，其他缺列/错类型及市场表契约不放宽；runner依据
  显式Arrow schema落结果，增加晚出现样本回归。新制品/新run-id重验，不能重写旧失败。
- 今晨08:58 Paper出现新自然SQLITE_CANTOPEN退出并由systemd自动拉起，当前PID2408585/
  NRestarts2，证据已补#539/#549；发生在本轮生产动作之前，未恢复账户。后续peer核验使用
  当前真实身份，不沿用昨晚634053。Tushare3facceb、Live PID0/KILL及自然观察计划保持。

## 10-29 #561证据版本绑定候选推进（生产尚未切换）

- 维护者再次全权授权继续#540。#561本地候选为表/关系质量元数据加入input_version，
  按实际读集与范围绑定源/目标物理身份，前后防漂移；Web/规范门禁区分当前适用性与历史。
  缺绑定/输入改变为gray待重验，原结果与TTL保留；市场事实不变，旧消费者仍按旧列投影读取。
- 日历API响应单独摘要；分钟日/年选择复用实际query，含覆盖候选/付费manifest和目标freshness。
  保留19:40受控重验，不给Tushare主链追加全量扫描。生产先catalog新证据，后Web读取器。
- 必要controller v37候选只增加原已安装active Web的停机Live维护路径，绑定原KILL/主库/
  稳定绑定，保护八peer并验HTTP；不启动inactive Web或交易核心。专项通过，全量/CI/发布
  以#561最新记录为准。本段是准备快照，不证明生产生效。
- 10:10节点仍catalog8d8307e、Tushare3facceb、controller v36；Live PID0；业务timer与
  17:20/19:50观察timer active。自然结果尚未发生，保持此前#562验收证据，不重复部署旧制品。

## 10-29 01:44：#562正式发布与人工验收完成，等自然采证

- 维护者“继续推进540，我全权授权”下，PR#563正常合并，catalog current现为
  `8d8307e9b2c6cb363facd9beb54dbf7a18d7fa4d`，可信controller v36已安装并留存v35。
  正式workflow40737455712、Deployment7392827014、节点实际validate_record三方success；
  审计根`/data/qsys/var-deployments/issue562-catalog-20261029/`，ZIP digest f965ba12...一致。
- 正式人工批次`catalog-verify-014221-2279566`，UID984/PID2279566/Invocation0dc17780...，
  真实unit契约绑定。session10-28，warning/exit0，字段636/阻断0/既有warning28，步骤warning；
  表级10绿2黄、关系7绿；C1实际114源码文件通过。旧三类QA全部逐值/重复次数保留，
  所有业务Parquet版本、配置/baseline/KILL/Live主库SHA保持。原19:40失败不改、不reset。
- Web990/日报988均用实际current venv只读新记录与表级证据，当前valuation_daily聚合green。
  这清除本次旧红灯现象，**不等于#561未来证据版本绑定/失效已修复**；旧red历史保留。
- catalog timer恢复active/enabled，下一自然10-29 19:40；独立只读采证timer
  `qsys-issue562-catalog-natural-20261029` active，19:50输出本审计根natural-output/report.json。
  原#540的17:20自然采证仍active且未改。尚无自然结果，人工/隔离成功不冒充自然成功。
- #562转monitoring，#540仍in-progress；共享checkout505d7e8、Tushare3facceb及八peer保持，
  模拟/实盘未恢复。下一步#561输入版本绑定与受控刷新，保留TTL、历史失败与全部门禁。
  详细验收及剩余规则见[catalog隔离计划](docs/plans/catalog-verify-production-isolation.md)
  和[#562正式验收](https://github.com/wanlinruo/quant-trade/issues/562#issuecomment-6476359685)。

## 10-29 维护者全权授权继续#540，#562修复与必要控制面准备

- 维护者最新明确“继续推进540，我全权授权给你”，无需重复询问已授权的数据恢复实施。
  顺序仍为数据→模拟→实盘，保持原KILL/交易门禁，不把代码发布当交易恢复。
- #562候选将字段blocking传播到步骤failed/任务failed/exit1，warning传播warning/exit0，
  字段与表级检查独立继续；实际ServiceRun文件正反组合回归通过。
- 必要controller v36只增加catalog-verify停机维护例外：Live loaded/inactive/dead/
  disabled/PID0，原绑定/KILL/状态事实保持；catalog timer inactive、oneshot终态PID0。
  保留精确failed/exit-code非零/Invocation，不reset-failed；保护八peer，其他组件不放宽。
- 代码/CI/test/PR和正式发布证据以#562最新记录为准；以下为当时准备快照，已由上文正式验收覆盖。
  当前生产catalog仍80f7068，保留10-28原失败。#561在本组件完成后继续处理，
  不通过修改历史证据或降低质量规则消除旧红灯。

## 10-29 00:24：八条历史现金修复已执行并验收

- 维护者已明确确认#558八项审阅包。00:22:21持真实写锁重核基线，00:22:54原子替换
  唯一事件表，00:23:21复验通过。61085行仅八个cash_per_share变化，其他值/键/顺序/
  Arrow schema+metadata及owner/group/mode/access ACL保持。生产SHA现df021519...，
  原eab786c3...以独立inode完整备份保留；此批准范围已执行，不再重复请求确认或重放。
- producer/backtest/Paper/Web/checks/digest六真实UID在替换前后均读取通过，替换后
  实际WarehouseQuery全表与候选精确相等。两因子表、KILL、Live主库、checkpoint、组件
  3facceb和共享checkout505d7e8及六peer/原timer完全保持。模拟/实盘未恢复。
- 真实维护PID2250665/UID0/invocation2dbe79ef...，exit0/success；一次性任务已停止。
  首次账号切换辅助失败在requested前退出，保留原记录，修复用新r2 run-id；没有回放。
- 结果见[生产验收](docs/reference/cash-dividend-production-acceptance.md)及#558最新记录。
  审计根/data/qsys/var-deployments/issue558-cash-approved-r2-20261029/，全部备份保留。
- #558仍跟踪未来增量现金选源，另八条null/0保持源值。#540继续等10-29自然业务；
  17:20只读采证timer保持active，脚本不绑定旧事件SHA，已核对无需修改。

## 10-29 零时：现金差异独立验真完成，历史覆盖未执行

- #558 承接 #540 的八条非空现金差异：正式实施公告每10股金额明确除以10后，与留存
  Tushare直取精确一致，QMT八条原值均不同；全部原PDF/元数据指纹已留存。不能用
  容差视为一致，也不推定QMT内部舍入原因。
- 本地候选61085行仅八个cash_per_share变化，其他值/键/顺序/Arrow schema保持，
  Parquet回读及实际现金消费函数隔离探针通过；未上传候选或改生产表。
- 另外八条null/0中，三份公告明确不派现，五份仅列转增；两源原值保持，不由未列现金补0。
  审阅包见[现金独立核验](docs/reference/cash-dividend-announcement-review.md)。
- 本次历史现金覆盖不在此前批准范围，须按AGENTS.md §4明确确认。未来增量现金策略
  未切换；初始窗口仍10-28，八条历史日期均在其前，不扩大checkpoint或重放旧请求。
- 23:54复核明日17:20只读timer仍active，尚无结果；本轮继续未启动业务或恢复模拟/实盘。

## 10-28 自动送配正式验收完成，20:30自然日报成功

- 维护者已明确确认并继续推进。PR#552/#554/#556依次正常合并、CI/test/自审通过；
  生产tushare-sync为`3faccebeb9736486f801ce1c91861b95083d7f4b`，controller v35。
  最终CI40682291567、dry-run40683731604、正式workflow40683959984、Deployment7384688652
  及实际节点record一致success，ZIP SHA与artifact12813541008 digest精确一致。
- 19:01:57首次自然运行因历史目录身份T600018.SH在PUT阶段被拒，原Run190159-2153226/
  invocation146edac390ab41fe9d399654432482fd与5条阻断保留。直取退市2006-10-20，
  修复只排除窗口外非原生历史身份并存scope，不去T映射、不删旧事件；真实完整5941清单
  PUT通过。本地最终4103 passed/7既有skipped/2既有依赖警告。#553控制依赖已验收关闭。
- 新版本**人工验收**Run`200201-2173949`（20:02:01–20:07:06）20步骤全部succeeded/
  exit0，invocation`7d3812657e1d4dcb829919b1097448ff`、实际业务PID2173949/UID983、
  parent2173945与实际unit绑定。User/Group/UMask/查询环境/CPU内存/Nice/IO/沙箱/精确
  写路径现场取证，MemoryPeak3221487616字节，未用辅助unit成功替代业务结果。
- 5941证券完整响应：5真实事件、5936 empty、failed/incomplete0；5条均已入库故新增0，
  事件表61085条SHA仍eab786c3...、全部旧字节保持。checkpoint结束2026-10-28，scope/
  bundle SHA核验通过。今日5570行价格因子与Tushare直取及规范表逐键精确一致，12只/
  336行修复历史样本保持；11张canonical写后对账通过。20:06最新556项质检0阻断，
  原19:02的5项失败记录仍在。不能把本次人工成功称为19点原自然任务成功。
- 正式Windows gateway及两组件key正/负向验证已通过，新增快照实际落E盘；旧分钟/竞价
  C盘根、活动QMT目录/任务/个人key保持。20:22 QMT3788与159个qsys任务文件SHA保持；
  C空闲4565495808字节、E空闲106036125696字节，#545仍需系统盘容量观察。
- 20:30:02–05自然digest-203002-2182508汇总/邮件均succeeded。20:00原service-checks
  为warning：旧Live无当日事件、修复前catalog阻断及存储保留警告，原记录不清、不重跑。
- 原归档/Tushare timer active/enabled。20:53复核Live inactive/PID0、Paper634053/
  NRestarts1、Web3700671、observer3933655、reader1466393保持，KILL未清、模拟/实盘未恢复。
  新增只读timer`qsys-issue540-next-natural-20261029`定于10-29 17:20，在节点观察下一次
  自然任务、scope/完整快照/质检/canonical；不启动业务、调用API或写Warehouse。
  此时仅已安排，结果未发生；输出位于下列审计根next-natural-output/report.json。
- #540继续in-progress：明日自然增量、8条非空现金/8条跨源空值差异、#550/#551和D-23
  约束仍分别保留。下一步先读#540/#555最新验收及节点只读报告，再按数据→模拟→实盘推进。
  Linux最终审计根`/data/qsys/var-deployments/issue555-dividend-scope-20261028/`，前次发布
  `/data/qsys/var-deployments/issue540-auto-release-20261028/`；Windows
  `E:/qsys-private-audit/issue540-auto-release-20261028/`。所有失败、requested和备份保留，
  已成功发布/业务不得重放；本条仅交接文档更新，不需要重复部署未变业务制品。

## 10-28 19点首次自然业务失败，#555前进修复准备（覆盖下文状态）

- PR#552/#554均已合并，main/test f09dcf7；controller v34和tushare-sync组件已正式安装。
  dry-run40675599024、正式40675756482、Deployment7383415419、实际节点record三方
  success，artifact digest与ZIP SHA一致，六peer及Live PID0保持。18:58:58恢复timer
  active/enabled，19:01:57实际自然触发；详见#540/#553最新正式验收。#553已关闭。
- 真实ServiceRun`190159-2153226`于19:03:16 failed，唯一invocation
  `146edac390ab41fe9d399654432482fd`。Tushare事实完成，送配PUT清单被拒，未请求QMT run、
  未写事件、未派生/canonical；原after_sync执行并报告5阻断。原failed/journal/目录保留，
  未重放、未回切或reset-failed。timer仍active，下一自然10-29 17:02:53。
- 根因已实测：5942行/130736字节清单唯一非原生标识T600018.SH，直取主表记录为
  上港集箱、上市2000-07-19/退市2006-10-20/as_of2026-10-28，历史事件0条。
  本地同版gateway也拒绝，Windows原作业目录为空且无run-requested，不是传输容量问题。
- #555为#540直接依赖：候选保留全部原生代码/历史事件，仅按直取退市日期排除窗口外
  非原生目录身份并存scope/SHA，未知或窗口内非原生身份显式报缺；不去T映射当前600018。
  controller v35候选限定PID0/非零exit-code/唯一invocation的failed终态维护，前后绑定
  原终态/KILL/主库/六peer；不清失败再安装。专项通过，全量/CI/test/PR与正式发布待记录。
- 当前事件仍61085条/eab786c3...，Windows正式gateway/脚本与E盘根已实际切换、真实两key
  正/负向验证通过。模拟/实盘未恢复；原自然失败与后续新版本新run验收须分开记录。
  工作详情优先读#540/#555最新评论，不把安装success描述为自动送配业务已恢复。

## 10-28 18点维护者已确认发布，控制面直接依赖准备

- 维护者明确“确认”PR#552合并与正式发布、必要gateway文件、E盘送配根和精确事件表
  写权限启用。PR已合并d56c9ac，自动对齐/审计及最终SHA CI40671319925成功。
- 发布预检发现旧controller仅reader允许Live停止时安装，tushare-sync仍要求Live active。
  #553作为#540直接依赖准备限定数据组件的停机守卫，不启动Live过门禁：Live严格停止/
  disabled、原KILL/主库/绑定及六peer保持，Tushare timer/oneshot均inactive方可安装。
  同时补齐该组件参数迁移的drop-in精确失败补偿，避免旧代码配新参数。
- 此修复仍须正常CI/test/PR再准备精确main控制器。Windows从GitHub读取d56源字节并
  创建版本化控制目录与E盘空根，准备快照时未切正式key、组件或生产事件写入；后续现场
  以#540/#553最新评论为准。原Tushare timer保持active，19点先到则由原版本自然执行。
- Live inactive/PID0、Paper634053/NRestarts1、Web3700671保持；模拟/实盘不恢复。

## 10-28 自动送配候选与17点自然验收（覆盖下文对应待办）

- 维护者明确继续推进#540，并确认Windows数据盘此前已扩容。实测E: NTFS约100GiB、
  空闲106077167616字节；C:空闲4586393600字节，QMT PID3788仍从C运行，活动userdata
  为普通目录。E盘此前已有私有备份。候选将**新**送配快照写独立E盘目录，旧分钟/竞价、
  活动QMT目录、恢复配置及备份不迁移、不清理。#545仍开放，系统盘余量需单独观察。
- 自动送配候选包含完整逐证券快照/固定窗口与SHA收据、两个bundle文件传输、仅追加与
  旧事实冲突整批拒绝、事件成功后才派生及发布因子。首次起点显式2026-10-28，按成功
  导入窗口回看7天，超过31天断流拒绝；不以最后事件日期判定供应完整。仅tushare-sync
  可用hash批准的dividend操作，独立E盘根与旧两个根不重叠，未知送达不重放。
- Windows隔离首轮发现只读句柄fsync报errno9，失败/请求/临时文件保留；修复为可写句柄
  并在R2新目录验收。3只证券返回2真实事件/1空响应，完整快照、重复run和跨组件拒绝通过；
  实际SSH probe/list/get及客户端长度/hash/schema/覆盖/隔离导入通过。QMT3788和159个
  qsys任务文件SHA保持，下载/账户/交易调用0。正式组件key/生产权限/控制面仍未切换。
- 最终本地4067通过/7既有跳过/2既有警告。冻结的Live/Paper代码保存在远端
  `fix/frozen-ops-recovery`（f87babd）；数据候选将对应5文件恢复至main，PR#547关闭未合并。
  CI/测试部署/新数据发布PR继续由#540记录，生产发布仍须精确审批；不得直接发布宽泛
  Windows控制面制品或重启业务任务。详情见[自动送配清单](docs/plans/dividend-data-recovery.md)。
- 原17:00自然同步`170005-2111515`于17:03:22 succeeded，19步骤成功、11表canonical
  对账通过。实际采集UID只读核对今日5570行因子与Tushare直取及规范表精确一致，12只/
  336行修复历史样本保持、事件仍61085条；不是新自动送配的自然验收。17:10原替代分钟
  源探针仅1次调用被40203频次限制拒绝，未重试，时间窗口未知；不算权限拒绝或供数通过。
- 17:14 Live inactive/PID0、Paper634053/NRestarts1、Web3700671保持；KILL未操作。
  19:00同步、晚间质检/日报仍待自然采证。模拟/实盘保持暂停恢复，#540唯一in-progress。
  Linux证据根`/data/qsys/var-deployments/issue540-dividend-auto-20261028/`；Windows实际
  隔离根`E:/qsys-private-audit/issue540-dividend-protocol-20261028-r2/`，首轮在无-r2目录。

## 10-28 16:14 送配历史修复已执行（覆盖下文准备/待确认状态）

- 维护者本会话明确确认#540审阅包6463418320后，等待15:41自然归档终态，再持真实
  warehouse-write.lock，于16:03:44–45完成三表修复；没有发布新组件或恢复模拟/实盘。
  corporate_actions新增661条、合61085条，旧60424条逐字段保持；adj_factors全18368804行
  与规范因子2026全1074139行均仅164个量因子值改变，其余键/列/物理顺序保持。
- 16:07生产全量逐行验证通过，真实backtest/Paper/Web/checks/digest五UID只读沙箱通过，
  全部读取61085事件、661新增及12只/336因子样本，旧/规范对账一致。SSH回执中断后只读
  核对五份节点报告及readers-verified.json，没有重跑消费者验证或写操作。
- 事件候选仅symbol的Arrow large_string与生产string不同：绑定原批准SHA后无损重编码，
  61085行逐值不变，schema匹配。最终生产事件SHA为
  `eab786c3a2de0a300c832a3b53749bcd33f6d7356f9b1ab6b47b28dce0b4dee5`；两因子SHA
  仍为审阅包2773ca...及177557...。原批准文件、转换对应、完整备份和全部失败证据保留。
  三表owner/group/mode/access ACL逐项保持；只收尾本次辅助timer/service，未reset-failed。
- 今日自然归档daily-archive-154113-2086038于16:03:22结束：5570股日/1342297根分钟，
  原质量0阻断/0已知差异，canonical逐键逐字段对账通过，竞价步骤成功。**整体warning**：
  Tushare停牌响应7行少于已有8行，原保护保留8行；差异仅301139.SZ当天S/null记录。
  当前直取退市日期为今天，该股已从今日分钟清单排除；不推断源删除原因、不删原快照。
  [#551](https://github.com/wanlinruo/quant-trade/issues/551)记录口径待核验，排期blocked。
- 16:14旧Live inactive/disabled/PID0、KILL保持；Paper634053/NRestarts1、Web3700671、
  observer3933655、reader1466393保持。7日14个旧分钟分区SHA保持。归档/Tushare timer
  active/enabled；下次Tushare17:00:02，归档10-29 15:41:08。16:12 Windows QMT仍3788，
  四业务任务SHA保持，C盘4579663872字节；没有重启或清理。
- **数据阶段仍未完**：本次仅恢复历史事件/量因子，未来自动送配入口/最小写权限/固定gateway
  协议未接入；候选导出/导入代码虽4061通过、7ebe332的CI成功，未生产发布。8条非空现金
  差异/8条跨源空值差异保留；今晚17/19主同步、17:10已排只读探针和质检/日报仍待自然验收。
  #540唯一in-progress，其他开放Issue blocked，PR#547不合并；后续发布先隔离冻结变更。
- 详细[修复记录](docs/plans/dividend-data-recovery.md)，节点审计根
  `/data/qsys/var-deployments/issue540-data-recovery-20261028/dividend-review/`：apply-result.json、
  applied-full-verification.json、readers-verified.json、final-boundaries.json。存在requested
  的写操作不得重放。代码/备份/历史失败与KILL均保留，不把数据修复说成交易恢复。

## 10-28 送配恢复准备（#540，生产事件表尚未写入）

- 5942只证券的20260910–20261028原生送配只读盘点完成：661条真实事件、5281只空表，
  None/失败0，下载/订阅/账户/交易调用0。旧事件表60424行止9-9，新增键重叠0，合并应61085行。
- 12条送转事件影响现有12只/164行量因子，价格因子不变。14只/17247行真实完整历史的
  实际构建器精确复现旧样本，导入661条后验证旧事件及价格因子保持；规范因子同步验收。
- Tushare29个除权日独立核对：661条送转比例全部精确一致；现金645条精确一致、8条小数
  差异、8条Tushare null/QMT原生0，原值保留，不设容差或填值，不宣称全部现金验真通过。
- 导出保留null、按固定窗口/SHA收据续传、数据先持久化再记完成；导入拒绝不完整事件的
  修复候选全量4061通过/7既有跳过。尚未发布，不把候选修复称为生产自动送配已恢复。
- 三张生产目标完整备份及SHA保持；全量候选文件与审阅包见
  [送配恢复计划](docs/plans/dividend-data-recovery.md)。此前批准不覆盖送配/两张量因子表，
  必须按AGENTS§4取得本次精确清单的明确确认后才覆盖。17:00同步改变基线后重核范围。
- #540仍唯一in-progress，其他事项blocked，PR#547不合并；今天15:41归档及后续自然
  Tushare/质检/日报待实测，不重复安排既有17:10探针。

## 10-28 14:55 数据恢复主线（覆盖下文冲突的旧快照）

- 维护者最新顺序为 **数据 → 模拟 → 实盘**。#540是唯一in-progress；其他开放Issue均
  blocked，PR#547冻结。Paper存活不等于账户恢复，不推进旧Live/内置交易或清KILL。
- 经维护者对#540审阅包明确“确认”，已完成10-26/27原正式QMT通道回补。分钟各5570只，
  分别1342305/1342229行，合11140股日/2684534行；raw与canonical对账通过，覆盖、
  null、重复及原质量门禁阻断均0。竞价72/44只新增8487/5334条，原275270条逐字段保持。
  原年度文件、错误raw及失败记录保留；未改变源值、单位、阈值或D-23裁决。
- 301139.SZ两日原RPC返回有量零价，被原质检拦截；正式get_local_data(fill_data=False)
  返回真实482根，已按精确输入SHA及原分区备份受控替换，其他证券保持。长期采集器缺陷
  由#550承接且blocked；本次维护没有修改生产下载器、gateway或部署新组件。
- 归档timer恢复active/enabled；14:33:44的Persistent补跑14:42:24成功，真实记录
  `daily-archive-143346-2047017`。7日38982股日无缺分钟，竞价无缺，质量0阻断，
  canonical发布9393887行。补跑前后14个raw/canonical分区SHA完全保持。下一自然触发
  15:41:18；今日收盘后的归档/Tushare/质检/日报尚未验收，不用补跑冒充自然增量成功。
- Web/checks/digest三个真实UID和只读沙箱读取通过。14:55旧Live仍inactive/PID0，
  KILL SHA保持；Paper634053/NRestarts1、Web3700671、observer3933655、reader1466393
  均保持。Windows QMT3788/08:53:53启动及四业务任务SHA保持，C盘4872556544字节。
- **数据阶段未完成**：corporate_actions仍止9-9，正式接口已证实001399.SZ/600017.SH
  有10-27送配事件；缺口早于MiniQMT升级，不能归咎本轮升级。下一步核对送配原调度、
  无填充字段映射及精确事件清单，独立准备事件/量因子恢复；不扩大本次分钟/竞价写授权。
  Tushare价格factor与依赖送配的cum_share_factor分别验收。冻结表不算新断流。
- 完整47表分类与来源/消费者矩阵及每次执行证据在
  [#540](https://github.com/wanlinruo/quant-trade/issues/540)。节点审计根为
  `/data/qsys/var-deployments/issue540-data-recovery-20261028/`，关键报告：
  `minute-verification.json`、`consumers-verified.json`、`timer-restored-final-readback.json`。
  不重放存在requested的脚本，不删备份、不清失败历史。

## 10-28 跨日排障与修复准备（覆盖下文对应快照）

- 维护者本轮再次全权授权继续推进并休息。00:37旧Live仍inactive/PID0，reader1466393、
  Paper634053/NRestarts1、Web3700671/NRestarts0保持；Tushare timer active，归档timer
  inactive。未清KILL、恢复旧Live、修改生产业务状态或发送测试通知。
- **Paper进程存活不等于业务恢复**：真实qsys-paper UID只读查得2个error/1个ended账户，
  没有running；error更新于10-26 09:18且错误包含行情。#549已登记，原assess_paper只查
  running而漏掉error，导致健康判断正常。已准备只读判定修复：已生效error账户明确DOWN，
  不改账户或自动重跑；专项50项通过。#540供数恢复与#539 SQLite故障仍分别承接。
- #535已准备连续故障熔断修复：本地KILL落下后锁定本进程，撤单只尝试一次；Redis超时
  记录未知结果并继续critical告警，不退出后自动拉起或自动恢复tick。真实KillSwitch/
  LiveBroker隔离测试覆盖未送达与已送达但回执超时，专项17项通过。没有启动旧Live或撤单。
- 两项合并本地全量4045通过/7跳过，2条既有依赖警告。代码尚未生产发布；CI、测试部署及
  PR最终证据继续由对应Issue与PR#547记录，不能把准备/离线通过说成现场已生效。
- #539当前权限链与主库/WAL/SHM的named ACL正常，真实UID只读可查；原失败栈仍在
  PRAGMA journal_mode=WAL。当前655–656个FD中652个指向Workbench，软上限1024。
  用实际生产PaperStore、真实UID、1024上限及正常GC分别跑空账户/相近容器结构的合成
  三账户3000轮，均未复现，峰值144/142，GC后4；故障根因仍未确定，不猜测改权限或归因。
- #545当前C盘约4.04GB；现有E盘NTFS约100GiB且已有此前64队列备份，本轮没有附盘或
  格式化。“唯一C盘”是旧快照。原审计根未压缩大队列候选0。按既定可恢复流程精确预检
  16个旧代理静态队列，源文件保持，仅E盘私有备份校验后NTFS压缩；先2个通过后再完成14个，C盘已升至约5.23GB；16份E备份和原文件全量复核后由#545
  记录最终结果，不重放有requested标记的步骤。
  原agent仍disabled、旧代理进程0，新QMT仍PID5932/10-27 20:54启动；新版活动目录不动。

## 10-27 21:03 实际Python3.12与跨库GET通过（覆盖20:53快照）

- 20:55只读复查发现客户端已自行换为PID5932，启动20:54:13.3114919；本轮没有发出
  第二次重启命令。既有watchdog20:54运行结果0、四业务任务XML保持；对应时段Windows
  Application1000/1001无匹配崩溃事件，原进程退出原因未知，#543不能据此关闭。
- 新进程恢复登录后重新绑定只读身份/桌面/前台守卫，在新建诊断模型中仅运行一次：
  实际Python3.12.10/pandas3.0.2/NumPy2.4.4，8条协议；本地600000.SH两根四字段返回
  普通DataFrame，000001.SZ空表未补值。下载/KV/账户/交易均0，未验证Panel接口/数值等价。
  [证据](https://github.com/wanlinruo/quant-trade/issues/546#issuecomment-6442527901)。该模型已停止关闭。
- 同一新进程打开原QSYS533_READONLY_20261024模型，源码逐字核对后21:01只执行既有key
  GET一次：返回码0、消息空、19字节合成值精确匹配，save/account/trading均0；该模型随后
  停止关闭。这进一步证明本原模型单key跨此次运行库切换保存，不代表账本/未决委托恢复。
- #544晚间自然验收已完成并关闭；reader/Paper/Web维持原PID与NRestarts，旧Live仍停止、
  KILL保持、归档timer仍inactive/enabled、Tushare timer active/enabled。#540数据缺口保持。
- 最新C盘约4.03GB，刚超过既定4GB门禁，#545空间风险仍在；未删除旧库/备份、未执行
  第二批压缩、未发出额外重启。后续优先做#538同输入精确算法对照、三个Panel接口容器
  专项，再推进#541账本恢复和#542原生事实。仍不激活真实交易。

## 10-27 20:52 晚间自然验收与新模型失败（覆盖下文对应快照）

- #544已关闭：20:00自然checks成功读取Live状态，仍如实报告当日无策略事件；20:30自然
  digest汇总/邮件均success、exit0，定点日志读取失败事件均0。Web当前live-core观测行
  HTTP200、reason=strategy_event_failed，与observer一致。reader仍PID1466393/NRestarts0。
  [最终证据](https://github.com/wanlinruo/quant-trade/issues/544#issuecomment-6442312508)。
  归档缺竞价44只/分钟5570只、原failed记录、#482维护语义与#540缺口分别保留。
- 维护者20:26回复桌面就绪后，已停止并关闭旧诊断模型。20:34在UI选择py3.12、将自动
  追加的嵌套路径纠正为已验证的python312根并确认设置；未出现重启提示，PID1596保持。
- 按指南新增QSYS546_RUNTIME312_20261027，逐字核对无交易探针源码，20:50编译成功；
  20:51仅运行一次被客户端拒绝：“Python版本3.6不匹配Python库路径…python312”。
  无协议输出，不把py312安装/编译成功当作实际运行成功。该模型已停止/关闭；未重跑，
  未进行第二次重启。下一步核对设置持久化与加载时点，不能直接改枚举或覆盖DLL。
- 原四业务任务XML保持，旧agent仍disabled；旧Live/KILL及真实交易门禁保持。20:50
  C盘3997032448字节，再次低于既定4GB重启门禁，不因卡点降低阈值或删除回退副本。


20:53再次只读打开设置，界面仍显示py3.12及精确python312根路径，随后取消退出。
当前进程运行却报3.6，设置展示与进程实际生效时点分开；后续重启须先重新满足容量与
进程/任务守卫，不直接修改枚举或绕过版本校验。

## 10-27 20:24 晚间复核与运行库分层结果（覆盖下文对应快照）

- #546新库安装已完整通过14497个文件SHA、Windows ZIP与Linux正式包一致性、旧库8个
  关键文件保持检查。容量首次拒绝后，只对4个未加载的候选DLL做普通NTFS压缩，文件内容、
  mtime、ACL、身份/单硬链接保持，物理分配实减42343936字节；第二批仅预检，未apply。
  点击前C盘4018573312字节通过既定门禁，15:11仅确认一次客户端下载完成后的原生重启。
- 新客户端自行恢复为PID1596/15:11:47.6215254/session1；20:22仍同PID响应，C盘4008337408
  字节、旧agent仍禁用。路径已指向python312，但**实际3.12运行尚未验收**：复用切换前
  诊断模型的一次运行未取得协议输出，未重复运行。配置枚举0不单独用于推断版本。
  下一步核对实际设置，并按指南新增无交易模型验证；不假设旧模型已自动迁移。
- Windows会话现已断开；20:19停止诊断及20:21设置查看均在输入前被WTS守卫拒绝，
  无input marker、无重启/写配置。不能将被拒绝的停止点击说成模型已停；已知源码只有
  有界只读历史查询，无账户/交易调用。待RDP保持连接并QMT置前后核验，不绕过守卫。
- #544永久reader PID1466393/NRestarts0仍active；20:00自然service-checks完成30步
  （29检查加交易日判定）。数据失败2项为归档缺竞价44只/分钟5570只，策略事件失败为
  旧Live暂停下“当日没有任何策略事件”，不是状态库读取不可用。运行结果failed保留，
  警告含catalog B4.arrival及存储到期；不清failed记录或为通过验收重跑/通知。
- 日线同步19:00自然终态success；20:30日报自然结果仍待采证。#540归档依赖未恢复、
  #541完整账本恢复和#533真实交易门禁保持；#546安装成功不替代实际运行/数据验收。

## 10-27 14:55 原生运行库核验在途（覆盖下文对应快照）

- 维护者本轮明确全权继续推进并准备休息。可恢复的独立运行库安装/设置和一次客户端
  原生重启按#546具体预检推进；旧Live停止/KILL与真实交易的独立门禁保持。
- #541原模型单key跨客户端GET已通过：当前PID5616读回旧进程保存的19字节合成值，
  GET1/save0/account0/trading0、精确匹配。#546已采得当前py3.6.8/pandas0.22.0/NumPy1.19.1
  基线，600000.SH返回2×4 DataFrame、000001.SZ空表未填补。完整业务恢复仍未通过。
- #546正式包在Linux完整通过MD5/SHA、ZIP CRC与路径核验。14:31只点击一次客户端正式
  下载；14:54 Windows已下完整204236998字节包，界面仍“解压中”。**不要再次点击下载、
  将目录存在当作安装通过或直接重启。** 当前进展以#546最新评论为准。
  独立目录`C:/self/qsys-qmt-2.1.33.0/bin.x64/python312`，py36原目录/库/压缩包保留。
- 保存/重启前须完成全部14497个展开文件与正式包摘要核验、旧库指纹保持、客户端与任务
  守卫，且C盘仍至少4000000000字节。当前尚未保存py312设置或重启；原PID5616仍响应。
  节点完整文件核验脚本已准备，详见[执行记录](docs/plans/qmt-python312-runtime-verification.md)。
- #542原生目录元数据新增“沪深京A股”等真实板块线索；过期合约SH16662/SZ15925/BJ0，
  抽样详情所查分类/日期字段均null，未生成历史池或据空集判断覆盖。11次只读查询，无
  下载/KV/账户/交易；该轮诊断已停止/关闭，模型基线源码先备份，后续须重新逐字核对再运行。
- #548记录私有配置转换异常意外回显输入的问题；节点侧改为白名单字段提取、异常仅类型，
  合成失败路径证明原文不输出。长期约束已写AGENTS.md，不在项目记录转载配置或敏感字段。
- #544永久reader仍active/enabled，旧Live inactive/disabled；归档timer继续inactive/enabled，
  Tushare timer保持。晚间自然任务观察待做，不把读库恢复描述为停机期间策略执行成功。

## 10-27 13:10 正式读库与QMT补充资料（覆盖下文对应快照）

- #544已按明确授权完成PR#534合并、控制面升级、正式发布及`live-state-reader`激活。
  main/test当时对齐`711fe0b0ddb2970675e72ccde69fa59ba33ad7ea`；正式workflow
  `40447170350`、Deployment`7349968407`和节点record一致成功。永久服务active/enabled、
  RuntimeMax=infinity，旧临时anchor已退出，原23:51期限已由永久组件接替。
- 实际Web/digest/checks/observer身份及只读沙箱三轮共12次读取通过，主库/KILL指纹保持。
  读回70条历史事件不代表停机期间事件已执行；#544保持monitoring，晚间自然任务仍待观察。
  旧Live仍停止/disabled、本地KILL保留，Paper/Web等原进程与原五项failed记录保持。
  详见[#544正式验收](https://github.com/wanlinruo/quant-trade/issues/544#issuecomment-6433684495)。
- 维护者提供两份QMT补充PDF，评估见
  [资料记录](docs/reference/qmt-python312-supplement-review.md)，#546跟踪运行库核验。
  实测运行时仍为py3.6.8，未保存切换设置、下载py312或重启客户端。第一份为第三方线索；
  第二份明确三个接口的Panel→MultiIndex DataFrame变化，不推广到get_market_data_ex。
- Windows 12:43只读观察仍为10:17启动的PID5616、C盘4931551232字节；不视作长期稳定。
  #541跨客户端GET尚未执行。13:03公告窗口无法成为前台，输入守卫拒绝，无点击或KV调用，
  新辅助任务disabled；待维护者将QMT置于前台并关闭公告再继续原诊断模型，只做既有key的GET。

## 10-27 11:15 停机态读库准备（覆盖下文对应快照）

- #544 新增独立 `live-state-reader` 准备件及仅限该组件的停机安装守卫，
  [方案与审批后步骤](docs/plans/live-state-reader-maintenance.md)。尚未生产安装/激活，
  原临时服务仍约今晚23:51:46到期；准备代码与隔离通过不解除期限。
- 真实生产者/两个只读消费者 UID、合成库和匹配 systemd 沙箱已验证冷库失败、持连接可读、
  新提交可见、SQL及主库/KILL/锁文件写入拒绝、文件替换退出。生产主库/KILL的SHA、mtime、
  权限/归属保持，原五项 failed units保留；失败探针与最终证据分别留存，不是生产故障演练。
- 11:09 Windows仍PID5616/10:17:16，C盘4920266752字节；旧agent任务disabled、
  LastRun仍09:14。只证明该观察区间未重拉起，客户端原生KV/必要输入和长期稳定仍未验收。
- 旧Live停止、本地KILL、归档临时暂停与日线timer保持；未生产发布、未清KILL或激活交易。
  控制面/CI workflow升级的证据bootstrap、正式部署及服务激活须另行完成，不能直接重启旧Live。

## 10-27 00:45 恢复排障交接（覆盖下文对应快照）

- 维护者已明确“按照建议继续推进，完全授权”。当前顺序为保住日线底座、排除独立故障、
  完成最短实盘闭环；全市场分钟/竞价归档恢复后置。旧 Live、KILL、资金与真实交易门禁保留。
- **归档临时暂停**：10-26 23:49 仅 stop `qsys-daily-archive.timer`，enabled 保留，
  Tushare timer 仍 active/enabled。节点重启会恢复归档 timer；未修上游前不能无条件恢复长重试。
- **状态读取临时缓解有到期时间**：`qsys-issue544-state-reader-anchor.service` 使用只读 URI
  维持 SQLite sidecar；真实 checks/observer UID 及只读沙箱读取通过，主库 SHA/mtime/权限不变。
  旧 Live 未启动。辅助服务最长 86400 秒，约 **10-27 23:51 到期**，重启后不自动恢复。
  #544 保持开放，到期前必须复核，不能把它当永久修复。恢复读取也不代表停机期间策略已执行。
- **发现C盘仅余约8MB，容量缓解后新版再次恢复界面，稳定性待观察**：#545在不删除文件的
  前提下，仅NTFS压缩79个静态审计备份，逐文件SHA/大小/mtime/ACL不变、无外部硬链接；
  实际余量升至5548810240字节（约5.17GiB）。不把磁盘风险直接认定为全部崩溃根因。
- #543此前重启后午夜复发。确认容量完成且余量至少4GB后，00:39进行另一次有界重启验证，
  新PID5540/session1/00:39:00.8500849，00:40确认登录后模型研究。未改DLL、配置或自动恢复。
  原四业务task XML不变，原三个UI辅助task disabled。新增只读观察任务
  `qsys-issue543-capacity-observe-20261027`，每分钟取PID/崩溃事件/余量，最多20分钟、25分钟
  任务上限，结束自禁用，不重启或调用交易；其结果须另读，不提前称长期稳定。
- WTS确认session1为Disconnected；23:57编辑器点击在输入前被守卫拒绝，新进程均未执行
  KV/账户/交易调用。待远程桌面重新连接后再操作，不改变RDP/登录配置来绕过前台守卫。
  **跨客户端 KV 恢复仍未验收**，不能把重启成功和旧进程的读回合并为通过。
- 当前明细及精确审计路径见 [恢复排障记录](docs/plans/qmt-recovery-operations-20261026.md)。
  GitHub 运维评论已在网络恢复、精确去重后补记。重试前仍须核对送达状态，禁止盲目重复POST。

> 快照时间：2026-10-22 20:12（Asia/Shanghai）。这是接手入口，不替代 GitHub、节点和机器可读
> 契约的实时状态。执行任何写操作前必须重新核验。

## 10-25 QMT迁移与旧Live暂停（覆盖下文对应历史状态）

- **实盘当前暂停，新版尚未接管**。#533是迁移主线，#535承接旧Live异常退出与启动重试。
  10-24 23:11三次Redis读取超时后，自动急停已写入本地，cancel_all投递再次超时导致退出；
  是否送达/产生券商撤单尚未核清。后续启动前门禁因账户快照和agent心跳过期拒绝运行。
- 维护者明确授权“仅停止旧Live服务”后，10-24 23:36:58只执行一次systemctl stop。
  qsys-live-core.service验后inactive/dead/MainPID0；停前241次重试已留证，unit哈希及原有
  UnitFileState=disabled不变。**不得自行重启旧Live、清除自动KILL或启用新版实盘**。
  停止授权不包含这些操作。Paper在10-25 20:02因SQLite打开失败退出后自动恢复为PID634053/NRestarts1，
  已登记#539，进程恢复不代表模拟事件连续性已验收；Web3700671保持active/NRestarts0。
- 新版2.1.33.0独立安装在`C:/self/qsys-qmt-2.1.33.0`，10-25午间XtItClient PID6004已登录；
  官方py36库安装后实际Python3.6.8、pandas0.22.0、NumPy1.19.1。旧Mini已不在运行，
  原四个Windows任务定义及旧目录保留，原QMT自动恢复仍指向旧目录，不能称其已适配新版。
- #533公开样本600000.SH在沙箱内可读取101根日线；GUI分钟下载显示完成后最初仅11根，
  正式内置download_history_data明确范围补充后取得10-23全天241根。成交量汇总与日线一致；
  成交额原始值差-16由#536核验，未改值或放宽门禁。两个价格指标在沙箱内计算成功，
  仅验证不复权样本上的既有算术，不代表生产复权/PIT、全市场候选、状态恢复或交易已通过。
- 补充正式过期合约列表元数据后，两种ST接口均取得000004.SZ历史ST/*ST区间；
  只证明接口及该样本可用，不证明全市场覆盖。过期合约列表SH16662/SZ15925、BJ空，
  不能当作历史全A股票池或认定北交所没有过期股票。历史限价、股本PIT与状态恢复仍待验证。
- 10-25午间补充：原生财务准备后，股本公告期43条/变动期47条，单样本公告日前后
  查询通过按日过滤；同公告日多事件、公告早于生效及盘中可见性仍需处理。当前沪深A股
  默认查询5225个代码、带历史时间为空，上证50正对照50个，不代表历史全A覆盖。
- #537承接调度：repeat_times=0/1/2/3实测回调1/1/2/3次；ContextInfo自定义标记
  停止模型再运行即不存在，不能充当持久化。未为验证退出客户端/重启Windows。
- #538承接复权适配：600000.SH截短到除权日前，重叠35根前复权价格仍含后续因子；
  301379.SZ送转样本39根，原生等比前/后复权量均等于不复权量。不能直接替代现有
  as_of锚点与独立股本量算法。正式单样本tick补充后，600000.SH有177条早期竞价、
  09:25:10前一条09:25:02记录及3条连续交易对照；只证明历史样本可读，不代表实时时效、
  全市场覆盖或完整单位验收。全部探针已停止，未激活策略交易。
- #538已增加前复权纯算术及原生内存映射，并在实际py36连接600000.SH/301379.SZ
  两组缓存：完整/末根收盘前/除权日收盘前与收盘时分别101/100/35/36根、39/38/22/23根，
  均可进入History，送转前22根量调整、成交额保留。原生日线为UTC+8午夜毫秒标签，
  映射用15:00收盘规则，不能以午夜视作可见。空事件/缺增量不补1；完整单位/事件覆盖
  与全市场仍未验收。现金样本对内置前复权有最高约1.78e-15差异，未抹平。
- 本轮新增多事件测试发现并修复准备核心的Polars单组标量/多组向量末位差异：
  reference_symbol_count必须显式提供实际可见证券组数，未知不默认1。只影响准备材料，
  未进入生产交易。全量/现场/CI与剩余门禁见迁移计划§0.2–0.4及#538，不据此启用实盘。
- 10-25晚间#538追加600036.SH配股日线：一次正式准备后19根，四个as_of场景
  19/18/9/10根、56行六列与实际HistoricalFeed及py36精确一致；成交额原样保留。
  但股票get_trading_dates也是19日，上证指数正对照25日，少了配股停牌期间6日；不能将
  股票列表当独立市场日历证明覆盖。停牌完整性仍未通过，不能补bar或放宽当前覆盖门禁。
- 历史限价stoppricedata在内置查询返回普通日线字段，正式单次下载返回False；当前合约
  限价不能补历史，能力仍未打通。没有据此判断所有正式接口均不支持。详见#533及计划§0.4。
- 10-25 21:51外部供数盘点由#540承接：现有Tushare日线/QMT分钟和竞价数据上界到10-23，
  只查footer/旧运行证据，未重做质量验收。corporate_actions用于累计股本量因子，价格因子
  可直取Tushare不代表全部派生独立。QMT补采失败后仍执行既有质检的代码修复尚未发布生产；
  不把整项任务改报成功、不恢复旧通道，详见docs/plans/qmt-data-continuity-migration.md。
- 10-25 21:35新版进程变为5916，启动20:54:12，不推断原因；弃用旧句柄。维护者解锁后，
  22:09实际调用get_trading_calendar三市场均NameError，ContextInfo同名方法不可调用，
  股票/指数仍19/25日；未取得独立日历或停牌完整性，不以较早“等待桌面”记录作为最新结论。
- #541承接状态恢复：原生只读ACCOUNT返回1条并与私有配置身份匹配，POSITION/ORDER/DEAL
  均空，历史交易明细函数三类查询均NameError；7次尝试/4次返回，下载及交易0。
  空查询不证明券商空仓/无委托或缓存完整；历史/持久化/lot与去重仍未通过，#535撤单结果不变。
  22:48检查点确认账号探针停止、原任务XML不变、临时辅助任务disabled。后续函数名枚举被
  前台守卫拒绝，未运行；详见docs/plans/qmt-inner-state-recovery.md，私有账号不入Git/Issue。
- #537新增独立决策回调守卫准备：按session/run_id及证据有效期拒绝未恢复状态，显式
  校验决策/行情时点；同实例非阻塞拒绝并发/重入，回调前消费检查点，异常或中断后整个实例暂停，其他检查点也不续跑。
  未接原生调度或生产入口，未提供实际持久化/共享锁/证据生产者，生产延迟阈值未设默认，
  不能把离线测试或局部内存去重当跨重启验收，详见docs/plans/qmt-inner-state-recovery.md§6。
- Linux停机审计在`/data/qsys/var-deployments/issue533-20261024-qmt-native-readonly/`；
  Windows源码、原始日志及缓存备份在`C:/qsys/var-deployments/issue533-20261024-qmt-install/`。
  账号、配置、截图和缓存不入Git；恢复/接管前须核对券商真实持仓、活动委托与pending，
  保证单一交易所有者。完整当前门禁及最新现场结论先读#533/#535/#536和
  `docs/plans/qmt-inner-strategy-migration.md`，不复用下文active快照作为现状。

## 先读什么

按以下顺序建立上下文：

1. GitHub 未关闭 Issue 列表，重点看各 Issue 的最新评论；`status:*` 标签就是当前阶段；
2. #137（实盘上线清单）、#330（独立制品与发布总跟踪）、#127（数据治理总跟踪）；
3. `docs/deploy/production-linux-release.md`：生产 Linux 发布规则，以及 10-19 归档修复的发布顺序；
4. `docs/reference/deployment-contract.md`、`deploy/deployment.toml`、`deploy/component-releases.json`：
   机器可读的部署边界与独立组件清单；
5. `.github/workflows/deploy-production-linux.yml`、`deploy-production-component.yml`：实际的 GitHub 门禁；
6. `deploy/linux/qsys-production-deploy-entrypoint.py`：节点最终执行与代码回滚逻辑；
7. `docs/deploy/linux-core.md`、`docs/deploy/windows-node.md`：节点实况和约束。

发生冲突时，优先级是：维护者最新明确指示 → GitHub Issue 最新记录 → 当前 workflow/
节点入口和 manifest → 本快照 → 其他历史文档。不得用旧文档覆盖维护者的新要求。

## 10-22 20:12最新交接（覆盖下文历史快照）

> 20:38补充（#122/#508/#515）：维护者明确确认应急入口及SSH维护窗口后，Windows
> 已新增`PerSourceMaxStartups 3`；全局10:30:100、LoginGraceTime120、密码/公钥yes均保留。
> 节点恢复保护先行；首次Get-ScheduledTask既有WMI错误拦在写配置前，失败证据保留，改用
> 任务文件核验后切换成功。Mac/Linux连接、Redis PONG、原Windows5业务进程/4任务/keys与
> ACL/boot保持、Live3385058/Web3448094/worker1300978保持通过；临时apply/rollback任务已
> disabled，原配置备份保留。Windows审计`C:/qsys/var-deployments/issue508-20261022-ssh-preparation`。
> 后续混合probe/list发现Windows复用通道重复首次响应，**两次相同probe不能证明协议正确**。
> #515改为每次操作独立连接并拒绝响应操作错配；正式发布/真实混合文件取回和自然验收以
> #515/#508/#475最新评论为准，不用下文“复用probe通过”证明混合协议已通过。

- main/test已对齐`b760b5f91eb0ff00e8737ed90e627c2a1f4557da`（PR#513）；共享checkout仍
  `505d7e885e7d98154c1d83cc150eaec59b4f6f7c`，入口v31。15/15独立部署数量不变，#330未关闭。
- **#485/#506/#492/#469/#512本轮已关闭**。归档15:40自然6步骤完成，18:15审计通过，
  canonical当时1341933行逐键逐字段对账通过；晚到新股缺口另由#475/#512承接。
  Live四张journal检查已提前至停旧/marker之前；hosted39765323139真实权限拒绝与连续性通过，
  共享正式39765540832/Deployment7250125728/实际validator三方success。
- Web current `b760b5f`，正式39775105208/Deployment7251627559/实际validator三方success。
  新PID3448094，UID990/GID982，仅私有组及observers；runs的47目录/769文件全可读不可写。
  Workbench access/default ACL已补，owner/group、worker/Paper合法写者与原事实保留；
  隔离真实SQLite/WAL/草稿/入队与worker领取取消通过，未写生产测试队列。Live3385058、
  worker1300978未重启，四个关键页面200。审计`issue492-20261022/production-acceptance.json`。
  Web既有Windows只读key缺失仍由**#511**承接，不能称该入口已验收。
- Tushare/archive current均`b760b5f`，分别正式39773504561/Deployment7251378853、
  39775472006/Deployment7251684725，workflow/Deployment/实际validator三方success。
  **#508/#475仍在进行**：Windows无效登录挤占MaxStartups已由精确服务端事件证实；
  有限重试及0700私有SSH multiplex已发布。Tushare实际两次probe复用同socket并清理通过，
  archive20:08实际probe仍在首次握手连续reset，客户端修复不能代替#122服务端治理。
  未改密码登录、个人key、Windows SSH配置、RDP/Autologon/QMT恢复。
- 17:00/19:00 Tushare自然任务失败记录保留；19:00真实raw已到301718.SZ的241行，
  但取result.json失败阻断canonical。#512已修复raw/canonical双重存在判断。
  **维护者本会话明确批准“更新该分区并运行质检”后**，持warehouse写锁并重新核验hash，
  原子更新10-22唯一canonical分区：1341933→1342174，只增该股241条，旧行改动0/删除0，
  owner/group/ACL与原备份保留。审计`issue512-20261022/{review,publication}.json`；
  此次特定授权不扩展到其他数据覆盖或删除备份，不切换D-23回测分钟源。
- catalog实际独立根为**`/opt/qsys-data/catalog-verify/current`**，current仍80f7068。
  19:40自然任务failed确因上述241条canonical缺口；获批修复后20:06–20:08实际unit复验
  exit0：636指标/阻断0/既有警告28，12规范表10绿2黄0红0灰。人工复验不改称自然成功。
  原三张质检表历史与冻结基线保留，当前Web/日报读取原failed及新warning共14条唯一记录，
  样本可读/结果只读。`issue469-20261021/post-repair-audit-2026-10-22.json`，原自然审计不覆盖。
- #495明日10:00/10:05自然dry-run待；#488 Redis5强制只读、#482通知语义、#511及
  #475/#508/#122仍未解决。Live仍c741c5f/3385058/重启0、1万元/live/true，marker及旧备份保留。

## 10-22 17:30历史交接

- **#497/#499已关闭，15/15 manifest组件已独立生产部署**；Shadow保持inactive/enabled/live/true，
  reboot-drill保持dry-run，不能称全部业务激活或#330完成。逐项current清单：
  `/data/qsys/var-deployments/issue497-20261022/all-component-currents.json`。
- main/test与生产共享基线`c741c5f7871eef01ab4a01bbce9325ec84ee085d`，固定入口v31。
  Live current同SHA，User/Group=qsys-live-core（UID976），PID3385058/NRestarts0，包内入口，
  WorkingDirectory=/；仍1万元/live/true，严格preflight16/16。Web/digest/observer/checks current
  `06cb7c1`；Shadow current`1e7fd0e`；其余current见清单，不用旧列表覆盖它。
- Live重试dry39753936011、正式39754118067、Deployment7248389752及实际record validator
  三方success。第一次39753509764因缺空live_rejects目录失败，自动补偿到共享入口；失败记录保留。
  #504直接脚本导入修复已通过PR#505及正式39752058392发布；#506承接目录检查提前到停旧前。
- 稳定marker `/etc/qsys/components/live-core/state-binding-v1` **已激活并必须保留**。最新state为
  `/home/ubuntu/qsys/var/live-core/var/live-state.sqlite3`，kill/lock/workspace也在该私有根。
  共享补偿入口同读最新私有状态，**不得移除marker或复制旧库覆盖新事实**。原库未移动或改symlink，
  与停旧一致性备份逐值相等；新库保留63事件/63策略记录/2历史成交，历史行无丢失/改写。
- 四个真实生产消费者已自动切读新库/kill，各自账号对主库及父目录只读，9 sessions/0pending。
  Live仅四张journal目录可写；完整配置不可读，旧state/Workbench/runs/日线不可写。
  证据`final-consumers.json`、`final-state-continuity.json`在issue497审计根。
- 分层证据：hosted真实安装器/代码补偿/部分成交连续性39739215169通过；生产第一次真实失败补偿
  与重试成功分别记录，不能把失败workflow写成成功。没有生产故障注入或重复交易实例探针。
- **#475 17:00自然任务失败**：17:02–17:05更新主数据/派生后，301718.SZ分钟补采Windows SSH
  握手被reset（rc255），收敛入口exit1。发生于Live切换之前，不归因于Live部署；失败journal保留，
  不reset-failed、不造分钟。19:00自然重试/19:15采证仍按既有timer，未手动恢复数据。
- #485今日15:40自然任务/18:15审计、#469 19:40/19:50、#495明日10:00/10:05仍须据实际证据
  收口；#488 Redis强制权限、#492 Web Unix权限、#482维护/异常通知区分继续保留。
  #137首笔自然费用仍待。#330以这些实际剩余项推进，不因15/15计数关闭。
- 本轮普通发布明确授权仍有效，不扩展到交易开关、Windows重启、生产故障注入或删除备份。

## 10:52历史快照（以上述最新交接为准）

### 生产版本

- 共享checkout：`98fff8b837a08b21acb1ff9826a154a50df704e4`（#444），干净；固定入口v30。
- 独立Web current：`34f9cf647926153982178de69fddb803c93653ac`（PR#471，#463），既有回退副本保留。
- Windows live_app（执行代理）与paper_app（行情网关）仍为`43f3f81`（#283）；本轮只新增
  专属取数/只读基线forced-command入口，未重启QMT/代理、未改任务XML/登录与恢复配置。
- catalog/limit-up-shadow `80f7068`、observer `dfd65bf`，checks/storage `b48e84b`，worker `3c182a7`；
  digest/paper `987175e`，tushare-sync `2e89e66`，daily-archive `e005bab`，premarket-limits `37bb3c4`，
  shadow-core `6e4393a`，reboot-drill `57562f4`。Web仍`34f9cf6`。
- **14/14个manifest目标已有独立制品与生产单元**；Shadow仍inactive/enabled/live/true，
  reboot-drill仍--dry-run，不能称全部业务激活或#330整体完成。catalog的既有独立根目录为
  `/opt/qsys/catalog-verify/`，其余在`/opt/qsys/components/`，计数以manifest为准，不只glob后者。
- 最新现场current清单：`/data/qsys/var-deployments/issue495-20261022/all-component-currents.json`。
  分层验收见`docs/reference/component-acceptance-matrix.md`与#330最新记录，所有历史副本保留。

### 实盘（#137）

- 仍为1万元实盘上限，未改资金/交易开关；Live Core PID1748883，启动于10-19 18:21:47，
  本轮所有组件发布及#444共享发布均未重启它。组件发布前后严格preflight通过。
- 10-20 09:25:10竞价事件completed，09:28只读采证无错误；首笔自然股票费用/入场成本仍待，
  #137保持monitoring，不用零成交代替费用验收。
- #433停机闸只读状态与布局已发布；三处均有效解除才显示解除，过期/异常立即未知。
  来源默认折叠、两级导航紧邻。#448服务页延迟、#449窄屏SVG溢出均已发布验收关闭。
- #444实际安装unit显式--dry-run，真实交易日分支exit0、拒绝重启Windows；timer恢复正常，
  failed units=0，旧失败journal保留。实际重启演练仍未授权。

### 本轮迁移收尾与未决项

- #463/#476/#479/#487/#490/#493已关闭；盘前10-22 08:58/09:15/09:24三次自然任务成功，
  09:35采证通过。5655条今日限价直取，QMT校验mismatched0/missing41如实保留，不称全覆盖。
- Paper #490与必要日报读取器联合发布均为`987175e`，各自三方success；Paper实际私有UID、
  supervisor+2workers，MainPID3011011、重启0。10-22两个运行账户开盘/竞价各2项completed，
  09:43采证healthy、Web200、日报可读2条真实投递账；不能据此代替维护者外部收件验收。
  原账户/订单/成交事实保留；Workbench保留原owner，Paper精确named ACL，没有加入workbench组。
- #493 Shadow正式39704790276/Deployment7241246964与7241250075/实际validate_record三方success。
  独立私有身份/配置/状态已生效，仍inactive/enabled/live/true；旧状态/kill/其他peer保持。
  隔离真实初始化与当前消费者显式新路径只读通过，不等于生产启动/自然策略事件或切读路径。
  未来启用需另行明确授权，并联合切换实际生产消费者，不能为验收改成shadow/false。
- #495 reboot-drill正式39712705553/Deployment7242347709与7242350244/实际validate_record三方success。
  实际私有unit保持--dry-run/readonly-baseline；Windows专属key可读基线、shell/SFTP/额外命令拒绝。
  原授权/ACL/boot/关键进程/任务XML保持，未执行重启或外发测试通知。隔离真实基线、Web/日报
  新旧记录只读与实际生产入口交易日门禁通过；**timer已恢复active/enabled**，原定义不变。
  status:validation：10-23 10:00首次新版本自然timer待，10:05节点只读采证已安排。
- #485 daily-archive current`e005bab`，正式39642942325三方success；6步骤真实任务成功，
  7天质检0阻断、canonical9,387,766行逐键逐字段对账及当前消费者通过；10-22 15:40自然任务待，
  18:15只读采证已安排，不能提前关闭。
- #475 tushare-sync current`2e89e66`，真实19步骤/限权Windows取数/当前消费者通过；
  10-22 17:00/19:00自然任务及19:15采证待。#469 catalog当前`80f7068`，19:40任务/19:50采证待。
- 下一主项 **#497 Live Core最后独立迁移**：生产仍共享`98fff8b`/Ubuntu，PID1748883保持。
  当前只做方案/依赖与隔离准备，不在交易时段顺手重启；先联查Web/日报/observer/checks的
  live-state及kill/preflight/共享journal写者，停止旧生产者后再取最新一致性状态，防止漏订单/成交。
  现有14组件通道要求Live身份不变，不能关闭全局peer保护或借其他组件发布绕过它。
- #488：Redis5经无密码loopback隧道访问、无ACL，代码只GET不等于强制只读；不擅自升级/重启Redis。
  #492：Web既有Unix workbench组还可写var/runs，unit沙箱阻断不等于Unix权限收敛，待单独修复。
  #482运维通知维护/失败区分仍未实现，不宣称全部异常告警根因已解决。
- #485/#487/#490/#493/#495证据根为`/data/qsys/var-deployments/issue<编号>-20261022/`；
  #473首次缓存权限失败、#495首次timer门禁拒绝等证据均保留。新失败先摘要/定点修复，未变CI不重复跑。

### 数据恢复历史证据（10-20 01:24快照，当前状态以上文为准）

- 10-19 归档恢复：#434 运行目录、#438 退市日、#440 未收盘候选问题均已修复并发布。
  10-20 01:13:47–01:16:47 手动归档成功，按最近已收盘日 10-19 执行；竞价候选 195 组、
  分钟 33,381 组全部已齐，6 个交易日跨源校验 0 阻断。canonical 10-19 已发布；没有请求或
  写入未收盘的 10-20 数据。生产恢复前保留 20 个分区备份及 SHA-256，审计目录
  `/data/qsys/var-deployments/issue440-20261020/`，代码回滚点 `c328b8c`，数据不随代码反向恢复。
  本次仅发布 linux-data-jobs，Live Core PID 1748883 / 启动时间 10-19 18:21:47 保持不变。
- canonical 10-19 与原始分钟线均为 **1,340,844 行 / 5,564 只**，重复键 0；写后对账
  source_only / target_only / mismatched 均为 0。旧 canonical 分区、原始竞价和分钟文件 hash
  未变，20 份备份完整。已知 D-23 未结，不切换回测分钟源。
- catalog-verify 01:17:22–01:18:22 成功，无 OOM：636 条字段结果、阻断 0、既有警告 28；
  支持的 12 张规范表为 **10 绿 / 2 黄 / 0 红 / 0 灰**，7 条关系全绿。
  黄项如实保留：名称区间 246 个已知问题；分钟 8 个非 240/241 根标的日。
  其他未覆盖表仍可灰色，不能将本结果表述为全仓库已验收。
- service-checks 按 10-19 业务日回看：01:18:44–01:19:29，28 项、数据失败 0、策略失败 1；
  catalog 两项旧失败显示 repaired，10-19 早盘 STALE_QUOTE 保留，存储保留告警保留。
  使用临时最小配置禁用额外告警发送，随后删除临时配置；归档与质检 runtime drop-in 均已移除，
  实际 unit 与执行前逐字比较一致。没有 reset-failed 或改写历史。
- 当前独立 Web 与日报的实际账号/venv 均能读取 15 条新旧记录，identity 无重复；Web 归档
  详情已消除启动失败 banner，服务/实盘/回测/表页均 HTTP 200。16 项实盘只读检查全通过，
  当前空仓 / 活动委托 0、三处停机闸未生效、启用资金仍 1 万元；systemd failed unit 为 0。
- **#442（P2 / in-progress）**：已实测确认持续更新的 live_equity 使全仓缓存失效，重复扫描
  约 19 亿行分钟数据。修复改为按表精确缓存、后台统计与明确的待更新/失败提示，见
  `docs/reference/data-catalog-latency.md`。本条记录代码推进状态，生产激活与实际时延以
  #442 最新发布证据为准；不能把本地测试写成生产已经解决。

### 在途 Issue

- #330仍为总跟踪：14个manifest组件已独立部署，#497承接Live Core；#485/#475/#469及#495
  保留各自自然验收，#488/#492保留残余权限，不因计数完成提前关闭总项。
- #137/#126继续自然交易费用和30日容量观察；#123/#122/#283/#138/#250按维护者排期。
- #304/#234/#139/#142/#143保持各自外部/口径阻塞，不擅自购买、删数据或更改认证入口。
- 历史数据恢复#434/#435/#436/#438/#440、页面#442/#433/#448/#449、参数#444已闭环。

### 本轮授权与证据

维护者明确指示“全权授予你部署和发布”，本轮据此完成 #440 发布及 10-19 数据恢复。
发布 PR #441 由 Codex 代行逐文件自审；test CI 39291429145、测试部署 39291676091、
PR CI 39291812341、生产 dry-run 39292039046、正式发布 39292155034 均 success。
GitHub Deployment 7179993822 success，节点 `issue440-20261020-release-linux/record.json`
经实际 validator 校验成功，三方一致后才启动归档。本轮没有故障注入、删备份、改资金或交易开关。

以上 SHA 和健康状态会变化。接手时至少重新查看 Issue、Actions、远端分支和节点只读状态。

## 不可擅自跨越的授权边界

- 本轮普通部署与发布已有维护者“全权授予”明确授权，执行前仍核对精确候选、受控 workflow 与现场门禁；该权限不扩展到故障注入、交易开关或不可逆数据处置。
- 未获得维护者明确确认，不得执行生产自动回滚故障注入演练。
- 不能仅凭“继续”“按建议处理”或本交接文档推定超出现有明确授权范围的新许可。
- Linux 与 Windows 都必须保留维护者的密码登录能力。
- 不得关闭 `PasswordAuthentication`，不得删除个人 SSH key，也不得更改 Windows
  Administrator 密码、RDP、Sysinternals Autologon 或 QMT 自动恢复配置。
- 不得把密码、私钥、token、完整配置或其他秘密写入 Git、Issue、Actions 日志或交接文档。
- 不得把代码回滚扩展成数据/schema 自动反向操作。

## 只读接手检查

这些检查不会授权后续写操作：

```bash
git status --short --branch
git fetch origin main test
git rev-parse origin/main origin/test
gh issue list --state open
gh run list --workflow deploy-production-linux.yml --limit 5
```

Linux 节点只读检查应确认生产 SHA、工作区、监控、health 和密码认证状态；不要在检查命令中
打印配置内容或任何 secret。预期快照是：共享生产 `98fff8b`、独立Web `34f9cf6`、入口 v30、工作区干净、
`qsys-live-core` / `qsys-monitor.service` active、`8420/healthz` 为 200、`PasswordAuthentication=yes`。

## GitHub 与节点名称

- Workflow：`Deploy production Linux`；只允许 `workflow_dispatch`，不会因 `main` push 自动发布。
- Environment：`production`，部署分支策略仅允许 `main`。
- Variables：`PRODUCTION_DEPLOY_HOST`、`PRODUCTION_DEPLOY_USER`。
- Secrets：`PRODUCTION_DEPLOY_SSH_KEY`、`PRODUCTION_DEPLOY_KNOWN_HOSTS`。
- production forced command：`/usr/local/libexec/qsys-production-deploy-ssh`。
- production entrypoint：`/usr/local/libexec/qsys-production-deploy-entrypoint`。
- production entrypoint config：`/etc/qsys/production-deployment-entrypoint.json`。
- production records：`/data/qsys/var-deployments/github/<run-id>/record.json`。

只记录名称，不尝试读取或回显 secret。部署 key 轮换只能替换带
`qsys-github-production` 标记的授权行，不能影响其他登录方式。

## 交接完成判据

接手者应先核对：当前生产 SHA、最近发布/回滚节点记录、服务与 health、Windows 心跳，
以及密码登录保留要求。信息不一致时停止写操作，先更新 Issue。
