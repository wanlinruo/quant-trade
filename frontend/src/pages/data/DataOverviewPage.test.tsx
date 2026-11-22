import { render, screen, within } from '@testing-library/react'
import type { EChartsOption } from '../../page/EChart'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { DataOverviewPage as Page } from './DataOverviewPage'
import { dfx } from '../data-fixtures'
import { domainLabel } from './labels'

const DataOverviewPage = () => <ThemeProvider><Page /></ThemeProvider>
const options: EChartsOption[] = []
let clickHandler: ((p: { dataType?: string; data?: unknown }) => void) | undefined
const handlers: (((p: unknown) => void) | undefined)[] = []
vi.mock('../../page/EChart', () => ({
  EChart: ({ option, onClick }: { option: EChartsOption; onClick?: (p: unknown) => void }) => {
    options.push(option); handlers.push(onClick); clickHandler = onClick as typeof clickHandler; return <div data-testid="echart" />
  },
}))
type Cell = { value: [number, number, number]; id: string; label: { formatter: string } }
const heatmap = () => {
  const i = options.map((o, k) => ((o.series as { type?: string }[]) ?? []).some((x) => x.type === 'heatmap') ? k : -1).reduce((a, b) => Math.max(a, b), -1)
  const o = options[i]
  return { rows: (o.yAxis as { data: string[] }).data, cells: ((o.series as { data: Cell[] }[])[0]).data, click: handlers[i]! }
}
let body: () => unknown
const ARRIVAL = { schema_version: 1, available: true, message: '', session: '2026-11-20', expected: 3, arrived: 2,
  latest: { table: 'limit_list_daily', services: ['tushare-sync'], arrived_at: '2026-11-20T17:12:00+08:00', by: 'tushare-sync', due_at: '2026-11-20T19:30:00+08:00', state: 'arrived' },
  tables: [
    { table: 'limit_list_daily', services: ['tushare-sync'], arrived_at: '2026-11-20T17:12:00+08:00', by: 'tushare-sync', due_at: '2026-11-20T19:30:00+08:00', state: 'arrived' },
    { table: 'price_limits_daily', services: ['premarket-limits'], arrived_at: '2026-11-20T09:01:00+08:00', by: 'premarket-limits', due_at: '2026-11-20T09:25:00+08:00', state: 'arrived' },
    { table: 'auction_ticks', services: ['daily-archive'], arrived_at: null, by: null, due_at: '2026-11-20T17:00:00+08:00', state: 'overdue' }] }
let arrival: unknown = ARRIVAL
const GIB = 2 ** 30
const NODES = { schema_version: 1, enabled: true, captured_at: '2026-11-22T08:00:00+00:00', ttl_seconds: 180, stale: false,
  nodes: [{ id: 'linux', label: 'Linux', platform: 'linux', state: 'warning', cpu: [], memory: [], io: [], disks: [
    { id: 'system', label: '系统盘', mount: '/', free_bytes: 17 * GIB, total_bytes: 118 * GIB, used_bytes: 95 * GIB, fail_below_bytes: 10 * GIB, state: 'warning' },
    { id: 'data', label: '数据盘', mount: '/data/qsys', free_bytes: 15 * GIB, total_bytes: 100 * GIB, used_bytes: 80 * GIB, fail_below_bytes: 10 * GIB, state: 'warning' }] }],
  links: [], processes: [], security: [], missing: {} }
let nodes: unknown = NODES
beforeEach(() => {
  options.length = 0; handlers.length = 0; history.replaceState(null, '', '/app/dataov')
  body = () => dfx.overview(); arrival = ARRIVAL; nodes = NODES
  vi.stubGlobal('fetch', vi.fn(async (u: string) => new Response(JSON.stringify(
    String(u).includes('/data/arrival') ? arrival : String(u).includes('/operations/nodes') ? nodes : body()), { status: 200 })))
})
afterEach(() => { vi.unstubAllGlobals() })

function mixed() {
  const d = dfx.overview()
  d.tables[0] = { ...d.tables[0], status: 'red', dimensions: { ...d.tables[0].dimensions, validity: 'red' } }
  d.tables[1] = { ...d.tables[1], status: 'green', dimensions: { freshness: 'green', completeness: 'green', structure: 'green', validity: 'green', lineage: 'green' } }
  return d
}

test('overview hero counts statuses and never shows gray as ok', async () => {
  render(<DataOverviewPage />)
  const title = await screen.findByTestId('hero-title')
  const n = dfx.overview().tables.length
  expect(title.textContent).toContain(`${n} 张核心表 · 0 健康`)
  // 灰（缺证据）单独计数，不算健康
  expect(screen.getByTestId('hero-subtitle').textContent).toContain(`灰 ${n}`)
  expect(screen.getByRole('img', { name: '待运行' })).toBeInTheDocument()
  expect(screen.queryByRole('img', { name: '正常' })).toBeNull()
})

test('matrix rows sorted worst first and cells use symbol+text', async () => {
  body = () => mixed()
  render(<DataOverviewPage />)
  await screen.findByText('每张表在五个维度上都健康吗？')
  const { rows, cells } = heatmap()
  const n = mixed().tables.length
  expect(rows[0]).toBe(mixed().tables[0].name)           // 红表排最前
  expect(rows[n - 1]).toBe(mixed().tables[1].name)       // 绿表排最后
  const rowCells = (y: number) => cells.filter((c) => c.value[1] === y).map((c) => c.label.formatter)
  expect(rowCells(0)[0]).toBe('✕')
  expect(rowCells(n - 1)).toEqual(['●', '●', '●', '●', '●', '●'])
  expect(rowCells(1)).toEqual(['○', '○', '○', '○', '○', '○'])  // 缺证据是灰○，不算健康
  expect(screen.getByRole('img', { name: '失败' })).toBeInTheDocument()
})

test('lineage graph option has adjacency focus and fixed columns', async () => {
  render(<DataOverviewPage />)
  await screen.findByText('数据从哪来、被谁用？')
  const g = options.flatMap((o) => (o.series as { type?: string; data?: { id: string; x: number; y: number; category: number }[]; links?: unknown[]; emphasis?: { focus?: string } }[]) ?? []).find((s) => s.type === 'graph')!
  expect(g.emphasis?.focus).toBe('adjacency')
  expect(g.links!.length).toBe(dfx.overview().lineage.edges.length)
  const xOf = (kind: string) => new Set(g.data!.filter((n) => dfx.overview().lineage.nodes.find((x) => x.id === n.id)?.kind === kind).map((n) => n.x))
  expect(xOf('source').size).toBe(1)
  expect([...xOf('source')][0]).toBeLessThan([...xOf('consumer')][0])
})

test('clicking a matrix row opens table detail', async () => {
  render(<DataOverviewPage />)
  const first = dfx.overview().tables[0]
  await screen.findByText('每张表在五个维度上都健康吗？')
  heatmap().click({ data: { id: first.id } })
  expect(location.pathname + location.search).toBe(`/app/tables?id=${first.id}`)
})

test('clicking a dataset node in the graph opens table detail', async () => {
  render(<DataOverviewPage />)
  await screen.findByText('数据从哪来、被谁用？')
  clickHandler!({ dataType: 'node', data: { id: 'dataset:instruments', ref: 'instruments', kind: 'canonical' } })
  expect(location.pathname + location.search).toBe('/app/tables?id=instruments')
})

test('domain summary lists counts', async () => {
  render(<DataOverviewPage />)
  const panel = (await screen.findByText('按数据域')).closest('section')!
  const d = dfx.overview().domains[0]
  const row = within(panel).getByText(domainLabel(d.domain)).closest('tr')!
  expect(row.textContent).toContain(`数据源 ${d.sources}`)
})

test('assets disabled shows message', async () => {
  body = () => ({ enabled: false })
  render(<DataOverviewPage />)
  expect(await screen.findByText('数据资产未启用')).toBeInTheDocument()
})

test('overview hero shows arrival, latest arrival, rule count and data-disk usage', async () => {
  render(<DataOverviewPage />)
  await screen.findByText('2 / 3')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent!)
  expect(kpis[0]).toContain('已到达（11-20）')
  expect(kpis[0]).toContain('过截止未到 1 张')
  expect(kpis[1]).toContain('17:12')
  expect(kpis[1]).toContain('limit_list_daily · tushare-sync')
  expect(kpis[2]).toContain('186')
  // 直取快照的 used_bytes（df 口径 80 GiB），不是 total − free 的 85 GiB；不冒充仓库体量
  expect(kpis[3]).toContain('数据盘已用')
  expect(kpis[3]).toContain('80.0 GiB')
  expect(kpis[3]).not.toContain('85.0 GiB')
  expect(kpis[3]).toContain('可用 15.0 GiB')
})

test('data-disk usage is missing when the snapshot is disabled, stale or lacks used_bytes', async () => {
  nodes = { schema_version: 1, enabled: false }
  const { unmount } = render(<DataOverviewPage />)
  await screen.findByText('2 / 3')
  expect(screen.getAllByTestId('hero-kpi')[3].textContent).toContain('缺失')
  unmount()
  nodes = { ...NODES, stale: true, missing: { snapshot: '采集快照已过期' } }
  const second = render(<DataOverviewPage />)
  await screen.findByText('2 / 3')
  expect(screen.getAllByTestId('hero-kpi')[3].textContent).toContain('缺失')
  second.unmount()
  // 旧版快照没有 used_bytes：不得退回 total − free 推算
  const old = structuredClone(NODES)
  for (const d of old.nodes[0].disks) delete (d as { used_bytes?: number }).used_bytes
  nodes = old
  render(<DataOverviewPage />)
  await screen.findByText('2 / 3')
  const kpi = screen.getAllByTestId('hero-kpi')[3].textContent!
  expect(kpi).toContain('缺失')
  expect(kpi).not.toContain('85.0 GiB')
})

test('arrival unavailable keeps the slot as missing', async () => {
  arrival = { schema_version: 1, available: false, message: '交易日历未配置', session: null, expected: 0, arrived: 0, latest: null, tables: [] }
  render(<DataOverviewPage />)
  await screen.findByTestId('hero-title')
  const kpis = screen.getAllByTestId('hero-kpi')
  expect(kpis[0].textContent).toContain('缺失')
  expect(kpis[1].textContent).toContain('缺失')
})
