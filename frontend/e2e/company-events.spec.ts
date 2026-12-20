import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'
import type { CompanyEvents } from '../src/api/contracts.gen'

const stamp = '2026-12-18T21:00:00+08:00'
const events: CompanyEvents = {
  schema_version: 1, created: stamp, scan_error: null,
  batches: [{ source: 'share_float', label: '解禁', announced: '2026-12-16', received: stamp,
    changed: stamp, revision: 2, fingerprint: 'a'.repeat(64), rejected: 2, error: '部分或全部行隔离',
    items: [{ symbol: '603373.SH', kind: '解禁', stage: '流通日期', action: '2026-12-21',
      period: null, count: 11, fingerprint: 'b'.repeat(64) }] }],
  scan: { session: '2026-12-18', covered: 5000, incomplete: 100, watches: [{
    symbol: '688489.SH', benchmark: '000688.SH', up: 2, down: 0, required: 3,
    windows: [{ span: 3, start: '2026-12-16', points: 29.5, threshold: 30, hit: false }],
    usable: 30, clues: ['向上'],
  }] },
}

test('公司事件、异动与日历联查，持仓仅主动、按时清除', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 390, height: 844 })
  const calls: string[] = []
  await page.route('**/api/app/company-events*', r => {
    calls.push(new URL(r.request().url()).search)
    return r.fulfill({ json: events })
  })
  await page.route('**/api/app/trading/holding-symbols*', r => {
    calls.push('holding' + new URL(r.request().url()).search)
    return r.fulfill({ json: { schema_version: 1, enabled: true, symbols: ['603373.SH'],
      at: new Date().toISOString(), valid_for_ms: 3000 } })
  })
  const hub = page.locator('.event-hub')
  await page.goto('/app/news')
  await hub.getByText(/交易公开线索/).click()
  await expect(hub.getByLabel('公告证券代码')).toHaveValue('688489.SH')
  await expect(hub.getByText(/29.5 个百分点/)).toBeVisible()
  await expect(hub).toContainText('全量公告未授权')
  await hub.locator('.event-tabs').getByText('财经日历').click()
  await hub.locator('.event-line').filter({ hasText: 'share_float' }).getByRole('button').click()
  await expect(hub.getByLabel('公告证券代码')).toHaveValue('603373.SH')
  await expect(hub).toContainText('11 行')
  await hub.getByText('持仓风险').click()
  await expect(hub).not.toContainText('安邦护卫')
  expect(calls).toEqual([''])
  await hub.getByText('本页加载持仓').click()
  await expect(hub).toContainText('安邦护卫')
  await expect(hub).not.toContainText('三未信安')
  await expect(hub.locator('a')).toHaveCount(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  await expect(hub).toContainText('结果已清空', { timeout: 7000 })
  await expect(hub).not.toContainText('安邦护卫')
  await page.goto('/app/news?day=2026-12-01')
  await expect(page.getByText(/公司事件与持仓已禁用/)).toBeVisible()
  expect(calls).toEqual(['', 'holding'])
})

test('离开持仓栏目后拒绝迟到结果，断流保留已核原文', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/app/company-events', r => r.fulfill({ json: { schema_version: 1, reason: '快照缺失' } }))
  let release!: () => void
  const pending = new Promise<void>(resolve => { release = resolve })
  await page.route('**/api/app/trading/holding-symbols', async r => {
    await pending
    await r.fulfill({ json: { schema_version: 1, enabled: true, symbols: ['603373.SH'],
      at: new Date().toISOString(), valid_for_ms: 30000 } })
  })
  await page.goto('/app/news')
  const hub = page.locator('.event-hub')
  await hub.getByText('持仓风险').click()
  const request = page.waitForRequest('**/api/app/trading/holding-symbols')
  await hub.getByText('本页加载持仓').click()
  await request
  await hub.getByText('公司公告').click()
  release()
  await expect(hub).toContainText('快照缺失')
  await expect(hub).toContainText('安邦护卫')
  await hub.getByText('持仓风险').click()
  await expect(hub).not.toContainText('安邦护卫')
  await expect(hub.getByText('本页加载持仓')).toBeVisible()
})

test('持仓资讯刷新后销毁私有详情，跨午夜日程按上海日期显示', async ({ page }) => {
  await mockApi(page)
  await page.clock.install({ time: new Date(stamp) })
  await page.setViewportSize({ width: 390, height: 844 })
  const items = ['第一条', '第二条'].map((title, i) => ({
    channel: 'manual', source: '统计局', available: stamp, received: stamp, first_received: stamp, revision: 1,
    article: { title, link: 'https://www.stats.gov.cn/news/' + i, topics: [], stage: '预告',
      symbols: ['603373.SH'], scheduled: '2026-12-09T19:00:00Z', published: stamp },
  }))
  await page.route('**/api/app/company-events', r => r.fulfill({ json: events }))
  await page.route('**/api/app/news', r => r.fulfill({ json: {
    schema_version: 1, items, calendar: [items[0]], day: null, health: [], as_of: stamp,
  } }))
  await page.route('**/api/app/trading/holding-symbols', r => r.fulfill({ json: {
    schema_version: 1, enabled: true, symbols: ['603373.SH'], at: stamp, valid_for_ms: 300000,
  } }))
  await page.goto('/app/news')
  await page.getByText('我的持仓', { exact: true }).click()
  await page.locator('.news-row').nth(1).click()
  await expect(page.getByRole('dialog')).toContainText('第二条')
  await expect(page.getByRole('dialog').locator('a')).toHaveCount(0)
  await page.clock.fastForward(61000)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.news-side')).toContainText('第一条')
  await page.locator('.event-tabs').getByText('财经日历').click()
  await expect(page.locator('.event-line').filter({ hasText: '第一条' })).toContainText('2026-12-10')
})
