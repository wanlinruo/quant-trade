# 生产数据只读 Web 预览

状态：#735 授权建设；用于候选 Web 的全页面人工验收。

## 目的与边界

默认测试 Web 的快照无法及时覆盖当日运行、实时链路和全部页面数据形状。预览模式复用
`test` 已通过 CI、由测试部署安装的候选 SPA，但页面 API 读取当前生产 Web 的只读结果。
它不是第二套生产服务，也不授权候选代码直接打开生产文件、Redis 或配置。

```text
Mac 浏览器 ──SSH 隧道──> 127.0.0.1:8421 qsys-web-test
                              ├─ /app/*  候选 SPA 制品
                              ├─ /api/*  GET/HEAD ──> 127.0.0.1:8420 生产 Web
                              └─ 写方法  本地 405 拒绝，不转发
```

## 强制隔离

- 预览上游只接受显式 `http://127.0.0.1:<port>`，拒绝主机名、公网/内网地址、凭据、路径、
  query 和 fragment；HTTP client 忽略环境代理。
- 只转发 `GET` / `HEAD`，`POST` / `PUT` / `PATCH` / `DELETE` 在网关内返回
  `preview_read_only`，请求体不读取、不转发；`OPTIONS` 只在本地应答。
- 只转发必要的缓存、范围和内容头，不转发 Cookie、Authorization、Host 或 Set-Cookie。
- test unit 只允许回环 IP，隐藏生产 checkout、`/data/qsys` 下除 `test-env` 外的各生产数据根、
  `/etc/qsys` 和 Redis reader socket；候选进程没有生产文件权限，也没有生产配置。节点上的
  `/data/qsys-test` 实际指向 `/data/qsys/test-env`，因此不能屏蔽其共同父目录 `/data/qsys`。
- 预览仅监听 `127.0.0.1:8421`，不增加 Nginx location 或公网端口。访问必须使用既有 SSH 隧道。
- 顶部固定显示“生产数据只读预览”、候选 SHA 和写入拒绝说明；生产 `8420/8443` 不显示该横幅。

## 发布与访问

正常从最新 `test` 集成候选，沿用 CI → 自动测试部署。测试部署安装精确 Web artifact 的
`spa_dist` 并重启 `qsys-web-test.service`；`/healthz` 返回
`mode=production-read-only-preview` 与候选 SHA。生产 `qsys-monitor` 不重启、不切版本。

Mac 上建立隧道：

```bash
ssh -N -L 18421:127.0.0.1:8421 \
  -i ~/.ssh/qmt_bridge_ed25519 ubuntu@110.42.205.144
```

浏览器访问 `http://127.0.0.1:18421/app/today`，再逐页验收。测试端口不配置 Basic Auth，
安全边界是 SSH key + 回环监听；公网生产入口仍使用原 Basic Auth。

## 验收与回滚

每次候选至少验证：候选 SHA、`/healthz` 模式、19 页 GET、生产数据可见、四类写方法 405、
非回环上游负例、生产 Web / live-core / backtest-worker 身份不变。回滚使用测试部署的上一个
成功 SHA；不需要切换或回滚生产数据。

历史 `Refresh test Web data snapshots` 仍保留给隔离后端/数据契约诊断，但默认人工页面预览
不挂载这些快照，也不得把快照刷新成功表述为生产数据预览已验收。
