import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'
import type { NewsEdition, NewsView } from '../src/api/contracts.gen'

const stamp = '2026-12-15T08:00:00+08:00'
const link = 'https://www.stats.gov.cn/sj/zxfb/202612/t20261215_1966084.html'
const items: NewsEdition[] = ['设备发布', '宏观预告'].map((title, i) => ({
  source: '国家统计局', channel: 'manual', revision: 1, raw_time: stamp, first_received: stamp,
  received: stamp, available: stamp, article: {
    link: i ? link.replace('1966084', '1234') : link, stage: i ? '日程' : '正式发布',
    title, category: i ? '宏观' : '产业', published: stamp, revised: null, scheduled: i ? '2026-12-30' : null,
    important_reason: i ? null : '官方首发', topics: i ? [] : ['智能设备'], symbols: i ? ['990002.SH'] : [],
    upstream: null, downstream: null, withdrawn: false,
  },
}))

test.beforeEach(async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/app/news*', r => {
    const day = new URL(r.request().url()).searchParams.get('day')
    const json: NewsView = { schema_version: 1, day, as_of: stamp, items, calendar: [items[1]], truncated: false,
      health: day ? [] : [{ channel: 'manual', seven_days: null, attempted: stamp, success: stamp, state: 'stale' }] }
    return r.fulfill({ json })
  })
})

test('资讯筛选与按需持仓隔离', async ({ page }) => {
  const calls: string[] = []
  page.on('request', r => { if (/app\/(trading|sector)/.test(r.url())) calls.push(r.url()) })
  await page.route('**/api/app/trading/holding-symbols', r => r.fulfill({ json: {
    schema_version: 1, enabled: true, valid_for_ms: 300000, at: new Date().toISOString(), symbols: ['990002.SH'],
  } }))
  await page.goto('/app/news')
  await expect(page.getByText('查看原文 ↗')).toHaveAttribute('href', link)
  await expect(page.getByText(/采集异常/)).toBeVisible()
  const feed = page.locator('.news-row')
  await expect(feed).toHaveCount(2)
  await page.getByRole('button', { name: '重要', exact: true }).click()
  await expect(feed).toHaveCount(1)
  await expect(feed).toContainText('设备发布')
  await page.getByLabel('资讯分类').selectOption('宏观')
  await expect(feed).toHaveCount(0)
  await page.getByText('重置', { exact: true }).click()
  await page.getByLabel('搜索资讯').fill('990002')
  await expect(feed).toHaveCount(1)
  await page.getByText('重置', { exact: true }).click()
  expect(calls).toEqual([])
  await page.getByText('我的持仓', { exact: true }).click()
  await expect(feed).toHaveCount(1)
  await expect(feed).toContainText('宏观预告')
  expect(calls).toHaveLength(1)
  expect(calls[0]).toMatch(/trading\/holding-symbols$/)
  await page.goto('/app/news?day=2026-12-15')
  await expect(page.getByRole('button', { name: '我的持仓' })).toBeDisabled()
  await expect(page.getByRole('button', { name: '采集健康' })).toBeDisabled()
  await expect(feed).toHaveCount(2)
  expect(calls).toHaveLength(1)
})

test('仅主动定位，侧栏恢复原榜', async ({ page }) => {
  await page.goto('/app/news')
  await page.getByText('智能设备 · 查板块全榜 →').click()
  await expect(page.locator('.sector-rank .qs-row-sel')).toContainText('智能设备')
  const concepts = page.locator('.sector-rank tr[data-row-key] .sector-link')
  await expect(concepts).toHaveText(['精密制造', '智能设备'])
  await page.getByRole('menuitem', { name: /板块复盘/ }).click()
  await expect(page.locator('.sector-rank .qs-row-sel')).toContainText('精密制造')
  await page.getByRole('menuitem', { name: /资讯中心/ }).click()
  await expect(page.locator('.news-row')).toHaveCount(2)
  await page.getByRole('menuitem', { name: /板块复盘/ }).click()
  await expect(page.locator('.sector-rank .qs-row-sel')).toContainText('精密制造')
})

test('窄屏打开详情与日历，过期持仓拒绝匹配', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.route('**/api/app/trading/holding-symbols', r => r.fulfill({ json: {
    schema_version: 1, enabled: true, at: '2020-01-01T00:00:00Z', symbols: ['990002.SH'],
  } }))
  await page.goto('/app/news')
  await page.locator('.news-row').first().click()
  await expect(page.getByRole('dialog')).toContainText('官方首发')
  await page.keyboard.press('Escape')
  await page.getByText('财经日历', { exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('2026-12-30')
  await page.keyboard.press('Escape')
  await page.getByText('我的持仓', { exact: true }).click()
  await expect(page.locator('.news-feed')).toContainText('过期或不可用')
  await expect(page.locator('.news-row')).toHaveCount(0)
})

test('按服务端剩余期限失效，自动刷新退出持仓且不重新读取', async ({ page }) => {
  await page.clock.install()
  let calls = 0
  await page.route('**/api/app/trading/holding-symbols', r => r.fulfill({ json: {
    schema_version: 1, enabled: true, at: new Date().toISOString(), valid_for_ms: ++calls === 1 ? 4000 : 300000,
    symbols: ['990002.SH'],
  } }))
  await page.goto('/app/news')
  await page.getByText('我的持仓', { exact: true }).click()
  await expect(page.locator('.news-row')).toHaveCount(1)
  await page.clock.fastForward(5000)
  await expect(page.locator('.news-feed')).toContainText('过期或不可用')
  await page.getByText('重置', { exact: true }).click()
  await page.getByText('我的持仓', { exact: true }).click()
  await expect(page.locator('.news-row')).toHaveCount(1)
  await page.clock.fastForward(61000)
  await expect(page.locator('.news-row')).toHaveCount(2)
  expect(calls).toBe(2)
})

test('撤稿保留占位，默认展示首条有效资讯', async ({ page }) => {
  await page.route('**/api/app/news', r => r.fulfill({ json: {
    schema_version: 1, day: null, as_of: stamp, items: [{ ...items[0], article: null, raw_time: null }, items[1]],
    calendar: [], health: [], truncated: false,
  } }))
  await page.goto('/app/news')
  await expect(page.locator('.news-row').first()).toContainText('已撤稿')
  await expect(page.locator('[data-region=evidence]')).toContainText('宏观预告')
  await expect(page.locator('.news-row').nth(1)).toHaveAttribute('aria-pressed', 'true')
})
