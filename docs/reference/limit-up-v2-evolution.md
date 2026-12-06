# 预测打板引擎自适应进化体系技术文档（`limit_up_v2`，Issue #780）

本文档记录 `qsys.research.limit_up_v2`（Phase 1–4）的技术架构、数据契约、交易微观结构仿真口径、自适应融合与不可变影子赛马场规范，与当前实现逐项对齐。

> **安全与发布边界**：本体系已随 `#780` / `#785` 接管生产 Web「AI 涨停」页面与每日 19:35 定时任务（`qsys-limit-up-arena.timer`），旧版 `#212` 影子服务已彻底退役。本体系仍**完全隔离于 Paper 模拟盘与 `live-core` 实盘交易链路**，不生成 `strategies/` 实盘策略文件；所有 Champion 切换须经维护者显式审批。

---

## 1. 模块总览

| 模块 | 阶段 | 职责 |
|---|---|---|
| `src/qsys/research/limit_up_v2/features.py` | Phase 1 | 双池独立建模（`continuation` / `first_board`）与 81 维 DuckDB SQL 特征物化 |
| `src/qsys/research/limit_up_v2/outcomes.py` | Phase 2 | 双入场（夜市排板 / 竞价限价）× 双退出（`next_open` / `two_stage_limit_hold`）反事实标签器 |
| `src/qsys/research/limit_up_v2/models.py` | Phase 2 | 指数时间衰减四头多目标 GBDT 专家、收益头原生 TreeSHAP / 扰动逐票归因与 `RegimeGate` |
| `src/qsys/research/limit_up_v2/evaluate.py` | Phase 2 | Purged Walk-Forward 四组消融对照、100% 并发槽位约束、Moving Block Bootstrap 与 `TEST`+`OBS` 双检裁决 |
| `src/qsys/research/limit_up_v2/ensemble.py` | Phase 3 | 对称归一化 Hedge / EWA 在线专家权重更新与分歧度不确定性惩罚 |
| `src/qsys/research/limit_up_v2/arena_store.py` | Phase 3 | 独立不可变 SQLite 赛马场账本（哨兵表防误指、`journal_mode=DELETE`、`BEGIN IMMEDIATE`、槽位唯一索引、`mode=ro` 只读） |
| `src/qsys/research/limit_up_v2/arena.py` | Phase 3 | Champion vs Challenger 前瞻打分、真实收益回填、历史 Hedge 权重与 PSI 漂移计算、Bonferroni Block Bootstrap 晋级提案器 |
| `src/qsys/research/limit_up_v2/briefing.py` | Phase 4 | 基于历史 Champion 快照与严格 PIT 回撤的隔夜决策简报及完全结算日复盘账本 |
| `scripts/research_limit_up_v2.py` | Phase 1-2 | 离线 Walk-Forward 消融研究入口 |
| `scripts/limit_up_arena_cli.py` | Phase 3-4 | 影子赛马场注册、打分、观察、晋级评审、人工审批、简报与复盘 CLI |

---

## 2. Phase 1：微观特征契约（81 维）

在 `#210` 既有 56 维基础特征之上，接入仓库已落库的 4 组微观数据（其中 `limit_list_daily`、`moneyflow_daily`、`bar_minute_1m` 纳入日常同步/归档链路，`industry_membership` 通过独立回填脚本维护）：

1. **封板质量组（`limit_list_daily`，7 维）**：
   - `limit_times`、`open_times`、`first_seal_minutes`（兼容 `#669` 实测 5 位 `HMMSS`、6 位 `HHMMSS` 与哨兵 `"0"` → `NULL`）、`fd_to_amount`、`fd_to_float_mv`、`is_one_word_today`、`seal_strength_rank`（严格限定在 `limit_type='U'` 封板股内排名，排除炸板股 `Z`）。
2. **筹码资金流组（`moneyflow_daily`，6 维）**：
   - `net_mf_amount_ratio`、`large_net_amount_ratio`、`elg_net_amount_ratio`、`net_mf_3d_ratio`、`net_mf_5d_ratio`（按 `v2_sessions.session_idx` 连续交易日索引计算）、`retail_vs_main_divergence`。
3. **题材共振与身位组（`industry_membership` 申万 L1/L2，8 维）**：
   - `l1_limit_up_count`、`l2_limit_up_count`、`l2_broken_board_rate`、`l2_advance_ratio`、`l2_max_limit_times`、`height_gap_to_sector_leader`、`l2_amount_market_ratio`、`l2_prior_limitup_premium`（通过 `lag(dt) = prev_session_dt` 校验连续交易日）。
4. **日内微观形态组（`bar_minute_1m`，4 维）**：
   - 严格按规范两级分区 `year=*/date=YYYYMMDD/part.parquet` 做日期剪枝读取，按市场事实时间 `ts` 切分 `10:30` / `14:30`（同时约束 `visible_at <= 15:30`），VWAP 按真实成交额口径 `sum(amount) / (sum(volume) * 100)` 计算；通过 `connect_warehouse_query()` 遵守 `QSYS_QUERY_*` 内存预算。
5. **分池边界**：
   - 严格要求 `daily_flags.is_limit_up IS NOT NULL`：`true` 进入 `continuation` 池，`false` 进入 `first_board` 池，未知状态直接排除。

---

## 3. Phase 2：交易微观结构仿真与多目标专家

- **双入场口径**：
  - `overnight_limit_queue`：全天一字板（`low >= limit_up - 0.005`）判为不可成交；非涨停开盘按集合竞价价格优先以 `open`（0.01 元取整）成交；涨停开盘后炸板按 `limit_up` 成交。
  - `auction_limit_gate`：拦截涨停开盘及超出 `[gap_min, gap_max)` 标的；优先 09:31 分钟线成交（可通过 `require_minute_entry=True` 禁止缺分钟回退）。
- **双退出与极端风险处理**：
  - `next_open`（跌停开盘顺延，不把退出日盘后下跌计入 MAE）与 `two_stage_limit_hold`（11:25 红盘未封板卖 / 14:25 强制要求 `ts >= 13:00` 下午分钟线，缺失时显式走日线收盘回退）；
  - 计入 A 股手续费、滑点、除权除息权益口径 MAE 与持股 ≤ 1 月 20% 短线红利税、T+1 `is_st` 检查；
  - 仅在持仓真实走满 `max_hold_sessions=15` 且仍跌停锁死时执行 `forced_mark_to_market`（保守折价）；因仓库数据末端截断而未平仓的持仓保持 `window_end_unclosed`，绝不提前固化。
- **Purged Walk-Forward 与双检裁决**：
  - `purge_before_cutoff` 剔除跨截止日及退出日未知的已成交样本；VALID 门控选参前先按 `TEST` 起点二次 purge；
  - `build_verdict` 强制要求 `TEST` 与 `OBS` 双区间存在且通过、`not frozen_policy.fallback_used`、按限槽后成交数校验 `min_obs_fills`，并经 Moving Block Bootstrap（block=5）验证。

---

## 4. Phase 3：自适应融合与不可变影子赛马场

- **Hedge 在线专家调权与 PSI 漂移**：
  - `score_arena_day` 对多专家集成包从账本读取 `exit_date < prediction_date` 的已全部闭环历史观察日送入 `OnlineExpertWeighter`（对称归一化损失 + `min_weight=0.05` 下限），并计算专家分歧度 `disagreement_std` 扣减 `utility`；
  - 当模型元数据包含 `drift_reference` 时，实时计算全量合格池 `p_close` 的 PSI 写入 `drift_psi`。
- **前瞻时点、防误指与并发安全**：
  - `ArenaWriter` 启动前检查 `arena_meta` 哨兵表，拒绝打开任何非 Arena 既有 SQLite 库（防误指交易库）；零待写回填时延迟构造 writer，避免无谓写事务；
  - `score_arena_day` 拒绝 `generated_at >= target_session 09:15` 的事后快照，并在交易日历存在时校验 `target_session` 为严格下一交易日；漏跑的前瞻批次超过截止时点后不可补建；
  - `backfill_arena_outcomes` / `backfill_arena_outcomes_detailed` 启用严格完整性门禁（`strict_completeness=True`）：以权威 `trading_calendar` 为准，逐键校验日线、直取限价、ST/停牌/退市状态、分钟线检查点及除权送配一致性，按池别对齐标签（`first_board` 用 `is_first_board`，`continuation` 用 `is_limit_up`），绝不固化 `window_end_unclosed` 或任何缺数/未决状态；采用 SQL 端过滤未结算键 + 有界批次短持共享锁读取 + 锁外内存仿真 + 单次 `BEGIN IMMEDIATE` 跨模型原子提交，避免长持 `warehouse-write.lock` 影响 19:40 `catalog-verify`；
  - `qsys-limit-up-arena.timer`（工作日 19:35 CST）运行 `score-daily`：先解析交易日历（休市跳过）→ 独立执行有界历史已结算回填（不受当日涨停名单延迟阻断）→ 等待当日 `limit_list_daily` 就绪 → 幂等发布当日隔夜前瞻评分；
  - PIT 观察日统一转换至 `Asia/Shanghai` 本地日期比较：同日晚回填的历史结算对同日评分的 Hedge 历史严格不可见，于次一交易日起生效；`replay-score` 写入独立按日旁库并使用当前 warehouse 重算特征，主库统计与晋级始终只读原始前瞻账本；
  - `arena_models` 通过槽位级部分唯一索引 `WHERE role = 'champion'` + `BEGIN IMMEDIATE` + 条件 `UPDATE` 彻底杜绝并发双 Champion；
  - `approve_promotion` 在数据库事务内强制复核双方同槽位、≥ 60 个前瞻闭环日、≥ 30 笔成交、Bonferroni Block Bootstrap CI > 0 及全部 checks 为真，才原子切换 Champion。

---

## 5. Phase 4：隔夜决策简报与每周误差复盘

- **`briefing`**：严格基于 `prediction_date` 当时记录的 `model_role='champion'` 快照与 `observed_before=prediction_date` 的 PIT 20 日回撤生成（冷启动缺历史回撤时默认 0.5x 保守仓位，`freezing` 一律强制 `NO_TRADE` + 0 仓位），后续晋级或回填不改写历史简报。
- **`error-ledger`**：仅统计已全部闭环结算的观察日（默认仅汇总历史 `champion` 快照，不混入未晋级 Challenger），输出 Top-K 范围内的亏损 Top-5、未入选盈利 Top-5 以及 `NO_TRADE` 日假设 Top-3 已成交条件均收益审计。
