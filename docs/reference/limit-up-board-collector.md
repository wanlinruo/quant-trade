# 打板看板盘中采集器 `limit-up-board`（#648 P2）与页面（P3）

设计：`docs/superpowers/specs/2026-11-11-limit-up-board-dashboard-design.md` §4.3、§5.1、§5.2、§6。
代码：`src/qsys/data/board/live.py`（状态机）、`store.py`（存储）、`collector_cli.py`（常驻循环）。

## 运行节奏（交易日，Asia/Shanghai）

| 时段 | 动作 |
|---|---|
| 08:30 起 | 拉同花顺概念快照（`ths_index` type=N + 逐概念 `ths_member`，间隔 0.35s）与当日 `stock_st` |
| 盘前任务写入当日 `price_limits_daily` 后 | 连同昨日连板高度（`limit_list_d` / ST 用 `daily_flags`）一次性落库，当日输入不再变 |
| 09:15–15:05 | 按网关发布间隔每 15 秒读一次只读代理 `state:quote_realtime_latest`，按 `published_at` 去重；先写临时全量，再推进状态机、保存事件和情绪聚合 |
| 15:10 起 | 压缩：全量重放的情绪聚合与盘中记录逐行相等、序列（入选票 + 昨日涨停票，含昨收）回读逐值相等，才删除临时全量；否则保留并在 `day_meta.compact_error` 记原因 |
| 17:30–23:30 | 当日 `limit_list_d` 入库后对账（每 10 分钟重试），差异写 `mismatches`，不改写盘中观测 |

[#881](https://github.com/wanlinruo/quant-trade/issues/881) 首次对账成功后，19:10–23:30 每分钟最多检查一次仓库锁同级
`service-runs` 中当日的两种同步记录布局。19:35 至 19:45 前避开质检。最新可见批次须在 19:00 或以后启动，
通过多轮核验，且结束秒不早于旧对账秒。仅在当前秒严格晚于该批次时，才在共享锁内核对 U/Z 和实际观测。
预筛先在独立事务将已见回执身份写入 `reconcile_seen`，运行中只允许同身份推进，已记录终态丢失或替换即拒绝。
通过预筛后在同一事务归档旧差异到 `reconcile_history` 并刷新对账。锁忙、输入变化、复核不通过均不替换旧记录。
`status.json` 的 `recheck` 表示最近一次检查结果，不能证明回执从未丢失，也不授予正式榜资格。

人工补跑须先取得同一仓库独占锁，维护窗口内可有界等待。非阻塞抢锁失败须确认未启动，不能把失败当成已补跑。
检查在提交前核对 5 秒预算，不能强制中止阻塞中的文件系统调用。退回旧版时保留新增历史表，旧入口仍读原表。

非交易日（warehouse 交易日历不含当日）不做任何事。

[限价迟到时的采集与复盘（#903）](https://github.com/wanlinruo/quant-trade/issues/903)
在交易日已核实且限价为空、准备退避或准备锁忙时，看板仍按原频率保存原始帧，不生成封板和情绪结果。
限价在当日就绪后，按发布时间重放并补齐派生记录。竞价评分通过日历、模型和盘前缓存检查后，
一旦取得合格的竞价帧就保存评分所需字段和校验文件。限价超时仍判评分失败，归档仅用于独立复盘。

未准备时每次取数前检查原始库所在盘，低于 11 GiB（10 GiB 失败线另留 1 GiB）时暂停额外采集并记录错误。
若始终未准备就绪，跨日原始库保留。按日期核对缺失输入、原始帧和评分归档后单独申请处置，不自动删除。

### 取数节流（#666）

行情快照约 1.8 MB，经只读代理走 Linux↔Windows 的单条 SSH 隧道，实盘核心、模拟与健康观察
共用这条隧道。2026-11-16 首个盘中运行日按 5 秒循环取数（网关 15 秒才发布一次），隧道被占满，
实盘核心连续 tick 超时并熔断落急停。实测单次 GET 1.2–1.9 秒，期间同隧道 PING 由 2 ms 升到
1.1 秒。

- 取数间隔不快于网关发布间隔（`QUOTE_INTERVAL` 15 秒），与主循环间隔无关。
- 取数抛错或单次传输超过 `SLOW_FETCH_S`（3 秒）视为隧道拥塞：退避 30 秒，连续发生加倍到
  上限 120 秒；恢复到快速成功后回到 15 秒。慢但成功取到的快照照常入库。
- 退避期间不取数、不补值，缺的时刻就是没有观测；`status.json` 的 `fetch_seconds`、
  `fetch_backoff_s` 记录最近一次传输耗时与当前退避。

## 口径要点

- 封板 = 现价等于直取涨停价、卖一量为 0、买一价等于涨停价且买一量 > 0。买卖两侧量都为 0 时
  无法区分"字段缺失"与"真实为 0"（#647），记"封板未知"，不计入封板、首封、开板、回封。
- 2026-11-12 收盘快照（全推带盘口后）实测：按此规则判出 37 只封板，与当日 `limit_list_d`
  的 U 类 37 只逐只一致，无"封板未知"。
- 昨日 `limit_list_d` 或 `daily_flags` 未入库时，全体高度与晋级记未知（`day_meta.heights_error`），
  不回退为首板。概念快照失败时不分题材（`concept_error`），不使用其他口径替代。
- 对账用的直取 `limit_list_d.first_time` 实测形态（#669，2026-11-17 只读读取 `limit_list_daily`
  2022–2026 全量 85,889 行）：VARCHAR，无 null；9 点为 **5 位 `HMMSS`、无前导零**（41,423 行，
  `92500`–`95959`），10 点起为 6 位 `HHMMSS`（44,463 行，`100000`–`150003`）；另有 3 行为
  `"0"`（2026-04-28 603272.SH、05-11/05-12 603311.SH），不是时刻，对账不比较首封时间。
  分、秒均不越界。其他形态显式报错，不猜。11-16、11-17 曾因按固定 6 位切片解析而对账失败。
- 当日 `stock_st` 为空（未发布）时 `st_published=0`，ST 标记显示未知，不用昨日名单代替。

## 存储

状态目录 `/data/qsys/var-prod/limit-up-board/`（数据盘）：

- `board.sqlite3`：长期按日留存（`day_meta`、`limits`、`prev_heights`、`st_symbols`、`concepts`、
  `concept_members`、`snapshots`、`events`、`board`、`series`、`mismatches`）。
- `raw/YYYYMMDD.sqlite3`：当日临时全量（约 5600 只 × 每 15 秒），校验通过后删除。删除授权仅限
  本组件当日临时全量文件（维护者 2026-11-11）。
- `status.json`：最近一次循环时间、阶段、最近快照与错误，供页面与健康检查读取。

两库 `journal_mode=DELETE`，Web 以 `mode=ro` 只读打开。读 warehouse 时短暂持有
`warehouse-write.lock` 共享锁（非阻塞重试，最长 120 秒），不长期占锁。

## 首次生产安装（维护者 2026-11-13 确认，收盘后执行）

顺序有依赖，逐步核对后再进行下一步；所有操作在 15:40 后、非交易时段进行。

1. 从已合并 main 的精确 SHA 建只读工作树 `/data/qsys/var-deployments/<run>/src`，留存执行记录。
2. 建系统账号 `qsys-limit-up-board`（`useradd --system --user-group --no-create-home
   --home-dir /nonexistent --shell /usr/sbin/nologin`），加入 `qsys-observers`（读 warehouse、
   遍历 home、访问只读代理 socket；与 limit-up-shadow 相同）。
3. 私有配置 `/etc/qsys/components/limit-up-board/deploy.toml`：采集器只需 `[tushare]` token
   （Redis 经只读代理 socket，不需要密码），按字节复制 limit-up-shadow 的最小配置，
   `root:qsys-limit-up-board 0640`；不写入 Git、不回显内容。
4. Redis 只读代理：节点上旧版本会拒绝含未审阅账号的 policy，必须先从工作树
   `install` 新版代理（用现有 policy），再备份并修改 `policy.json`（该 UID →
   `keys=["state:quote_realtime_latest"]`、`date_prefixes=[]`，`blocked_uids` 加入该 UID），
   `check` 通过后 daemon-reload、重启 `qsys-redis-reader.service`、reload netguard；
   前后核对 web / health-observer 读取正常。
5. 固定生产入口与白名单：工作树内 `scripts/install_production_deployment_entrypoint.sh`，
   核对 `/etc/qsys/component-releases.json` 与 main 一致（#511/#523）。
6. 安装基础 unit `deploy/systemd/qsys-limit-up-board.service` 并 daemon-reload（不启动）。
7. 组件发布 workflow：先 dry-run 再正式（首次安装 `uninstalled` 路径，不自动启动）；
   workflow、GitHub Deployment 与节点 record 三方一致。
8. 状态目录加 ACL（与 limit-up-shadow 相同）：`user:ubuntu:r-x`、`group:qsys-observers:r-x`，
   含 default ACL，供 Web 只读。
9. `systemctl enable --now qsys-limit-up-board`，核对 journal、`status.json`、只读代理读取；
   随后发布 web（读页面）与 Windows 行情网关（#647）。

## Web 页面（P3）

- 路由 `/market/limit-up-board`（行情子导航"打板看板"）；只读 API
  `/api/market/limit-up-board?day=&at=` 与分时 `/api/market/limit-up-board/series?day=&symbol=`。
  代码 `src/qsys/web/limit_up_board.py`（`LimitUpBoardReader`）、模板 `limit_up_board.html`。
- Web 参数 `--limit-up-board-state /data/qsys/var-prod/limit-up-board`（测试环境指向不存在的
  目录，页面显示"尚未产生数据"）。读取只用 `mode=ro` + `query_only`，每次请求新开并关闭连接。
- 回放到快照时刻 T 只用 T 及之前的记录：情绪栏取 T 的聚合；入选/首封/开板/回封取 T 及之前
  事件；归列由当前归列按 T 之后的改列事件倒推；卡片状态取 T 时报价按同一封板口径判定。
  当日有临时全量时读全量，压缩后读序列。
- 模式：当日未对账为"盘中"，当日对账成功为"盘后定版"（差异以"≠ 直取值"标出），过去交易日
  为"历史"。AI 晋级列只读影子榜单 `limit_up_scores`：盘中取昨日预测，盘后/历史取当日预测。
- 尚未实现：封单额（盘口量单位未核实，见 `ths-concept-probe.md`）、盘后 `fd_amount` 直取展示、
  上线前历史日的高度梯队（P1 `history_cli` 已能汇总，页面暂只提示无留存）、分时叠加同题材前排、
  未被盘中观测到但直取在列的涨停票（对账目前只核对已观测票）。

## KPL 盘中研究截面留存

`qsys.data.board.kpl_evidence` 随看板隔离制品交付。两个独立的 systemd timer 需另行启用。
正式采集与缺档核验自 2027-01-04 起按上海时间执行。既有临时样本原地保留，
不读取临时样本，不改看板采集和压缩，也不接触交易、Redis 或影子账。

- `qsys-kpl-evidence.timer` 每日 15:05:20 触发，15:06 前才可开采，15:09 起拒绝发布。
  只读受管日历 SSE 当日唯一记录，明确休市才跳过，缺证或冲突失败。错过窗口不补采。
  只读当日 raw，取各截止时刻之前或正好在该时刻发布的最新整帧，原样保留 15 列。
  主包共 73 帧，09:25:15、09:29 至 10:01 逐分钟、10:30、11:00、11:30、13:01、
  13:30、14:00、14:29 至 15:01 逐分钟。发布距截止超过 30 秒、缺帧、少于 5000 行、
  与末帧证券集合不符、源时间无效或跨日或晚于发布，均隔离原件并非零退出。
- [#971](https://github.com/wanlinruo/quant-trade/issues/971) 的 10:15:00 复核帧独立留存。
  自 `REVIEW_FIRST`（候选生效日 2027-01-04）起，主包完整封存后，同次任务按同一规则
  读取 10:15 截止的单帧。复核包沿用 15:09 发布截止，不能另起任务补写。复核异常
  导致任务失败，保留成功主包，18:30 尾盘只使用原 73 帧。两包均不能证明盘中实收。
- `/data/qsys/research/kpl-evidence/` 下主包目录 `YYYYMMDD/` 和复核目录
  `review-YYYYMMDD/` 分别独占新建。正常包为 `frames.jsonl.gz`，
  异常包为 `incomplete.jsonl.gz`，另存 `quarantine.json` 异常清单，仅供排查。
  逐帧回读、核对源身份后最后发布 `receipt.json`。核验要求目录仅含正常包与回执，
  包括历史日期。目录 0700，文件 0600。
  仅供研究，`pending_review` 表示采集校验通过，`incomplete` 表示存在缺陷。
  `official=false`，接收与可用时间均未知。发布新鲜度不能证明逐股报价新鲜、
  停牌事实或策略当时已收到。每包上限 128 MiB，开始前须另留 12 GiB，长期保留，不自动清理。
- `qsys-kpl-evidence-check.timer` 每日 15:15 独立只读检查，重启补触发按最近已到期日计算。
  分别从各自生效日起核验主包和复核包，核对同一天的 invocation、原库身份、
  日历和采集脚本摘要相同。逐一核对所有应采日回执与包大小，近七个自然日及最近交易日重算包摘要，
  最近交易日另解压逐帧复算。缺档持续报错，无回执不得当作成功。结合对应 service 的
  invocation、journal、退出状态和现有 infra_watch 的 failed unit CRITICAL 排查。
  两个 timer 同时停用时任务无法自报，不能依赖“无告警”判断健康。

### 复核截面升级与回退

首次升级前核实正式主包已采日期，须在复核生效日首次采集前完成切换。若错过，
先另定尚未到来的交易日并重新审计和测试，不能追溯要求已封存的主包附带复核包。
启用后不移动日期规避缺档。看板与 Web 必须使用相同版本的采集脚本，核对两端
SHA-256，避开 15:05 采集至尾盘任务结束之间切换或回退。按现有 unit 身份、沙箱和
配额演练双包留存、核验及压缩后的回读，核对两次预留空间检查和原任务超时。
回退保留双包及失败现场，旧核验器只看主包，需另行核对复核缺口并登记。

### 首次启用与回退

生产准备与切换须单独确认。先验证目标看板 wheel 包含该模块，核对共享 unit 发布计划和
组件 current。以专用账号和同名私有组 `qsys-kpl-evidence` 拥有新归档根目录。
只给必要父目录遍历、raw 与日历只读权限，逐级核验 ACL、默认 ACL 和 mask。
以实际身份和 unit 沙箱验证新生成的 raw、替换后的日历分区和隔离 venv 可读，
源库和日历不可写、核验服务不能写归档、网络被拒绝。用隔离合成目录走完采集和核验，
不得创建正式交易日目录占位。未完成验证保持停用。

原临时排程覆盖 1 月 4 至 8 日，触发时刻与正式采集相同，两个目录不能互斥。首日前先保存
临时脚本、摘要、排程和恢复依据，确认四个 unit、磁盘预算、失败告警通路与隔离演练结果。
停用临时 timer，确认无后续触发、排队或运行实例，再启用正式两项。交接失败先查实际状态，
仅在正式两项均停妥且无在途任务时恢复未来尚未执行的临时排程。不得重放已到期的采集。
旧版从 1 月 11 日才开始核验，回退时须另核首周缺档。临时样本不能填补正式缺档。
发布、重启、升级及回退均核对两项 timer 的 enabled、active、
NextElapse 和服务终态。首个开市日核对自然触发、摘要、实际权限、看板压缩和独立核验。
回退到缺模块的看板版本前先停用两个 timer 并确认无运行实例，保留样本及失败现场，
记录缺口与下一交易日接续安排。不得覆盖、清理半成品或沿用失效的临时日程。
