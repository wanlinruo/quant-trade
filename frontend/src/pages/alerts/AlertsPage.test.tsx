import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '../../shell/ThemeProvider'
import type { AlertCenter } from '../../api/alerts'
import { AlertsPage as Inner } from './AlertsPage'
import sample from './alerts.sample.json'
import detailSample from './detail.sample.json'

vi.mock('../../page/EChart', () => ({ EChart: () => <div data-testid="echart" /> }))
const AlertsPage = () => <ThemeProvider><Inner /></ThemeProvider>
const center = (over: Partial<AlertCenter> = {}) => ({ ...(structuredClone(sample) as unknown as AlertCenter), ...over })
let calls: [string, RequestInit | undefined][] = []
let body: () => unknown
function mockApi() {
  calls = []
  vi.stubGlobal('fetch', vi.fn(async (u: string, init?: RequestInit) => {
    calls.push([String(u), init])
    if (init?.method === 'POST') return new Response(JSON.stringify({ schema_version: 1, ack: { by: '维护者', acked_at: '2026-11-18T10:00:00+08:00', through: '2026-11-17T09:33:00+08:00' } }), { status: 201 })
    if (String(u).startsWith('/api/app/alerts/detail')) return new Response(JSON.stringify(detailSample), { status: 200 })
    return new Response(JSON.stringify(body()), { status: 200 })
  }))
}
beforeEach(() => { body = () => center(); history.replaceState(null, '', '/app/alerts'); mockApi() })
afterEach(() => { vi.unstubAllGlobals() })

test('alerts page shows unhandled conclusion and unknown state', async () => {
  render(<AlertsPage />)
  await waitFor(() => expect(screen.getByTestId('hero-title').textContent).toBe('近 14 日窗口未处理：严重 2 · 警告 0'))
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[0]).toContain('未处理严重')
  expect(kpis[0]).toContain('2 个')
  expect(kpis[1]).toContain('未处理警告')
  expect(kpis[2]).toContain('最早未处理时间')
  expect(kpis[3]).toContain('事件次数')
  expect(kpis[3]).toContain('已恢复去重问题')
}, 10_000)

test('unknown state never shows zero', async () => {
  body = () => center({ state: 'unknown', unhandled: null, unhandled_critical: null, acknowledged: null, notices: null, items: [], trend: [], missing: { alerts: '告警存储不可读或未配置' } })
  render(<AlertsPage />)
  expect(await screen.findByText('告警存储不可读')).toBeInTheDocument()
  expect(screen.queryByText(/未处理 0 条/)).toBeNull()
})

test('tabs filter by status', async () => {
  render(<AlertsPage />)
  const table = await screen.findByTestId('alerts-table')
  expect(within(table).getByText('模拟交易已停止')).toBeInTheDocument()
  expect(within(table).queryByText('Web 已恢复')).toBeNull()
  await userEvent.click(screen.getByText(/^已恢复/))
  expect(await within(screen.getByTestId('alerts-table')).findByText('Web 已恢复')).toBeInTheDocument()
  await userEvent.click(screen.getByText(/^全部/))
  expect(within(screen.getByTestId('alerts-table')).getByText('模拟｜A 竞价决策')).toBeInTheDocument()
})

test('unregistered badge', async () => {
  render(<AlertsPage />)
  expect(await screen.findByText('未登记键')).toBeInTheDocument()
})

test('drawer acks with note and refreshes', async () => {
  render(<AlertsPage />)
  await userEvent.click(await screen.findByText('模拟交易已停止'))
  expect(await screen.findByText('只记录已知悉，不改变任何交易状态')).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: '确认已知悉' }))
  await waitFor(() => expect(calls.some(([u, i]) => u === '/api/app/alerts/ack' && i?.method === 'POST')).toBe(true))
  const post = calls.find(([u]) => u === '/api/app/alerts/ack')!
  expect(JSON.parse(String(post[1]!.body))).toMatchObject({ key: 'observer.process.down', subject: 'paper' })
  expect(await screen.findByRole('status')).toHaveTextContent('已确认已知悉「模拟交易已停止」')
  await waitFor(() => expect(calls.filter(([u]) => u.startsWith('/api/app/alerts?') || u === '/api/app/alerts').length).toBeGreaterThan(1))
})

test('day view hides ack button', async () => {
  history.replaceState(null, '', '/app/alerts?day=2026-11-17')
  render(<AlertsPage />)
  await userEvent.click(await screen.findByText('模拟交易已停止'))
  expect(await screen.findByText('回看 2026-11-17：只读，不能确认')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: '确认已知悉' })).toBeNull()
  expect(calls.some(([u]) => u.includes('day=2026-11-17'))).toBe(true)
})

test('alert drawer links lifecycle, warns on expired ack after recurrence, and uses Shanghai day for services link (#856)', async () => {
  const base = center()
  const recurred = {
    ...base.items[0],
    status: 'unhandled' as const,
    first_at: '2026-11-17T09:20:00+08:00',
    // UTC 16:30 == Asia/Shanghai 次日 00:30
    last_at: '2026-11-17T16:30:00+00:00',
    count: 5,
    ack: { by: '维护者', acked_at: '2026-11-17T10:00:00+08:00', through: '2026-11-17T09:30:00+08:00' },
  }
  body = () => center({ unhandled: 1, unhandled_critical: 1, items: [recurred] })
  render(<AlertsPage />)
  await userEvent.click(await screen.findByText('模拟交易已停止'))
  const life = await screen.findByTestId('alert-lifecycle')
  expect(life).toHaveTextContent('首次触发（14 日窗口内）')
  expect(life).toHaveTextContent('累计 5 次事件')
  expect(life).toHaveTextContent('上次确认已过期')
  expect(life).toHaveTextContent('尚未恢复')
  expect(screen.getByRole('link', { name: '查看 2026-11-18 服务运行记录' })).toHaveAttribute('href', '/app/services?day=2026-11-18')
})

test('alerts earliestUnhandled skips invalid first_at and shows 未知 when all timestamps invalid (#856)', async () => {
  const base = center().items[0]
  body = () => center({
    unhandled: 2,
    unhandled_critical: 1,
    items: [
      { ...base, key: 'bad.ts', subject: 's1', status: 'unhandled', first_at: 'not-a-timestamp', last_at: '2026-11-18T10:00:00+08:00' },
      { ...base, key: 'good.ts', subject: 's2', status: 'unhandled', severity: 'WARNING', first_at: '2026-11-17T08:30:00+08:00', last_at: '2026-11-18T10:00:00+08:00' },
    ],
  })
  const first = render(<AlertsPage />)
  const kpis1 = await screen.findAllByTestId('hero-kpi')
  expect(kpis1[2]).toHaveTextContent('11-17 08:30')
  first.unmount()

  body = () => center({
    unhandled: 1,
    unhandled_critical: 1,
    items: [{ ...base, key: 'only.bad', subject: 's3', status: 'unhandled', first_at: 'invalid-date' }],
  })
  render(<AlertsPage />)
  const kpis2 = await screen.findAllByTestId('hero-kpi')
  expect(kpis2[2]).toHaveTextContent('未知')
  expect(kpis2[2]).not.toHaveTextContent('无未处理')
})
