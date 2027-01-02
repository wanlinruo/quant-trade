/**
 * 原型结构基线（#705 高还原度整改）。
 *
 * 来源：docs/superpowers/specs/2026-11-17-web-redesign-prototype/src（晚间 20:40 场景）与设计文档 §5–§8。
 * 每页按从上到下的行列出顶层面板：标题（原型问句）、在该行中的宽度占比、必须具备的元素。
 * 元素记法：
 *   chart            有图表（canvas），或数据缺失时的 MissingBlock 占位
 *   spark            有迷你走势，或缺失占位
 *   table:a|b|c      表头包含这些列
 *   seg:a/b/c        分段切换包含这些选项
 *   tabs:a/b/c       Tab 包含这些页签（前缀匹配，允许带计数）
 *   region:name      面板内有 data-region=name 的区块
 * hero：结论条 KPI 格数；null 表示该页没有结论条。
 * strips：结论条之外、面板之外的顶层区块（data-region）。
 * 允许的偏离逐条记录在 deviations，并已在 #705 登记。
 */
export type Expect = { title: string | RegExp; span: number; el?: string[] }
export type PageBaseline = { path: string; hero: number | null; strips?: string[]; rows: Expect[][]; deviations?: string[] }

const T = 2 / 3, O = 1 / 3, F3 = 3 / 5, F2 = 2 / 5

export const BASELINE: Record<string, PageBaseline> = {
  // #882 第二版二级详情。仅右栏的题材面板单独计一行。
  stock: {
    path: '/app/stock?symbol=990001.SH&day=2026-12-18', hero: 4,
    rows: [
      [{ title: '价格与成交额', span: 1.58 / 2.58, el: ['chart', 'seg:分时/日 K/前复权'] },
        { title: '涨停与开板', span: 1 / 2.58, el: ['region:limit'] }],
      [{ title: '题材与同组表现', span: 1, el: ['region:topics'] }],
      [{ title: '各档买卖差额', span: 1.58 / 2.58, el: ['region:flow'] },
        { title: '估值与股本', span: 1 / 2.58, el: ['region:value'] }],
      [{ title: '公告与资讯', span: 1, el: ['region:disclosures'] }],
      [{ title: '历史异动与风险', span: 1, el: ['region:moves'] }],
    ],
  },
  news: {
    path: '/app/news', hero: 4,
    rows: [
      [{ title: '资讯流', span: 1.12 / 2.12, el: ['region:feed'] }, { title: '资讯详情', span: 1 / 2.12, el: ['region:evidence'] }],
      [{ title: '关联题材', span: 1, el: ['chart'] }],
      [{ title: '关联个股', span: 1, el: ['region:symbols'] }],
    ],
  },
  // #881 方案 C。第二行只有右侧个股明细，span 按该行唯一面板计算。
  sector: {
    path: 'http://127.0.0.1:4174/app/e2e/sector.html', hero: 4,
    rows: [
      [{ title: '哪些概念涨停最多？', span: 1.19 / 2.19, el: ['table:对比|排名|概念|涨停|炸板|最高板|上涨占比|成交额变化'] },
        { title: /^精密制造 TEST01$/, span: 1 / 2.19, el: ['region:history', 'region:leaders'] }],
      [{ title: '精密制造 · 个股明细', span: 1, el: ['seg:涨停/炸板', 'table:股票|首封时间|开板次数|高度|成交额 / 亿'] }],
    ],
  },
  sectorPage: {
    path: '/app/sector', hero: 4,
    rows: [
      [{ title: '哪些概念涨停最多？', span: 1.19 / 2.19, el: ['table:对比|排名|概念|涨停|炸板|最高板|上涨占比|成交额变化'] },
        { title: /^精密制造 TEST01$/, span: 1 / 2.19, el: ['region:history', 'region:leaders'] }],
      [{ title: '精密制造 · 个股明细', span: 1, el: ['seg:涨停/炸板', 'table:股票|首封时间|开板次数|高度|成交额 / 亿'] }],
    ],
  },
  today: {
    path: '/app/today', hero: 4, strips: ['phases'],
    rows: [
      [{ title: /^大盘(今天怎么走的|此刻怎么样)？$/, span: T, el: ['chart'] }, { title: '策略事件按时完成了吗？', span: O, el: ['table'] }],
      [{ title: '交易链路一直在线吗？', span: T, el: ['chart'] }, { title: '短线情绪热不热？', span: O, el: ['spark'] }],
    ],
    deviations: ['短线情绪保留可由现有真实数据证明的涨停、跌停、炸板率、昨涨停今日四项，并明确标注定版日期；不合成原型中的情绪温度、连板高度或亏钱效应（#732）'],
  },
  alerts: {
    path: '/app/alerts', hero: 4,
    rows: [[{ title: '告警是在变多还是变少？', span: F2, el: ['chart'] }, { title: '告警', span: F3, el: ['seg:未处理/已确认/已恢复/全部', 'table:告警|级别|状态|首次 / 最近|次数'] }]],
  },
  live: {
    path: '/app/live', hero: 4,
    rows: [
      [{ title: '链路每一段现在通吗？', span: T, el: ['region:topology', 'region:link-stats'] }, { title: '风险额度用了多少？', span: O, el: ['region:bullets'] }],
      [{ title: '今天账户怎么走的？', span: 1, el: ['chart'] }],
      [{ title: '持仓', span: 1, el: ['table:代码|名称|持仓|可用|本系统预留|成本|现价|今日涨跌|浮动盈亏|占总资产（单票上限 5%）'] }],
    ],
  },
  orders: {
    path: '/app/orders', hero: 5,
    rows: [
      [{ title: '每笔委托走到哪一步了？', span: 1, el: ['chart'] }],
      [{ title: '委托', span: 1, el: ['seg:全部/只看未决', 'table:时间|代码|方向|价格|数量|已成|金额|状态|client_order_id|券商单号'] }],
      [{ title: '被风控拦下的', span: 1, el: ['table:时间|代码|数量|规则|说明'] }],
    ],
  },
  recon: {
    path: '/app/recon', hero: 6,
    rows: [
      [{ title: /^所选日分层对账覆盖/, span: 1, el: ['table:层级|结论|原因与覆盖说明|核对时刻'] }],
      [{ title: '最近 30 个交易日每一层都对上了吗？', span: 1, el: ['chart'] }],
      [{ title: '风控门禁都在吗？', span: F3, el: ['table:规则|上限|当前|状态'] }, { title: '急停记录', span: F2, el: ['region:kill-log'] }],
      [{ title: '不一致记录', span: 1, el: ['table:交易日|层级|差异条数|结论|说明'] }],
    ],
  },
  runs: {
    path: '/app/runs', hero: 4, strips: ['report'],
    rows: [
      [{ title: '今天每个时点按时触发了吗？', span: 1, el: ['chart'] }],
      [{ title: '运行明细', span: 1, el: ['table:计划|实际|阶段|结果|候选|发出委托|被风控拦截|耗时'] }],
    ],
  },
  paper: {
    path: '/app/paper', hero: 4,
    rows: [
      [{ title: '账户列表', span: 1, el: ['table:账户|策略 / 版本|状态|收益|最大回撤|持仓|近 40 日净值|启用日'] }],
      [{ title: /：净值和来源回测对得上吗？$/, span: 1, el: ['seg:近 10 日/近 20 日/近 40 日', 'chart'] }],
      [{ title: '账户明细', span: 1, el: ['tabs:持仓/委托/成交/拒单/事件/通知设置'] }],
    ],
  },
  market: {
    path: '/app/market', hero: 4,
    rows: [
      [{ title: /^大盘今天怎么走(的)?？$/, span: F3, el: ['chart'] }, { title: '今天多数股票在涨还是跌？', span: F2, el: ['chart'] }],
      [{ title: '近 60 个交易日，短线情绪在升温还是降温？', span: 1, el: ['chart'] }],
      [{ title: '这份快照覆盖全了吗？', span: F3, el: ['table:市场|应有|有效|缺失|无效|源时间|结论'] }, { title: '涨停价核对通过了吗？', span: F2, el: ['region:limit-tiles'] }],
    ],
  },
  board: {
    path: '/app/board', hero: 4,
    rows: [
      [{ title: /^(今天的连板梯队|昨天的涨停，今天接上了吗？)$/, span: 1, el: ['seg:实时/盘后定版/昨日涨停今日表现'] }],
      [{ title: '什么时候封的板？', span: F3, el: ['chart'] }, { title: '近 20 日接力成功率', span: F2, el: ['chart'] }],
    ],
    deviations: ['盘中回放时间轴（11-11 设计的生产能力）保留在页头下方'],
  },
  strategies: {
    path: '/app/strategies', hero: 3,
    rows: [
      [{ title: '策略走到哪一步了？', span: 1, el: ['table:策略|版本|推进|累计收益（最近回测）|夏普|最大回撤|回测净值|更新'] }],
      [{ title: /.+/, span: 1, el: ['region:source', 'tabs:参数/版本/回测记录'] }],
    ],
  },
  backtest: {
    path: '/app/backtest', hero: null, strips: ['bt-banner'],
    rows: [
      [{ title: '策略跑赢基准了吗？', span: 1, el: ['seg:1月/3月/1年/全部', 'chart'] }],
      [{ title: '哪些月份赚、哪些月份亏？', span: 1 / 2.4, el: ['chart'] }, { title: '交易明细', span: 1.4 / 2.4, el: ['table'] }],
    ],
  },
  // KPL 只读首版沿用五页定稿中两页的区域与比例。仅有竞价主线评分，分时广度和轨迹保留缺证说明。
  'kpl-overview': {
    path: '/app/ailu?view=kpl-overview', hero: 4, strips: ['kpl-workbench'],
    rows: [
      [{ title: '全市场情绪 · 涨跌广度', span: T, el: ['region:kpl-breadth'] },
        { title: '动态仓位', span: O, el: ['region:kpl-budget'] }],
      [{ title: '板块热力图 · 竞价主线', span: T, el: ['region:kpl-heat'] },
        { title: '核心领涨', span: O, el: ['region:kpl-leaders'] }],
    ],
  },
  'kpl-selection': {
    path: '/app/ailu?view=kpl-selection&session=2026-11-17&cutoff=09:35:00', hero: 4, strips: ['kpl-workbench', 'kpl-funnel'],
    rows: [
      [{ title: '监控标的', span: F3, el: ['table:证券代码|状态|主题|开盘涨幅|竞价额占昨额|依据'] },
        { title: '个股竞价轨迹', span: F2, el: ['region:kpl-detail'] }],
    ],
  },
  'kpl-entry': {
    path: '/app/ailu?view=kpl-entry', hero: 4, strips: ['kpl-workbench'],
    rows: [
      [{ title: '日内仓位与执行', span: 1, el: ['chart'] }],
      [{ title: '五组执行对照', span: 1, el: ['table:组别|早盘预算占比|尾盘方式|早盘买入|尾盘买入|执行记录|仓位|单位净值|收益率|当前回撤|交割单'] }],
      [{ title: '入选标的', span: F3, el: ['table:证券代码|筛选状态|竞价主题|开盘涨幅|竞价额占昨额'] },
        { title: '执行明细', span: F2, el: ['region:kpl-entry-detail'] }],
    ],
  },
  ailu: {
    path: '/app/ailu', hero: 4, strips: ['ailu-funnel'],
    rows: [
      [{ title: '今日 09:25 全市场 Top 5 资金主线风口', span: 1, el: [] }],
      [
        { title: '当前进度标的列表（最终执行 & 满槽候补）', span: F3, el: ['seg:全部当前进度/已执行买入/满槽候补'] },
        { title: /超声电子 · 000823\.SZ/, span: F2, el: [] },
      ],
    ],
  },
  dataov: {
    path: '/app/dataov', hero: 4,
    rows: [
      [{ title: '每张表在五个维度上都健康吗？', span: F2, el: ['chart'] }, { title: '数据从哪来、被谁用？', span: F3, el: ['chart'] }],
      [{ title: '按数据域', span: 1, el: ['table:数据域|表数|状态|说明'] }],
    ],
  },
  tables: {
    path: '/app/tables', hero: null,
    rows: [
      [{ title: '数据表', span: 1, el: ['seg:全部', 'table:表|域|层|粒度|行数|覆盖起点|覆盖截止|统计时间|五维|角色'] }],
      [{ title: /.+/, span: 1, el: ['tabs:概览/字段/质量/血缘/样本'] }],
    ],
  },
  catalog: {
    path: '/app/catalog', hero: 4,
    rows: [[{ title: '指标', span: F2, el: ['table:指标|类型|状态'] }, { title: /.+/, span: F3, el: ['chart', 'table'] }]],
  },
  quality: {
    path: '/app/quality', hero: 4,
    rows: [
      [{ title: '近 30 次质检的结果构成', span: F3, el: ['chart'] }, { title: '警告都来自哪？', span: F2, el: ['region:warning-sources'] }],
      [{ title: '规则', span: 1, el: ['seg:全部/字段/表/关系', 'table:规则|对象|层|违规 / 行数|结果|已知问题|Issue'] }],
    ],
  },
  services: {
    path: '/app/services', hero: 4,
    rows: [
      [{ title: /^(近 30 天每个任务都跑成功了吗？|.+的时间花在哪？)$/, span: 1, el: ['seg:30 日矩阵', 'chart'] }],
      [{ title: '服务清单', span: 1, el: ['table:服务|计划|最近结果|30 日完成率|耗时趋势|平均耗时|版本'] }],
    ],
  },
  nodes: {
    path: '/app/nodes', hero: 4, strips: ['nodes-capacity-strip'],
    rows: [
      // 每个节点一个面板；Windows 资源未采集时整块显示缺失 + 原因（MissingBlock）
      [{ title: /^Linux.* 的资源够用吗？$/, span: 1, el: ['chart'] }],
      [{ title: /^Windows.* 的资源够用吗？$/, span: 1, el: ['chart'] }],
      [{ title: '节点之间的链路通吗？', span: F3, el: ['table:链路|状态|近 24h|最近检查'] }, { title: '常驻进程', span: F2, el: ['table:进程|节点|状态|重启|内存|运行'] }],
      [{ title: '安全核验结论是什么？', span: 1, el: ['table:检查|状态|不一致项'] }],
    ],
    deviations: [
      '原型 KPI“时钟偏差”没有数据源，换成“Linux 数据盘余量”（系统盘与数据盘分开，#126）',
      '链路“延迟”列头按快照 series_label 显示（心跳年龄 / 往返延迟），口径不统一时为“最近值”',
      '原型没有安全核验面板；按设计文档 §8.15 / §13.3 增加，只给结论与计数',
    ],
  },
  releases: {
    path: '/app/releases', hero: 4,
    rows: [
      [{ title: '最近 30 天每个组件发布了什么？', span: 1, el: ['chart'] }],
      [{ title: '组件当前版本', span: 1, el: ['table:组件|当前|回退目标|发布时间|PR|三方一致|保留'] }],
    ],
    deviations: [
      '原型 workflow / Deployment / 节点 record 三列合并为“三方一致”一列，逐项证据在抽屉；快照未核验时显示缺失 + 原因',
      '散点横轴为截止快照当天的近 30 个自然日（时间轴），不是交易日类目',
    ],
  },
}

/** 尚在整改的页面：结构测试预期失败（test.fail）。改好一页即移出；生产发布前必须清空。 */
export const PENDING = new Set<string>([
    
])
