# 生产只读运维快照 ops-snapshot（#697 / #709）

设计见 [#709 B 组与 #697 合并设计](../superpowers/specs/2026-11-22-709b-ops-snapshot-design.md)。

## 组件边界

- 入口 `qsys-ops-snapshot`（`qsys.ops.ops_snapshot:main`），制品 `/opt/qsys/components/ops-snapshot/{releases/<SHA>,current}`。
- 独立账号 `qsys-ops-snapshot`，每分钟由 `qsys-ops-snapshot.timer` 触发一次 oneshot，原子写
  `/home/ubuntu/qsys/var/ops-snapshots/{nodes,releases}.json`（目录 `qsys-ops-snapshot:qsys-observers 0750`，
  文件 0640 且改到目录属组，供 Web 经 `qsys-observers` 只读）。
- 只读来源：`/proc`、`statvfs`、`systemctl show`、健康观察库、`/etc/qsys/component-releases.json`
  列出的 current 指针与 `release.json`。不 SSH、不读 Redis、不读 journal、不读部署记录。
- 磁盘：系统盘与数据盘分别 `statvfs`；`used_bytes = (f_blocks − f_bfree) × f_frsize`，与 `df` 同口径，
  `free_bytes` 是非特权可用量（`f_bavail`）。两者不能互相推算。
- `SYSTEMD_ENABLE_ON_INSTALL` 刻意不含本 timer：账号与组件未就绪前自动启用会每分钟失败。

## 发布页第二步：公开发布摘要（#697，2026-11-23 进 test）

- 生产发布固定入口在每次写 record 后刷新 `success-index.json` 的同一处，原子写出
  `/data/qsys/var-deployments/release-summary.json`（0644）。每个组件包含最近成功 record 的
  `run_id`、完成时间、`source_sha`、PR 号、`rollback_targets` 中的回滚目标，以及近 30 天的成功列表
  （最多 20 条）。字段逐项校验格式，不含 repository、actor、配置指纹、节点身份。摘要写失败不影响发布结果。
- ops-snapshot 以 `--release-summary` 只读这份摘要，填 `rollback_sha`、`record_id`、`events`；current 与最近成功
  record 的 SHA 不一致时标 warning。保留数按白名单 `release_root` 下的目录计数。
- `three_way_consistent`、`workflow_id`、`deployment_id`、`main_sha` 仍为 null：record 不含这些 id，节点也访问不到 GitHub。
- 顶栏 QMT：Web 从同一份 nodes 快照的 agent / executor 链路行组装，带快照采集时刻；快照过期、停用或缺链路行时显示缺失。
- 生产启用顺序（等维护者指示）：从精确 main 重新安装固定入口与白名单 → 发布 ops-snapshot（新参数）
  → 发布 Web。摘要要等下一次任意生产发布成功后才首次生成，之前快照如实记为“尚未生成”。

## 数据总览“数据盘已用”（偏离原型）

原型 Hero 第四格是“仓库体量”。整盘已用还包含暂存区、测试快照、研究产物等，不能冒充 warehouse
目录体量，所以该格显示“数据盘已用”（快照直取 `used_bytes`）。warehouse 目录体量由 storage-report
的 `categories`（生产仓库，跨目录硬链接全局只计一次）提供，但其输出目录
`var/storage-history` 为 `qsys-storage-report` 私有 0750、每日 18:20 一次，Web 目前读不到；
接入需另行评估只读 ACL 与两个组件的发布，登记在 #709。旧版快照没有 `used_bytes` 时页面显示缺失，
不退回 `total − free` 推算。

## 首次生产安装（2026-11-23 已完成，main `788bdc6`，证据见 #697）

以下为首装步骤，2026-11-23 经维护者授权按此执行。节点执行记录在
`/data/qsys/var-deployments/issue709-ops-snapshot-20261123-r1/execution.log`。重装或迁移时仍按此顺序逐项请示。

以下每步都是节点 root 级变更或对外发布，**未经确认不得执行**；收盘后、非交易时段进行，
执行前后在 `/data/qsys/var-deployments/<run>/` 留记录。

1. 从已合并 main 的精确 SHA 建只读工作树，留存执行记录。
2. 建系统账号 `qsys-ops-snapshot`（`useradd --system --user-group --no-create-home --home-dir /nonexistent
   --shell /usr/sbin/nologin`），补充组只加 `qsys-observers`（写文件后需 `chown` 到该组，否则
   `write_atomic` 抛 `PermissionError`，整轮失败）。不加入 `qsys-workbench` 等写组（#479）。
3. 健康观察库只读：先 `getfacl` 实测 `var/health-observer` 及库文件现有 ACL（Web 如何读取以现场为准）。
   11-23 实测：目录和库文件已有 `group:qsys-observers` 只读 access/default ACL，WAL/SHM 常驻，
   账号加入该组即可读，不新增 ACL。如果现场没有该组 ACL，再为该 UID 加精确只读 access/default ACL；按 #529 用真实 UID 与相同 unit 沙箱验证
   `service-health.sqlite3` 的 WAL/SHM 生命周期（观察器连接关闭前后、新提交后）。不开放写权限、
   不用 immutable。未授权前快照的 Windows 与链路两块如实显示缺失，不影响 Linux 部分。
4. 固定生产入口与白名单：工作树内 `scripts/install_production_deployment_entrypoint.sh`，核对
   `/etc/qsys/component-releases.json` 含 `ops-snapshot` 且与 main 规范 JSON 指纹一致（#511/#523），留备份。
5. 安装基础 unit 与 timer（`deploy/systemd/qsys-ops-snapshot.{service,timer}`），daemon-reload，不启用。
   **已实测（11-23）**：组件首装前，`systemd-analyze verify` 对该 unit 报
   `…/ops-snapshot/current/venv/bin/qsys-ops-snapshot is not executable` 并以 1 退出，因此基础 unit
   只能手工安装，不能交给共享 systemd 发布。首装完成后可执行文件已存在，后续共享发布不受影响。
   不为通过 verify 放宽门禁。
6. 组件发布 workflow：先 dry-run 再正式（`uninstalled` 首装路径），workflow、GitHub Deployment
   与节点 record 三方一致。
7. 以 `qsys-ops-snapshot` 身份手动启动一次 oneshot，核对两个 JSON 的 owner/group/mode、内容与
   Web 节点页、发布页、数据总览读取；再 `systemctl enable --now qsys-ops-snapshot.timer`，观察数轮。
