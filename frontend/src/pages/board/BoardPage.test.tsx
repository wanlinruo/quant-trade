import { act, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { EChartsOption } from '../../page/EChart'
import { BoardPage } from './BoardPage'
import { board } from './fixtures'

const options: EChartsOption[] = []
vi.mock('../../page/EChart', () => ({ EChart: ({ option }: { option: EChartsOption }) => { options.push(option); return <div data-testid="echart" /> } }))

let fetchMock: ReturnType<typeof vi.fn>
const RELAY = { schema_version: 1, available: true, message: 'limit_list_d 直取连板数（不含 ST）', days: [
  { day: '2026-11-12', prev_day: '2026-11-11', max_height: 3, rates: [{ level: 1, base: 40, promoted: 10, rate: 0.25 }, { level: 2, base: 5, promoted: 2, rate: 0.4 }] },
  { day: '2026-11-13', prev_day: '2026-11-12', max_height: null, rates: [{ level: 1, base: null, promoted: null, rate: null }, { level: 2, base: null, promoted: null, rate: null }] },
] }
function mockFetch(body: unknown, relay: unknown = RELAY) {
  fetchMock = vi.fn(async (u: string) => new Response(JSON.stringify(String(u).includes('/board/relay') ? relay : body), { status: 200 }))
  vi.stubGlobal('fetch', fetchMock)
}
const boardCalls = () => fetchMock.mock.calls.filter(([u]) => String(u).startsWith('/api/app/board?') || String(u) === '/api/app/board')

beforeEach(() => { options.length = 0; history.replaceState(null, '', '/app/board') })
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

test('board hero shows counts and provisional tag in live mode', async () => {
  vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(new Date(2026, 10, 13, 9, 31, 40))
  mockFetch(board())
  render(<BoardPage />)
  await screen.findByText(/涨停 2 · 跌停 1/)
  const title = screen.getByTestId('hero-title')
  expect(title.textContent).toContain('涨停 2 · 跌停 1')
  expect(title.textContent).toContain('最高 2 板')
  expect(title.textContent).toContain('封板率 100.0%')
  expect(screen.getByText('● 盘中 · 暂计 · ≈09:31:30')).toBeInTheDocument()
  expect(screen.getByTestId('board-frame-badge').textContent).toContain('2026-11-13 ≈09:31:30 · 盘中暂计')
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('≈09:31:30')
})

test('live snapshot older than 45s while open is flagged stale', async () => {
  vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(new Date(2026, 10, 13, 9, 33, 0))
  mockFetch(board({ schedule: { checked_at: '2026-11-13T09:33:00', is_trading_day: true, is_open: true, next_open_at: null } }))
  render(<BoardPage />)
  expect(await screen.findByText('▲ 快照已过期 · ≈09:31:30')).toBeInTheDocument()
})

test('board hero warns on concept error', async () => {
  const d = board()
  d.meta = { ...(d.meta as object), concept_error: 'RuntimeError: 积分不足' } as typeof d.meta
  mockFetch(d)
  render(<BoardPage />)
  expect(await screen.findByText(/题材维度不可用：RuntimeError: 积分不足/)).toBeInTheDocument()
  expect(screen.getByText(/^▲ /)).toBeInTheDocument()
})

test('final mode shows mismatch count', async () => {
  mockFetch(board({ mode: 'final', provisional: false, reconciled: true, mismatch_count: 3 }))
  render(<BoardPage />)
  expect(await screen.findByText('▲ 盘后定版 · 09:31:30 · ≠ 直取 3 处')).toBeInTheDocument()
})

test('history mode is read-only with back-to-today', async () => {
  history.replaceState(null, '', '/app/board?day=2026-11-12')
  mockFetch(board({ mode: 'history', provisional: false }))
  render(<BoardPage />)
  expect(await screen.findByText('— 历史 · 只读 · 09:31:30')).toBeInTheDocument()
  expect(screen.getByText('▲ 正在回看 · 只读')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '回到今天' })).toBeInTheDocument()
})

test('unavailable board shows message', async () => {
  mockFetch({ available: false, message: '打板看板采集器尚未产生数据' })
  render(<BoardPage />)
  expect(await screen.findByRole('img', { name: '待运行' })).toBeInTheDocument()
  expect(screen.getByTestId('hero-title').textContent).toBe('打板看板采集器尚未产生数据')
})

test('sentiment null promotions show 未知', async () => {
  const d = board()
  d.sentiment!.promote_3_up = [null, null]
  mockFetch(d)
  render(<BoardPage />)
  await screen.findByTestId('promote-1_2')
  // 原型 Hero 只放 1→2、2→3；3→4+ 在副行
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('晋级 3→4+ 未知')
  expect(screen.getByTestId('promote-1_2').textContent).toBe('1 / 1')
})

test('board polls only live mode and backs off when closed', async () => {
  vi.useFakeTimers()
  history.replaceState(null, '', '/app/board?day=2026-11-12')
  mockFetch(board({ mode: 'history' }))
  const { unmount } = render(<BoardPage />)
  await act(async () => { await vi.advanceTimersByTimeAsync(100) })
  await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
  expect(boardCalls().length).toBe(1)
  unmount()
  history.replaceState(null, '', '/app/board')
  mockFetch(board({ schedule: { checked_at: '2026-11-13T20:00:00', is_trading_day: true, is_open: false, next_open_at: null } }))
  render(<BoardPage />)
  await act(async () => { await vi.advanceTimersByTimeAsync(100) })
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
  expect(boardCalls().length).toBe(1)
  await act(async () => { await vi.advanceTimersByTimeAsync(31_000) })
  expect(boardCalls().length).toBe(2)
})

test('replay writes at into the url and refetches', async () => {
  mockFetch(board({ mode: 'final', provisional: false }))
  render(<BoardPage />)
  await screen.findByTestId('hero-title')
  const { replayTo } = await import('./DayControls')
  act(() => replayTo('2026-11-13', '2026-11-13T09:31:15'))
  expect(location.search).toContain('at=09%3A31%3A15')
  await act(async () => { await Promise.resolve() })
  expect(boardCalls().some(([u]) => String(u).includes('at=2026-11-13T09%3A31%3A15'))).toBe(true)
})

test('relay chart plots daily promotion rates and breaks on unknown days', async () => {
  mockFetch(board())
  render(<BoardPage />)
  const panel = (await screen.findByText('近 20 日接力成功率')).closest('section')!
  await within(panel).findByTestId('echart')
  const series = options.flatMap((o) => (o.series as { name?: string; data?: unknown[]; connectNulls?: boolean }[]) ?? [])
  const one = series.find((x) => x.name === '1→2')!
  expect(one.data).toEqual([0.25, null])
  expect(one.connectNulls).toBe(false)
})

test('relay unavailable keeps the slot with the backend reason', async () => {
  mockFetch(board(), { schema_version: 1, available: false, message: 'warehouse 中没有可用的 limit_list_d 交易日', days: [] })
  render(<BoardPage />)
  const panel = (await screen.findByText('近 20 日接力成功率')).closest('section')!
  expect(await within(panel).findByText('warehouse 中没有可用的 limit_list_d 交易日')).toBeInTheDocument()
})

test('reconciled day defaults to final with direct diffs, filter and field comparison table (#850)', async () => {
  const d = board({
    mode: 'final', provisional: false, reconciled: true, is_replay: false, mismatch_count: 2,
    mismatches: [
      { symbol: 'A.SH', name: '甲科技', field: 'open_times', observed: 1, direct: 3, in_cards: true },
      { symbol: 'MISS.SZ', name: '缺卡股', field: 'height', observed: null, direct: 2, in_cards: false },
    ],
  })
  d.meta = { ...(d.meta as object), reconciled_at: '2026-11-13T17:40:00+08:00', reconcile_error: null } as typeof d.meta
  d.cards['A.SH'] = { ...d.cards['A.SH'], diffs: { open_times: 3 } }
  mockFetch(d)
  render(<BoardPage />)
  expect(await screen.findByText(/已与直取 limit_list_d 对账，2 处不一致/)).toBeInTheDocument()
  expect(screen.getByText('≠ 直取开板次数 3')).toBeInTheDocument()

  // 开启“只看差异”自动展开字段对照表并仅保留差异卡片
  await userEvent.click(screen.getByRole('switch', { name: '只看差异' }))
  const table = await screen.findByTestId('mismatch-table')
  expect(table.textContent).toContain('开板次数')
  expect(table.textContent).toContain('缺卡股')
  expect(table.textContent).toContain('未在当前梯队')
  expect(table.textContent).toContain('缺失')
  expect(screen.getByTestId('height-ladder').querySelectorAll('[data-card]')).toHaveLength(1)

  await userEvent.click(screen.getByText('收盘实时'))
  expect(screen.queryByText('≠ 直取开板次数 3')).toBeNull()

  // 切回盘后定版时，此前开启的“只看差异”与字段对照表应已重置，不跨视图残留脏状态
  await userEvent.click(screen.getByText('盘后定版'))
  expect(screen.getByRole('switch', { name: '只看差异' })).not.toBeChecked()
  expect(screen.queryByTestId('mismatch-table')).toBeNull()
})

test('replay frame blocks close-reconcile final overlay and shows replay badge (#850)', async () => {
  history.replaceState(null, '', '/app/board?day=2026-11-13&at=09%3A31%3A15&view=final')
  const d = board({ mode: 'final', provisional: false, reconciled: true, is_replay: true, at: '2026-11-13T09:31:15+08:00', mismatch_count: 0, mismatches: [] })
  d.meta = { ...(d.meta as object), reconciled_at: '2026-11-13T17:40:00+08:00', reconcile_error: null } as typeof d.meta
  mockFetch(d)
  render(<BoardPage />)
  expect(await screen.findByText('— 回放 · 09:31:15')).toBeInTheDocument()
  expect(screen.getByTestId('board-frame-badge').textContent).toContain('回放（不含收盘差异）')
  expect(screen.getByText(/当前为盘中回放帧/)).toBeInTheDocument()
  expect(screen.queryByRole('switch', { name: '只看差异' })).toBeNull()
})

test('board zero touched displays uncomputable seal rate (#850)', async () => {
  const d = board()
  d.sentiment = { ...d.sentiment!, touched: 0, sealed: 0, broken: 0, seal_rate: null }
  mockFetch(d)
  render(<BoardPage />)
  expect(await screen.findByText(/封板率 不可算/)).toBeInTheDocument()
  expect(screen.getByTestId('hero-title').textContent).not.toContain('100.0%')
})

test('final view before reconciliation explains instead of showing observed values', async () => {
  history.replaceState(null, '', '/app/board?view=final')
  mockFetch(board())
  render(<BoardPage />)
  expect(await screen.findByText('这一天还没有盘后定版')).toBeInTheDocument()
})
