import { render, screen, waitFor, within } from '@testing-library/react'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { CatalogPage as Page } from './CatalogPage'
import { dfx } from '../data-fixtures'

vi.mock('../../page/EChart', () => ({ EChart: () => <div data-testid="echart" /> }))
const CatalogPage = () => <ThemeProvider><Page /></ThemeProvider>
const MID = dfx.metric().row.id
let urls: string[] = []
let metric: () => unknown
beforeEach(() => {
  urls = []; metric = () => dfx.metric()
  history.replaceState(null, '', '/app/catalog')
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    urls.push(String(u))
    const body = String(u).startsWith('/api/app/data/catalog/') ? metric() : dfx.catalog()
    return new Response(JSON.stringify(body), { status: 200 })
  }))
})
afterEach(() => { vi.unstubAllGlobals() })

test('catalog filters write url and detail shows evidence table', async () => {
  history.replaceState(null, '', `/app/catalog?kind=derived&id=${encodeURIComponent(MID)}`)
  render(<CatalogPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toContain(`${dfx.catalog().summary.total} 个指标`)
  await waitFor(() => expect(urls.some((u) => u === '/api/app/data/catalog?kind=derived')).toBe(true))
  const ev = (await screen.findByText('人工与第三方证据')).closest('section')!
  const row = within(ev).getByText('600000.SH').closest('tr')!
  expect(row.textContent).toContain('同花顺')
  expect(row.textContent).toContain('一致')
  expect(row.textContent).toContain('维护者')
})

test('catalog detail without evidence says no manual samples', async () => {
  metric = () => ({ ...dfx.metric(), evidence: [] })
  history.replaceState(null, '', `/app/catalog?id=${encodeURIComponent(MID)}`)
  render(<CatalogPage />)
  expect(await screen.findByText('暂无人工抽样记录')).toBeInTheDocument()
})

test('catalog separates coverage from pass/fail and marks failed metrics explicitly (#852)', async () => {
  const cat = dfx.catalog()
  const failedRow = { ...cat.rows[0], id: 'daily_bars.bad_col', status: 'failed' as const, last_checked_at: '2026-11-20T19:40:00+08:00', issues: ['阻断失败'] }
  const okRow = { ...cat.rows[0], id: 'daily_bars.ok_col', status: 'ok' as const, last_checked_at: '2026-11-20T19:40:00+08:00', issues: [] }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    if (String(u).startsWith('/api/app/data/catalog/')) {
      return new Response(JSON.stringify({ ...dfx.metric(), row: failedRow }), { status: 200 })
    }
    return new Response(JSON.stringify({
      ...cat,
      summary: {
        ...cat.summary, total: 5, covered: 3, pending: 2,
        passed: 1, failed: 1, known_issue: 1, unverified: 1, uncovered: 1, unknown: 0,
        latest_run: '2026-11-20T19:40:00+08:00',
      },
      rows: [failedRow, okRow],
    }), { status: 200 })
  }))
  render(<CatalogPage />)
  const title = (await screen.findByTestId('hero-title')).textContent!
  expect(title).toContain('通过 1')
  expect(title).toContain('已检查且失败 1')
  expect(title).toContain('已知缺陷 1')
  expect(title).toContain('待验/未覆盖 2')
  expect(title).not.toContain('全部已覆盖验证')
  expect(screen.getByRole('img', { name: '失败' })).toBeInTheDocument()
  expect(screen.getAllByText(/已检查且失败/).length).toBeGreaterThan(0)
  // 默认展示定义、单位未登记、来源类型、最后检查与状态；长来源下沉折叠区
  expect(await screen.findByText(/单位未登记/)).toBeInTheDocument()
  expect(screen.getByText('来源与血缘详情（直取 / 公式 / 上下游）')).toBeInTheDocument()
})

test('catalog N-1 payload without full 6-state buckets never shows ok even when pending is 0 (#852)', async () => {
  const cat = dfx.catalog()
  // 即使部分分桶之和恰好等于 total，缺少任一分桶字段时仍必须保守判 warn，绝不误绿
  const partialSummary = { total: 10, by_kind: cat.summary.by_kind, covered: 10, pending: 0, passed: 10, latest_run: '2026-11-20T19:40:00+08:00' }
  vi.stubGlobal('fetch', vi.fn(async (u: string) => {
    if (String(u).startsWith('/api/app/data/catalog/')) return new Response(JSON.stringify(dfx.metric()), { status: 200 })
    return new Response(JSON.stringify({ ...cat, summary: partialSummary }), { status: 200 })
  }))
  render(<CatalogPage />)
  expect(await screen.findByRole('img', { name: '警告' })).toBeInTheDocument()
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('旧接口未提供互斥状态分桶')
})
