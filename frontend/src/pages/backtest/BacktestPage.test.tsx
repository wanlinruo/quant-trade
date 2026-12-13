import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { EChartsOption } from '../../page/EChart'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { BacktestPage as Page } from './BacktestPage'
import { BacktestReport } from './BacktestReport'
import { fx } from '../research-fixtures'
import type { BacktestDetail, BacktestList } from '../../api/research'

const BacktestPage = () => <ThemeProvider><Page /></ThemeProvider>
const options: EChartsOption[] = []
vi.mock('../../page/EChart', () => ({ EChart: ({ option }: { option: EChartsOption }) => { options.push(option); return <div data-testid="echart" /> } }))

type Report = Extract<BacktestDetail, { report: true }>
const list = () => fx.backtests() as Extract<BacktestList, { enabled: true }>
const REPORT_ID = list().rows.find((r) => r.has_report)!.id
const RUNNING_ID = list().rows.find((r) => !r.has_report)!.id
let detail: () => unknown
let calls: string[] = []
function mockApi() {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    calls.push(String(u))
    const body = String(u).startsWith('/api/app/backtests/') ? detail() : String(u).startsWith('/api/app/research-jobs') ? fx.research() : list()
    return new Response(JSON.stringify(body), { status: 200 })
  }))
}
type S = { name?: string; data?: unknown[]; connectNulls?: boolean; markArea?: { data: unknown[] } }
const series = () => options.flatMap((o) => (o.series as S[]) ?? [])

beforeEach(() => { options.length = 0; detail = () => fx.backtest(); history.replaceState(null, '', `/app/backtest?id=${REPORT_ID}`) })
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

test('report shows kpis, warnings and charts with null benchmark gaps', async () => {
  mockApi()
  render(<BacktestPage />)
  const alert = await screen.findByText(/下单被拒 1 笔/)
  expect(alert.closest('[role="alert"]')!.textContent).toContain('1 个交易日缺基准')
  // 原型：回测页没有结论条，用 7 格统计横幅；报告缺的指标显示缺失，不补 0
  expect(screen.queryByTestId('hero-title')).toBeNull()
  const cells = screen.getAllByTestId('bt-banner-cell').map((x) => x.textContent)
  ;['年化收益', '累计收益', '最大回撤', 'Sharpe', '胜率', '交易笔数', '手续费'].forEach((k, i) => expect(cells[i]!.startsWith(k)).toBe(true))
  expect(cells[1]).toContain('-1.00%')
  expect(cells[2]).toContain('-20.00%')
  expect(cells[0]).toContain('缺失')
  expect(cells[3]).toContain('缺失')
  expect(document.body.textContent).toContain('基准 +10.00%')
  expect(document.body.textContent).toContain('买 / 卖 1 / 1')
  const bench = series().find((s) => s.name === '基准')!
  expect((bench.data![2] as [string, number | null])[1]).toBeNull()
  expect(bench.connectNulls).toBe(false)
  // #709：主表为买入→卖出配对（closed_lots.csv），成交流水收在折叠区
  expect(screen.getByText('共 1 笔往返，显示最后 1 笔')).toBeInTheDocument()
  expect(screen.getByText('2 天')).toBeInTheDocument()
  await userEvent.click(screen.getByText('成交流水（共 2 笔，显示最后 2 笔）'))
  expect(await screen.findByText('1,000.00')).toBeInTheDocument()
  expect(screen.getByText('990.00')).toBeInTheDocument()
  expect(document.body.textContent).toContain('入场口径 连续竞价判定')
})

test('FIFO gross returns are already percentages, including small moves and later pages', async () => {
  const report = fx.backtest()
  const values = [10, -1, 0, 0.04, null, '4', NaN, Infinity, ...Array<number>(12).fill(4), -4.210526]
  const lots = values.map((value, i) => ({
    ...report.lots?.[0], lot_id: i, symbol: `LOT-${i}`, return_pct: value,
    entry_price: 10, exit_price: typeof value === 'number' && Number.isFinite(value) ? 10 * (1 + value / 100) : null,
  }))
  render(<ThemeProvider><BacktestReport d={{ ...report, lots, lots_total: lots.length }} /></ThemeProvider>)
  const grossReturn = (i: number) => within(screen.getByText(`LOT-${i}`).closest('tr')!).getAllByRole('cell').at(-1)
  expect(grossReturn(0)).toHaveTextContent(/^\+10\.00%$/)
  expect(grossReturn(1)).toHaveTextContent(/^-1\.00%$/)
  expect(grossReturn(2)).toHaveTextContent(/^0\.00%$/)
  expect(grossReturn(3)).toHaveTextContent(/^\+0\.04%$/)
  for (const i of [4, 5, 6, 7]) expect(grossReturn(i)).toHaveTextContent(/^—$/)
  await userEvent.click(screen.getByRole('button', { name: '页 2' }))
  await screen.findByText('LOT-20')
  expect(grossReturn(20)).toHaveTextContent(/^-4\.21%$/)
})

test('trade times are formatted to seconds without timezone reinterpretation', async () => {
  // 报告没有 closed_lots.csv 时直接显示成交流水
  detail = () => ({ ...fx.backtest(), lots: null, lots_total: 0, fills: [{ ...(fx.backtest() as Report).fills[0], filled_at: '2025-01-08T09:31:00.000000' }] })
  mockApi()
  render(<BacktestPage />)
  expect(await screen.findByText('2025-01-08 09:31:00')).toBeInTheDocument()
  expect(screen.queryByText(/09:31:00\.000000/)).toBeNull()
  expect(screen.getByText('该回测报告没有 closed_lots.csv，只显示逐笔成交流水。')).toBeInTheDocument()
})

test('underwater chart marks the 5 deepest episodes and lists them', async () => {
  mockApi()
  render(<BacktestPage />)
  // 原型：收益与回撤同一张图（上下子图），最深回撤段的表在同一面板
  const panel = (await screen.findByText('策略跑赢基准了吗？')).closest('section')!
  const dd = series().find((s) => s.name === '回撤')!
  expect(dd.markArea!.data).toHaveLength(1)
  const row = within(panel).getByText('2024-01-03').closest('tr')!
  expect(row.textContent).toContain('未收复')
  expect(row.textContent).toContain('-20.00%')
})

test('monthly heatmap lays out years by months', async () => {
  detail = () => { const d = fx.backtest() as Report; d.monthly = [{ month: '2023-12', value: 0.02 }, { month: '2024-01', value: -0.01 }, { month: '2024-03', value: null }]; return d }
  mockApi()
  render(<BacktestPage />)
  await screen.findByTestId('monthly-heatmap')
  const heat = options.filter((o) => ((o.series as { type?: string }[]) ?? []).some((x) => x.type === 'heatmap')).at(-1)!
  expect((heat.yAxis as { data: string[] }).data).toEqual(['2023', '2024'])
  const cells = ((heat.series as { data: { month: string; value: number[]; label: { formatter: string } }[] }[])[0]).data
  expect(cells.find((c) => c.month === '2023-12')!.value.slice(0, 2)).toEqual([11, 0])
  expect(cells.find((c) => c.month === '2024-01')!.label.formatter).toBe('-1.00')
  expect(cells.find((c) => c.month === '2024-03')!.label.formatter).toBe('缺失')
  expect(cells.some((c) => c.month === '2024-02')).toBe(false)  // 空月份不画
})

test('running backtest shows progress and polls until done', async () => {
  vi.useFakeTimers()
  history.replaceState(null, '', `/app/backtest?id=${RUNNING_ID}`)
  let n = 0
  detail = () => {
    n += 1
    if (n === 1) return fx.backtestRunning()
    if (n === 2) { const r = fx.backtestRunning() as Extract<BacktestDetail, { report: false }>; r.job.status = 'running'; r.job.progress = 30; r.job.total = 60; r.job.current_session = '2024-02-15'; return r }
    return fx.backtest()
  }
  mockApi()
  render(<BacktestPage />)
  await act(async () => { await vi.advanceTimersByTimeAsync(100) })
  expect(screen.getByText('◐ 排队中')).toBeInTheDocument()
  await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
  expect(screen.getByText(/30 \/ 60/)).toBeInTheDocument()
  expect(screen.getByText(/2024-02-15/)).toBeInTheDocument()
  await act(async () => { await vi.advanceTimersByTimeAsync(5_000) })
  expect(screen.getByText(/下单被拒 1 笔/)).toBeInTheDocument()
  const before = calls.filter((u) => u.startsWith('/api/app/backtests/')).length
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
  expect(calls.filter((u) => u.startsWith('/api/app/backtests/')).length).toBe(before)
})

test('picker defaults to latest report and writes id to url', async () => {
  history.replaceState(null, '', '/app/backtest')
  const depth = history.length
  mockApi()
  render(<BacktestPage />)
  await screen.findByText(/下单被拒 1 笔/)
  expect(location.search).toContain(`id=${REPORT_ID}`)
  expect(history.length).toBe(depth) // 默认选中只替换当前记录，不制造后退陷阱
})

test('report download links use new route', async () => {
  mockApi()
  render(<BacktestPage />)
  // 报告文件在横幅下方的下拉里
  await userEvent.hover(await screen.findByText(/报告文件（/))
  const link = await screen.findByRole('link', { name: 'fills.csv' })
  expect(link.getAttribute("href")).toBe(`/api/app/backtests/${(fx.backtest() as Report).name}/files/fills.csv`)
})

test('null summary shows unknown, not zero', async () => {
  detail = () => { const d = fx.backtest() as Report; d.summary = { ...d.summary, cumulative_return: null, buys: null, sells: null, rejects: null }; return d }
  mockApi()
  render(<BacktestPage />)
  await screen.findByText(/买 \/ 卖/)
  expect(document.body.textContent).toContain('买 / 卖 未知 / 未知 · 被拒 未知')
  expect(screen.getAllByTestId('bt-banner-cell')[1].textContent).toContain('缺失')
})

test('benchmark toggle hides benchmark and excess, range buttons narrow the zoom window', async () => {
  mockApi()
  render(<BacktestPage />)
  await screen.findByText('策略跑赢基准了吗？')
  const latest = () => options.filter((o) => ((o.series as S[]) ?? []).some((x) => x.name === '回撤')).at(-1)!
  expect(((latest().series as S[]).map((x) => x.name))).toEqual(['策略', '基准', '超额', '回撤'])
  await userEvent.click(screen.getByLabelText('显示基准'))
  expect(((latest().series as S[]).map((x) => x.name))).toEqual(['策略', '回撤'])
  const zoom = () => (latest().dataZoom as { startValue: string }[])[0].startValue
  const all = zoom()
  await userEvent.click(screen.getByText('1月'))
  expect(zoom() >= all).toBe(true)
})

test('report metadata bar shows version, benchmark object, sample bounds, drawdown sign and OOS only with evidence (#851)', async () => {
  const base = fx.backtest() as Report
  const withEvidence: Report = {
    ...base,
    metrics: { ...base.metrics, max_drawdown: 0.236 },
    summary: {
      ...base.summary,
      run_id: 'run-internal-99',
      strategy_version: 'ver1234567890abc',
      benchmark: '000300.SH',
      universe_size: 5120,
      out_of_sample: '2024-07~2024-12',
    },
  }
  const { unmount } = render(<ThemeProvider><BacktestReport d={withEvidence} /></ThemeProvider>)
  expect(screen.getAllByTestId('bt-banner-cell')[2].textContent).toContain('-23.60%')
  const bar = screen.getByTestId('bt-meta-bar')
  expect(bar.textContent).toContain('版本 ver12345')
  expect(bar.textContent).toContain('运行 run-internal-99')
  expect(bar.textContent).toContain('沪深300 (000300.SH)')
  expect(bar.textContent).toContain('有效 4 交易日')
  expect(bar.textContent).toContain('股票池 5120 只')
  expect(bar.textContent).toContain('样本外 · 2024-07~2024-12')
  unmount()

  // 无基准对象、无 OOS 证据、零回撤：显示基准对象未记录、不展示样本外标签、零回撤显示 0.00%
  const noEvidence: Report = {
    ...base,
    metrics: { ...base.metrics, max_drawdown: 0 },
    summary: {
      ...base.summary,
      strategy_version: null,
      benchmark: null,
      universe_size: null,
      out_of_sample: null,
    },
  }
  render(<ThemeProvider><BacktestReport d={noEvidence} /></ThemeProvider>)
  expect(screen.getAllByTestId('bt-banner-cell')[2].textContent).toContain('0.00%')
  expect(screen.getAllByTestId('bt-banner-cell')[2].textContent).not.toContain('-0.00%')
  const bar2 = screen.getByTestId('bt-meta-bar')
  expect(bar2.textContent).toContain('版本 未记录')
  expect(bar2.textContent).toContain('基准对象未记录')
  expect(bar2.textContent).not.toContain('样本外')
})
