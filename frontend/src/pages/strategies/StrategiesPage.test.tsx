import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { StrategiesPage as Page } from './StrategiesPage'
import { ThemeProvider } from '../../shell/ThemeProvider'
const StrategiesPage = () => <ThemeProvider><Page /></ThemeProvider>
import { fx } from '../research-fixtures'
import type { StrategyList } from '../../api/research'

type Route = (url: string, init?: RequestInit) => unknown | Response
let calls: [string, RequestInit | undefined][] = []
function mockApi(route: Route) {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (u: string, init?: RequestInit) => {
    calls.push([String(u), init])
    const r = route(String(u), init)
    return r instanceof Response ? r : new Response(JSON.stringify(r), { status: 200 })
  }))
}
const S1 = (fx.strategies() as Extract<ReturnType<typeof fx.strategies>, { enabled: true }>).strategies[0].id

beforeEach(() => { history.replaceState(null, '', '/app/strategies') })
afterEach(() => { vi.unstubAllGlobals() })

test('strategy table shows stage steps and latest backtest from the shared row', async () => {
  mockApi(() => fx.strategies())
  render(<StrategiesPage />)
  const row = (await screen.findByText('首板打板')).closest('tr') as HTMLElement
  expect(within(row).getByText('模拟').getAttribute('aria-current')).toBe('step')
  expect(row.textContent).toContain('-1.00%')
  expect(row.textContent).toContain('-20.00%')
  // #709：夏普直取回测 metrics.csv，净值迷你图来自 daily_nav.csv
  expect(within(row).getByText('1.21')).toBeInTheDocument()
  expect(within(row).getByRole('img', { name: '最近一次回测逐日总资产' })).toBeInTheDocument()
  expect(row.textContent).toContain((fx.strategies() as StrategyList).strategies[0].version_id.slice(0, 8))
  const draft = screen.getByText('草稿策略').closest('tr') as HTMLElement
  expect(within(draft).getAllByText('—').length).toBeGreaterThan(0)  // 无回测：收益、回撤显示 —
  expect(within(draft).getByText('草稿').getAttribute('aria-current')).toBe('step')
  expect(screen.getByTestId('hero-title').textContent).toContain('2 个策略')
})

test('in-use strategy is read-only and offers save-as', async () => {
  history.replaceState(null, '', `/app/strategies?id=${S1}`)
  mockApi((u) => (u.includes(`/api/app/strategies/${S1}`) ? fx.strategy() : fx.strategies()))
  render(<StrategiesPage />)
  const src = await screen.findByLabelText('策略源码')
  expect((src as HTMLTextAreaElement).readOnly).toBe(true)
  expect(screen.getByText(/模拟账户 模拟一号使用中 · .* 只读/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '保 存' })).toBeNull()
  expect(screen.queryByRole('button', { name: '保存' })).toBeNull()
  expect(screen.getByRole('button', { name: '保存为新版本' })).toBeInTheDocument()
  expect(screen.getAllByText('window').length).toBeGreaterThan(0)
  expect(screen.getByText(/回测 → 模拟 → 影子盘 推进/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('tab', { name: '回测记录' }))
  expect(await screen.findByText('已完成')).toBeInTheDocument()
})

test('saving asks for confirmation mentioning 不影响实盘 and surfaces 409 detail', async () => {
  history.replaceState(null, '', `/app/strategies?id=${S1}`)
  const d = fx.strategy(); d.in_use = false; d.used_by = []
  mockApi((u, init) => {
    if (init?.method === 'PUT') return new Response(JSON.stringify({ error: { code: 'http_409', message: '该版本正被影子盘使用，只读；请另存为新策略' } }), { status: 409 })
    return u.includes(`/api/app/strategies/${S1}`) ? d : fx.strategies()
  })
  render(<StrategiesPage />)
  const src = await screen.findByLabelText('策略源码')
  await userEvent.type(src, '# edit')
  await userEvent.click(screen.getByRole('button', { name: '保存' }))
  const dialog = await screen.findByRole('dialog')
  expect(dialog.textContent).toContain('不影响实盘')
  await userEvent.click(within(dialog).getByRole('button', { name: '确认' }))
  expect(await screen.findByText('该版本正被影子盘使用，只读；请另存为新策略')).toBeInTheDocument()
  const put = calls.find(([, i]) => i?.method === 'PUT')!
  expect(put[0]).toBe(`/api/app/strategies/${S1}`)
  expect(JSON.parse(String(put[1]!.body)).source).toContain('# edit')
})

test('new backtest dialog builds params from spec and posts', async () => {
  history.replaceState(null, '', `/app/strategies?id=${S1}`)
  mockApi((u, init) => {
    if (init?.method === 'POST') return { id: 'job123', location: '/backtests/job123' }
    if (u.includes(`/api/app/strategies/${S1}`)) return fx.strategy()
    if (u.startsWith('/api/app/strategies/')) return new Response(JSON.stringify({ error: { code: 'http_404', message: '策略不存在' } }), { status: 404 })
    return fx.strategies()
  })
  render(<StrategiesPage />)
  await userEvent.click(await screen.findByRole('button', { name: '用此版本回测' }))
  const dlg = await screen.findByRole('dialog')
  await userEvent.type(within(dlg).getByLabelText('开始日期'), '2024-01-02')
  await userEvent.type(within(dlg).getByLabelText('结束日期'), '2024-06-28')
  expect((within(dlg).getByLabelText('window') as HTMLInputElement).value).toBe('20')
  await userEvent.click(within(dlg).getByRole('button', { name: '提交回测' }))
  const confirm = (await screen.findAllByRole('dialog')).at(-1)!
  expect(confirm.textContent).toContain('不影响实盘')
  await userEvent.click(within(confirm).getByRole('button', { name: '确认' }))
  await waitFor(() => expect(calls.some(([u, i]) => u === '/api/app/backtests' && i?.method === 'POST')).toBe(true))
  const body = JSON.parse(String(calls.find(([u]) => u === '/api/app/backtests')![1]!.body))
  expect(body).toEqual({ strategy_id: S1, start: '2024-01-02', end: '2024-06-28', cash: 100000, params: { window: 20 }, entry_fill: 'continuous', jq_compat: false })
  await waitFor(() => expect(location.pathname + location.search).toBe('/app/backtest?id=job123'))
})

test('create strategy modal displays validation error inside dialog and clears input on cancel', async () => {
  mockApi(() => fx.strategies())
  render(<StrategiesPage />)
  await userEvent.click(await screen.findByRole('button', { name: '新建策略' }))
  const dlg = await screen.findByRole('dialog')
  await userEvent.click(within(dlg).getByRole('button', { name: '创建' }))
  expect(await within(dlg).findByRole('alert')).toHaveTextContent('名称不能为空')
  const nameInput = within(dlg).getByLabelText('策略名称')
  expect(nameInput).toHaveAttribute('aria-invalid', 'true')
  await userEvent.type(nameInput, '草稿A')
  await userEvent.click(within(dlg).getByRole('button', { name: '取消' }))
  await userEvent.click(screen.getByRole('button', { name: '新建策略' }))
  const reopened = await screen.findByRole('dialog')
  expect((within(reopened).getByLabelText('策略名称') as HTMLInputElement).value).toBe('')
})

test('workbench disabled shows message', async () => {
  mockApi(() => ({ enabled: false }))
  render(<StrategiesPage />)
  expect(await screen.findByText('策略工作台未启用')).toBeInTheDocument()
})

test('strategy table normalizes positive drawdown magnitude, splits stage versions and links latest backtest (#851)', async () => {
  const data = fx.strategies() as StrategyList
  const first = data.strategies[0]
  first.version_id = 'newdraft11111111'
  first.in_use = false
  first.used_by = []
  first.paper_versions = [{ label: '模拟一号', version_id: 'oldver0022222222' }]
  first.live_version_id = 'livever033333333'
  first.latest_backtest = {
    ...first.latest_backtest!,
    id: 'e81941e6abcdef',
    start: '2024-01-02',
    end: '2024-06-28',
    max_drawdown: 0.236, // 引擎正幅度：策略列表必须统一展示 -23.60%，绝不出现 +23.60%
    version_id: 'oldver0022222222',
  }
  const detail = fx.strategy()
  detail.version_id = 'newdraft11111111'
  detail.in_use = false
  detail.used_by = []
  detail.latest_backtest = first.latest_backtest
  detail.versions = [
    { id: 'newdraft11111111', created_at: '2024-07-01T10:00:00+08:00', used_by: [] },
    { id: 'oldver0022222222', created_at: '2024-01-01T10:00:00+08:00', used_by: ['模拟账户 模拟一号', '影子盘'] },
  ]
  mockApi((u) => (u.includes(`/api/app/strategies/${first.id}`) ? detail : data))
  render(<StrategiesPage />)
  const row = (await screen.findByText('首板打板')).closest('tr') as HTMLElement
  expect(row.textContent).toContain('-23.60%')
  expect(row.textContent).not.toContain('+23.60%')
  expect(row.textContent).toContain('草稿 newdraft')
  expect(row.textContent).toContain('回测 oldver00')
  expect(row.textContent).toContain('模拟 模拟一号 oldver00')
  expect(row.textContent).toContain('影子盘 livever0')
  expect(row.textContent).toContain('旧版回测（草稿未重测）')
  expect(row.textContent).toContain('2024-01-02 ~ 2024-06-28')
  const btLink = within(row).getByRole('link', { name: 'e81941e6' })
  expect(btLink.getAttribute('href')).toBe('/app/backtest?id=e81941e6abcdef')

  // 详情页版本表按逐版本展示使用状态，不因草稿未在用而隐藏旧版使用方
  await userEvent.click(await screen.findByRole('tab', { name: '版本' }))
  expect(await screen.findByText('模拟账户 模拟一号、影子盘')).toBeInTheDocument()
  expect(screen.getByText('当前草稿')).toBeInTheDocument()
  expect(screen.getByText('最近回测')).toBeInTheDocument()
})

test('live hero subtitle never falls back to draft version when N-1 omits live_version_id (#851)', async () => {
  const data = fx.strategies() as StrategyList
  const first = data.strategies[0]
  first.stage = 'live'
  first.version_id = 'draftonly9999999'
  delete (first as { live_version_id?: string | null }).live_version_id
  mockApi(() => data)
  render(<StrategiesPage />)
  const sub = await screen.findByTestId('hero-subtitle')
  expect(sub.textContent).toContain('首板打板（版本未知）')
  expect(sub.textContent).not.toContain('draftonl')
})

test('NewBacktestDialog shows minute coverage, blocks out-of-range/invalid dates without rewriting input (#731)', async () => {
  const { NewBacktestDialog, isValidIsoDate } = await import('./NewBacktestDialog')
  expect(isValidIsoDate('2026-11-23')).toBe(true)
  expect(isValidIsoDate('2026-02-31')).toBe(false)

  const postSpy = vi.fn(async () => new Response(JSON.stringify({ schema_version: 1, id: 'bt-1' }), { status: 201 }))
  vi.stubGlobal('fetch', postSpy)

  const user = userEvent.setup()
  render(
    <NewBacktestDialog
      open
      onClose={() => {}}
      strategyId="s1"
      strategyName="Structural V1.2"
      specs={[]}
      hasUnsavedChanges
      coverage={{
        checkpoint_requires_minute: true,
        dynamic_param: null,
        non_checkpoint_values: [],
        minute_start: '2020-01-02',
        minute_end: '2026-11-23',
        unavailable_reason: null,
      }}
    />,
  )

  expect(await screen.findByTestId('bt-unsaved-note')).toHaveTextContent('未保存修改')
  expect(screen.getByTestId('bt-minute-coverage')).toHaveTextContent('2020-01-02 ~ 2026-11-23')

  const startInput = screen.getByLabelText('开始日期') as HTMLInputElement
  const endInput = screen.getByLabelText('结束日期') as HTMLInputElement
  await user.type(startInput, '2025-01-01')
  await user.type(endInput, '2026-11-24')
  await user.click(screen.getByRole('button', { name: '提交回测' }))

  // 明确拒绝超界区间且不自动把 2026-11-24 改写为 2026-11-23，不触发 POST
  expect(await screen.findByRole('alert')).toHaveTextContent('当前最大可回测日期为 2026-11-23')
  expect(endInput.value).toBe('2026-11-24')
  expect(postSpy).not.toHaveBeenCalled()
})

test('NewBacktestDialog allows weekend end date past Friday minute_end for backend calendar validation (#731)', async () => {
  const { NewBacktestDialog } = await import('./NewBacktestDialog')
  const postSpy = vi.fn(async () => new Response(JSON.stringify({ schema_version: 1, id: 'bt-wknd' }), { status: 201 }))
  vi.stubGlobal('fetch', postSpy)

  const user = userEvent.setup()
  render(
    <NewBacktestDialog
      open
      onClose={() => {}}
      strategyId="s1"
      strategyName="Structural V1.2"
      specs={[]}
      coverage={{
        checkpoint_requires_minute: true,
        dynamic_param: null,
        non_checkpoint_values: [],
        minute_start: '2020-01-02',
        minute_end: '2026-11-20', // 周五
        unavailable_reason: null,
      }}
    />,
  )

  await user.type(screen.getByLabelText('开始日期'), '2026-11-19')
  await user.type(screen.getByLabelText('结束日期'), '2026-11-22') // 周日
  await user.click(screen.getByRole('button', { name: '提交回测' }))

  // 不应被前端硬拦截，应弹出确认对话框交由后端按交易日历复核
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(await screen.findByText(/将为「Structural V1.2」排队一次回测：2026-11-19 ~ 2026-11-22/)).toBeInTheDocument()
})
