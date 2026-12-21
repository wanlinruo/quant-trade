import { render, screen, within } from '@testing-library/react'
import type { EChartsOption } from '../../page/EChart'
import { MarketPage } from './MarketPage'
import { payload, snapshot } from './fixtures'

const options: EChartsOption[] = []
vi.mock('../../page/EChart', () => ({
  EChart: ({ option }: { option: EChartsOption }) => { options.push(option); return <div data-testid="echart" /> },
}))

const sentiment = (day: string, max_height: number | null = 4) => ({ schema_version: 1, available: true, message: '盘中观测', day, mode: 'live',
  sentiment: { published_at: `${day}T10:42:30+08:00`, quotes: 5000, sealed: 54, limit_down: 3, touched: 60, broken: 6, seal_rate: 0.9,
    max_height, promote_1_2: [5, 40], promote_2_3: [2, 5], promote_3_up: [1, 2], rushing: 3, missing_limit: 0, seal_unknown: 0 } })
function mockFetch(body: unknown, sent: unknown = sentiment('2026-11-17')) {
  vi.stubGlobal('fetch', vi.fn(async (u: string) => new Response(JSON.stringify(String(u).includes('/board/sentiment') ? sent : body), { status: 200 })))
}

beforeEach(() => { options.length = 0; vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(new Date(2026, 10, 17, 10, 43)) })
afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })

test('market hero shows counts, coverage and snapshot time', async () => {
  mockFetch(payload())
  render(<MarketPage />)
  const title = await screen.findByTestId('hero-title')
  expect(title.textContent).toContain('涨停 54')
  expect(title.textContent).toContain('跌停 3')
  expect(title.textContent).toContain('62.3%')
  const sub = screen.getByTestId('hero-subtitle').textContent!
  expect(sub).toContain('有效 5,438 / 5,441 只')
  expect(sub).toContain('10:42:00')
  expect(screen.getByRole('img', { name: '正常' })).toBeInTheDocument()
  expect(screen.getByText('上证指数')).toBeInTheDocument()
  expect(screen.getAllByText('+0.81%').length).toBe(2) // 上证涨幅与中位涨幅恰好相同
})

test('market page renders history without live snapshot', async () => {
  mockFetch(payload({ live: { available: false, stale: true, snapshot: null } }))
  render(<MarketPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('无实时快照')
  expect(screen.getByRole('img', { name: '待运行' })).toBeInTheDocument()
  expect(screen.getByText('近 60 个交易日，短线情绪在升温还是降温？')).toBeInTheDocument()
  expect(options.length).toBeGreaterThan(0)
})

test('stale snapshot is flagged and closed market says so', async () => {
  mockFetch(payload({ live: { available: true, stale: true, snapshot: snapshot() } }))
  const { unmount } = render(<MarketPage />)
  expect(await screen.findByText('▲ 已过期')).toBeInTheDocument()
  unmount()
  mockFetch(payload({ live: { available: true, stale: true, snapshot: snapshot() }, schedule: { checked_at: '2026-11-17T20:00:00', is_trading_day: true, is_open: false, next_open_at: null } }))
  render(<MarketPage />)
  expect(await screen.findByText('— 休市 · 最近快照')).toBeInTheDocument()
})

test('coverage null shows unbound, never zeros', async () => {
  const s = snapshot({ coverage: null })
  mockFetch(payload({ live: { available: true, stale: false, snapshot: s } }))
  const { unmount } = render(<MarketPage />)
  expect(await screen.findByText(/未绑定覆盖信息/)).toBeInTheDocument()
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('应有未知')
  unmount()
  const s2 = snapshot()
  s2.coverage!.expected = null
  mockFetch(payload({ live: { available: true, stale: false, snapshot: s2 } }))
  render(<MarketPage />)
  expect((await screen.findByTestId('hero-subtitle')).textContent).toContain('应有未知')
  expect(screen.getByText('北交所')).toBeInTheDocument()
  expect(screen.getAllByText('未知').length).toBeGreaterThan(0) // 源时间缺失
})

test('intraday keeps the prototype slot with reason and issue; distribution uses direct counts', async () => {
  mockFetch(payload())
  render(<MarketPage />)
  await screen.findByTestId('hero-title')
  vi.useRealTimers()
  const panel = (await screen.findByText('大盘今天怎么走的？')).closest('section')!
  const block = panel.querySelector('[data-missing="block"]') as HTMLElement
  expect(block.textContent).toContain('缺失')
  expect(within(block).getByText('#675 承接')).toBeInTheDocument()
  expect(screen.getByText('今天多数股票在涨还是跌？')).toBeInTheDocument()
  expect(screen.getByText(/上涨含涨停、下跌含跌停/)).toBeInTheDocument()
})

test('trend series keeps null days as gaps', async () => {
  mockFetch(payload())
  render(<MarketPage />)
  await screen.findByText('近 60 个交易日，短线情绪在升温还是降温？')
  const slope = options.flatMap((o) => (o.series as { name?: string; data?: unknown[]; connectNulls?: boolean }[]) ?? [])
    .find((s) => s.name === 'HS300 MA20 五日斜率')!
  expect(slope.data).toEqual([['2026-11-13', 0.1], ['2026-11-14', null], ['2026-11-16', 0.2]])
  expect(slope.connectNulls).toBe(false)
})

test('limit check unpublished says so', async () => {
  mockFetch(payload({ limit_check: null }))
  render(<MarketPage />)
  expect(await screen.findByText('今日核对结果未发布')).toBeInTheDocument()
})

test('market disabled shows message', async () => {
  mockFetch({ enabled: false })
  render(<MarketPage />)
  expect(await screen.findByText('行情控制台未启用')).toBeInTheDocument()
})

test('board height kpi comes from the same-day board snapshot only', async () => {
  mockFetch(payload())
  render(<MarketPage />)
  const kpi = (await screen.findByText('连板高度')).closest('[data-testid="hero-kpi"]') as HTMLElement
  expect(await within(kpi).findByText('≈4 板')).toBeInTheDocument()
})

test('board height kpi is missing when board snapshot is another day', async () => {
  mockFetch(payload(), sentiment('2026-11-14'))
  render(<MarketPage />)
  const kpi = (await screen.findByText('连板高度')).closest('[data-testid="hero-kpi"]') as HTMLElement
  expect(await within(kpi).findByText('缺失')).toBeInTheDocument()
  expect(within(kpi).queryByText(/板$/)).toBeNull()
})


test('distribution uses gateway bins with total equal to valid count (#675)', async () => {
  const bins = [['limit_down', '跌停', 3], ['range', '−7%以下', 40], ['range', '−7~−5', 90], ['range', '−5~−3', 280], ['range', '−3~0', 1500],
    ['flat', '平', 438], ['range', '0~3', 2200], ['range', '3~5', 520], ['range', '5~7', 200], ['range', '7%以上', 113], ['limit_up', '涨停', 54]] as const
  const dist = { sample_count: 5438, bins: bins.map(([kind, label, count]) => ({ kind, label, count, lower: null, upper: null, lower_inclusive: false, upper_inclusive: false })) }
  mockFetch(payload({ live: { available: true, stale: false, snapshot: snapshot({ return_distribution: dist }) }, missing: {} }))
  render(<MarketPage />)
  expect((await screen.findByTestId('dist-total')).textContent).toContain('合计 5,438 只')
  const bar = options.find((o) => JSON.stringify(o.xAxis).includes('7%以上'))!
  const data = (bar.series as { data: { value: number }[] }[])[0].data.map((x) => x.value)
  expect(data.reduce((a, b) => a + b, 0)).toBe(5438)
})

test('intraday chart renders observer samples and breaks on gaps (#675)', async () => {
  const points = [['09:30', 3300], ['09:31', 3302], ['09:40', 3270]].map(([t, v]) => ({ at: `2026-11-17T${t}:00+08:00`, price: v as number, change_pct: (v as number) / 3280 - 1 }))
  mockFetch(payload({ index_intraday: { symbol: '000001.SH', name: '上证指数', session: '2026-11-17', interval_seconds: 60, prev_close: 3280, points } }))
  render(<MarketPage />)
  await screen.findByTestId('hero-title')
  const line = options.find((o) => JSON.stringify(o.series).includes('昨收 3280.00'))!
  expect(line.visualMap).toBeUndefined()  // ECharts 6.1.0 真实分时会在 visualMap 内部读取空 coord（#728）
  const series = line.series as { name: string; data: [string, number | null][]; connectNulls: boolean }[]
  expect(series.map((x) => x.name)).toEqual(['上证指数 · 昨收以上', '上证指数 · 昨收以下'])
  expect(series.every((x) => x.connectNulls === false)).toBe(true)
  expect(series[0].data.filter((x) => x[1] != null).map((x) => x[1])).toEqual([3300, 3302])
  expect(series[1].data.filter((x) => x[1] != null).map((x) => x[1])).toEqual([3270])
  expect(series[0].data.filter((x) => x[1] == null).length).toBeGreaterThanOrEqual(8) // 不插值填补缺失分钟
  expect(screen.queryByText(/上证分时尚未采集/)).toBeNull()
})

test('intraday folds the scheduled lunch out of the time axis but keeps abnormal gaps visible (#732)', async () => {
  const points = [
    ['11:29', 3300],
    ['11:30', 3301],
    ['13:00', 3302],
    ['13:01', 3303],
    ['13:10', 3299],
  ].map(([t, v]) => ({ at: `2026-11-17T${t}:00+08:00`, price: v as number, change_pct: (v as number) / 3280 - 1 }))
  mockFetch(payload({ index_intraday: { symbol: '000001.SH', name: '上证指数', session: '2026-11-17', interval_seconds: 60, prev_close: 3280, points } }))
  render(<MarketPage />)
  await screen.findByTestId('hero-title')

  const line = options.find((o) => JSON.stringify(o.series).includes('昨收 3280.00'))!
  const series = line.series as { data: [string, number | null][] }[]
  const xAxis = line.xAxis as { type: string; data: string[]; axisLabel: { formatter: (v: string) => string } }
  expect(xAxis.type).toBe('category')
  expect(xAxis.data.filter((x) => x > '11:30:00' && x < '13:00:00')).toEqual([])
  expect(xAxis.data.indexOf('13:00:00') - xAxis.data.indexOf('11:30:00')).toBe(1)
  expect(xAxis.axisLabel.formatter('13:00:00')).toBe('13:00')
  expect(series[0].data.some(([at, value]) => at === '13:02:00' && value == null)).toBe(true)
})

test('market touched-unsealed KPI shows numerator, denominator, unknown count and uncomputable on zero touched (#850)', async () => {
  mockFetch(payload({
    live: {
      available: true, stale: false,
      snapshot: snapshot({
        limit_up_count: 6, touched_limit_up_count: 10, broken_board_count: 3,
        broken_board_rate: 0.3, seal_rate: 0.6, limit_up_unknown_count: 1,
      }),
    },
  }))
  const { unmount } = render(<MarketPage />)
  const kpi = (await screen.findByText('触板未封率')).closest('[data-testid="hero-kpi"]') as HTMLElement
  expect(kpi.textContent).toContain('30.0%')
  expect(kpi.textContent).toContain('触板未封 3 / 触板 10')
  expect(kpi.textContent).toContain('封板未知 1')
  expect(kpi.textContent).toContain('封板率 60.0%')
  unmount()

  // 零触板：显示不可算，绝不显示 0.0% 或 100.0%；旧生产者 unknown=null 保留“未知”
  mockFetch(payload({
    live: {
      available: true, stale: false,
      snapshot: snapshot({
        limit_up_count: 0, touched_limit_up_count: 0, broken_board_count: 0,
        broken_board_rate: null, seal_rate: null, limit_up_unknown_count: null,
      }),
    },
  }))
  render(<MarketPage />)
  const zeroKpi = (await screen.findByText('触板未封率')).closest('[data-testid="hero-kpi"]') as HTMLElement
  expect(zeroKpi.textContent).toContain('不可算')
  expect(zeroKpi.textContent).toContain('封板未知 未知')
  expect(zeroKpi.textContent).not.toContain('100.0%')
  expect(zeroKpi.textContent).not.toContain('0.0%')
})

test('market page fails closed on inconsistent counts and falls back to limit_up/touched when N-1 omits seal_rate (#850)', async () => {
  // 异常计数：broken > touched，即使后端传来数字也必须 fail-closed 显示不可算并保留“封板率 不可算”
  mockFetch(payload({
    live: {
      available: true, stale: false,
      snapshot: snapshot({
        limit_up_count: 4, touched_limit_up_count: 5, broken_board_count: 3,
        broken_board_rate: 0.6, seal_rate: 0.8, limit_up_unknown_count: 0,
      }),
    },
  }))
  const { unmount } = render(<MarketPage />)
  const badKpi = (await screen.findByText('触板未封率')).closest('[data-testid="hero-kpi"]') as HTMLElement
  expect(badKpi.textContent).toContain('不可算')
  expect(badKpi.textContent).toContain('封板率 不可算')
  expect(badKpi.textContent).not.toContain('60.0%')
  unmount()

  // N-1 旧后端缺少 seal_rate 字段（undefined）：合法计数时回退计算 limit_up / touched
  const legacySnap = { ...snapshot({ limit_up_count: 6, touched_limit_up_count: 10, broken_board_count: 3, broken_board_rate: 0.3, limit_up_unknown_count: 1 }) }
  delete (legacySnap as { seal_rate?: number | null }).seal_rate
  mockFetch(payload({ live: { available: true, stale: false, snapshot: legacySnap } }))
  render(<MarketPage />)
  const legacyKpi = (await screen.findByText('触板未封率')).closest('[data-testid="hero-kpi"]') as HTMLElement
  expect(legacyKpi.textContent).toContain('30.0%')
  expect(legacyKpi.textContent).toContain('封板率 60.0%')
})

test('先后选择两股时，迟到的第一股不得覆盖第二股', async () => {
  const { LiveStudy } = await import('../stock/journey')
  history.replaceState(null, '', '/app/market')
  const pending: Array<(r: Response) => void> = []
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(done => pending.push(done))))
  const symbols = ['600000.SH', '000066.SZ']
  const snapshot = {}
  render(<>{symbols.map(symbol => <LiveStudy key={symbol} symbol={symbol} session="2026-11-17" snapshot={snapshot} busy={false} />)}</>)
  for (const s of symbols) screen.getByText(s).click()
  const response = (symbol: string) => new Response(JSON.stringify({
    scope: 'matches', day: '2026-11-16', items: [{ symbol }], expires: new Date(Date.now() + 5000).toISOString(),
  }))
  pending[0](response(symbols[0]))
  await new Promise(done => setTimeout(done, 0))
  expect(location.pathname).toBe('/app/market')
  pending[1](response(symbols[1]))
  await new Promise(done => setTimeout(done, 0))
  expect(location.search).toBe('?symbol=000066.SZ&day=2026-11-16')
})
