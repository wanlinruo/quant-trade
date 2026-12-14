import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { TablesPage as Page } from './TablesPage'
import { dfx } from '../data-fixtures'
import { domainLabel, sourceText } from './labels'

const TablesPage = () => <ThemeProvider><Page /></ThemeProvider>
const ID = dfx.table().row.id
let urls: string[] = []
let sample: () => unknown
let list: () => unknown
beforeEach(() => {
  urls = []; sample = () => dfx.sample(); list = () => dfx.tables()
  history.replaceState(null, '', '/app/tables')
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    urls.push(String(u))
    const s = String(u)
    const body = s.endsWith('/sample') ? sample() : s.startsWith(`/api/app/data/tables/`) ? dfx.table() : list()
    return new Response(JSON.stringify(body), { status: 200 })
  }))
})
afterEach(() => { vi.unstubAllGlobals() })

test('tables list filters by domain and shows coverage pending', async () => {
  list = () => {
    const d = dfx.tables()
    d.rows[0] = { ...d.rows[0], coverage: null, coverage_state: 'pending', has_time_column: true }
    d.rows[1] = { ...d.rows[1], coverage: { rows: 12345, symbols: 10, first_dt: '2020-01-02', last_dt: '2026-11-17', measured_at: '2026-11-17T20:05:00+08:00' }, coverage_state: 'ready', has_time_column: true }
    return d
  }
  render(<TablesPage />)
  const all = dfx.tables().rows
  const first = (await screen.findByText(all[0].name)).closest('tr')!
  expect(first.textContent).toContain('统计中')
  const second = screen.getByText(all[1].name).closest('tr')!
  expect(second.textContent).toContain('12,345')
  expect(second.textContent).toContain('2020-01-02')
  expect(second.textContent).toContain('10 标的')
  expect(second.textContent).toContain('2026-11-17')
  expect(second.textContent).toContain('2026-11-17 20:05')
  // 表头拆分覆盖起点、覆盖截止与统计时间（#859）
  const headers = within(first.closest('table')!).getAllByRole('columnheader').map((h) => h.textContent)
  expect(headers).toEqual(['表', '域', '层', '粒度', '行数', '覆盖起点', '覆盖截止', '统计时间', '五维', '角色'])
  const dom = domainLabel(all[0].domain)
  history.replaceState(null, '', `/app/tables?domain=${encodeURIComponent(dom)}`)
  dispatchEvent(new PopStateEvent('popstate'))
  await waitFor(() => expect(screen.queryByText(all.find((r) => domainLabel(r.domain) !== dom)!.name)).toBeNull())
  expect(screen.getByText(all[0].name)).toBeInTheDocument()
})

test('detail tabs render overview fields quality lineage', async () => {
  history.replaceState(null, '', `/app/tables?id=${ID}`)
  render(<TablesPage />)
  const t = dfx.table()
  expect((await screen.findAllByText(t.row.grain)).length).toBeGreaterThan(0)
  // 粒度先出现在列表里；详情异步加载，显式等待详情的页签
  await userEvent.click(await screen.findByRole('tab', { name: '字段' }))
  expect(screen.getByText(t.fields[0].name)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('tab', { name: '质量' }))
  expect(screen.getAllByText(t.reasons[0].message).length).toBeGreaterThan(0)
  await userEvent.click(screen.getByRole('tab', { name: '血缘' }))
  expect(screen.getByText(sourceText(t.sources[0]))).toBeInTheDocument()
  expect(location.search).toContain('tab=lineage')
})

test('sample loads lazily and shows null literally', async () => {
  history.replaceState(null, '', `/app/tables?id=${ID}`)
  render(<TablesPage />)
  const sampleTab = await screen.findByRole('tab', { name: '样本' })
  expect(urls.some((u) => u.endsWith('/sample'))).toBe(false)
  await userEvent.click(sampleTab)
  const nul = await screen.findByText('null')
  expect(nul.closest('tr')!.textContent).toContain('000001.SZ')
  expect(screen.getByText(/只读抽样，不代表全表/)).toBeInTheDocument()
})

test('sample unavailable shows reason', async () => {
  sample = () => ({ schema_version: 1, enabled: true, available: false, reason: 'no_file', file: null, row_group: null, columns: [], rows: [], limit: 20 })
  history.replaceState(null, '', `/app/tables?id=${ID}&tab=sample`)
  render(<TablesPage />)
  expect(await screen.findByText('仓库里没有这张表的文件')).toBeInTheDocument()
})

test('tables first column shows worst status, folded issues, non-time-column and stale coverage, and supports keyboard return (#859)', async () => {
  const base = dfx.tables()
  const r0 = {
    ...base.rows[0],
    status: 'yellow' as const,
    has_time_column: false,
    coverage_state: 'ready' as const,
    coverage: { rows: 500, symbols: 500, first_dt: null, last_dt: null, measured_at: '2026-11-18T19:00:00+08:00' },
  }
  const r1 = {
    ...base.rows[1],
    status: 'green' as const,
    has_time_column: true,
    coverage_state: 'failed' as const,
    coverage: { rows: 99, symbols: 2, first_dt: '2025-01-02', last_dt: '2026-11-10', measured_at: '2026-11-10T20:00:00+08:00' },
  }
  const ov = {
    schema_version: 1, enabled: true,
    tables: [
      // r0 有 3 个非绿维度（1 红 + 1 黄 + 1 灰）：第一列升级为红并折叠为前 2 个 + "+1"
      { id: r0.id, dimensions: { completeness: 'red', freshness: 'yellow', lineage: 'gray', validity: 'green', structure: 'green' } },
      { id: r1.id, dimensions: { completeness: 'green', freshness: 'green', lineage: 'green', validity: 'green', structure: 'green' } },
    ],
  }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    const s = String(u)
    if (s.endsWith('/overview')) return new Response(JSON.stringify(ov), { status: 200 })
    if (s.endsWith('/sample')) return new Response(JSON.stringify(dfx.sample()), { status: 200 })
    if (s.startsWith('/api/app/data/tables/')) return new Response(JSON.stringify(dfx.table()), { status: 200 })
    return new Response(JSON.stringify({ ...base, rows: [r0, r1] }), { status: 200 })
  }))

  const user = userEvent.setup()
  const dom = domainLabel(r0.domain)
  history.replaceState(null, '', `/app/tables?domain=${encodeURIComponent(dom)}`)
  render(<TablesPage />)

  // 1) 第一列显示最严重状态（由五维红升级）和折叠维度提示（最多 2 个 + "+1"）
  const primary0 = await screen.findByTestId(`table-primary-${r0.id}`)
  expect(primary0).toHaveTextContent('红·阻断')
  const issues0 = await screen.findByTestId(`table-issues-${r0.id}`)
  expect(issues0).toHaveTextContent('完整·异常')
  expect(issues0).toHaveTextContent('时效·警告')
  expect(issues0).toHaveTextContent('+1')

  // 2) 无日期列（has_time_column=false）显示“不适用（无日期列）”，不显示“未知 ~”
  const tr0 = primary0.closest('tr')!
  expect(tr0.textContent).toContain('不适用（无日期列）')
  expect(tr0.textContent).not.toContain('未知 ~')

  // 3) 键盘 Enter 打开详情，焦点移至“返回列表”按钮；按 Escape 返回并保持 domain 筛选与焦点还原
  tr0.focus()
  await user.keyboard('{Enter}')
  const backBtn = await screen.findByRole('button', { name: /返回列表/ })
  await waitFor(() => expect(backBtn).toHaveFocus())
  await user.keyboard('{Escape}')
  expect(new URLSearchParams(location.search).get('domain')).toBe(dom)
  await waitFor(() => expect(tr0).toHaveFocus())

  // 4) 切回全部域，验证 failed 携带上次覆盖时保留旧起止并注明“统计失败（上次结果）”
  await user.click(screen.getByText('全部'))
  const tr1 = (await screen.findByTestId(`table-primary-${r1.id}`)).closest('tr')!
  expect(tr1.textContent).toContain('2025-01-02')
  expect(tr1.textContent).toContain('2026-11-10')
  expect(tr1.textContent).toContain('统计失败，上次结果')
})

test('tables does not fabricate gray missing dims when overview fetch fails (#859)', async () => {
  const base = dfx.tables()
  const r0 = { ...base.rows[0], status: 'green' as const }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    const s = String(u)
    if (s.endsWith('/overview')) return new Response('', { status: 503 })
    if (s.startsWith('/api/app/data/tables/')) return new Response(JSON.stringify(dfx.table()), { status: 200 })
    return new Response(JSON.stringify({ ...base, rows: [r0] }), { status: 200 })
  }))
  render(<TablesPage />)
  const primary0 = await screen.findByTestId(`table-primary-${r0.id}`)
  expect(primary0).toHaveTextContent('绿·健康')
  expect(await screen.findByText('五维不可读')).toBeInTheDocument()
  expect(primary0).not.toHaveTextContent('缺证')
})

test('tables preserves page 2 after keyboard open and blocks Escape when AntD overlay is open (#859)', async () => {
  const base = dfx.tables()
  const template = base.rows[0]
  const many = Array.from({ length: 22 }, (_, i) => ({
    ...template,
    id: `tbl_${String(i + 1).padStart(2, '0')}`,
    name: `测试表 ${i + 1}`,
  }))
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    const s = String(u)
    if (s.endsWith('/overview')) return new Response(JSON.stringify({ schema_version: 1, enabled: true, tables: [] }), { status: 200 })
    if (s.startsWith('/api/app/data/tables/')) return new Response(JSON.stringify(dfx.table()), { status: 200 })
    return new Response(JSON.stringify({ ...base, rows: many }), { status: 200 })
  }))
  const user = userEvent.setup()
  render(<TablesPage />)
  // 翻到第 2 页并键盘打开第 21 项详情
  await screen.findByText('测试表 1')
  await user.click(document.querySelector('.ant-pagination-item-2 a')!)
  const row21 = (await screen.findByText('测试表 21')).closest('tr')!
  row21.focus()
  await user.keyboard('{Enter}')
  const backBtn = await screen.findByRole('button', { name: /返回列表/ })
  await waitFor(() => expect(backBtn).toHaveFocus())

  // 当存在打开的 AntD Popover 浮层时，Escape 不得误触发返回列表
  const pop = document.createElement('div')
  pop.className = 'ant-popover'
  document.body.appendChild(pop)
  try {
    await user.keyboard('{Escape}')
    expect(backBtn).toHaveFocus()
  } finally {
    pop.remove()
  }

  // 关闭浮层后按 Escape 返回，焦点回到第 2 页的原行且仍停留在第 2 页
  await user.keyboard('{Escape}')
  await waitFor(() => expect(row21).toHaveFocus())
  expect(screen.getByText('测试表 21')).toBeInTheDocument()
})
