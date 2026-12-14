import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ThemeProvider } from './ThemeProvider'
import { SEARCH_PLACEHOLDER, SearchPalette } from './SearchPalette'

afterEach(() => vi.unstubAllGlobals())

test('global search includes business objects, clarifies scope in placeholder, and preserves destination params', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ schema_version: 1, missing: {}, items: [
    { kind: '指标', key: 'daily.close', label: 'daily.close', hint: '收盘价', page: 'catalog', params: { id: 'daily.close' } },
  ] }), { status: 200 })))
  const pick = vi.fn()
  render(<ThemeProvider><SearchPalette open recent={[]} onClose={() => {}} onPick={pick} /></ThemeProvider>)
  await userEvent.type(screen.getByPlaceholderText(SEARCH_PLACEHOLDER), 'daily.close')
  await userEvent.click(await screen.findByText('daily.close'))
  expect(pick).toHaveBeenCalledWith('catalog', { id: 'daily.close' })
})

test('search palette ignores Enter during IME composition, clamps empty list navigation, and supports Home/End', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ schema_version: 1, missing: {}, items: [] }), { status: 200 })))
  const pick = vi.fn()
  render(<ThemeProvider><SearchPalette open recent={['today', 'orders', 'live']} onClose={() => {}} onPick={pick} /></ThemeProvider>)
  const input = screen.getByRole('combobox')
  expect(screen.getByRole('listbox', { name: '搜索结果' })).toBeInTheDocument()
  fireEvent.keyDown(input, { key: 'Enter', isComposing: true, keyCode: 229 })
  expect(pick).not.toHaveBeenCalled()
  fireEvent.keyDown(input, { key: 'End' })
  fireEvent.keyDown(input, { key: 'Enter', isComposing: false })
  expect(pick).toHaveBeenCalledWith('live', {})
  pick.mockClear()
  fireEvent.keyDown(input, { key: 'Home' })
  fireEvent.keyDown(input, { key: 'Enter', isComposing: false })
  expect(pick).toHaveBeenCalledWith('today', {})
})

test('search palette distinguishes loading, partial missing index, fetch failure, and complete no-match', async () => {
  const pending: { resolve?: (v: Response) => void } = {}
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>((r) => { pending.resolve = r })))
  const { unmount } = render(<ThemeProvider><SearchPalette open recent={[]} onClose={() => {}} onPick={() => {}} /></ThemeProvider>)
  const input = screen.getByRole('combobox')
  await userEvent.type(input, 'zzz_no_such_item')
  // 1) 加载中不得误报无匹配
  expect(screen.getByText('正在加载业务索引，请稍候…')).toBeInTheDocument()
  // 空列表按 ArrowDown/ArrowUp/Home/End 均不会产生非法索引
  for (const key of ['ArrowDown', 'ArrowUp', 'Home', 'End', 'Enter']) {
    fireEvent.keyDown(input, { key })
    expect(input.getAttribute('aria-activedescendant')).toBeNull()
  }

  // 2) 部分索引缺失时明确提示无法排除缺失范围
  expect(pending.resolve).toBeDefined()
  pending.resolve?.(new Response(JSON.stringify({
    schema_version: 1,
    missing: { orders: '委托库未挂载' },
    items: [],
  }), { status: 200 }))
  expect(await screen.findByText(/部分索引缺失：委托库未挂载/)).toBeInTheDocument()
  expect(screen.getByText(/无法排除缺失范围中的对象/)).toBeInTheDocument()
  unmount()

  // 3) 业务索引请求失败时提示仅可搜索页面
  vi.stubGlobal('fetch', vi.fn(async () => { throw new Error('network error') }))
  const failedView = render(<ThemeProvider><SearchPalette open recent={[]} onClose={() => {}} onPick={() => {}} /></ThemeProvider>)
  await userEvent.type(screen.getByRole('combobox'), 'zzz_no_such_item')
  expect(await screen.findByText(/业务索引不可访问/)).toBeInTheDocument()
  failedView.unmount()

  // 4) 索引完整且无匹配时明确提示没有匹配的页面或业务对象
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ schema_version: 1, missing: {}, items: [] }), { status: 200 })))
  render(<ThemeProvider><SearchPalette open recent={[]} onClose={() => {}} onPick={() => {}} /></ThemeProvider>)
  await userEvent.type(screen.getByRole('combobox'), 'zzz_no_such_item')
  expect(await screen.findByText('没有匹配的页面或业务对象')).toBeInTheDocument()
})
