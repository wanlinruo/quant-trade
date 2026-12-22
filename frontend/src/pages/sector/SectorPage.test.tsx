import { act, render, screen } from '@testing-library/react'
import { sectorResponse } from '../../../e2e/sectorFixture'
import { refreshPage } from '../../shell/refresh'
import { setSearch } from '../../shell/router'
import * as review from './review'
import { SectorPage } from './SectorPage'

let requests: ((body: unknown) => void)[]
let signals: AbortSignal[]
const ok = sectorResponse()
const blocked = { schema_version: 1, scope: 'unavailable', reason: '材料已变更' }

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date(ok.review.checked_at))
  history.replaceState(null, '', '/app/sector')
  requests = []
  signals = []
  // 模拟即使取消也会迟到的响应。
  vi.stubGlobal('fetch', (_url: string, init: { signal: AbortSignal }) => new Promise(resolve => {
    signals.push(init.signal)
    const requested = new URL(_url, location.href).searchParams.get('day')
    const days = ['2026-12-18', '2026-12-17']
    const selected = requested === 'latest' ? days[0] : requested
    // 原有单日样本放入本次请求的历史列表响应，内层日期和版本原样交给页面。
    requests.push(body => {
      const payload = body && typeof body === 'object' && 'schema_version' in body && body.schema_version === 1
        ? { schema_version: 2, requested, selected_day: selected, days, result: body }
        : body
      resolve(new Response(JSON.stringify(payload)))
    })
  }))
})

afterEach(() => { vi.unstubAllGlobals(); vi.useRealTimers() })
const advance = async (ms = 0) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
const answer = async (n: number, body: unknown) => { await act(async () => { requests[n](body) }) }
const title = () => screen.getByTestId('hero-title').textContent
const reason = () => screen.getByTestId('hero-subtitle').textContent

test('A → B → A 只接收最后一轮，切日立即清空原榜', async () => {
  render(<SectorPage />)
  await advance()
  act(() => setSearch({ day: '2026-12-17' }))
  await advance()
  act(() => setSearch({ day: '2026-12-18' }))
  await advance()
  await answer(2, ok)
  await answer(1, sectorResponse('2026-12-17'))
  await answer(0, blocked)
  expect(title()).toBe(ok.review.headline)
  act(() => setSearch({ day: '2026-12-17' }))
  expect(screen.queryByText(ok.review.headline)).toBeNull()
})

test('旧成功不能覆盖新拒绝，失败后不显示上轮结果', async () => {
  render(<SectorPage />)
  await advance()
  act(() => refreshPage())
  await advance()
  await answer(1, blocked)
  await answer(0, ok)
  expect(reason()).toBe(blocked.reason)
  expect(screen.queryByText(ok.review.headline)).toBeNull()
})

test('过期清空，重取失败不复用，回放不发请求', async () => {
  render(<SectorPage />)
  await advance()
  await answer(0, ok)
  expect(title()).toBe(ok.review.headline)
  await advance(300_000)
  expect(reason()).toContain('已过期')
  act(() => refreshPage())
  await advance(20_001)
  expect(reason()).toContain('超时')
  act(() => setSearch({ at: '09:30' }))
  await advance()
  expect(reason()).toContain('盘中回放')
  expect(requests).toHaveLength(2)
})

test.each([{ ...ok, version: 'other' }, { ...ok, scope: 'final' }, sectorResponse('2026-12-17')])(
  '拒绝版本、范围或日期错配 %#', async body => {
    render(<SectorPage />)
    await advance()
    await answer(0, body)
    expect(reason()).toContain('不一致')
  },
)

test('系统休眠后先到的响应也必须按真实时钟判过期', async () => {
  render(<SectorPage />)
  await advance()
  vi.setSystemTime(Date.now() + 21_000)
  await answer(0, ok)
  expect(reason()).toContain('过期')
})

test.each([-301_000, 60_000])('拒绝异常服务器时间 %i', async delta => {
  render(<SectorPage />)
  await advance()
  await answer(0, { ...ok, review: { ...ok.review, checked_at: new Date(Date.now() + delta).toISOString() } })
  expect(reason()).toContain('过期')
})

test('页面隐藏取消排队及进行中的请求，恢复时重新核验', async () => {
  const hidden = vi.spyOn(document, 'hidden', 'get')
  const change = (value: boolean) => act(() => {
    hidden.mockReturnValue(value)
    document.dispatchEvent(new Event('visibilitychange'))
  })
  try {
    render(<SectorPage />)
    change(true)
    await advance()
    expect(requests).toHaveLength(0)
    change(false)
    await advance()
    expect(signals[0].aborted).toBe(false)
    change(true)
    expect(signals[0].aborted).toBe(true)
    await answer(0, ok)
    expect(screen.queryByText(ok.review.headline)).toBeNull()
    change(false)
    await advance()
    await answer(1, ok)
    expect(title()).toBe(ok.review.headline)
  } finally {
    hidden.mockRestore()
  }
})

function currentPage() {
  const selected = '2026-12-21'
  const result = sectorResponse(selected)
  result.review.reviewed_at = null
  result.review.checked_at = '2026-12-21T20:15:00+08:00'
  vi.setSystemTime(new Date(result.review.checked_at))
  return { schema_version: 2, requested: 'latest', days: [selected, '2026-12-18', '2026-12-17'],
    selected_day: selected, result }
}

test('自动选中最新交易日，复核失败不回退到历史榜', async () => {
  const page = currentPage()
  render(<SectorPage />)
  await advance()
  await answer(0, page)
  expect(title()).toBe(page.result.review.headline)
  expect(reason()).toContain('2026-12-21')
  expect(reason()).not.toContain('审定')
  act(() => refreshPage())
  await advance()
  await answer(1, { ...page, result: blocked })
  expect(reason()).toBe(blocked.reason)
  expect(requests).toHaveLength(2)
  expect(screen.queryByText(page.result.review.headline)).toBeNull()
})

test.each(['order', 'duplicate', 'selected', 'requested', 'inner', 'scope'])(
  '动态交易日拒绝不一致响应 %s', async fault => {
    const page = currentPage()
    render(<SectorPage />)
    await advance()
    if (fault === 'order') page.days.reverse()
    if (fault === 'duplicate') page.days.push('2026-12-17')
    if (fault === 'selected') page.selected_day = '2026-12-18'
    if (fault === 'requested') page.requested = '2026-12-18'
    if (fault === 'inner') page.result.review.day = '2026-12-18'
    if (fault === 'scope') Object.assign(page.result, { scope: 'final' })
    await answer(0, page)
    expect(reason()).toContain('不一致')
    expect(requests).toHaveLength(1)
  },
)


test('最新日请求不接受旧版裸榜单', async () => {
  vi.stubGlobal('fetch', async () => new Response(JSON.stringify(ok)))
  render(<SectorPage />)
  await advance()
  expect(reason()).toContain('不一致')
  expect(screen.queryByText(ok.review.headline)).toBeNull()
})

test('新增交易日不能沿用旧审定时间', async () => {
  const page = currentPage()
  page.result.review.reviewed_at = ok.review.reviewed_at
  render(<SectorPage />)
  await advance()
  await answer(0, page)
  expect(reason()).toContain('不一致')
})

test('数字形式的对账时间不能绕过时间检查', async () => {
  const page = currentPage()
  Object.assign(page.result.review, { reconciled_at: Date.parse(page.result.review.reconciled_at) })
  render(<SectorPage />)
  await advance()
  await answer(0, page)
  expect(reason()).toContain('不一致')
})

test('非预览的 422 不开放旧日兼容入口', async () => {
  const calls: string[] = []
  vi.stubGlobal('fetch', async (path: string) => {
    calls.push(path)
    return path === '/healthz' ? new Response('{}') : new Response('{}', { status: 422 })
  })
  render(<SectorPage />)
  await advance()
  expect(reason()).toContain('无法读取')
  expect(calls).toEqual(['/api/app/sector?view=review&day=latest', '/healthz'])
  expect(screen.queryByText(ok.review.headline)).toBeNull()
})

test('外壳刷新不重复核对同一名单，同日同版本换证仍复核并立即移除失效榜', async () => {
  const check = vi.spyOn(review, 'completeLists')
  const { rerender } = render(<SectorPage />)
  await advance()
  await answer(0, ok)
  expect(title()).toBe(ok.review.headline)
  rerender(<SectorPage />)
  expect(title()).toBe(ok.review.headline)
  expect(check).toHaveBeenCalledTimes(1)
  act(() => refreshPage())
  expect(screen.queryByText(ok.review.headline)).toBeNull()
  await advance()
  await answer(1, { ...ok, review: { ...ok.review, stocks: [] } })
  expect(check).toHaveBeenCalledTimes(2)
  check.mockRestore()
  expect(reason()).toContain('名单缺失')
  expect(screen.queryByText(ok.review.headline)).toBeNull()
})

function published() {
  const day = '2026-12-24'
  const version = 'a'.repeat(64)
  const data = sectorResponse(day)
  const result = { ...data, scope: 'official', version, snapshot_sha256: 'b'.repeat(64),
    published_at: day + 'T20:00:00+08:00', review: { ...data.review, version, reviewed_at: null } }
  return { schema_version: 2, requested: 'latest', selected_day: day, days: [day, '2026-12-23'], result }
}

test('正式榜显示定版时刻，撤证立即移除', async () => {
  vi.setSystemTime(new Date('2026-12-24T20:30:00+08:00'))
  render(<SectorPage />)
  await advance()
  await answer(0, published())
  expect(screen.getByTestId('hero-status')).toHaveAttribute('aria-label', '盘后正式榜')
  expect(reason()).toContain('定版 2026-12-24')
  expect(screen.queryByText(/未定版/)).toBeNull()
  act(() => refreshPage())
  await advance()
  await answer(1, blocked)
  expect(reason()).toBe(blocked.reason)
  expect(screen.queryByText(ok.review.headline)).toBeNull()
})

test.each([{ snapshot_sha256: '' }, { published_at: '2026-12-24T19:44:59+08:00' },
  { published_at: '2026-12-24T21:00:00+08:00' }, { published_at: null }, { version: 'test' }])(
  '拒绝正式证据缺失或时序冲突 %#', async fields => {
    vi.setSystemTime(new Date('2026-12-24T20:30:00+08:00'))
    render(<SectorPage />)
    await advance()
    const page = published()
    await answer(0, { ...page, result: { ...page.result, ...fields } })
    expect(reason()).toContain('不一致')
    expect(screen.queryByText(ok.review.headline)).toBeNull()
  },
)

function reviewed() {
  const day = '2026-12-22'
  const version = 'e'.repeat(64)
  const data = sectorResponse(day)
  const result = { ...data, schema_version: 2, basis: 'suspension_review', excluded_symbol: '603360.SH',
    version, review: { ...data.review, version, reviewed_at: '2026-12-23T00:09:32+08:00' } }
  return { schema_version: 2, requested: 'latest', selected_day: day, days: [day, '2026-12-21'], result }
}

test('独立复核仅显示未定版，标出缺证和排除的停牌股', async () => {
  vi.setSystemTime(new Date('2026-12-23T00:15:00+08:00'))
  render(<SectorPage />)
  await advance()
  await answer(0, reviewed())
  expect(screen.getByTestId('hero-status')).toHaveAttribute('aria-label', '盘后研究 · 未定版')
  expect(reason()).toContain('缺少原轮收盘凭证，已独立复核并排除全天停牌的 603360.SH')
  expect(reason()).not.toContain('按当日同步凭据复核')
})

test.each(['basis', 'symbol', 'early', 'future', 'leak', 'version', 'scope'])(
  '拒绝独立复核材料冲突 %s', async fault => {
    vi.setSystemTime(new Date('2026-12-23T00:15:00+08:00'))
    render(<SectorPage />)
    await advance()
    const page = reviewed()
    const result = page.result
    if (fault === 'basis') result.basis = ''
    if (fault === 'symbol') result.excluded_symbol = '600001.SH'
    if (fault === 'early') result.review.reviewed_at = '2026-12-22T18:00:00+08:00'
    if (fault === 'future') result.review.reviewed_at = '2026-12-23T00:16:00+08:00'
    if (fault === 'leak') result.review.stocks[0].symbol = result.excluded_symbol
    if (fault === 'version') result.schema_version = 1
    await answer(0, fault === 'scope' ? { ...page, result: { ...result, scope: 'official' } } : page)
    expect(reason()).toContain('不一致')
    expect(screen.queryByText(ok.review.headline)).toBeNull()
  },
)
