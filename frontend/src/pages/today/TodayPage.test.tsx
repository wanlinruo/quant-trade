import today from '../../../e2e/fixtures/today.json'
import { setSearch } from '../../shell/router'
import { act, render, screen } from '@testing-library/react'
import { PAGE_HEAD_SLOT } from '../../page/PageHead'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { TodayPage } from './TodayPage'

vi.mock('../../page/EChart', () => ({ EChart: () => <div data-testid="echart" /> }))
beforeEach(() => {
  history.replaceState(null, '', '/app/today')
  const slot = document.createElement('span')
  slot.id = PAGE_HEAD_SLOT
  document.body.append(slot)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    schema_version: 1, enabled: true, day: '2026-11-19', days: ['2026-11-19'], state: 'running', title: '运行中', kill: null,
    concerns: [], kpis: { account_total: 100000, account_at: '2026-11-19T10:00:00+08:00', index_name: '上证指数', index_price: 3400, index_change_ratio: .01, limit_up: 10, limit_down: 2, seal_ratio: .8, link_max_age_seconds: 1, link_fresh: 1, link_total: 1 },
    phases: [{ id: 'auction', label: '竞价', time_label: '09:25–09:30', state: 'ok', completed: 1, recorded: 1 }],
    events: [{ event_key: 'auction', phase: 'auction', scheduled_at: '2026-11-19T09:25:00+08:00', started_at: '2026-11-19T09:25:01+08:00', finished_at: '2026-11-19T09:25:02+08:00', state: 'completed', summary: '未下单', detail: null }],
    links: [{ source: 'agent', points: [{ sampled_at: '2026-11-19T10:00:00+08:00', age_seconds: 1, threshold_seconds: 10, fresh: true }] }],
    sentiment: [{ day: '2026-11-19', limit_up: 10, limit_down: 2, broken_board_ratio: .2, prior_limitup_return_ratio: null }],
    missing: { index_intraday: '上证 1 分钟分时尚未采集，由 #675 承接；不从当前价生成曲线' },
  }), { status: 200 })))
})
afterEach(() => {
  document.getElementById(PAGE_HEAD_SLOT)?.remove()
  vi.unstubAllGlobals()
})

test('today shows direct account value and does not fake intraday', async () => {
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  expect(await screen.findByText('¥100,000.00')).toBeInTheDocument()
  expect(screen.getByTestId('hero-title')).toHaveTextContent('运行中')
  expect(screen.getByText(/不从当前价生成曲线/)).toBeInTheDocument()
  expect(await screen.findByRole('button', { name: '暂停' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '刷新' })).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /下单|解除|重启|补跑/ })).toBeNull()
})

test('concerns live in the hero, phases show real completion, sentiment uses direct fields only', async () => {
  const days = ['2026-11-18', '2026-11-19']
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    schema_version: 1, enabled: true, day: '2026-11-19', days, state: 'closed', title: '已收盘', kill: null,
    concerns: [{ id: 'm', severity: 'warning', label: '市场快照已过期', detail: null, page: 'market' }],
    kpis: { account_total: null, account_at: null, index_name: '上证指数', index_price: null, index_change_ratio: null, limit_up: 30, limit_down: 61, seal_ratio: .68, link_max_age_seconds: null, link_fresh: null, link_total: null },
    phases: [{ id: 'pm', label: '晚间任务', time_label: '15:40–23:59', state: 'running', completed: 3, recorded: 4 }],
    events: [], links: [],
    sentiment: [{ day: '2026-11-18', limit_up: 25, limit_down: 70, broken_board_ratio: .3, prior_limitup_return_ratio: -.01 },
      { day: '2026-11-19', limit_up: 30, limit_down: 61, broken_board_ratio: null, prior_limitup_return_ratio: -.02 }],
    missing: { links: '当日没有链路采样', index_intraday: '未采集' },
  }), { status: 200 })))
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('已收盘 · 1 项需要留意')
  expect(screen.getByTestId('hero-status')).toHaveAccessibleName('警告')
  expect(screen.getByTestId('hero-concerns').textContent).toContain('▲ 市场快照已过期')
  expect(screen.queryByText('现在需要留意什么？')).toBeNull()
  expect(screen.getByRole('progressbar', { name: '晚间任务 完成 3/4' }).getAttribute('aria-valuenow')).toBe('75')
  const rows = screen.getAllByTestId('sentiment-row').map((x) => x.textContent)
  expect(rows).toHaveLength(4)
  expect(rows[0]).toContain('30')
  expect(rows[0]).toContain('11-18 25')
  expect(rows[2]).toContain('炸板率—')  // 当日缺值显示“—”，不沿用昨日
  expect(screen.getByText(/截至 11-19 定版/)).toBeInTheDocument()
  expect(screen.queryByText(/情绪温度/)).not.toBeInTheDocument()
  expect(screen.queryByTestId('link-timeline')).toBeNull()
})

test('old payload without a market session never supplies dated snapshot figures', async () => {
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  expect(await screen.findByTestId('hero-subtitle')).toHaveTextContent('查看日 2026-11-19')
  expect(screen.getByTestId('hero-subtitle')).toHaveTextContent('行情事实日未知')
  expect(screen.getAllByTestId('hero-kpi')[1]).toHaveTextContent('缺失')
  expect(screen.getAllByTestId('hero-kpi')[2]).not.toHaveTextContent('封板率')
  expect(screen.getByText(/页面刷新/)).toBeInTheDocument()
})

test('same-session snapshot shows its own publication time and date', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...today, is_trading_day: true,
    market_session: today.day, market_published_at: '2026-11-19T07:00:00Z' })))
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  expect(await screen.findByTestId('hero-subtitle')).toHaveTextContent('行情快照日 2026-11-19')
  expect(screen.getByTestId('hero-subtitle')).toHaveTextContent('指数源行情事实日未知')
  expect(screen.getByTestId('hero-subtitle')).toHaveTextContent('发布 2026-11-19 15:00:00')
  expect(screen.getAllByTestId('hero-kpi')[1]).toHaveTextContent('3452.18')
})

test('closed day has no false missing samples, failure or zero progress', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...today, is_trading_day: false, title: '休市',
    index_not_due: true, index_intraday: null, phases: [{ ...today.phases[0], recorded: 0, completed: 0, state: 'not_due' }] })))
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  expect(await screen.findByText('休市，无需采样')).toBeVisible()
  expect(screen.getByTestId('phase')).toHaveTextContent('无需执行')
  expect(screen.queryByRole('progressbar')).toBeNull()
  expect(screen.getByTestId('hero-concerns')).toHaveTextContent('调仓迟到')
})

test('switching history days discards a failed or late response and excludes future mood', async () => {
  let resolveOld!: (response: Response) => void
  const slow = new Promise<Response>((resolve) => { resolveOld = resolve })
  vi.stubGlobal('fetch', vi.fn(async (path: string) => {
    if (path.endsWith('11-17')) return slow
    if (path.endsWith('11-16')) return new Response('', { status: 503 })
    return Response.json({ ...today, day: '2026-11-18', market_session: today.day })
  }))
  history.replaceState(null, '', '/app/today?day=2026-11-17')
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  act(() => setSearch({ day: '2026-11-18' }))
  expect(await screen.findByTestId('hero-subtitle')).toHaveTextContent('查看日 2026-11-18')
  await act(async () => resolveOld(Response.json({ ...today, day: '2026-11-17' })))
  expect(screen.getByTestId('hero-subtitle')).toHaveTextContent('查看日 2026-11-18')
  expect(screen.getByText(/截至 11-18 定版/)).toBeVisible()
  expect(screen.getAllByTestId('hero-kpi')[1]).toHaveTextContent('缺失')
  expect(screen.getAllByTestId('hero-kpi')[0]).toHaveTextContent('缺失')
  expect(screen.getAllByTestId('hero-kpi')[0]).toHaveTextContent('观测 2026-11-19')
  expect(screen.queryByText('3452.180')).toBeNull()
  act(() => setSearch({ day: '2026-11-16' }))
  expect(await screen.findByText('接口返回 503')).toBeVisible()
  expect(screen.queryByTestId('hero-subtitle')).toBeNull()
})

test('historical risk links retain the selected day on date-aware pages', async () => {
  history.replaceState(null, '', '/app/today?day=2026-11-19&focus=other')
  const concerns = ['alerts', 'orders', 'runs'].map((page) => ({ ...today.concerns[0], id: page, label: page, page }))
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({ ...today, concerns })))
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  for (const { page } of concerns) {
    expect(await screen.findByRole('link', { name: new RegExp(page) })).toHaveAttribute('href', `/app/${page}?day=2026-11-19`)
  }
})

test('today seal ratio shows uncomputable on zero touched and shares market numerator/unknown semantics (#850)', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...today, is_trading_day: true, market_session: today.day, market_published_at: '2026-11-19T07:00:00Z',
    kpis: { ...today.kpis, limit_up: 0, limit_down: 0, touched_limit_up: 0, broken_board: 0, limit_up_unknown: 0, seal_ratio: null, broken_board_ratio: null },
  })))
  const { unmount } = render(<ThemeProvider><TodayPage /></ThemeProvider>)
  const zeroKpi = (await screen.findAllByTestId('hero-kpi'))[2]
  expect(zeroKpi.textContent).toContain('封板率 不可算（零触板）')
  expect(zeroKpi.textContent).not.toContain('100.0%')
  unmount()

  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...today, is_trading_day: true, market_session: today.day, market_published_at: '2026-11-19T07:00:00Z',
    kpis: { ...today.kpis, limit_up: 6, limit_down: 1, touched_limit_up: 10, broken_board: 3, limit_up_unknown: 1, seal_ratio: 0.6, broken_board_ratio: 0.3 },
  })))
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  const kpi = (await screen.findAllByTestId('hero-kpi'))[2]
  expect(kpi.textContent).toContain('封板率 60.0%')
  expect(kpi.textContent).toContain('触板未封 3 / 触板 10')
  expect(kpi.textContent).toContain('封板未知 1')
})

test('today concerns display alert source, timestamp and aligned ops-snapshot note (#855)', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...today,
    concerns: [{
      id: 'alert:infra.disk.free:/data/qsys',
      severity: 'warning',
      label: '数据盘余量警告',
      detail: '剩余 11.3 GiB',
      page: 'alerts',
      source: 'health-observer',
      at: '2026-11-19T13:50:00+08:00',
      snapshot_at: '2026-11-19T14:00:00+08:00',
      snapshot_note: 'ops-snapshot 同源：数据盘余 11.1 GiB（距失败线余 +1.1 GiB）',
    }],
  })))
  render(<ThemeProvider><TodayPage /></ThemeProvider>)
  const concerns = await screen.findByTestId('hero-concerns')
  expect(concerns).toHaveTextContent('来源 health-observer 13:50')
  expect(concerns).toHaveTextContent('ops-snapshot 同源：数据盘余 11.1 GiB（距失败线余 +1.1 GiB） @ 14:00')
})

test('today shows order scope fallback note without warning tint when disabled, and avoids duplicate subtitle note when order concerns exist (#865)', async () => {
  // 1) 仅 missing.orders（trading 未装配）：显示轻量提示，不染黄休市 Hero
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...today, state: 'closed', title: '休市', is_trading_day: false,
    concerns: [], missing: { ...today.missing, orders: '委托查询未启用' },
  })))
  const v1 = render(<ThemeProvider><TodayPage /></ThemeProvider>)
  expect(await screen.findByTestId('hero-subtitle')).toHaveTextContent('委托查询未启用（未核查未知委托）')
  expect(screen.queryByTestId('hero-concerns')).toBeNull()
  v1.unmount()

  // 2) 已有 orders:unknown 与 orders:incomplete 并存：concerns 展示两条，subtitle 不重复追加轻量提示
  vi.stubGlobal('fetch', vi.fn(async () => Response.json({
    ...today,
    missing: { ...today.missing, orders: '阶段记录只读取最近 500 条，所选日可能不完整' },
    concerns: [
      { id: 'orders:unknown', severity: 'warning', label: '1 笔委托状态未知（仅已读范围）', detail: '按交易契约不自动重发', page: 'orders' },
      { id: 'orders:incomplete', severity: 'warning', label: '委托与未决统计不完整（仅已读范围）', detail: '阶段记录只读取最近 500 条，所选日可能不完整；按交易契约未知状态不自动重发', page: 'orders' },
    ],
  })))
  const v2 = render(<ThemeProvider><TodayPage /></ThemeProvider>)
  const concerns = await screen.findByTestId('hero-concerns')
  expect(concerns).toHaveTextContent('1 笔委托状态未知（仅已读范围）')
  expect(concerns).toHaveTextContent('委托与未决统计不完整（仅已读范围）')
  expect(screen.getByTestId('hero-subtitle').textContent).not.toContain('（未核查未知委托）')
  v2.unmount()
})
