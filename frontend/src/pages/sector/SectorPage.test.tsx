import { act, render, screen } from '@testing-library/react'
import { sectorResponse } from '../../../e2e/sectorFixture'
import { refreshPage } from '../../shell/refresh'
import { setSearch } from '../../shell/router'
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
    requests.push(body => resolve(new Response(JSON.stringify(body))))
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
