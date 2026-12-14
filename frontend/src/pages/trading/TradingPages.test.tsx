import trading from '../../../e2e/fixtures/trading.json'
import { refreshPage } from '../../shell/refresh'
import { setSearch } from '../../shell/router'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { LivePage } from './LivePage'
import { laneOf, OrdersPage, summarizeOrderFills } from './OrdersPage'
import { ReconciliationPage } from './ReconciliationPage'
import { RunsPage } from './RunsPage'
import { PaperPage } from './PaperPage'
import { riskReasonLabel } from './common'

vi.mock('../../page/EChart', () => ({ EChart: () => <div data-testid="echart" /> }))
const wrap = (page: React.ReactNode) => render(<ThemeProvider>{page}</ThemeProvider>)
const day = { selected: '2026-11-19', available: ['2026-11-19'] }
const kill = { state: 'clear', label: '停机闸已解除', message: '只表示三道闸未生效', sources: [] }
let payload: unknown
let ordersPayload: unknown
const binding = { version_id: '24f79413abcd', paper_account_name: '结构模拟', release_sha: 'd540c8659768e3126b2108f3979172ad1aaa4215', released_at: '2026-11-17T18:17:45+08:00' }
beforeEach(() => {
  history.replaceState(null, '', '/app/live')
  ordersPayload = undefined
  // 实盘页另取当日委托算下单往返：未单独指定时委托接口返回空委托
  vi.stubGlobal('fetch', vi.fn(async (u: string) => new Response(JSON.stringify(
    String(u).includes('/trading/orders') && ordersPayload !== undefined ? ordersPayload
      : String(u).includes('/trading/orders') && (payload as { orders?: unknown })?.orders === undefined
        ? { schema_version: 1, enabled: true, day, orders: [], fills: [], rejects: [], missing: {} } : payload), { status: 200 })))
})
afterEach(() => vi.unstubAllGlobals())

test('live page never turns total asset into return', async () => {
  payload = { schema_version: 1, enabled: true, day, posture: 'trading', posture_label: '可下单',
    observation: { at: '2026-11-19T14:00:00+08:00', cash: 90000, market_value: 10000, total_value: 100000, return_ratio: null },
    positions: [], heartbeats: [], kill, risks: [], equity: [], order_count: 0, link_faults: 1,
    missing: { return_ratio: '缺少完整资金变动流水，不从总资产跳变计算收益' } }
  wrap(<LivePage />)
  expect(await screen.findByText('可下单')).toBeInTheDocument()
  expect(screen.getByText('¥100,000.00')).toBeInTheDocument()
  expect(screen.getByText('收益率').parentElement?.textContent).toContain('缺失')
})

test('unknown order says no retry and missing broker acceptance stays missing', async () => {
  payload = { schema_version: 1, enabled: true, day, fills: [], rejects: [], missing: { broker_accepted_at: '未记录，不用成交时刻反推' }, orders: [{
    id: 'o1', event_key: 'auction', symbol: '600000.SH', side: 'buy', qty: 100, remaining_qty: 100,
    order_type: 'limit', limit_price: 10, status: 'unknown', created_at: '2026-11-19T09:25:00+08:00', updated_at: null,
    broker_order_id: null, broker_accepted_at: null, unknown_no_retry: true,
    stages: [{ state: 'dispatch:unknown', at: '2026-11-19T09:25:01+08:00', detail: 'timeout' }],
  }] }
  wrap(<OrdersPage />)
  expect(await screen.findByText(/未知·不重发/)).toBeInTheDocument()
  await userEvent.click(screen.getByText('o1'))
  expect(await screen.findByText(/状态未知：按交易契约不自动重发/)).toBeInTheDocument()
  const missing = screen.getAllByText('缺失')
  await userEvent.hover(missing[missing.length - 1])
  expect(await screen.findByText('未记录，不用成交时刻反推')).toBeInTheDocument()
})

test('reconciliation page has managed checklist but no release control', async () => {
  payload = { schema_version: 1, enabled: true, day_scope: 'today', day, heatmap: [
    { day: '2026-11-19', layer: 'cash', state: 'consistent', at: '2026-11-19T15:30:00+08:00', detail: '', reason: '实盘资金对账一致', mismatch_count: null },
    { day: '2026-11-19', layer: 'positions', state: 'consistent', at: '2026-11-19T15:30:00+08:00', detail: '', reason: '持仓一致', mismatch_count: 0 },
    { day: '2026-11-19', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '未接入委托对账', mismatch_count: null }], records: [], risks: [],
    // 原型：停机闸触发时才展开解除前核对清单
    kill: { ...kill, state: 'stopped', label: '停机闸已触发' },
    review: { reviewed_at: '2026-11-19T16:00:00+08:00', overall: 'needs_confirmation', engaged: true, stale: false,
      items: [{ id: 'maintainer.confirmation', label: '维护者确认', state: 'confirm', detail: '尚未确认', observed: {} }] }, missing: {} }
  wrap(<ReconciliationPage />)
  expect(await screen.findByText(/解除停机闸前还差什么？/)).toBeInTheDocument()
  expect(screen.getByText(/本页没有解除按钮/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /解除/ })).toBeNull()
})

test('runs page shows missing planned time instead of guessing', async () => {
  payload = { schema_version: 1, enabled: true, day, report_text: null, binding, missing: { report: '没有日报' }, runs: [{
    event_key: 'auction', phase: 'auction', scheduled_at: null, started_at: '2026-11-19T09:25:01+08:00', finished_at: '2026-11-19T09:25:02+08:00', duration_ms: 1000,
    status: 'completed', candidates: 3, routed: 2, passed: 1, orders: 0, rejects: 0, summary: '未下单', reasons: {}, note: '', error: '', event_status: null, event_detail: null }] }
  wrap(<RunsPage />)
  const missing = await screen.findAllByText('缺失')
  await userEvent.hover(missing[0])
  expect(await screen.findByText('调度记录未关联')).toBeInTheDocument()
  // 日报在页面底部的折叠条里（原型），展开后看到缺失原因
  await userEvent.click(screen.getByText('当日日报（未生成）'))
  const all = await screen.findAllByText('缺失')
  await userEvent.hover(all[all.length - 1])
  expect(await screen.findByText('没有日报')).toBeInTheDocument()
})

test('paper page only displays masked webhook', async () => {
  const list = { schema_version: 1, enabled: true, accounts: [{ id: 'p1', name: '模拟一号', strategy_name: 'S', version_id: 'v1', status: 'running', activation_date: '2026-11-19', error: null, total_value: 100001, return_ratio: .00001, max_drawdown_ratio: 0, position_count: 0, recent_nav: [] as number[] }] }
  const detail = { ...list.accounts[0], schema_version: 1, enabled: true, backtest_id: 'b1', strategy_id: 's1', initial_cash: 100000, cash: 100001,
    notify_mask: '••••••abcdef', positions: [], orders: [], fills: [], rejects: [], events: [], logs: [], runs: [], equity: [], source_backtest: [], day, missing: { fill_reference: '模拟成交尚未记录独立参考价' } }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => new Response(JSON.stringify(String(u).endsWith('/paper') ? list : detail), { status: 200 })))
  wrap(<PaperPage />)
  // 原型：通知设置在账户明细的 Tab 里
  await userEvent.click(await screen.findByRole('tab', { name: '通知设置' }))
  // 净值不足两天：列表迷你图位置显示缺失而不是空白
  expect(screen.getAllByText('缺失').length).toBeGreaterThan(0)
  expect(await screen.findByText(/已配置 ••••••abcdef/)).toBeInTheDocument()
  expect(screen.queryByText(/qyapi\.weixin/)).toBeNull()
  // 账户操作在行尾菜单里，有确认框
  await userEvent.click(screen.getByRole('button', { name: '模拟一号 操作' }))
  expect(await screen.findByText('暂停账户…')).toBeInTheDocument()
})

test('paper distinguishes duplicate names in first column and confirm dialogs, translates rejects and scopes comparison (#858)', async () => {
  // 同名两行，且前 8 位 ID 碰撞，测试短 ID 自动延长与不同启用日不可直比提示
  const acc1 = {
    id: 'abcdef1200011111', name: '主力结构', strategy_name: 'Structural V1.2', version_id: 'v11111111aaa',
    status: 'running', activation_date: '2026-10-10', error: null, total_value: 112000, return_ratio: 0.12,
    max_drawdown_ratio: 0.03, position_count: 2, recent_nav: [100000, 112000],
  }
  const acc2 = {
    id: 'abcdef1299992222', name: '主力结构', strategy_name: 'Structural V1.2', version_id: 'v22222222bbb',
    status: 'paused', activation_date: '2026-11-15', error: null, total_value: 101000, return_ratio: 0.01,
    max_drawdown_ratio: 0.01, position_count: 0, recent_nav: [100000, 101000],
  }
  const list = { schema_version: 1, enabled: true, accounts: [acc1, acc2] }
  const detail1 = {
    ...acc1, schema_version: 1, enabled: true, backtest_id: 'bt1', strategy_id: 's1', initial_cash: 100000, cash: 50000,
    notify_mask: null, positions: [], orders: [], fills: [], events: [], logs: [], runs: [], day,
    cost_assumption: 'qsys 实盘档位（佣金万0.75最低5元 / 滑点 0.05% / 印花税 0.05% / 含过户费）',
    source_cost_assumption: '聚宽默认（滑点 0.123% / 印花税 0.1% / 无过户费）',
    rejects: [
      { at: '2026-11-18T15:00:00+08:00', symbol: '600000.SH', qty: 100, reason: 'PAPER ACCOUNT PAUSED' },
      { at: '2026-11-18T09:30:00+08:00', symbol: '000001.SZ', qty: 100, reason: 'cash: insufficient cash: 500.00 cannot buy one share' },
      { at: '2026-11-18T09:31:00+08:00', symbol: '000002.SZ', qty: 100, reason: 'limit up at 12.34: buy cannot fill' },
      { at: '2026-11-18T09:32:00+08:00', symbol: '000003.SZ', qty: 100, reason: 'custom broker error XYZ' },
      { at: '2026-11-18T09:33:00+08:00', symbol: '000004.SZ', qty: 100, reason: '' },
    ],
    equity: [
      { at: '2026-11-18T15:00:00+08:00', day: '2026-11-18', total_value: 110000, strategy_ratio: 0.10, benchmark_ratio: 0.01 },
      { at: '2026-11-19T15:00:00+08:00', day: '2026-11-19', total_value: 112000, strategy_ratio: 0.12, benchmark_ratio: 0.02 },
    ],
    source_backtest: [
      { day: '2026-11-18', total_value: 120000, return_ratio: 0.20 },
      { day: '2026-11-19', total_value: 121200, return_ratio: 0.212 },
    ],
    missing: { fill_reference: '模拟成交尚未记录独立参考价' },
  }
  const detail2 = {
    ...acc2, schema_version: 1, enabled: true, backtest_id: 'bt2', strategy_id: 's1', initial_cash: 100000, cash: 101000,
    notify_mask: null, positions: [], orders: [], fills: [], rejects: [], events: [], logs: [], runs: [], day,
    cost_assumption: null, source_cost_assumption: null,
    equity: [{ at: '2026-11-19T15:00:00+08:00', day: '2026-11-19', total_value: 101000, strategy_ratio: 0.01, benchmark_ratio: 0.0 }],
    source_backtest: [{ day: '2026-11-19', total_value: 105000, return_ratio: 0.05 }],
    missing: { fill_reference: '模拟成交尚未记录独立参考价' },
  }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    const url = String(u)
    if (url.endsWith('/paper')) return new Response(JSON.stringify(list), { status: 200 })
    if (url.includes(acc2.id)) return new Response(JSON.stringify(detail2), { status: 200 })
    return new Response(JSON.stringify(detail1), { status: 200 })
  }))

  const user = userEvent.setup()
  wrap(<PaperPage />)
  // 1) Hero 明确提示不同启用日不可直比策略优劣
  expect((await screen.findByTestId('hero-subtitle')).textContent).toContain('不同启用日收益不可直接作为策略优劣比较')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[3]).toContain('不同启用日不可直比策略优劣')

  // 2) 第一列内聚模拟标识、延长后的短 ID、启用日与版本，窄屏即可区分同名两行
  const c1 = screen.getByTestId(`paper-account-cell-${acc1.id}`)
  const c2 = screen.getByTestId(`paper-account-cell-${acc2.id}`)
  expect(c1).toHaveTextContent('模拟')
  expect(c1).toHaveTextContent('#abcdef1200')
  expect(c1).toHaveTextContent('启用 2026-10-10')
  expect(c2).toHaveTextContent('#abcdef1299')
  expect(c2).toHaveTextContent('启用 2026-11-15')

  // 3) 对比卡显示共同可比区间与双侧费用口径不一致警示（≥2 日时绘制归一化偏离图）
  const meta = await screen.findByTestId('paper-compare-meta')
  expect(meta).toHaveTextContent('共同可比区间：2026-11-18 ~ 2026-11-19（当前窗口 2 日）')
  expect(meta).toHaveTextContent('模拟费用假设：qsys 实盘档位')
  expect(meta).toHaveTextContent('来源回测费用假设：聚宽默认')
  expect(meta).toHaveTextContent('费用口径不一致')

  // 4) 拒单 Tab：先展示可验证中文原因，再展示原文；未知原因不乱猜；空串标原因缺失
  await user.click(screen.getByRole('tab', { name: /拒单/ }))
  const reasons = await screen.findAllByTestId('paper-reject-reason')
  expect(reasons[0]).toHaveTextContent('模拟账户已暂停，未成交委托撤单')
  expect(reasons[0]).toHaveTextContent('PAPER ACCOUNT PAUSED')
  expect(reasons[1]).toHaveTextContent('可用资金不足（剩余 500.00，不足买入 1 股）')
  expect(reasons[1]).toHaveTextContent('cash: insufficient cash: 500.00 cannot buy one share')
  expect(reasons[2]).toHaveTextContent('触及涨停价（12.34），买单无法成交')
  expect(reasons[3]).toHaveTextContent('未映射原因（见原文）')
  expect(reasons[3]).toHaveTextContent('custom broker error XYZ')
  expect(reasons[4]).toHaveTextContent('原因缺失')

  // 5) 恢复操作确认框包含同名账户的完整身份与启用日更新说明（仅取消，不触发写入）
  await user.click(screen.getByRole('button', { name: '主力结构 #abcdef1299（启用 2026-11-15）操作' }))
  await user.click(await screen.findByText('恢复账户…'))
  const modal = await screen.findByRole('dialog')
  expect(modal).toHaveTextContent('主力结构')
  expect(modal).toHaveTextContent('#abcdef1299')
  expect(modal).toHaveTextContent('恢复后启用日将更新为下一生效日')
  await user.click(within(modal).getByRole('button', { name: /取\s*消/ }))
  // 清理 jsdom 中 Antd Modal.confirm 的离场残留容器，避免影响后续测试
  document.querySelectorAll('.ant-modal-root').forEach((el) => el.remove())

  // 6) 切换到仅单日重合且费用缺失的账户：不绘制误导性偏离柱，并提示费用不可确认
  await user.click(c2)
  expect(await screen.findByTestId('paper-diff-omitted')).toHaveTextContent('不足 2 日，不绘制偏离柱')
  const meta2 = screen.getByTestId('paper-compare-meta')
  expect(meta2).toHaveTextContent('当前窗口仅单日重合（2026-11-19），不足构成可比区间')
  expect(meta2).toHaveTextContent('模拟费用假设：未记录（不可确认）')
})

test('orders map live_orders terminal/pending to labels and summarise in hero KPIs', async () => {
  const order = (id: string, status: string, remaining: number) => ({ id, event_key: 'auction', symbol: '600000.SH', side: 'buy', qty: 100, remaining_qty: remaining,
    order_type: 'limit', limit_price: 10, status, created_at: '2026-11-19T09:25:00+08:00', updated_at: null,
    broker_order_id: 'b1', broker_accepted_at: null, unknown_no_retry: false, stages: [] })
  payload = { schema_version: 1, enabled: true, day, missing: {}, orders: [order('o1', 'terminal', 0), order('o2', 'pending', 100)],
    fills: [{ order_id: 'o1', symbol: '600000.SH', side: 'buy', qty: 100, price: 10, fee: 5, filled_at: '2026-11-19T09:30:00+08:00', broker_trade_id: 't1' }],
    rejects: [{ order_id: 'r1', symbol: '920001.BJ', side: 'buy', qty: 100, reason: '北交所禁开仓', at: '2026-11-19T09:25:00+08:00' }] }
  wrap(<OrdersPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('2 笔委托，1 笔未终结')
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('交易日 2026-11-19')
  expect(screen.getByText('● 已终结')).toBeInTheDocument()
  expect(screen.getByText('◐ 未终结')).toBeInTheDocument()
  expect(screen.queryByText('terminal')).toBeNull()
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[0]).toContain('1 / 2')
  expect(kpis[3]).toMatch(/风控拦截.*1/)
  // 页面内不再有重复的交易日下拉（全局日期在顶栏）
  expect(screen.queryByLabelText('交易日')).toBeNull()
})

test('orders and risk rejects are presented in chronological order with semantic rule labels', async () => {
  const order = (id: string, created_at: string, symbol: string) => ({ id, event_key: 'auction', symbol, side: 'buy', qty: 100, remaining_qty: 0,
    order_type: 'limit', limit_price: 10, status: 'terminal', created_at, updated_at: null,
    broker_order_id: 'b1', broker_accepted_at: null, unknown_no_retry: false, stages: [] })
  payload = { schema_version: 1, enabled: true, day, missing: {},
    orders: [order('o-late', '2026-11-19T14:25:00+08:00', '600002.SH'), order('o-early', '2026-11-19T09:25:00+08:00', '600001.SH')],
    fills: [], rejects: [{ order_id: 'r1', symbol: '600003.SH', side: 'buy', qty: 100,
      reason: 'unresolved dispatch blocks new opening intents', at: '2026-11-19T09:25:15+08:00' }] }
  wrap(<OrdersPage />)
  await screen.findByText('o-early')
  const rows = screen.getAllByRole('row')
  const early = rows.findIndex((row) => row.textContent?.includes('o-early'))
  const late = rows.findIndex((row) => row.textContent?.includes('o-late'))
  expect(early).toBeGreaterThan(-1)
  expect(late).toBeGreaterThan(early)
  expect(riskReasonLabel('unresolved dispatch blocks new opening intents')).toBe('未完成派发，阻断新的开仓委托')
})

test('reconciliation hero shows each layer of the selected day and never counts unknown as consistent', async () => {
  payload = { schema_version: 1, enabled: true, day_scope: 'today', day: { selected: '2026-11-19', available: ['2026-11-18', '2026-11-19'] }, heatmap: [
    { day: '2026-11-18', layer: 'cash', state: 'inconsistent', at: null, detail: '现金差', reason: '盘中资金不一致', mismatch_count: null },
    { day: '2026-11-19', layer: 'cash', state: 'consistent', at: null, detail: '', reason: '实盘资金对账一致', mismatch_count: null },
    { day: '2026-11-19', layer: 'positions', state: 'consistent', at: null, detail: '', reason: '持仓一致', mismatch_count: 0 },
    { day: '2026-11-19', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '尚未接入委托对账', mismatch_count: null }], records: [], risks: [], kill, review: null, missing: {} }
  wrap(<ReconciliationPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('11-19 仅资金、持仓已核对一致；委托 / 成交未核对')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[0]).toContain('✓ 已核对一致')
  expect(kpis[2]).toContain('○ 未核对')
  expect(kpis[3]).toContain('1 天')
  expect(kpis[4]).toContain('下一次对账')
  expect(kpis[5]).toContain('当前停机闸')
  expect(kpis[5]).toContain('停机闸已解除')
})

test('runs hero shows current binding, sums orders and the slowest step', async () => {
  const run = (key: string, phase: string, sched: string | null, start: string, ms: number, orders: number) => ({ event_key: key, phase, scheduled_at: sched, started_at: start,
    finished_at: start, duration_ms: ms, status: 'completed', candidates: phase === 'auction' ? 12 : null, routed: phase === 'auction' ? 3 : null, passed: phase === 'auction' ? 1 : null,
    orders, rejects: 0, summary: '', reasons: {}, note: '', error: '', event_status: null, event_detail: null })
  payload = { schema_version: 1, enabled: true, day, report_text: null, binding, missing: {}, runs: [
    run('a', 'auction', '2026-11-19T09:25:00+08:00', '2026-11-19T09:25:10+08:00', 2100, 2),
    run('b', 'checkpoint', '2026-11-19T10:05:00+08:00', '2026-11-19T10:05:44+08:00', 2400, 1),
    run('c', 'bar', null, '2026-11-19T15:00:01+08:00', 700, 0)] }
  wrap(<RunsPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('3 个策略事件全部完成')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  // #709：第一格为当前绑定的策略版本与 live-core 发布
  expect(kpis[0]).toContain('24f79413 · d540c86')
  expect(kpis[0]).toContain('当前绑定 · 结构模拟')
  expect(kpis[1]).toContain('12')
  expect(kpis[2]).toContain('3 / 0')
  expect(kpis[3]).toContain('2.4s')
})

test('reconciliation shows a 30-day matrix, gate sources and clickable inconsistencies; no checklist while clear', async () => {
  payload = { schema_version: 1, enabled: true, day: { selected: '2026-11-20', available: ['2026-09-30', '2026-11-20'] }, heatmap: [
    { day: '2026-09-30', layer: 'cash', state: 'inconsistent', at: null, detail: 'reconcile: INCONSISTENT (cash diff 49,998.69)' },
    { day: '2026-11-20', layer: 'cash', state: 'consistent', at: null, detail: '' }], records: [], risks: [],
    kill: { state: 'clear', label: '停机闸已解除', message: '仅表示三处停机闸未生效', sources: [
      { id: 'linux', name: 'Linux 本地停机闸', state: 'clear', reason: '未发现停机标记', recorded_at: null },
      { id: 'agent', name: 'Windows 实盘 agent', state: 'unknown', reason: '心跳过期', recorded_at: '2026-11-20T15:00:00+08:00' }] },
    review: null, missing: { kill_review: '没有核对记录' } }
  wrap(<ReconciliationPage />)
  expect(await screen.findByTestId('recon-matrix')).toBeInTheDocument()
  expect(screen.queryByText('解除停机闸前还差什么？')).toBeNull()
  const sources = screen.getAllByTestId('kill-source').map((x) => x.textContent)
  expect(sources[0]).toContain('● 未生效')
  expect(sources[1]).toContain('○ 未知')
  await userEvent.click(screen.getByText('reconcile: INCONSISTENT (cash diff 49,998.69)'))
  expect(location.search).toContain('day=2026-09-30')
  expect(screen.getByText('急停记录')).toBeInTheDocument()
})

test('lifecycle lane merges same-instant stages and labels repeated stages once, without inventing times', () => {
  const lane = laneOf({ id: 'q1', event_key: 'a', symbol: '603078.SH', side: 'buy', qty: 100, remaining_qty: 0, order_type: 'limit', limit_price: 26.11,
    status: 'terminal', created_at: '2026-11-20T09:25:10+08:00', updated_at: null, broker_order_id: '817', broker_accepted_at: null, unknown_no_retry: false, stages: [
      { state: 'created', at: '2026-11-20T09:25:14.148+08:00', detail: null }, { state: 'risk_passed', at: '2026-11-20T09:25:14.148+08:00', detail: null },
      { state: 'sent', at: '2026-11-20T09:25:14.148+08:00', detail: null }, { state: 'accepted', at: '2026-11-20T09:25:17.675+08:00', detail: '0/100' },
      { state: 'unknown', at: null, detail: null },
      { state: 'filled', at: '2026-11-20T09:30:00+08:00', detail: 't1' }, { state: 'filled', at: '2026-11-20T09:30:01.956+08:00', detail: '100/100' }] })
  // 原点取“意图生成”阶段的记录时刻（原型 t0 = 首个阶段）；同刻阶段合点，偏移 0 夹到对数轴下限 0.01s
  expect(lane.points.map((x) => x.names)).toEqual([['意图生成', '风控通过', '已发送'], ['券商受理'], ['已成交'], []])
  expect(lane.points[0].offset).toBe(0.01)
  expect(lane.points[1].offset).toBeCloseTo(3.527, 2)
  expect(lane.points).toHaveLength(4) // 没有时刻的 unknown 阶段不画点
})

test('paper list draws the recent 40-day nav sparkline', async () => {
  const list = { schema_version: 1, enabled: true, accounts: [{ id: 'p1', name: '模拟一号', strategy_name: 'S', version_id: 'v1', status: 'running', activation_date: '2026-11-19', error: null, total_value: 100001, return_ratio: .00001, max_drawdown_ratio: 0, position_count: 0, recent_nav: [100000, 100500, 100001] }] }
  const detail = { ...list.accounts[0], schema_version: 1, enabled: true, backtest_id: 'b1', strategy_id: 's1', initial_cash: 100000, cash: 100001,
    notify_mask: null, positions: [], orders: [], fills: [], rejects: [], events: [], logs: [], runs: [], equity: [], source_backtest: [], day, missing: {} }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => new Response(JSON.stringify(String(u).endsWith('/paper') ? list : detail), { status: 200 })))
  wrap(<PaperPage />)
  expect(await screen.findByRole('img', { name: '近 40 个交易日收盘结算后的总资产' })).toBeInTheDocument()
})

test('live positions show name, today change from direct pre_close, and link stats', async () => {
  const created = '2026-11-19T09:25:00+08:00'
  payload = { schema_version: 1, enabled: true, day, posture: 'trading', posture_label: '可下单',
    observation: { at: '2026-11-19T14:00:00+08:00', cash: 90000, market_value: 20000, total_value: 110000, return_ratio: null },
    positions: [
      { symbol: '600000.SH', name: '浦发银行', total_qty: 1000, available_qty: 1000, avg_cost: 10, last_price: null, market_value: 10500, reserved_qty: 0, pre_close: 10, pre_close_day: '2026-11-19' },
      { symbol: '000001.SZ', name: null, total_qty: 1000, available_qty: 1000, avg_cost: 9, last_price: null, market_value: 9500, reserved_qty: 0, pre_close: null, pre_close_day: null }],
    heartbeats: [], kill, risks: [], equity: [], order_count: 0, link_faults: 2,
    missing: { pre_close: '当日昨收随 17:00 日线同步入库' } }
  ordersPayload = { schema_version: 1, enabled: true, day, fills: [], rejects: [], missing: {}, orders: [
    { id: 'o1', stages: [{ state: 'created', at: created, detail: null }, { state: 'accepted', at: '2026-11-19T09:25:01.200+08:00', detail: null }] },
    { id: 'o2', stages: [{ state: 'created', at: created, detail: null }] }] }
  wrap(<LivePage />)
  const row = (await screen.findByText('浦发银行')).closest('tr')!
  expect(row.textContent).toContain('+5.00%')   // 10.5 ÷ 10 − 1
  const other = screen.getByText('000001.SZ').closest('tr')!
  expect(other.textContent).toContain('缺失')
  const stats = document.querySelector('[data-region="link-stats"]')!
  expect(stats.textContent).toContain('2 次')
  expect(await screen.findByText('1.20s')).toBeInTheDocument()
  expect(stats.textContent).toContain('意图 → 券商受理 · 1 笔')
})

test('reconciliation shows kill history from observer and hides baseline rows', async () => {
  payload = { schema_version: 1, enabled: true, day, heatmap: [], records: [], risks: [], kill, review: null, missing: {},
    kill_events: [
      { observed_at: '2026-11-17T18:10:00+08:00', source: 'redis', state: 'clear', reason: null, stamp: null, baseline: false },
      { observed_at: '2026-11-17T09:25:08+08:00', source: 'redis', state: 'engaged', reason: '竞价熔断', stamp: '2026-11-17T09:25:03+08:00', baseline: false },
      { observed_at: '2026-11-16T08:00:00+08:00', source: 'linux_local', state: 'clear', reason: null, stamp: null, baseline: true }] }
  wrap(<ReconciliationPage />)
  const rows = await screen.findAllByTestId('kill-event')
  expect(rows).toHaveLength(2)
  expect(rows[0].textContent).toContain('观测到解除')
  expect(rows[1].textContent).toContain('落闸')
  expect(rows[1].textContent).toContain('09:25:03')
  expect(rows[1].textContent).toContain('竞价熔断')
})

test('reconciliation kill history unreadable stays missing', async () => {
  payload = { schema_version: 1, enabled: true, day, heatmap: [], records: [], risks: [], kill, review: null,
    kill_events: null, missing: { kill_events: '健康观察库未配置' } }
  wrap(<ReconciliationPage />)
  const region = (await screen.findByText(/近 30 天状态变化/)).parentElement!
  expect(region.textContent).toContain('缺失')
})

test('live account panel prefers intraday samples and falls back to daily closes', async () => {
  const base = { schema_version: 1, enabled: true, day, posture: 'trading', posture_label: '可下单',
    observation: { at: '2026-11-19T14:00:00+08:00', cash: 90000, market_value: 10000, total_value: 100000, return_ratio: null },
    positions: [], heartbeats: [], kill, risks: [], equity: [{ day: '2026-11-18', total_value: 99000 }, { day: '2026-11-19', total_value: 100000 }],
    order_count: 0, link_faults: 0, missing: {} }
  payload = { ...base, intraday: [
    { at: '2026-11-19T09:30:00+08:00', total_value: 100000, cash: 90000, market_value: 10000 },
    { at: '2026-11-19T09:31:00+08:00', total_value: 100050, cash: 90000, market_value: 10050 }] }
  const { unmount } = wrap(<LivePage />)
  expect(await screen.findByText('2026-11-19 当日分时 · 2 个券商快照')).toBeInTheDocument()
  unmount()
  payload = { ...base, intraday: [], missing: {} }
  wrap(<LivePage />)
  expect(await screen.findByText(/该日没有分时样本.*近 2 个交易日收盘观测/)).toBeInTheDocument()
})

test('historical live view labels missing current-only facts instead of showing current positions', async () => {
  payload = {
    schema_version: 1, enabled: true, historical: true,
    day: { selected: '2026-11-18', available: ['2026-11-18'] }, posture: 'unknown', posture_label: '历史账户快照',
    observation: { at: '2026-11-18T15:00:00+08:00', cash: 90000, market_value: 10000, total_value: 100000, return_ratio: null },
    positions: [], heartbeats: [
      { source: 'core', at: null, age_seconds: null, threshold_seconds: null, fresh: null, detail: null, version: null },
      { source: 'redis_rtt', at: null, age_seconds: null, threshold_seconds: null, fresh: null, detail: null, version: null },
      { source: 'agent', at: null, age_seconds: null, threshold_seconds: null, fresh: null, detail: null, version: null },
      { source: 'executor', at: null, age_seconds: null, threshold_seconds: null, fresh: null, detail: null, version: 'abc123def456' },
    ], kill: { state: 'unknown', label: '历史停机状态缺失', message: 'missing', sources: [] }, risks: [
      { id: 'max_position_weight', label: '单票占比', value: null, limit: .05, ratio: null, unit: 'ratio', state: 'unknown' },
      { id: 'max_gross_exposure', label: '总敞口', value: .1, limit: .1, ratio: 1, unit: 'ratio', state: 'warning' },
      { id: 'max_daily_loss', label: '单日亏损', value: null, limit: .02, ratio: null, unit: 'ratio', state: 'unknown' },
      { id: 'max_order_value', label: '单笔委托', value: 0, limit: 10000, ratio: 0, unit: 'yuan', state: 'ok' },
    ], equity: [], intraday: [], order_count: 0, link_faults: 0,
    missing: { positions: '所选交易日未留存持仓明细（#736），不以当前持仓替代', kill: '历史状态未留存', return_ratio: '缺少流水' },
  }
  wrap(<LivePage />)
  expect(await screen.findByText('历史账户快照')).toBeInTheDocument()
  expect(screen.getByText(/所选交易日未留存持仓明细/)).toBeInTheDocument()
  expect(screen.getByText('abc123d')).toBeInTheDocument()
})

test('runs drawer shows four funnel paths, supports filtering, and flags missing historical details', async () => {
  payload = {
    schema_version: 1, enabled: true, day,
    binding: { version_id: 'v12345678', paper_account_name: '模拟一号', release_sha: '1faf2df', released_at: '2026-11-19T08:00:00+08:00' },
    report_text: null, missing: { report: '尚未生成' },
    runs: [
      {
        event_key: '2026-11-19:auction:09:25:00', phase: 'auction',
        scheduled_at: '2026-11-19T09:25:00+08:00', started_at: '2026-11-19T09:25:01+08:00', finished_at: '2026-11-19T09:25:03+08:00',
        duration_ms: 2000, status: 'completed', candidates: 4, routed: 3, passed: 2, orders: 1, rejects: 1,
        summary: '竞价完成', reasons: { '不在低开/高开价格带': 1 }, note: '', error: '', event_status: 'completed', event_detail: null,
        details: [
          { symbol: '000001.SZ', name: '平安银行', step: 'route', reason: '不在低开/高开价格带' },
          { symbol: '000002.SZ', name: '万科A', step: 'gate', reason: '盘中情绪闸门拦截' },
          { symbol: '600000.SH', name: '浦发银行', step: 'allowed', reason: '闸门通过', order_id: 'ord-1', order_side: 'buy', qty: 300, limit_price: 10.5, order_status: 'terminal' },
          { symbol: '600519.SH', name: '贵州茅台', step: 'allowed', reason: '闸门通过', reject_order_id: 'rej-1', reject_reason: '单笔委托超限额', order_side: 'buy', qty: 100, order_status: 'rejected' },
        ],
      },
      {
        event_key: '2026-11-19:checkpoint:11:25:00', phase: 'checkpoint',
        scheduled_at: '2026-11-19T11:25:00+08:00', started_at: '2026-11-19T11:25:01+08:00', finished_at: '2026-11-19T11:25:02+08:00',
        duration_ms: 1000, status: 'completed', candidates: 12, routed: 0, passed: 0, orders: 0, rejects: 0,
        summary: '历史记录', reasons: { '入档前·不在低开/高开价格带': 12 }, note: '', error: '', event_status: 'completed', event_detail: null,
        details: [],
      },
    ],
  }
  const user = userEvent.setup()
  wrap(<RunsPage />)
  await user.click(await screen.findByText('09:25:00'))
  expect(await screen.findByText('委托 ord-1')).toBeInTheDocument()
  expect(screen.getByText('单笔委托超限额')).toBeInTheDocument()
  expect(screen.getByText('查看风控拦截 (rej-1)')).toBeInTheDocument()
  expect(screen.getByText('▲ 闸门拦截')).toBeInTheDocument()
  expect(screen.getByText('○ 入档前过滤')).toBeInTheDocument()
  // 点击“下单/被拒”筛选，过滤掉入档前与闸门拦截标的
  await user.click(screen.getByText('下单/被拒 (2)'))
  expect(screen.queryByText('000001.SZ')).not.toBeInTheDocument()
  expect(screen.getByText('600000.SH')).toBeInTheDocument()
  expect(screen.getByText('600519.SH')).toBeInTheDocument()
  // 切到历史无逐标的记录的运行，必须明确提示“逐标的证据未记录”
  await user.click(screen.getByText('11:25:00'))
  expect(await screen.findByTestId('details-missing-notice')).toHaveTextContent('逐标的证据未记录')
  expect(within(screen.getByRole('dialog')).getByRole('cell', { name: '入档前·不在低开/高开价格带' })).toBeInTheDocument()
})

test('runs expandable funnel explains zero-order stops, dual reasons, missing reasons and links without guessing active empty (#857)', async () => {
  payload = {
    schema_version: 1, enabled: true, day,
    binding: {
      version_id: 'v12345678',
      paper_account_name: '结构模拟',
      release_sha: '1faf2df',
      released_at: '2026-11-19T08:00:00+08:00',
      strategy_id: 'strat-v12',
      strategy_name: 'Structural V1.2',
    },
    report_text: null, missing: { report: '尚未生成' },
    runs: [
      // 1) 43 候选、0 入档、0 发单，同时有 details 和 reasons，两类来源均保留
      {
        event_key: '2026-11-19:auction:09:25:00', phase: 'auction',
        scheduled_at: '2026-11-19T09:25:00+08:00', started_at: '2026-11-19T09:25:01+08:00', finished_at: '2026-11-19T09:25:03+08:00',
        duration_ms: 2000, status: 'completed', candidates: 43, routed: 0, passed: 0, orders: 0, rejects: 0,
        summary: '竞价完成', reasons: { '全局情绪未达标': 43 }, note: '', error: '', event_status: 'completed', event_detail: null,
        details: [
          { symbol: '000001.SZ', name: '平安银行', step: 'route', reason: '不在低开/高开价格带' },
        ],
      },
      // 2) 候选=0 且无任何排除原因（仅 summary 非空）：summary 不得消除原因缺失提示，不推定为主动空仓
      {
        event_key: '2026-11-19:checkpoint:10:30:00', phase: 'checkpoint',
        scheduled_at: '2026-11-19T10:30:00+08:00', started_at: '2026-11-19T10:30:01+08:00', finished_at: '2026-11-19T10:30:02+08:00',
        duration_ms: 1000, status: 'completed', candidates: 0, routed: 0, passed: 0, orders: 0, rejects: 0,
        summary: '检查点完成', reasons: {}, note: '例行完成', error: '', event_status: 'completed', event_detail: null,
        details: [],
      },
      // 3) 部分计数为 null（candidates=5, routed=null）：不得把 null 当 0 或穿透下游
      {
        event_key: '2026-11-19:checkpoint:11:25:00', phase: 'checkpoint',
        scheduled_at: '2026-11-19T11:25:00+08:00', started_at: '2026-11-19T11:25:01+08:00', finished_at: '2026-11-19T11:25:02+08:00',
        duration_ms: 1000, status: 'completed', candidates: 5, routed: null, passed: 0, orders: 0, rejects: 0,
        summary: '', reasons: {}, note: '', error: '', event_status: 'completed', event_detail: null,
        details: [],
      },
      // 4) 过闸 2 但发单 0、风控拦截 2 且无逐标的/聚合原因：计数与原因解耦
      {
        event_key: '2026-11-19:checkpoint:14:50:00', phase: 'checkpoint',
        scheduled_at: '2026-11-19T14:50:00+08:00', started_at: '2026-11-19T14:50:01+08:00', finished_at: '2026-11-19T14:50:02+08:00',
        duration_ms: 1000, status: 'completed', candidates: 2, routed: 2, passed: 2, orders: 0, rejects: 2,
        summary: '', reasons: {}, note: '', error: '', event_status: 'completed', event_detail: null,
        details: [],
      },
    ],
  }
  const user = userEvent.setup()
  wrap(<RunsPage />)
  // Hero 副标题聚合多条零发单停止环节，且声明技术完成不代表业务已解释、不推定主动空仓
  const sub = (await screen.findByTestId('hero-subtitle')).textContent!
  expect(sub).toContain('当日零发单（技术完成不代表业务已解释）')
  expect(sub).toContain('候选 → 入档（全部未入档）')
  expect(sub).toContain('不推定为主动空仓')

  // 点击展开第一行（43 候选、0 入档）：不应触发抽屉，且同时展示逐标的与聚合两类原因与正确入口
  const expandBtns = screen.getAllByRole('button', { name: '展开漏斗说明' })
  await user.click(expandBtns[0])
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  expect(screen.getByTestId('zero-order-stop')).toHaveTextContent('零发单停止环节：候选 → 入档（全部未入档）')
  expect(screen.getByTestId('detail-reasons')).toHaveTextContent('入档前过滤 · 不在低开/高开价格带（1）')
  expect(screen.getByTestId('aggregate-reasons')).toHaveTextContent('全局情绪未达标（43）')
  expect(screen.getByRole('link', { name: '查看当日委托' })).toHaveAttribute('href', '/app/orders?day=2026-11-19')
  expect(screen.getByRole('link', { name: /查看当前绑定策略.*v1234567.*非历史运行快照/ })).toHaveAttribute('href', '/app/strategies?id=strat-v12')

  // 展开第二行（candidates=0 无原因）：仍提示原因缺失且不推定主动空仓
  await user.click(expandBtns[1])
  expect(screen.getByText(/候选数为 0，但未记录无候选原因（保持未知），不推定为主动空仓/)).toBeInTheDocument()

  // 展开第三行（routed=null）：明确显示入档计数未记录，流失未记录，不把 null 当 0
  await user.click(expandBtns[2])
  expect(screen.getByText('零发单停止环节：入档计数未记录（无法定位停止环节）')).toBeInTheDocument()
  expect(screen.getAllByText(/流失未记录/).length).toBeGreaterThan(0)

  // 展开第四行（orders=0, rejects=2 但无原因记录）：定位到风控拦截并提示未留存具体原因，提供风控拦截直达链接
  await user.click(expandBtns[3])
  expect(screen.getByText(/过闸 → 发单（记录到 2 笔风控拦截）/)).toBeInTheDocument()
  expect(screen.getByText(/已记录 2 笔风控拦截，但本条运行未留存具体拦截原因/)).toBeInTheDocument()
  expect(screen.getByRole('link', { name: '查看当日风控拦截' })).toHaveAttribute('href', '/app/orders?day=2026-11-19&focus=rejects')

  // 点击行主体仍可正常打开抽屉
  await user.click(screen.getByText('09:25:00'))
  expect(await screen.findByRole('dialog')).toBeInTheDocument()
})

test('runs omits fake strategy link when binding.strategy_id is null (#857)', async () => {
  payload = {
    schema_version: 1, enabled: true, day,
    binding: { version_id: null, paper_account_name: null, release_sha: null, released_at: null, strategy_id: null, strategy_name: null },
    report_text: null, missing: {},
    runs: [{
      event_key: '2026-11-19:auction:09:25:00', phase: 'auction',
      scheduled_at: '2026-11-19T09:25:00+08:00', started_at: '2026-11-19T09:25:01+08:00', finished_at: '2026-11-19T09:25:02+08:00',
      duration_ms: 1000, status: 'completed', candidates: 10, routed: 0, passed: 0, orders: 0, rejects: 0,
      summary: '', reasons: {}, note: '', error: '', event_status: 'completed', event_detail: null, details: [],
    }],
  }
  const user = userEvent.setup()
  wrap(<RunsPage />)
  await user.click(await screen.findByRole('button', { name: '展开漏斗说明' }))
  expect(screen.getByText('当前绑定策略 ID 未记录')).toBeInTheDocument()
  expect(screen.queryByRole('link', { name: /查看当前绑定策略/ })).toBeNull()
})

test('runs funnel handles keyboard expand, drawer stage filters, invalid counts and partial orders (#857)', async () => {
  payload = {
    schema_version: 1, enabled: true, day,
    binding: { version_id: 'v12345678', paper_account_name: '结构模拟', release_sha: '1faf2df', released_at: '2026-11-19T08:00:00+08:00', strategy_id: 'strat-v12', strategy_name: 'Structural V1.2' },
    report_text: null, missing: {},
    runs: [
      // 1) 计数倒挂（candidates=2, routed=3）：必须显示“计数异常”而不是 -0
      {
        event_key: '2026-11-19:auction:09:25:00', phase: 'auction',
        scheduled_at: '2026-11-19T09:25:00+08:00', started_at: '2026-11-19T09:25:01+08:00', finished_at: '2026-11-19T09:25:02+08:00',
        duration_ms: 1000, status: 'completed', candidates: 2, routed: 3, passed: 0, orders: 0, rejects: 0,
        summary: '', reasons: {}, note: '', error: '', event_status: 'completed', event_detail: null, details: [],
      },
      // 2) 有发单也有拒单（orders=1, rejects=1）：非零发单，不误标零发单停止环节，且抽屉漏斗点击精确联动对应 filter
      {
        event_key: '2026-11-19:checkpoint:10:30:00', phase: 'checkpoint',
        scheduled_at: '2026-11-19T10:30:00+08:00', started_at: '2026-11-19T10:30:01+08:00', finished_at: '2026-11-19T10:30:02+08:00',
        duration_ms: 1000, status: 'completed', candidates: 4, routed: 3, passed: 2, orders: 1, rejects: 1,
        summary: '', reasons: {}, note: '', error: '', event_status: 'completed', event_detail: null,
        details: [
          { symbol: '000001.SZ', name: '平安银行', step: 'route', reason: '价格带过滤' },
          { symbol: '000002.SZ', name: '万科A', step: 'gate', reason: '情绪闸门拦截' },
          { symbol: '600000.SH', name: '浦发银行', step: 'allowed', reason: '闸门通过', order_id: 'ord-9', order_side: 'buy', qty: 100, limit_price: 10, order_status: 'terminal' },
          { symbol: '600519.SH', name: '贵州茅台', step: 'allowed', reason: '闸门通过', reject_order_id: 'rej-9', reject_reason: '单笔超限', order_side: 'buy', qty: 100, order_status: 'rejected' },
        ],
      },
    ],
  }
  const user = userEvent.setup()
  wrap(<RunsPage />)
  const expandBtns = await screen.findAllByRole('button', { name: '展开漏斗说明' })
  // 键盘 Space 展开第一行，不应误触发抽屉，且点击展开区内容也不打开抽屉
  expandBtns[0].focus()
  await user.keyboard(' ')
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  const invalidExp = screen.getByTestId('funnel-explanation')
  expect(invalidExp).toHaveTextContent('候选 2→（计数异常）→入档 3')
  expect(invalidExp).toHaveTextContent('零发单停止环节：计数异常（无法定位停止环节）')
  await user.click(invalidExp)
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

  // 打开第二行（orders=1, rejects=1）抽屉：不出现零发单停止环节，且点击漏斗按钮精确联动对应桶
  await user.click(screen.getByText('10:30:00'))
  const dialog = await screen.findByRole('dialog')
  expect(within(dialog).queryByTestId('zero-order-stop')).toBeNull()
  // 点击“过闸” -> 筛出闸门通过（600000.SH + 600519.SH），不含入档前/闸门拦截
  await user.click(within(dialog).getByRole('button', { name: '筛选闸门通过' }))
  expect(within(dialog).getByText('600000.SH')).toBeInTheDocument()
  expect(within(dialog).getByText('600519.SH')).toBeInTheDocument()
  expect(within(dialog).queryByText('000001.SZ')).toBeNull()
  expect(within(dialog).queryByText('000002.SZ')).toBeNull()
  // 点击入档前流失 -> 只剩 000001.SZ
  await user.click(within(dialog).getByRole('button', { name: '筛选入档前过滤' }))
  expect(within(dialog).getByText('000001.SZ')).toBeInTheDocument()
  expect(within(dialog).queryByText('600000.SH')).toBeNull()
  // 点击闸门拦截流失 -> 只剩 000002.SZ
  await user.click(within(dialog).getByRole('button', { name: '筛选闸门拦截' }))
  expect(within(dialog).getByText('000002.SZ')).toBeInTheDocument()
  expect(within(dialog).queryByText('000001.SZ')).toBeNull()
})

test('orders page opens matching order drawer from ?order query parameter', async () => {
  history.replaceState(null, '', '/app/orders?order=ord-jump')
  payload = {
    schema_version: 1, enabled: true, day, fills: [], rejects: [], missing: {},
    orders: [{
      id: 'ord-jump', event_key: 'e1', symbol: '600000.SH', side: 'buy', qty: 300, remaining_qty: 0,
      order_type: 'limit', limit_price: 10.5, status: 'terminal',
      created_at: '2026-11-19T09:25:01+08:00', updated_at: '2026-11-19T09:25:05+08:00',
      broker_order_id: 'B-999', broker_accepted_at: '2026-11-19T09:25:02+08:00', unknown_no_retry: false,
      stages: [{ state: 'created', at: '2026-11-19T09:25:01+08:00', detail: null }],
    }],
  }
  wrap(<OrdersPage />)
  expect(await screen.findByText('委托 ord-jump')).toBeInTheDocument()
  history.replaceState(null, '', '/app/orders')
})

test('orders page announces unknown_no_retry orders via role=alert', async () => {
  payload = {
    schema_version: 1, enabled: true, day, fills: [], rejects: [], missing: {},
    orders: [{
      id: 'ord-unk', event_key: 'e1', symbol: '600000.SH', side: 'buy', qty: 100, remaining_qty: 100,
      order_type: 'limit', limit_price: 10.5, status: 'unknown',
      created_at: '2026-11-19T09:25:01+08:00', updated_at: '2026-11-19T09:25:05+08:00',
      broker_order_id: null, broker_accepted_at: null, unknown_no_retry: true,
      stages: [{ state: 'created', at: '2026-11-19T09:25:01+08:00', detail: null }],
    }],
  }
  wrap(<OrdersPage />)
  expect(await screen.findByRole('alert')).toHaveTextContent('存在 1 笔状态未知委托')
})

test('paper webhook form validates URL, blocks POST, and announces save status or failure', async () => {
  const user = userEvent.setup()
  let postCount = 0
  let failNext = false
  vi.stubGlobal('fetch', vi.fn(async (u: string, init?: RequestInit) => {
    if (init?.method === 'POST') {
      postCount += 1
      if (failNext) return new Response(JSON.stringify({ error: { code: 'http_500', message: '写入失败' } }), { status: 500 })
      return new Response('{}', { status: 200 })
    }
    if (u.includes('/paper/acc1')) {
      return new Response(JSON.stringify({
        schema_version: 1, enabled: true, id: 'acc1', name: '模拟一号', status: 'running',
        strategy_name: 'S1', version_id: 'v123456789012', day, error: null, notify_mask: null,
        equity: [], source_backtest: [], positions: [], orders: [], fills: [], rejects: [], events: [], runs: [],
        missing: { recovery: '', fill_reference: '' },
      }))
    }
    return new Response(JSON.stringify({
      schema_version: 1, enabled: true,
      accounts: [{ id: 'acc1', name: '模拟一号', strategy_name: 'S1', version_id: 'v123456789012', status: 'running', return_ratio: null, max_drawdown_ratio: null, position_count: 0, recent_nav: [], activation_date: '2026-11-01' }],
    }))
  }))
  wrap(<PaperPage />)
  await user.click(await screen.findByRole('tab', { name: '通知设置' }))
  const input = await screen.findByLabelText('通知 Webhook')
  await user.type(input, 'not-a-url')
  await user.click(screen.getByRole('button', { name: '保存通知' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('http:// 或 https://')
  expect(input).toHaveAttribute('aria-invalid', 'true')
  expect(postCount).toBe(0)

  await user.clear(input)
  await user.type(input, 'https://hooks.example.com/abc')
  await user.click(screen.getByRole('button', { name: '保存通知' }))
  await waitFor(() => expect(postCount).toBe(1))
  expect(await screen.findByText(/已保存通知 Webhook/)).toHaveAttribute('role', 'status')

  failNext = true
  const inputAfter = await screen.findByLabelText('通知 Webhook')
  await user.type(inputAfter, 'https://hooks.example.com/fail')
  await user.click(await screen.findByRole('button', { name: /保存通知/ }))
  expect(await screen.findByRole('alert')).toHaveTextContent('写入失败')
})

test('historical orders with unknown_no_retry downgrade banner from alert to note', async () => {
  history.replaceState(null, '', '/app/orders?day=2026-11-18')
  payload = {
    schema_version: 1, enabled: true, day: { selected: '2026-11-18', available: ['2026-11-19', '2026-11-18'] },
    fills: [], rejects: [], missing: {},
    orders: [{
      id: 'ord-unk-hist', event_key: 'e1', symbol: '600000.SH', side: 'buy', qty: 100, remaining_qty: 100,
      order_type: 'limit', limit_price: 10.5, status: 'unknown',
      created_at: '2026-11-18T09:25:01+08:00', updated_at: '2026-11-18T09:25:05+08:00',
      broker_order_id: null, broker_accepted_at: null, unknown_no_retry: true,
      stages: [{ state: 'created', at: '2026-11-18T09:25:01+08:00', detail: null }],
    }],
  }
  wrap(<OrdersPage />)
  expect(await screen.findByRole('note')).toHaveTextContent('2026-11-18 存在 1 笔状态未知委托')
  expect(screen.queryByRole('alert')).toBeNull()
  history.replaceState(null, '', '/app/orders')
})

test('default historical live links use actual day without copying other query params', async () => {
  history.replaceState(null, '', '/app/live?focus=other')
  payload = { ...trading.live, historical: true, posture_label: '历史账户快照' }
  wrap(<LivePage />)
  expect(await screen.findByRole('link', { name: /去对账/ })).toHaveAttribute('href', '/app/recon?day=2026-11-19')
  await userEvent.click(screen.getByRole('button', { name: /停机闸/ }))
  expect(location.pathname + location.search).toBe('/app/recon?day=2026-11-19')
})

test('broker active and system cumulative counts stay separate and live links stay undated', async () => {
  payload = trading.live
  ordersPayload = { ...trading.orders, orders: [{ ...trading.orders.orders[0], status: 'terminal', remaining_qty: 0, unknown_no_retry: false }] }
  wrap(<LivePage />)
  const card = await screen.findByRole('button', { name: /系统当日累计/ })
  expect(card).toHaveTextContent(/系统当日累计.*1.*券商活动委托 0/)
  await userEvent.click(card)
  expect(location.pathname + location.search).toBe('/app/orders')
})

test('cross-day orders do not supply count or latency to live', async () => {
  payload = trading.live
  ordersPayload = { ...trading.orders, day: { ...day, selected: '2026-11-18' } }
  wrap(<LivePage />)
  expect(await screen.findByRole('button', { name: /系统当日累计/ })).toHaveTextContent('缺失')
})

test('order lifecycle distinguishes a confirmed empty day', async () => {
  payload = { ...trading.orders, orders: [], fills: [], rejects: [], missing: {} }
  wrap(<OrdersPage />)
  expect(await screen.findByText('当日无委托，无生命周期')).toBeVisible()
})

test('unreadable orders do not claim an empty day', async () => {
  payload = { ...trading.orders, orders: [], missing: { orders: '委托读取权限不足' } }
  wrap(<OrdersPage />)
  expect(await screen.findByTestId('hero-subtitle')).toHaveTextContent('委托读取权限不足')
  expect(document.body.textContent).not.toMatch(/当日没有委托|当日无委托|全部终态/)
})

test('partial transitions keep the unknown warning and never claim a complete timeline', async () => {
  payload = { ...trading.orders, missing: { transitions: '阶段记录不完整' } }
  wrap(<OrdersPage />)
  expect(await screen.findByTestId('hero-subtitle')).toHaveTextContent('阶段记录不完整')
  expect(screen.getByText(/按交易契约不自动重发/)).toBeVisible()
})

test('selected reconciliation outside heatmap uses selected_layers without extending the matrix', async () => {
  payload = {
    ...trading.reconciliation,
    day_scope: 'historical',
    day,
    selected_layers: [
      { day: '2026-11-19', layer: 'cash', state: 'not_applicable', at: '2026-11-19T15:30:00+08:00', detail: '', reason: '影子模式账户非核心独占，资金差仅作观测留痕、不参与一致性判定', mismatch_count: null },
      { day: '2026-11-19', layer: 'positions', state: 'consistent', at: '2026-11-19T15:30:00+08:00', detail: '', reason: '持仓数量与券商快照一致', mismatch_count: 0 },
      { day: '2026-11-19', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '尚未接入券商委托/成交逐笔对账；无本地委托不自动免核；#804 执行归因不替代本层对账', mismatch_count: null },
    ],
    heatmap: [],
    records: [
      { consistent: true, layer: 'eod', mode: 'shadow', cash_diff: 123, mismatches: 0, detail: 'reconcile: consistent', at: '2026-11-19T15:30:00+08:00' },
    ],
  }
  wrap(<ReconciliationPage />)
  expect(await screen.findByTestId('hero-title')).toHaveTextContent('11-19 仅持仓已核对一致；委托 / 成交未核对；资金不适用')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[0]).toContain('⊘ 不适用')
  expect(kpis[1]).toContain('✓ 已核对一致')
  expect(kpis[2]).toContain('○ 未核对')
  expect(document.body.textContent).toContain('共 0 个有记录交易日')
  expect(document.body.textContent).toContain('影子模式账户非核心独占')
})

test('reconciliation distinguishes historical inconsistency from current live kill switch and states #804 boundary', async () => {
  payload = {
    ...trading.reconciliation,
    day_scope: 'historical',
    day: { selected: '2026-11-18', available: ['2026-11-19', '2026-11-18'] },
    selected_layers: [
      { day: '2026-11-18', layer: 'cash', state: 'inconsistent', at: '2026-11-18T10:00:00+08:00', detail: 'cash diff', reason: '盘中资金对账不一致', mismatch_count: null },
      { day: '2026-11-18', layer: 'positions', state: 'unknown', at: '2026-11-18T10:00:00+08:00', detail: 'cash diff', reason: '联合失败未拆分持仓', mismatch_count: null },
      { day: '2026-11-18', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '无本地委托不自动免核', mismatch_count: null },
    ],
    records: [
      { consistent: false, layer: 'intraday', mode: 'live', cash_diff: 50, mismatches: 0, detail: 'cash diff', at: '2026-11-18T10:00:00+08:00' },
    ],
    kill: { ...kill, state: 'stopped', label: '停机闸已触发' },
    review: { reviewed_at: '2026-11-19T16:00:00+08:00', overall: 'ready', engaged: true, stale: false, items: [] },
  }
  wrap(<ReconciliationPage />)
  expect(await screen.findByRole('alert')).toHaveTextContent('当前实时停机闸已触发')
  expect(screen.getByRole('note')).toHaveTextContent('历史对账记录（2026-11-18）')
  expect(screen.getByTestId('recon-coverage-note')).toHaveTextContent('无本地委托不自动免核')
  expect(screen.getByTestId('recon-coverage-note')).toHaveTextContent('#804')
  expect(document.body.textContent).toContain('当前实时状态，非所选日历史')
  expect(screen.queryByRole('button', { name: /解除/ })).toBeNull()
})

test('reconciliation never claims full consistency when orders layer is unverified even if review is ready', async () => {
  payload = {
    ...trading.reconciliation,
    day_scope: 'today',
    review: { reviewed_at: '2026-11-19T16:00:00+08:00', overall: 'ready', engaged: false, stale: false, items: [] },
  }
  wrap(<ReconciliationPage />)
  expect(await screen.findByTestId('hero-title')).toHaveTextContent('11-19 仅资金、持仓已核对一致；委托 / 成交未核对')
  expect(document.body.textContent).toContain('已核对层 0 天不一致 · 1/1 个有记录交易日存在未核对层')
  expect(document.body.textContent).toContain('近 30 日已核对层未发现不一致（委托 / 成交等未核对层不计入一致）')
})

test('reconciliation dirty records do not trigger false inconsistency and eod joint failure states unattributed', async () => {
  payload = {
    ...trading.reconciliation,
    day_scope: 'today',
    selected_layers: [
      { day: '2026-11-19', layer: 'cash', state: 'unknown', at: null, detail: null, reason: '关键字段无效', mismatch_count: null },
      { day: '2026-11-19', layer: 'positions', state: 'unknown', at: null, detail: null, reason: '关键字段无效', mismatch_count: null },
      { day: '2026-11-19', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '未接入委托对账', mismatch_count: null },
    ],
    records: [
      { at: null, layer: 'intraday', mode: 'live', consistent: null, cash_diff: null, mismatches: null, detail: 'corrupt' },
    ],
  }
  const { unmount } = wrap(<ReconciliationPage />)
  expect(await screen.findByTestId('hero-title')).toHaveTextContent('11-19 尚无已核对一致层；资金、持仓、委托 / 成交未核对')
  expect(screen.queryByRole('alert')).toBeNull()
  unmount()

  // 缺失 mode 的台账失败记录按无效字段处理，不误报确定联合失败
  payload = {
    ...trading.reconciliation,
    day_scope: 'today',
    selected_layers: [
      { day: '2026-11-19', layer: 'cash', state: 'unknown', at: null, detail: null, reason: '缺少有效运行模式', mismatch_count: null },
      { day: '2026-11-19', layer: 'positions', state: 'unknown', at: null, detail: null, reason: '联合失败未拆分持仓', mismatch_count: null },
      { day: '2026-11-19', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '未接入委托对账', mismatch_count: null },
    ],
    records: [
      { at: '2026-11-19T15:30:00+08:00', layer: 'eod', mode: '', consistent: false, cash_diff: 0, mismatches: 0, detail: 'missing mode' },
    ],
  }
  const missingModeView = wrap(<ReconciliationPage />)
  expect(await screen.findByTestId('hero-title')).toHaveTextContent('11-19 尚无已核对一致层；资金、持仓、委托 / 成交未核对')
  expect(screen.queryByRole('alert')).toBeNull()
  missingModeView.unmount()

  payload = {
    ...trading.reconciliation,
    day_scope: 'today',
    selected_layers: [
      { day: '2026-11-19', layer: 'cash', state: 'unknown', at: '2026-11-19T15:30:00+08:00', detail: '1 orders still non-terminal', reason: '收盘联合对账失败未拆分', mismatch_count: null },
      { day: '2026-11-19', layer: 'positions', state: 'unknown', at: '2026-11-19T15:30:00+08:00', detail: '1 orders still non-terminal', reason: '联合失败未拆分持仓', mismatch_count: null },
      { day: '2026-11-19', layer: 'orders', state: 'unknown', at: null, detail: null, reason: '未接入委托对账', mismatch_count: null },
    ],
    records: [
      { at: '2026-11-19T15:30:00+08:00', layer: 'eod', mode: 'live', consistent: false, cash_diff: 0, mismatches: 0, detail: '1 orders still non-terminal' },
    ],
  }
  wrap(<ReconciliationPage />)
  expect(await screen.findByTestId('hero-title')).toHaveTextContent('11-19 存在 1 次联合对账未通过（未拆分至单层）')
  expect(screen.getByRole('alert')).toHaveTextContent('联合对账未通过（未拆分至单层')
})

test('position drawer links to orders on the explicitly selected day only', async () => {
  history.replaceState(null, '', '/app/live?day=2026-11-19&focus=other')
  payload = trading.live
  wrap(<LivePage />)
  await userEvent.click(await screen.findByText('600000.SH'))
  await userEvent.click(await screen.findByText(/在委托与成交中查看/))
  expect(location.pathname + location.search).toBe('/app/orders?day=2026-11-19')
})

test('latency counts only complete, valid and ordered stage pairs', async () => {
  const created = '2026-11-19T09:25:01+08:00'
  const orders = [null, 'invalid', '2026-11-19T09:25:00+08:00', '2026-11-19T09:25:03+08:00'].map((at, i) => ({
    ...trading.orders.orders[0], id: String(i), stages: [{ state: 'created', at: created }, { state: 'accepted', at }],
  }))
  payload = { ...trading.orders, orders }
  wrap(<OrdersPage />)
  expect(await screen.findByText('有效样本 1 笔')).toBeVisible()
  expect(screen.getByText('2.00s')).toBeVisible()
})

test('changing day closes old order details and replaces stale deep links', async () => {
  history.replaceState(null, '', '/app/orders?day=2026-11-19&order=o1')
  payload = trading.orders
  wrap(<OrdersPage />)
  expect(await screen.findByText('委托 o1')).toBeInTheDocument()
  payload = { ...trading.orders, day: { selected: '2026-11-18', available: ['2026-11-18'] }, orders: [], fills: [], rejects: [] }
  act(() => setSearch({ day: '2026-11-18' }))
  expect(await screen.findByText('当日无委托，无生命周期')).toBeVisible()
  expect(screen.queryByText('委托 o1')).not.toBeInTheDocument()
  expect(location.search).toBe('?day=2026-11-18')
})

test('refreshing an undated live page cannot reopen the previous session position', async () => {
  payload = trading.live
  wrap(<LivePage />)
  await userEvent.click(await screen.findByText('600000.SH'))
  expect(await screen.findByText(/在委托与成交中查看/)).toBeVisible()
  payload = { ...trading.live, day: { selected: '2026-11-20', available: ['2026-11-20'] }, positions: [] }
  act(() => refreshPage())
  expect(await screen.findByText('当前没有持仓')).toBeInTheDocument()
  expect(screen.queryByText(/在委托与成交中查看/)).not.toBeInTheDocument()
})

test('orders distinguishes orders-with-fills from fully-filled across partial, partial-cancelled, multi-fill, empty, orphan and missing gaps (#864)', async () => {
  const mkOrder = (id: string, status: string, qty: number, remaining_qty: number, unknown_no_retry = false) => ({
    id, event_key: 'auction', symbol: '600000.SH', side: 'buy', qty, remaining_qty,
    order_type: 'limit', limit_price: 10, status, created_at: '2026-11-19T09:25:00+08:00', updated_at: null,
    broker_order_id: 'b1', broker_accepted_at: null, unknown_no_retry, stages: [],
  })
  const mkFill = (order_id: string, qty: number, tradeId: string) => ({
    order_id, symbol: '600000.SH', side: 'buy', qty, price: 10, fee: 5,
    filled_at: '2026-11-19T09:30:00+08:00', broker_order_id: 'b1', broker_trade_id: tradeId,
  })

  // 1) 混合场景：完全成交(多笔合计=qty)、部分成交(pending)、部分成交后撤单(cancelled)、剩余为0但可见成交量不足、未成交、孤儿fill
  payload = {
    schema_version: 1, enabled: true, day, missing: {},
    orders: [
      mkOrder('o-full', 'terminal', 200, 0),
      mkOrder('o-part-open', 'pending', 200, 100),
      mkOrder('o-part-cancel', 'cancelled', 200, 100),
      mkOrder('o-short-fill', 'terminal', 200, 0), // remaining_qty=0 但正向成交仅 100 != 200，不计完全成交
      mkOrder('o-unfilled', 'cancelled', 100, 100),
    ],
    fills: [
      mkFill('o-full', 100, 't1'),
      mkFill('o-full', 100, 't2'),
      mkFill('o-part-open', 100, 't3'),
      mkFill('o-part-cancel', 100, 't4'),
      mkFill('o-short-fill', 100, 't5'),
      mkFill('o-unfilled', 0, 't-zero'), // 非正向成交不计入
      mkFill('o-orphan', 100, 't-orphan'), // 跨日/孤儿 fill 不抬高分子
    ],
    rejects: [],
  }
  // 重复 order.id 时分子与分母均去重一致
  const dupSummary = summarizeOrderFills(
    [mkOrder('o-full', 'terminal', 200, 0), mkOrder('o-full', 'terminal', 200, 0)],
    new Map([['o-full', [mkFill('o-full', 100, 't1'), mkFill('o-full', 100, 't2')]]]),
  )
  expect(dupSummary).toEqual({ totalOrders: 1, ordersWithFills: 1, fullyFilled: 1, matchedFillRecords: 2 })
  const v1 = wrap(<OrdersPage />)
  const kpi1 = (await screen.findAllByTestId('hero-kpi'))[0]
  expect(kpi1).toHaveTextContent('4 / 5')
  expect(kpi1).toHaveTextContent('完全成交 1 笔')
  expect(kpi1).toHaveTextContent('关联成交 5 笔（当日记录共 7 笔）')
  v1.unmount()

  // 2) 空单场景
  payload = { schema_version: 1, enabled: true, day, missing: {}, orders: [], fills: [], rejects: [] }
  const v2 = wrap(<OrdersPage />)
  const kpi2 = (await screen.findAllByTestId('hero-kpi'))[0]
  expect(kpi2).toHaveTextContent('0 / 0')
  expect(kpi2).toHaveTextContent('完全成交 0 笔 · 成交记录 0 笔')
  v2.unmount()

  // 3) 仅阶段记录缺证（transitions）：保留有成交计数，但拒绝断言完全成交数
  payload = {
    schema_version: 1, enabled: true, day,
    missing: { transitions: '阶段记录只读取最近 500 条，所选日可能不完整' },
    orders: [mkOrder('o-full', 'terminal', 100, 0)],
    fills: [mkFill('o-full', 100, 't1')],
    rejects: [],
  }
  const v3 = wrap(<OrdersPage />)
  const kpi3 = (await screen.findAllByTestId('hero-kpi'))[0]
  expect(kpi3).toHaveTextContent('1 / 1')
  expect(kpi3).toHaveTextContent('完全成交待核实（阶段记录不完整）')
  expect(kpi3.textContent).not.toContain('完全成交 1 笔')
  v3.unmount()

  // 4) 成交缺证（fills）：主值降级为 Missing，副标题仅提示已读成交记录
  payload = {
    schema_version: 1, enabled: true, day,
    missing: { fills: '成交记录读取失败' },
    orders: [mkOrder('o-full', 'terminal', 100, 0)],
    fills: [mkFill('o-full', 100, 't1')],
    rejects: [],
  }
  const v4 = wrap(<OrdersPage />)
  const kpi4 = (await screen.findAllByTestId('hero-kpi'))[0]
  expect(kpi4).toHaveTextContent('已读成交记录 1 笔')
  expect(kpi4.textContent).not.toContain('1 / 1')
  expect(kpi4.textContent).not.toContain('完全成交')
  v4.unmount()
})
