import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { EChartsOption } from '../../page/EChart'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { ResearchJobs as Inner } from './ResearchJobs'
import { fx } from '../research-fixtures'
import type { ResearchJobList } from '../../api/research'

vi.mock('../../page/EChart', () => ({ EChart: (_props: { option: EChartsOption }) => <div data-testid="echart" /> }))
const ResearchJobs = () => <ThemeProvider><Inner /></ThemeProvider>
type L = Extract<ResearchJobList, { enabled: true }>
let calls: [string, RequestInit | undefined][] = []
let list: () => unknown
function mockApi() {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (u: string, init?: RequestInit) => {
    calls.push([String(u), init])
    if (init?.method === 'POST') return new Response(JSON.stringify({ id: 'newjob' }), { status: 201 })
    return new Response(JSON.stringify(list()), { status: 200 })
  }))
}
const failed = () => (fx.research() as L).jobs.find((j) => j.state === 'failed')!

beforeEach(() => { list = () => fx.research() })
afterEach(() => { vi.unstubAllGlobals() })

test('research job progress shows 缺失', async () => {
  mockApi()
  render(<ResearchJobs />)
  const row = (await screen.findAllByText('verify-snapshot'))[0].closest('tr')!
  expect(within(row).getByText('缺失')).toBeInTheDocument()
  expect(screen.queryByText('0%')).toBeNull()
  expect(row.textContent).toContain('aaaaaaaaaaaa')
})

test('failed job can be resubmitted after confirmation and list refreshes', async () => {
  mockApi()
  render(<ResearchJobs />)
  const id = failed().id
  const row = (await screen.findByText(id.slice(0, 8))).closest('tr')!
  expect(within(row).getByText('✕ 失败')).toBeInTheDocument()
  const before = calls.filter(([u, i]) => u === '/api/app/research-jobs' && i?.method === 'GET').length
  await userEvent.click(within(row).getByRole('button', { name: '重新提交' }))
  const dlg = await screen.findByRole('dialog')
  expect(dlg.textContent).toContain('原记录保留')
  expect(dlg.textContent).toContain('不影响实盘')
  await userEvent.click(within(dlg).getByRole('button', { name: '确认' }))
  await waitFor(() => expect(calls.some(([u, i]) => u === `/api/app/research-jobs/${id}/resubmit` && i?.method === 'POST')).toBe(true))
  await waitFor(() => expect(calls.filter(([u, i]) => u === '/api/app/research-jobs' && i?.method === 'GET').length).toBeGreaterThan(before))
})

test('submission disabled hides write actions', async () => {
  list = () => ({ ...fx.research(), submission_enabled: false })
  mockApi()
  render(<ResearchJobs />)
  expect(await screen.findByText(/本节点未开启网页提交/)).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '重新提交' })).toBeNull()
  expect(screen.queryByRole('button', { name: '取消' })).toBeNull()
  expect(screen.queryByRole('button', { name: '提交研究任务' })).toBeNull()
})

test('invalid parameter json is rejected before submit', async () => {
  mockApi()
  render(<ResearchJobs />)
  await userEvent.click(await screen.findByRole('button', { name: '提交研究任务' }))
  const dlg = await screen.findByRole('dialog')
  await userEvent.type(within(dlg).getByLabelText('任务名'), 'verify-snapshot')
  const params = within(dlg).getByLabelText('参数 JSON')
  await userEvent.clear(params)
  await userEvent.type(params, 'not json')
  await userEvent.click(within(dlg).getByRole('button', { name: '提交' }))
  expect(await within(dlg).findByText('参数必须是 JSON 对象')).toBeInTheDocument()
  expect(calls.some(([, i]) => i?.method === 'POST')).toBe(false)
})

test('research disabled shows message', async () => {
  list = () => ({ enabled: false })
  mockApi()
  render(<ResearchJobs />)
  expect(await screen.findByText('研究任务未启用')).toBeInTheDocument()
})

test('etf-overlay-study succeeded job renders structured report view', async () => {
  const base = fx.research() as L
  const etfJob = {
    ...base.jobs[0],
    id: 'etf26120001',
    task: 'etf-overlay-study',
    state: 'succeeded',
    artifacts: [{ path: 'study_report.json', bytes: 2048, sha256: 'b'.repeat(64) }],
  }
  const fakeReport = {
    windows: { is: ['2020-01-02', '2024-12-31'], oos: ['2025-01-01', '2026-11-30'], exclude_924: ['2024-09-24', '2024-10-10'] },
    standalone: {
      A1_DUAL_500_300_3pct_5d: {
        is_full: { total_return: 0.5435, cagr: 0.0905, sharpe: 1.12, max_drawdown: -0.0491, avg_utilization: 0.05, empty_days_pct: 0.95, trades: 16, win_rate: 0.8125 },
        is_ex924: { total_return: 0.1915, cagr: 0.0356, sharpe: 0.69, max_drawdown: -0.053, avg_utilization: 0.04, empty_days_pct: 0.96, trades: 14, win_rate: 0.7857 },
        oos_5bp: { total_return: 0.0477, cagr: 0.0247, sharpe: 0.47, max_drawdown: -0.0717, avg_utilization: 0.04, empty_days_pct: 0.96, trades: 7, win_rate: 0.8571 },
        oos_10bp: { total_return: 0.041, cagr: 0.021, sharpe: 0.41, max_drawdown: -0.072, avg_utilization: 0.04, empty_days_pct: 0.96, trades: 7, win_rate: 0.8571 },
      },
    },
    overlay_oos: [
      {
        strategy: '3TIER_V12_DUAL_REPO',
        label: '3TIER_V12_DUAL_REPO|shared_v12_priority|cap=0.8',
        summary: { total_return: 0.7982, cagr: 0.9125, sharpe: 1.496, max_drawdown: -0.231, avg_utilization: 0.997, empty_days_pct: 0.0, trades: 7, win_rate: 0.857 },
        diagnostics: { v12_fill_ratio: 1.0, priority_liquidations: 10, repo_interest: 1644.77 },
      },
    ],
    curves_2026: {
      v12_only: { dates: ['2026-01-05', '2026-11-30'], rets: [0, 0.7498], dds: [0, -0.05], utils: [0, 0.3] },
      v12_3tier: { dates: ['2026-01-05', '2026-11-30'], rets: [0, 0.7982], dds: [0, -0.04], utils: [0.99, 0.997] },
    },
    nov_2026_replay: { A1_DUAL_500_300_3pct_5d: { '2026-11-26': {}, '2026-11-27': { '510500.SH': 0.5, '510300.SH': 0.5 }, '2026-11-30': { '510500.SH': 0.5, '510300.SH': 0.5 } } },
  }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    if (String(u).includes('study_report.json')) return new Response(JSON.stringify(fakeReport), { status: 200 })
    return new Response(JSON.stringify({ ...base, jobs: [etfJob, ...base.jobs] }), { status: 200 })
  }))
  render(<ResearchJobs />)
  expect(await screen.findByTestId('etf-overlay-report')).toBeInTheDocument()
  expect(screen.getByText('三层组合跑赢纯 V1.2 基线了吗？')).toBeInTheDocument()
  expect(screen.getAllByText('+1645').length).toBeGreaterThanOrEqual(2)
})
