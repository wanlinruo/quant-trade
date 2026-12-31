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
  await page.getByLabel('快捷时点').selectOption('09:25:15')
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  await expect(page).not.toHaveURL(/stock=/)
  await expect(page.locator('.kpl-desk')).not.toContainText('示例主题')
  await page.getByRole('button', { name: '尾盘终筛' }).click()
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
  await expect(page.getByLabel('上海截止时间')).toHaveValue('09:25:15')
  await expect(page.locator('.kpl-desk')).not.toContainText('示例主题')
  await page.getByLabel('快捷时点').selectOption('14:45:00')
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
    await page.goto(selectURL)
    await page.getByRole('button', { name: /最终入选/ }).click()
    await page.getByRole('dialog').getByRole('button', { name: '990002.SH' }).click()
    await expect(page.locator('[data-region=kpl-detail]')).toContainText('990002.SH')
    await page.getByLabel('交易日', { exact: true }).fill('2026-11-16')
    await expect(page.getByTestId('hero-title')).toHaveText('当日名单缺证')
    await expect(page).not.toHaveURL(/stock=|cutoff=/)
    await expect(page.locator('[data-region=kpl-list]')).not.toContainText('990002.SH')
    await page.goBack()
    await expect(page.locator('[data-region=kpl-detail]')).toContainText('990002.SH')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
}

test('自选上海秒级截止必须提交后生效，最新记录清除旧时点', async ({ page }) => {
  await page.goto(selectURL + '&stock=990002.SH')
  const clock = page.getByLabel('上海截止时间')
  await clock.fill('09:25:16')
  await expect(page.getByTestId('hero-title')).toHaveText('入选 1 只 · 候补 0 只')
  await page.getByRole('button', { name: '应用时间' }).click()
  await expect(page.getByTestId('hero-title')).toHaveText('仅有盘前名单')
  await expect(page).not.toHaveURL(/stock=/)
  await page.getByRole('button', { name: '最新记录' }).click()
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
