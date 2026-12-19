import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'

test('正式导航打开未定版历史研究，切日卸载抽屉，回放拒绝', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 1600, height: 1000 })
  await page.goto('/app/today')
  await page.getByRole('menuitem', { name: /板块复盘/ }).click()
  await expect(page).toHaveURL(/\/app\/sector$/)
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-12-18')
  await expect(page.getByTestId('hero-status')).toHaveAttribute('aria-label', '盘后研究 · 未定版')
  await page.getByLabel('对比精密制造').check()
  await page.getByLabel('对比智能设备').check()
  await page.getByRole('button', { name: /查看重叠/ }).click()
  await expect(page.getByRole('dialog')).toContainText('未定版')
  await page.getByRole('dialog').getByText('示例机电', { exact: false }).first().click()
  await expect(page.getByRole('dialog').last()).toContainText('个股详情')
  await expect(page.getByRole('dialog').last()).toContainText('未定版')
  await page.evaluate(() => {
    history.pushState(null, '', '?day=2026-12-17')
    dispatchEvent(new PopStateEvent('popstate'))
  })
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-12-17')
  await page.goto('/app/sector?day=2026-12-18&at=09:40')
  await expect(page.getByTestId('hero-subtitle')).toContainText('盘中回放')
  await expect(page.getByText('精密制造')).toHaveCount(0)
})

test('窄屏进入明细仍展示所选日、未定版与复核时间', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/app/sector')
  await page.getByRole('button', { name: '精密制造', exact: true }).click()
  const notice = page.locator('[data-region="detail"] .sector-research')
  await expect(notice).toBeVisible()
  await expect(notice).toContainText('盘后研究 · 未定版')
  await expect(notice).toContainText('2026-12-18')
  await expect(notice).toContainText('复核')
  const stocks = page.locator('[data-region="stocks"] .sector-research')
  await expect(stocks).toBeVisible()
  await expect(stocks).toContainText('盘后研究 · 未定版')
  await expect(stocks).toContainText('2026-12-18')
  await expect(stocks).toContainText('复核')
})

test('新增收盘日缺证不回退，手动选择历史日仍可看研究榜', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/app/sector?view=review&day=latest', r => r.fulfill({
    json: { schema_version: 2, requested: 'latest', selected_day: '2026-12-21',
      days: ['2026-12-21', '2026-12-18', '2026-12-17'],
      result: { schema_version: 1, scope: 'unavailable', reason: '12-21 对账待复核' } },
  }))
  await page.goto('/app/sector')
  await expect(page.getByTestId('hero-subtitle')).toContainText('12-21 对账待复核')
  await expect(page.getByText('精密制造')).toHaveCount(0)
  await page.getByRole('combobox', { name: '复盘交易日' }).click()
  await page.locator('.ant-select-item-option-content').filter({ hasText: '2026-12-17' }).click()
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-12-17')
})

test('旧接口只读预览必须在手动选择历史日后才请求旧榜', async ({ page }) => {
  await mockApi(page)
  const paths: string[] = []
  page.on('request', r => {
    if (r.url().includes('/api/app/sector?')) paths.push(new URL(r.url()).search)
  })
  await page.route('**/healthz', r => r.fulfill({ json: {
    mode: 'production-read-only-preview', candidate_sha: 'a'.repeat(40),
  } }))
  await page.route('**/api/app/sector?view=review&day=latest', r => r.fulfill({ status: 422, json: {} }))
  await page.goto('/app/sector')
  await expect(page.getByTestId('hero-subtitle')).toContainText('手动选择历史研究日期')
  await expect(page.getByText('精密制造')).toHaveCount(0)
  expect(paths).toEqual(['?view=review&day=latest'])
  await page.getByRole('combobox', { name: '复盘交易日' }).click()
  await page.locator('.ant-select-item-option-content').filter({ hasText: '2026-12-18' }).click()
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-12-18')
  expect(paths).toEqual(['?view=review&day=latest', '?day=2026-12-18'])
  await page.getByRole('button', { name: '刷新', exact: true }).last().click()
  await expect(page.getByTestId('hero-subtitle')).toContainText('手动选择历史研究日期')
  expect(paths.slice(2)).toEqual(['?view=review&day=latest'])
  await page.getByRole('combobox', { name: '复盘交易日' }).click()
  await page.locator('.ant-select-item-option-content').filter({ hasText: '2026-12-17' }).click()
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-12-17')
  await page.evaluate(() => {
    dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))
    dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))
  })
  await expect(page.getByTestId('hero-subtitle')).toContainText('手动选择历史研究日期')
  expect(paths.slice(3)).toEqual(['?day=2026-12-17', '?view=review&day=latest'])
})
