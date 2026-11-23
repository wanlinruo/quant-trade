# 市场总览：指数分时与涨跌幅分布（#675）

## 涨跌幅分布（行情网关生产）

- `build_market_overview` 在聚合有效股票的同一次计算里分档计数，写进 `MarketOverviewSnapshot.return_distribution`。
  涨跌幅 = `price / prev_close − 1`，两者都是 QMT 直取值；判档前舍入到 1e-10，只为消除浮点表示误差
  （如 `9.5/10−1`），不改变任何非边界值的归属。
- 档位（与原型一致，边界随数据发布）：跌停 · −7%以下 · [−7%,−5%) · [−5%,−3%) · [−3%,0) · 平(=0) · (0,3%) ·
  [3%,5%) · [5%,7%) · ≥7% · 涨停。
- 涨停 / 跌停档只计 stk_limit 直取价且封板证据成立的（与 `limit_up_count` / `limit_down_count` 同口径）。
  封板未知或缺直取涨跌停价的，按涨跌幅归入数值档，不猜是否封板。各档合计 = `sample_count` = `valid_stock_count`，
  不等时抛错、不发布。
- 旧网关没有该字段时为 null，页面显示缺失，不由涨跌家数反推。

## 指数分时（health-observer 留存）

- 观察器在交易日 09:15–15:05 每 60 秒读一次 `state:market_overview`（行情网关每 15 秒发布一次），快照
  `published_at` 不变或会话不是当日时不写。表 `market_index_samples`（快照时刻 × 指数唯一）保留 10 天。
- 口径是“按快照采样（约 1 分钟）”，不是交易所 1 分钟 K 线；缺采样即缺口，页面在相邻两点间隔超过 3 倍
  名义间隔时断开，不插值。昨收由最新一点 `price/(1+change_pct)` 纯派生。
- **偏离原型**：原型分时下方有成交量。快照的累计成交额不对齐分钟边界，做差得到的不是分钟成交量，暂不画。

## 生产启用（等维护者指示，收盘后）

1. Windows 行情网关升级（`live/messages.py`、`paper/quotes.py`）。升级前用 live-core、Paper、观察器、Web 的生产 venv
   实测能解析带 `return_distribution` 的快照（`Message` 默认忽略未知字段）。
2. Redis 只读代理给观察器 UID 987 追加 `state:market_overview`，先实测键大小与读取耗时（#666）。
3. 发布 health-observer（新表由观察器自建，只增不改），再发布 Web。
