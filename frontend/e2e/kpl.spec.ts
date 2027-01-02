import { expect, test } from '@playwright/test'
import { kplResponse } from './kplFixture'
import { mockApi } from './mocks'

test.beforeEach(async ({ page }) => { await mockApi(page) })
const selectURL = '/app/ailu?view=kpl-selection&session=2026-11-17&cutoff=15:00:00&book=expanded'
const api = '**/api/app/ailu/workbench*'

test('旧入口保留，跨页与切账只保留本池股票，回拨清除结果', async ({ page }) => {
  const writes: string[] = []
  page.on('request', r => { if (!['GET', 'HEAD'].includes(r.method())) writes.push(r.url()) })
  await page.goto('/app/ailu?day=2026-11-17')
  await page.getByRole('button', { name: /KPL 策略工作台/ }).click()
  await expect(page.getByLabel('全局回看日期')).toBeDisabled()
  await expect(page.getByTestId('hero-title')).toHaveText('入选 1 只 · 候补 0 只')
  await expect(page.getByLabel('交易日', { exact: true })).toHaveValue('2026-11-17')
  await page.getByRole('button', { name: '选股中心', exact: true }).click()
  const detail = page.locator('[data-region=kpl-detail]')
  await detail.getByRole('button', { name: /回查早盘竞价/ }).click()
  await expect(detail).toContainText('990002.SH')
  await page.getByRole('button', { name: '990002.SH', exact: true }).click()
  await expect(detail).toContainText('2.00%')
  await page.getByRole('button', { name: '策略总览' }).click()
  await page.getByRole('button', { name: /990002.SH · 查看依据/ }).click()
  await expect(detail).toContainText('990002.SH')
  await page.getByLabel('影子账本').selectOption('zt_only')
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  await expect(page).not.toHaveURL(/stock=/)
  await expect(page.locator('.kpl-desk')).not.toContainText('990002.SH')
  await page.getByRole('button', { name: '990001.SH', exact: true }).click()
  await page.getByLabel('影子账本').selectOption('expanded')
  await expect(detail).toContainText('竞价数据缺失')
  await page.getByLabel('观察时点').selectOption('09:25:00')
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  await expect(page).not.toHaveURL(/stock=/)
  await expect(page.locator('.kpl-desk')).not.toContainText('示例主题')
  await page.getByLabel('观察时点').selectOption('14:30:00')
  await expect(page.locator('.kpl-desk')).toContainText('尚未到达尾盘终筛时点')
  await page.getByRole('button', { name: '返回 AI 涨停' }).click()
  await expect(page.locator('[data-region=ailu-v3]')).toBeVisible()
  await expect(page.getByLabel('全局回看日期')).toBeEnabled()
  expect(writes).toEqual([])
})

test('只查工作台，拒绝错账与无效时间，旧请求迟到不回填', async ({ page }) => {
  const paths: string[] = []
  page.on('request', r => {
    const path = new URL(r.url()).pathname
    if (path.includes('/api/app/ailu/')) paths.push(path)
  })
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await page.route(api, async route => {
    const q = new URL(route.request().url()).searchParams
    const data = kplResponse(q)
    if (q.get('cutoff') === '15:00:00') await pending
    if (q.get('cutoff') === '14:45:00') data.book = 'zt_only'
    if (q.get('cutoff') === '14:57:00') data.cutoff = '2026-11-17T15:00:00+08:00'
    await route.fulfill({ json: data })
  })
  const first = page.waitForRequest(api)
  await page.goto(selectURL)
  await first
  await page.evaluate(() => {
    history.pushState(null, '', location.href.replace('15:00:00', '09:25:15'))
    dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  release()
  await expect(page.getByLabel('观察时点')).toHaveValue('09:25:15')
  await expect(page.locator('.kpl-desk')).not.toContainText('示例主题')
  await page.getByLabel('观察时点').selectOption('14:45:00')
  await expect(page.getByRole('alert')).toContainText('不符')
  await page.goto(selectURL.replace('15:00:00', '14:57:00'))
  await expect(page.getByRole('alert')).toContainText('不符')
  await page.goto(selectURL + '&day=2026-11-16')
  await expect(page.getByText('工作台查询参数冲突')).toBeVisible()
  expect(new Set(paths)).toEqual(new Set(['/api/app/ailu/workbench']))
})

for (const [width, mode] of [[390, 'dark'], [1440, 'light']] as const) {
  test(`漏斗明细、空记录和日期回退 ${width}`, async ({ page }) => {
    await page.addInitScript(m => localStorage.setItem('qs-theme', m), mode)
    await page.setViewportSize({ width, height: 900 })
    await page.goto(selectURL.replace('15:00:00', '09:35:00'))
    await page.getByRole('button', { name: /最终入选/ }).click()
    await page.getByRole('dialog').getByRole('button', { name: '990002.SH' }).click()
    await expect(page.locator('[data-region=kpl-detail]')).toContainText('990002.SH')
    await page.getByLabel('交易日', { exact: true }).fill('2026-11-16')
    await expect(page.getByTestId('hero-title')).toHaveText('尾盘终筛 · 缺证')
    await expect(page).not.toHaveURL(/stock=|cutoff=/)
    await expect(page.locator('[data-region=kpl-list]')).not.toContainText('990002.SH')
    await page.goBack()
    await expect(page.locator('[data-region=kpl-detail]')).toContainText('990002.SH')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
}

test('显式上海秒级截止严格排除同秒，返回默认归档清除旧时点', async ({ page }) => {
  await page.goto(selectURL.replace('15:00:00', '09:25:17') + '&stock=990002.SH')
  await expect(page.getByTestId('hero-title')).toHaveText('入选 1 只 · 候补 0 只')
  await page.getByLabel('观察时点').selectOption('09:25:00')
  await expect(page).not.toHaveURL(/stock=/)
  await page.goto(selectURL.replace('15:00:00', '09:25:16'))
  await expect(page.getByLabel('观察时点')).toHaveValue('09:25:16')
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  await expect(page).not.toHaveURL(/stock=/)
  await page.getByRole('menuitem', { name: /KPL 策略工作台/ }).click()
  await expect(page.getByTestId('hero-title')).toHaveText('入选 1 只 · 候补 0 只')
  await expect(page).not.toHaveURL(/session=|cutoff=|stock=/)
})

test('拒绝歧义参数，截止尚未到达时可以直接改正', async ({ page }) => {
  const requests: string[] = []
  page.on('request', r => { if (r.url().includes('/api/app/ailu/')) requests.push(r.url()) })
  for (const query of [
    'view=radar&view=kpl-selection', 'view=kpl-overview&cutof=09:25:14',
    'view=kpl-selecton&session=2026-11-17&cutoff=09:25:15', 'cutoff=09:25:15', 'session=2026-11-17',
    'view=kpl-other', 'stock=990001.SH', 'view=kpl-overview&session=2026-11-17&session=2026-11-16',
  ]) {
    await page.goto('/app/ailu?' + query)
    await expect(page.getByText('工作台查询参数冲突')).toBeVisible()
  }
  expect(requests).toHaveLength(0)
  await page.route(api, route => {
    const q = new URL(route.request().url()).searchParams
    return q.get('cutoff') === '15:00:00'
      ? route.fulfill({ status: 422, json: { error: { code: 'http_422', message: '尚未到达' } } })
      : route.fulfill({ json: kplResponse(q) })
  })
  await page.goto(selectURL + '&stock=990002.SH')
  await expect(page.getByRole('alert')).toContainText('尚未到达')
  await page.getByLabel('上海截止时间').fill('09:25:15')
  await page.getByRole('button', { name: '重新查询' }).click()
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  await expect(page).not.toHaveURL(/stock=/)
})

const entryURL = selectURL.replace('kpl-selection', 'kpl-entry')

for (const width of [390, 1440]) {
  test(`入场研究只读联查，五组规则和执行缺证分开 ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const calls: string[] = []
    page.on('request', r => {
      const path = new URL(r.url()).pathname
      if (path.includes('/api/app/ailu/') || r.method() !== 'GET') calls.push(r.method() + ' ' + path)
    })
    await page.goto(selectURL + '&stock=990002.SH')
    await page.getByRole('button', { name: '入场研究' }).click()
    const detail = page.locator('[data-region=kpl-entry-detail]')
    await expect(detail).toContainText('990002.SH')
    await expect(detail).toContainText('盘中留存 · 09:25:16')
    await expect(page.getByLabel('全局回看日期')).toBeDisabled()
    await expect(page.locator('[data-region=kpl-entry-curve] [data-missing]')).toContainText('缺少逐时持仓')
    await expect(page.locator('[data-region=kpl-entry-groups] tbody tr')).toHaveCount(5)
    await page.getByRole('button', { name: 'E 组交割单' }).click()
    await expect(page.getByRole('dialog')).toContainText('交割单缺证')
    await page.keyboard.press('Escape')
    await expect(detail).toContainText('E 组 · 动态分批')
    await page.getByRole('button', { name: '入场规则', exact: true }).click()
    await expect(page.getByRole('dialog')).toContainText('逐批确认')
    await page.keyboard.press('Escape')
    await detail.getByRole('button', { name: /核对筛选依据/ }).click()
    await expect(page.locator('[data-region=kpl-detail]')).toContainText('990002.SH')
    await page.getByRole('button', { name: '策略总览' }).click()
    await page.getByRole('button', { name: '入场研究' }).click()
    await expect(detail).toContainText('E 组 · 动态分批')
    await expect(page.getByLabel('观察时点')).toHaveValue('09:35:00')
    await expect(page).toHaveURL(/stock=990002.SH/)
    await page.goto(entryURL.replace('15:00:00', '09:25:16') + '&stock=990002.SH')
    await expect(page.getByLabel('观察时点')).toHaveValue('09:25:16')
    await expect(page.locator('[data-region=kpl-entry-list]')).toContainText('筛选缺证')
    await expect(page.locator('.kpl-desk')).not.toContainText('990002.SH')
    await expect(page).not.toHaveURL(/stock=/)
    await page.goBack()
    await expect(detail).toContainText('990002.SH')
    await page.getByLabel('交易日', { exact: true }).fill('2026-11-16')
    await expect(page.locator('[data-region=kpl-entry-list]')).toContainText('缺少名单')
    await expect(page).not.toHaveURL(/stock=|cutoff=/)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    expect(new Set(calls)).toEqual(new Set(['GET /api/app/ailu/workbench']))
  })
}

test('入场同股换池按当前筛选重新核对，候补可转入选，剔除不再选中', async ({ page }) => {
  await page.route(api, route => {
    const q = new URL(route.request().url()).searchParams
    const data = kplResponse(new URLSearchParams({ book: 'expanded', cutoff: '23:59:59' }))
    const first = data.candidates?.[0]
    const second = data.candidates?.[1]
    if (!first || !second) throw new Error('缺少双池夹具')
    data.stage = 'radar'
    data.recorded_at = data.session + 'T20:10:02+08:00'
    data.message = '仅为盘后重算'
    if (q.get('book') === 'zt_only') {
      data.book = 'zt_only'
      data.candidates = [{ ...first, symbol: second.symbol, theme_name: '原池主题' }, { ...second, symbol: first.symbol }]
    } else {
      data.candidates = [first, { ...first, symbol: second.symbol, status: 'wait', stage_reached: 4, reason: '名额已满，候补' }]
      data.funnel = [2, 2, 2, 2, 1]
    }
    return route.fulfill({ json: data })
  })
  await page.goto(entryURL.replace('15:00:00', '23:59:59'))
  const detail = page.locator('[data-region=kpl-entry-detail]')
  const book = page.getByLabel('影子账本')
  await page.getByRole('button', { name: '990001.SH' }).click()
  await expect(page).toHaveURL(/view=kpl-entry.*stock=990001.SH/)
  await expect(detail).toContainText('名额已满，候补')
  await book.selectOption('zt_only')
  await expect(detail).toContainText('原池主题')
  await expect(detail).toContainText('盘后雷达重算 · 20:10:02')
  await expect(page.getByLabel('观察时点')).toHaveValue('23:59:59')
  await expect(page.getByTestId('hero-subtitle')).toContainText('当前截止 23:59:59 · 不含同秒')
  await expect(detail).toContainText('盘后雷达重算 · 20:10:02')
  await expect(detail).not.toContainText('候补')
  await book.selectOption('expanded')
  await page.getByRole('button', { name: '990002.SH' }).click()
  await book.selectOption('zt_only')
  await expect(page).not.toHaveURL(/stock=/)
  await expect(detail).toContainText('选择证券代码')
  await expect(detail).not.toContainText('990002.SH')
})

test('入场拒绝重复和未知参数，迟到请求不能覆盖零入选', async ({ page }) => {
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await page.route(api, async route => {
    const q = new URL(route.request().url()).searchParams
    const data = kplResponse(q)
    if (q.get('cutoff') === '15:00:00') await pending
    else {
      const rejected = data.candidates?.[1]
      if (!rejected || !data.pool) throw new Error('缺少筛空夹具')
      data.candidates = data.pool.map(symbol => ({ ...rejected, symbol }))
      data.funnel = [2, 0, 0, 0, 0]
    }
    await route.fulfill({ json: data })
  })
  for (const suffix of ['&view=kpl-entry', '&stock=A&stock=B', '&group=E']) {
    await page.goto(entryURL + suffix)
    await expect(page.getByText('工作台查询参数冲突')).toBeVisible()
  }
  const started = page.waitForRequest(api)
  await page.goto(entryURL + '&stock=990002.SH')
  await started
  await page.evaluate(() => {
    history.pushState(null, '', location.href.replace('15:00:00', '09:35:00'))
    dispatchEvent(new PopStateEvent('popstate'))
  })
  const list = page.locator('[data-region=kpl-entry-list]')
  await expect(list).toContainText('不能据此判断是否空仓')
  release()
  await expect(page).not.toHaveURL(/stock=/)
  await expect(page.locator('.kpl-desk')).toContainText('0 只')
  await expect(page.locator('.kpl-desk')).not.toContainText('990002.SH')
  await expect(page.getByLabel('观察时点')).toHaveValue('09:35:00')
})

test('盘后独立尾盘名单支持分池检索，回拨不保留结果', async ({ page }, info) => {
  await page.addInitScript(() => localStorage.setItem('qs-theme', 'dark'))
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.route(api, async route => {
    const data = kplResponse(new URL(route.request().url()).searchParams)
    if (data.cutoff.slice(11, 19) === '23:59:59') data.tail = {
      generated_at: data.session + 'T18:30:13+08:00', fade: ['N', 'N', '?', 'N', 'N'],
      state: '部分缺证', selected: ['990003.SH'], freeze_gaps: 1, rows: [
        { symbol: '990003.SH', tags: [false, true, true], status: '入选', gap: null, sector: '示例一', main: '示例二' },
        { symbol: '990004.SH', tags: [true, false, false], status: '微观缺证', gap: '14:42', sector: '示例三', main: null },
      ],
    }
    await route.fulfill({ json: data })
  })
  await page.goto(selectURL.replace('15:00:00', '23:59:59'))
  await expect(page.getByRole('button', { name: /^(早盘竞价|尾盘终筛)$/ })).toHaveCount(0)
  const panel = page.locator('[data-region=kpl-tail]')
  await expect(panel).toContainText('已确认入选 1 只')
  await expect(panel).toContainText('09:40 不确定')
  await expect(panel).toContainText('990003.SH')
  await expect(panel).not.toContainText('990004.SH')
  await panel.getByRole('button', { name: '涨停核心 1' }).click()
  await expect(panel).toContainText('微观缺证 · 14:42')
  await panel.getByRole('button', { name: '全部 2' }).click()
  await expect(panel.locator('tbody tr')).toHaveCount(2)
  await page.screenshot({ path: info.outputPath('尾盘-1280-dark.png'), fullPage: true, animations: 'disabled' })
  await page.getByLabel('搜索尾盘代码或题材').fill('示例二')
  await expect(panel).toContainText('990003.SH')
  await expect(panel).not.toContainText('990004.SH')
  await expect(page.locator('.kp-steps > div')).toHaveCount(5)
  await expect(page.locator('.kp-steps')).toContainText('三池 1 / 1 / 1 · 重合 1')
  await page.getByRole('button', { name: '入场研究', exact: true }).click()
  await page.getByRole('button', { name: '尾盘 · 1 只' }).click()
  const list = page.locator('[data-region=kpl-entry-list]')
  await expect(list).toContainText('990003.SH')
  await expect(list).not.toContainText('990004.SH')
  await expect(page.locator('[data-region=kpl-entry-detail]')).toContainText('990003.SH')
  await page.getByRole('button', { name: /回查选股中心/ }).click()
  await page.getByRole('button', { name: /回查早盘竞价/ }).click()
  const detail = page.locator('[data-region=kpl-detail]')
  await expect(detail).toContainText('回查标的不在当前早盘池')
  await expect(page).not.toHaveURL(/stock=/)
  await expect(detail).not.toContainText('990002.SH')
  await expect(page.locator('[data-region=kpl-list] tr[data-current=true]')).toHaveCount(0)
  await page.getByRole('button', { name: '990002.SH', exact: true }).click()
  await expect(detail).toContainText('990002.SH')
  await page.getByLabel('观察时点').selectOption('14:57:00')
  await expect(page.getByRole('button', { name: /^(早盘竞价|尾盘终筛)$/ })).toHaveCount(0)
  await expect(page.locator('.kpl-desk')).toContainText('没有可核验的盘后重建结果')
  await expect(page.locator('.kpl-desk')).not.toContainText('990003.SH')
})

test('从尾盘离开后联查竞价标的，显示对应的竞价依据', async ({ page }) => {
  await page.goto(selectURL + '&stock=990002.SH')
  const clock = page.getByLabel('观察时点')
  const detail = page.locator('[data-region=kpl-detail]')
  await expect(clock).toHaveValue('15:00:00')
  await page.getByRole('button', { name: '入场研究' }).click()
  await page.getByRole('button', { name: /核对筛选依据/ }).click()
  await expect(detail).toContainText('990002.SH')
  await clock.selectOption('15:00:00')
  await expect(page).not.toHaveURL(/stock=/)
  await page.getByRole('button', { name: '策略总览' }).click()
  await page.getByRole('button', { name: /入选 · 990002.SH/ }).click()
  await expect(clock).toHaveValue('09:35:00')
  await expect(page).toHaveURL(/stock=990002.SH/)
  await expect(detail).toContainText('990002.SH')
})

test('原影子日结区分池外持股与空仓，联查限当日，回拨后隐藏金额', async ({ page }) => {
  await page.route(api, route => {
    const q = new URL(route.request().url()).searchParams
    const data = kplResponse(q)
    if (q.get('cutoff') === '23:59:59') {
      const expanded = data.book === 'expanded'
      const row = { buy_date: '2026-11-16', qty: 100, avg_cost: 11, last_price: 12, market_value: 1200 }
      data.stage = 'radar'
      data.recorded_at = data.session + 'T20:10:02+08:00'
      data.shadow_balance = {
        cash: expanded ? 998600 : 1000000, market_value: expanded ? 2400 : 0,
        total_equity: expanded ? 1001000 : 1000000, cum_return: expanded ? 0.001 : 0,
        settled_days: 2, closed_trades: 0,
        positions: expanded ? [{ ...row, symbol: '990003.SH' }, { ...row, symbol: '990002.SH' }] : [],
      }
    }
    return route.fulfill({ json: data })
  })
  const url = '/app/ailu?view=kpl-overview&session=2026-11-17&cutoff=23:59:59&book=expanded'
  await page.goto(url)
  const panel = page.locator('.kp-balance')
  await expect(panel).toContainText('总权益 ¥1,001,000.00')
  await panel.locator('summary').click()
  await expect(panel).toContainText('当日池外')
  await expect(panel).toContainText('无法证明两份归档来自同一次执行或发生了实际成交')
  await expect(panel).toContainText('0.1000%')
  await expect(panel.getByRole('button')).toHaveCount(1)
  await panel.getByRole('button', { name: /查 2026-11-17 筛选/ }).click()
  await expect(page).toHaveURL(/view=kpl-selection.*stock=990002.SH/)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(url)
  await panel.locator('summary').click()
  await expect(panel.getByText('当日池外')).toBeVisible()
  expect(await panel.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
  await page.getByLabel('影子账本').selectOption('zt_only')
  await expect(panel).not.toContainText('990003.SH')
  await panel.locator('summary').click()
  await expect(panel.getByText('日结空仓')).toBeVisible()
  await page.getByLabel('观察时点').selectOption('15:00:00')
  await expect(panel).toContainText('缺证')
  await expect(panel).not.toContainText('¥')
})

test('研究菜单切换工作台与 AI 涨停，缺证页和规则不复用选股结果', async ({ page }) => {
  await page.goto('/app/ailu')
  const menu = page.getByRole('menuitem', { name: /KPL 策略工作台/ })
  await menu.click()
  await expect(page).toHaveURL(/ailu\?view=kpl-overview$/)
  await expect(menu).toHaveClass(/ant-menu-item-selected/)
  const desk = page.locator('.kpl-desk')
  for (const name of ['判定依据', '进出规则', '额度明细']) {
    await desk.getByRole('button', { name, exact: true }).click()
    await expect(page.getByRole('dialog')).toContainText(name)
    await page.keyboard.press('Escape')
    await expect(page.getByRole('dialog')).toBeHidden()
  }
  for (const name of ['退出研究', '策略验收']) {
    await desk.getByRole('button', { name, exact: true }).click()
    await expect(desk.getByRole('heading', { name })).toBeVisible()
    await expect(desk).toContainText('#971')
    await expect(desk).not.toContainText('990002.SH')
  }
  await page.getByRole('menuitem', { name: /AI 涨停/ }).click()
  await expect(page).toHaveURL(/\/app\/ailu$/)
  await expect(page.locator('[data-region=ailu-v3]')).toBeVisible()
})

for (const width of [1280, 390]) for (const mode of ['light', 'dark']) {
  test(`工作台九时点、板块搜索与选股布局 ${width} ${mode}`, async ({ page }, info) => {
    await page.addInitScript(m => localStorage.setItem('qs-theme', m), mode)
    await page.setViewportSize({ width, height: 898 })
    await page.route(api, route => {
      const data = kplResponse(new URL(route.request().url()).searchParams)
      const theme = data.themes?.[0]
      // 09:35 使用长榜测试两端截取与搜索，10:00 按接口实际最多五项验收布局。
      const length = data.cutoff.includes('T09:35:00') ? 20 : 4
      if (theme) data.themes = [theme, ...Array.from({ length }, (_, i) => ({
        ...theme, code: 'TEST' + i, name: '测试板块' + i, score: i + 4, leader_text: '',
      }))]
      return route.fulfill({ json: data })
    })
    await page.goto('/app/ailu?view=kpl-overview')
    const desk = page.locator('.kpl-desk')
    const clock = page.getByLabel('观察时点')
    await expect(clock.locator('option:enabled')).toHaveCount(12)
    await expect(clock.locator('option:enabled')).toHaveText(['09:25', '09:32', '09:35', '09:40', '09:45', '10:00',
      '14:30', '14:45', '14:55', '14:57', '15:00 收盘复核', '15:00 收盘复核 · 日终归档'])
    await clock.selectOption('09:35:00')
    await expect(page.getByLabel('观察时点')).toHaveValue('09:35:00')
    await expect(desk.locator('.kp-times span')).toHaveCount(9)
    await expect(desk.locator('.kp-scale').first()).toContainText('100%')
    await expect(desk).toContainText('盘中板块涨幅占比缺证')
    const tabs = desk.locator('nav button')
    await expect(tabs).toHaveCount(5)
    expect(await tabs.evaluateAll(nodes => new Set(nodes.map(node => node.getBoundingClientRect().top)).size)).toBe(1)
    const tiles = desk.locator('.kp-heat button')
    await expect(tiles).toHaveCount(20)
    const colors = await tiles.evaluateAll(nodes => nodes.map(node => getComputedStyle(node).backgroundColor))
    expect(colors[0]).not.toBe(colors.at(-1))
    await desk.getByRole('button', { name: '全部', exact: true }).click()
    await expect(tiles).toHaveCount(21)
    const search = page.getByLabel('搜索板块')
    await search.fill('不存在')
    await expect(desk).toContainText('无匹配板块')
    await expect(desk).not.toContainText('先锋：')
    await search.fill('示例')
    await desk.getByRole('button', { name: /示例主题/ }).click()
    await expect(desk.locator('[data-region=kpl-leaders]')).toContainText('先锋：990002.SH')
    await desk.getByRole('button', { name: '强弱两端' }).click()
    await clock.selectOption('10:00:00')
    await expect(tiles).toHaveCount(5)
    await expect(desk).toContainText('榜内竞价评分')
    await expect(tiles.first()).toContainText('7 分')
    await expect(tiles.last()).toContainText('3 分')
    const channels = await tiles.evaluateAll(nodes => nodes.map(node => {
      // Chromium 对普通颜色返回 rgb(...)，对混色返回 color(srgb ...)。
      const [red, green] = (getComputedStyle(node).backgroundColor.match(/[0-9.]+/g) ?? []).map(Number)
      return red - green
    }))
    expect(channels[0]).toBeGreaterThan(0)
    expect(channels[4]).toBeLessThan(0)
    for (const tab of ['策略总览', '选股中心']) {
      if (tab === '选股中心') {
        await desk.getByRole('button', { name: tab, exact: true }).click()
        await expect(desk.locator('.kp-steps button')).toHaveCount(5)
        await desk.getByRole('button', { name: '990002.SH', exact: true }).click()
        await expect(desk).toContainText('逐时轨迹缺证')
      }
      expect(await desk.evaluate(el => el.scrollWidth <= el.clientWidth && document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      await page.evaluate(() => window.scrollTo(0, 0))
      await page.screenshot({ path: info.outputPath(tab + '.png'), fullPage: true, animations: 'disabled' })
    }
  })
}

test('上海时钟只允许选择已到达的观察时点', async ({ page }) => {
  await page.clock.setFixedTime('2026-11-17T09:35:00+08:00')
  await page.goto('/app/ailu?view=kpl-overview&session=2026-11-17&cutoff=09:35:00')
  const select = page.getByLabel('观察时点')
  await expect(select.locator('option:enabled')).toHaveText(['09:25', '09:32', '09:35'])
  await expect(select.locator('option[value="09:40:00"]')).toBeDisabled()
  await page.clock.setFixedTime('2026-11-17T09:40:00+08:00')
  await select.focus()
  await expect(select.locator('option:enabled')).toHaveText(['09:25', '09:32', '09:35', '09:40'])
})

for (const width of [1280, 390]) for (const mode of ['light', 'dark']) {
  test(`五组与退出法跨页联动，缺证不补值 ${width} ${mode}`, async ({ page }, info) => {
    await page.addInitScript(m => localStorage.setItem('qs-theme', m), mode)
    await page.setViewportSize({ width, height: 900 })
    await page.goto(entryURL + '&stock=990002.SH')
    const desk = page.locator('.kpl-desk')
    const region = (name: string) => desk.locator('[data-region=kpl-' + name + ']')
    const tab = (name: string) => desk.locator('nav').getByRole('button', { name }).click()
    const capture = async (name: string) => {
      await expect(page.getByLabel('观察时点')).toHaveValue('15:00:00')
      await expect(page.getByLabel('影子账本')).toHaveValue('expanded')
      await expect(page.getByLabel('交易日', { exact: true })).toHaveValue('2026-11-17')
      expect(await desk.evaluate(el => el.scrollWidth <= el.clientWidth && document.documentElement.scrollWidth <= innerWidth)).toBe(true)
      await page.evaluate(() => window.scrollTo(0, 0))
      await page.screenshot({ path: info.outputPath(name + '-' + width + '-' + mode + '.png'), fullPage: true, animations: 'disabled' })
    }
    await region('entry-curve').getByRole('button', { name: /E 动态分批/ }).click()
    await expect(region('entry-groups').locator('[data-current=true]')).toContainText('动态分批')
    await region('entry-curve').getByRole('button', { name: '回撤', exact: true }).click()
    await expect(region('entry-curve').locator('[data-missing]')).toContainText('回撤')
    await region('entry-curve').getByRole('button', { name: '仓位', exact: true }).click()
    await capture('入场')
    await tab('退出研究')
    await expect(region('path')).toContainText('990002.SH')
    await region('exit-plan').getByRole('button', { name: 'X3 三级联动' }).click()
    await expect(region('path')).toContainText('E–X3')
    await expect(region('exit-plan')).toContainText('卖后观察 · E–X3')
    await capture('退出')
    await tab('策略验收')
    const cells = region('matrix').locator('.kp-matrix button')
    await expect(cells).toHaveCount(25)
    await expect(cells.filter({ hasText: '缺证' })).toHaveCount(25)
    await expect(region('returns')).toContainText('E–X3 · 收益曲线')
    await expect(region('rank').locator('tbody tr')).toHaveCount(5)
    await capture('验收')
    await cells.filter({ hasText: 'C–X4' }).click()
    await expect(region('rank').locator('[data-current=true]')).toContainText('双窗各一次')
    await expect(region('returns')).toContainText('C–X4 · 收益曲线')
    await region('returns').getByRole('button', { name: '当日分时' }).click()
    await expect(region('returns').locator('[data-missing]')).toContainText('昨收权益')
    await tab('策略总览')
    await tab('退出研究')
    await expect(region('exit-plan').locator('[data-current=true]')).toContainText('X4 动态分批')
    await expect(region('path')).toContainText('C–X4')
    await page.getByLabel('影子账本').selectOption('zt_only')
    await expect(region('path')).toContainText('未选筛选标的')
    await expect(page).not.toHaveURL(/stock=/)
    await tab('入场研究')
    await expect(region('entry-detail')).toContainText('C 组')
    await expect(page.getByLabel('影子账本')).toHaveValue('zt_only')
  })
}

test('验收页换池后清除仍在池内但已剔除的筛选标的', async ({ page }) => {
  await page.route(api, route => {
    const q = new URL(route.request().url()).searchParams
    const data = kplResponse(new URLSearchParams({ book: 'expanded' }))
    if (q.get('book') === 'zt_only') {
      const rejected = data.candidates?.find(r => r.status === 'drop')
      if (!rejected) throw new Error('缺少剔除夹具')
      data.book = 'zt_only'
      data.pool = ['990002.SH']
      data.candidates = [{ ...rejected, symbol: '990002.SH' }]
      data.funnel = [1, 0, 0, 0, 0]
    }
    return route.fulfill({ json: data })
  })
  await page.goto(entryURL + '&stock=990002.SH')
  await page.locator('nav').getByRole('button', { name: '策略验收' }).click()
  await expect(page).toHaveURL(/view=kpl-acceptance.*stock=990002.SH/)
  await page.getByLabel('影子账本').selectOption('zt_only')
  await expect(page).not.toHaveURL(/stock=/)
  await expect(page.locator('[data-region=kpl-matrix] button[aria-pressed=true]')).toContainText('A–X0')
})

test('日终收盘复核与显式秒级独立，14:30 自动切换，未决单股不得计入入场', async ({ page }) => {
  await page.route(api, route => {
    const q = new URL(route.request().url()).searchParams
    if (!q.has('cutoff')) q.set('cutoff', '23:59:59')
    const data = kplResponse(q)
    if (q.get('cutoff') === '23:59:59') data.tail = {
      generated_at: data.session + 'T18:30:13+08:00', fade: ['N', 'N', '?', 'N', 'N'],
      state: '终筛未决', selected: null, freeze_gaps: 0, rows: [
        { symbol: '990003.SH', tags: [false, true, true], status: '入选', gap: null, sector: '示例一', main: '示例二' },
        { symbol: '990004.SH', tags: [true, false, false], status: '主线缺证', gap: null, sector: '示例三', main: null },
      ],
    }
    return route.fulfill({ json: data })
  })
  await page.goto('/app/ailu?view=kpl-selection&session=2026-11-17')
  const clock = page.getByLabel('观察时点')
  await expect(clock.locator('option:checked')).toHaveText('15:00 收盘复核 · 日终归档')
  await expect(page.locator('[data-region=kpl-detail]')).toContainText('单股通过 · 名单未决')
  await expect(page.locator('.kp-steps strong')).toHaveText(['2 只', '通过', '2 只', '1 只', '未确定'])
  await page.getByLabel('影子账本').selectOption('zt_only')
  await expect(clock).toHaveValue('daily')
  await page.locator('.kp-controls nav').getByText('入场研究').click()
  await expect(page).not.toHaveURL(/cutoff=/)
  await page.getByRole('button', { name: '尾盘 · 未确定' }).click()
  await expect(page.locator('[data-region=kpl-entry-list]')).toContainText('尾盘名单未确定')
  await expect(page.locator('.kpl-desk')).not.toContainText('990003.SH')
  await page.goto(selectURL.replace('15:00:00', '23:59:59'))
  await expect(clock).toHaveValue('23:59:59')
  await clock.selectOption('15:00:00')
  await expect(page.locator('.kpl-desk')).not.toContainText('990003.SH')
  await page.goto(selectURL.replace('15:00:00', '14:29:59'))
  await expect(page.locator('[data-region=kpl-detail]')).toContainText('990002.SH')
  await clock.selectOption('14:30:00')
  await expect(page.locator('[data-region=kpl-tail]')).toContainText('尚未到达尾盘终筛时点')
  await expect(page.locator('.kpl-desk')).not.toContainText('990002.SH')
})

test('研究规则、持仓筛选、批次和验收联查保留组合', async ({ page }) => {
  await page.goto(entryURL)
  const desk = page.locator('.kpl-desk')
  await expect(desk.locator('.kp-archive, footer input, .anticon-warning')).toHaveCount(0)
  await expect(desk.getByRole('columnheader', { name: '早盘方式' })).toHaveCount(0)
  await expect(desk.locator('.kp-position-track')).toHaveCount(5)
  await expect(desk.locator('.kp-metrics .kp-pair')).toHaveText(['14:30 冻结价缺证', '14:45 终筛价缺证'])
  await desk.locator('nav').getByText('策略验收').click()
  await page.getByLabel('统计区间').selectOption({ label: '近 20 日' })
  const curve = desk.locator('[data-region=kpl-returns]')
  await expect(curve).toContainText('近 20 日 · 区间收益缺证')
  await desk.locator('.kp-matrix button').filter({ hasText: 'D–X2' }).click()
  await desk.getByText('验收口径').click()
  await expect(page.getByRole('dialog')).toContainText('不计算收益或排名')
  await page.keyboard.press('Escape')
  await curve.getByText('退出研究 ↗').click()
  await expect(desk.locator('[data-region=kpl-path]')).toContainText('D–X2')
  for (const label of ['可卖', '锁定', '已退出', '全部']) {
    await desk.getByRole('button', { name: label, exact: true }).click()
    await expect(desk.locator('.kp-empty')).toContainText(label + ' · 持仓缺证')
  }
  for (const label of ['退出规则', '成交批次 ↗']) {
    await desk.getByText(label, { exact: true }).click()
    await expect(page.getByRole('dialog')).toContainText('#971')
    await page.keyboard.press('Escape')
    await expect(page.getByRole('dialog')).toBeHidden()
  }
  await desk.locator('nav').getByText('策略验收').click()
  await curve.getByText('入场研究 ↗').click()
  await expect(desk.locator('[data-region=kpl-entry-detail]')).toContainText('D 组')
})

test('情绪冰点拦截与静态、微观、主线淘汰分列', async ({ page }) => {
  await page.route(api, route => {
    const data = kplResponse(new URL(route.request().url()).searchParams)
    const drop = data.candidates?.[1]
    if (!drop) throw new Error('缺少剔除夹具')
    data.candidates = ['情绪冰点熔断', '竞价额不足1500万', '09:20→25 砸盘', '非Top5主线'].map((reason, i) =>
      ({ ...drop, reason, symbol: '99000' + i + '.SH', stage_reached: Math.max(1, i) }))
    data.pool = data.candidates.map(row => row.symbol)
    data.funnel = [4, 2, 1, 0, 0]
    return route.fulfill({ json: data })
  })
  await page.goto(selectURL.replace('15:00:00', '09:35:00'))
  await expect(page.locator('[data-region=kpl-list] td[data-result=drop]')).toHaveText(['情绪拦截', '静态淘汰', '微观淘汰', '主线淘汰'])
})

test('入场尾盘回查保留第二只入选，换账后重新选取', async ({ page }) => {
  await page.route(api, route => {
    const q = new URL(route.request().url()).searchParams
    if (!q.has('cutoff')) q.set('cutoff', '23:59:59')
    const data = kplResponse(q)
    const selected = ['990003.SH', '990004.SH']
    data.tail = { generated_at: data.session + 'T18:30:13+08:00', fade: ['N', 'N', 'N', 'N', 'N'],
      state: '完成', selected, freeze_gaps: 0, rows: selected.map(symbol => ({
        symbol, tags: [true, false, false], status: '入选', gap: null, sector: '示例一', main: '示例二',
      })) }
    return route.fulfill({ json: data })
  })
  for (const url of [entryURL.replace('15:00:00', '23:59:59'), '/app/ailu?view=kpl-entry']) {
    await page.goto(url)
    await page.getByRole('button', { name: '尾盘 · 2 只' }).click()
    await page.getByRole('button', { name: '990004.SH' }).click()
    await page.getByRole('button', { name: /回查选股中心/ }).click()
    const detail = page.locator('[data-region=kpl-detail]')
    await expect(detail).toContainText('990004.SH')
    await expect(page).not.toHaveURL(/stock=/)
    await page.getByLabel('影子账本').selectOption('zt_only')
    await expect(detail).toContainText('990003.SH')
  }
})

test('日终九点联查保留原截止和账本，回拨隔离盘后数据', async ({ page }) => {
  const session = '2026-11-17'
  const symbol = '990002.SH'
  const source = '盘后分钟重建 · 非实收'
  const clocks = ['09:32', '09:35', '09:40', '09:45', '10:00', '14:30', '14:55', '14:57', '15:00']
  await page.route(api, r => {
    const params = new URL(r.request().url()).searchParams
    if (!params.has('cutoff')) params.set('cutoff', '23:59:59')
    const view = kplResponse(params)
    if (params.get('cutoff') !== '23:59:59') return r.fulfill({ json: view })
    view.review = { total: 100, source, metrics: {
      [symbol]: { name: '测试标的', day_change: .02, recent: null, amount: 100000000, rank: 1 },
    }, points: clocks.map(clock => ({
      clock, rise: .6, fall: .3, seen: 100, locked: false, cap: null,
      sectors: [{ code: 'T', name: '示例主题', size: 30, seen: 30, rise: .9, strong: true }],
      leaders: [{ symbol, code: 'T', change: .02, edge: 1.2 }],
    })) }
    return r.fulfill({ json: view })
  })
  await page.route('**/workbench/minutes?*', r => {
    const params = new URL(r.request().url()).searchParams
    return r.fulfill({ json: { source, session, cutoff: params.get('cutoff'), book: params.get('book'),
      symbol: params.get('symbol'), minutes: [{ clock: '14:30', price: 10, amount: 10000 }] } })
  })
  await page.goto('/app/ailu?view=kpl-selection')
  const clock = page.getByLabel('观察时点')
  const manual = page.getByRole('button', { name: /^(早盘竞价|尾盘终筛)$/ })
  await expect(page.locator('[data-region=kpl-tail]')).toBeVisible()
  await expect(manual).toHaveCount(0)
  await page.getByRole('button', { name: /回查早盘竞价/ }).click()
  await expect(clock).toHaveValue('review-09:35')
  await expect(manual).toHaveCount(0)
  await expect(page.getByLabel('筛选状态')).toHaveCount(0)
  await page.getByRole('button', { name: '剔除 1', exact: true }).click()
  await expect(page.locator('[data-region=kpl-list] tbody tr')).toHaveCount(1)
  await page.getByRole('button', { name: '全部 2', exact: true }).click()
  await expect(page.locator('[data-region=kpl-list]')).toContainText('测试标的')
  await page.goto('/app/ailu?view=kpl-overview&session=' + session + '&cutoff=23:59:59&book=expanded')
  await expect(page.getByLabel('九时点涨跌广度')).toBeVisible()
  await page.locator('.kp-budget button').filter({ hasText: '14:55' }).click()
  await expect(page.locator('[data-region=kpl-heat]')).toContainText('14:55')
  await page.locator('.kp-leader').click()
  await expect(page.getByLabel(symbol + ' 分时价格与成交额')).toBeVisible()
  await expect(page.locator('[data-region=kpl-list]')).toContainText('测试标的')
  await expect(clock).toHaveValue('review-09:35')
  await clock.selectOption('23:59:59')
  await expect(page.locator('[data-region=kpl-tail]')).toBeVisible()
  await expect(manual).toHaveCount(0)
  await expect(page.getByLabel('观察时点')).toHaveValue('23:59:59')
  await page.getByLabel('观察时点').selectOption('15:00:00')
  await expect(page.locator('.kpl-desk')).not.toContainText(source)
  await clock.selectOption('09:35:00')
  await expect(clock).toHaveValue('09:35:00')
  await expect(page.locator('[data-region=kpl-tail]')).toHaveCount(0)
  await expect(page.locator('.kpl-desk')).not.toContainText(source)
})
