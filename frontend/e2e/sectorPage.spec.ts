import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'
import { sectorResponse } from './sectorFixture'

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

test('窄屏长榜只挂载窗口内行，深处下钻返回、筛选与键盘完整表格保留全榜语义', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.route('**/api/app/sector?view=review&day=latest', r => {
    const result = sectorResponse()
    const { concepts, stocks, summary } = result.review
    for (let i = 100; i <= 360; i++) {
      const code = 'TEST' + i
      concepts.push({ ...concepts[0], code, name: '长榜概念' + i })
      stocks[0].concepts.push(code)
    }
    summary.withUp = summary.majority = concepts.length
    return r.fulfill({ json: { schema_version: 2, requested: 'latest', selected_day: result.day,
      days: [result.day, '2026-12-17'], result } })
  })
  await page.goto('/app/sector')
  const rank = page.locator('.sector-rank')
  const body = rank.locator('.ant-table-tbody-virtual-holder')
  const rows = rank.locator('[data-row-key]')
  const full = page.getByRole('checkbox', { name: '完整表格' })
  const search = page.getByRole('textbox', { name: '搜索概念' })
  await expect(body).toBeVisible()
  await expect(page.getByText('263 个概念', { exact: true })).toBeVisible()
  await expect(page.locator('[data-region=detail]')).toHaveCount(0)
  await page.getByLabel('对比精密制造').check()
  expect(await rows.count()).toBeLessThan(50)
  await body.scrollIntoViewIfNeeded()
  await body.evaluate(el => { el.scrollTop = el.scrollHeight })
  const last = rank.getByRole('button', { name: '长榜概念360' })
  await expect(last).toBeInViewport()
  await page.getByLabel('对比长榜概念360').check()
  await expect(page.locator('.sector-foot')).toContainText('2 次涨停归属，去重后 1 只')
  const top = await body.evaluate(el => el.scrollTop)
  expect(top).toBeGreaterThan(3000)
  await last.click()
  await expect(page.locator('[data-region=detail] h3')).toContainText('长榜概念360')
  await page.getByText('返回概念排行', { exact: false }).click()
  await expect(last).toBeFocused()
  await expect.poll(() => body.evaluate(el => el.scrollTop)).toBe(top)
  await rank.getByRole('button', { name: '炸板', exact: true }).click()
  await search.fill('长榜概念3')
  await search.press('Shift+Tab')
  await expect(full).toBeFocused()
  await full.press('Space')
  await expect(full).toBeFocused()
  await expect(rank.locator('tr.ant-table-row')).toHaveCount(61)
  await expect(rank.getByRole('button', { name: '炸板', exact: true })).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByLabel('对比长榜概念360')).toBeChecked()
  await full.press('Space')
  await search.fill('')
  await expect(page.getByLabel('对比精密制造')).toBeChecked()
  await expect(body).toBeVisible()
  await page.setViewportSize({ width: 1440, height: 900 })
  await expect(rank.locator('tr.ant-table-row')).toHaveCount(263)
  await expect(page.getByLabel('对比长榜概念360')).toBeChecked()
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(body).toBeVisible()
  await page.getByRole('combobox', { name: '复盘交易日' }).click()
  await page.locator('.ant-select-item-option-content').filter({ hasText: '2026-12-17' }).click()
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-12-17')
  await expect(full).toHaveCount(0)
  await expect(page.getByLabel('对比精密制造')).not.toBeChecked()
})

test('窄屏从重叠个股跳到概念，返回时聚焦本次入口', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/app/sector')
  await page.getByRole('button', { name: '精密制造', exact: true }).click()
  const back = page.getByRole('button', { name: /返回概念排行/ })
  await back.click()
  await page.getByLabel('对比精密制造').check()
  await page.getByLabel('对比智能设备').check()
  const overlap = page.getByRole('button', { name: /查看重叠/ })
  await overlap.click()
  await page.getByRole('dialog').getByText('示例机电', { exact: false }).first().click()
  await page.getByRole('dialog').last().getByRole('button', { name: '智能设备' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('[data-region=detail] h3')).toContainText('智能设备')
  await back.click()
  await expect(overlap).toBeFocused()
})

test('正式定版仅随双日审核响应展示，抽屉与榜单一致', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 1600, height: 1000 })
  const day = '2026-12-24'
  const checked = day + 'T20:30:00+08:00'
  await page.clock.setFixedTime(checked)
  await page.route('**/api/app/sector?view=review&day=latest', r => {
    const version = 'a'.repeat(64)
    const data = sectorResponse(day)
    return r.fulfill({ json: { schema_version: 2, requested: 'latest', days: [day, '2026-12-23'],
      selected_day: day, result: { ...data, version, scope: 'official', snapshot_sha256: 'b'.repeat(64),
        published_at: day + 'T20:00:00+08:00',
        review: { ...data.review, version, reviewed_at: null, checked_at: checked } } } })
  })
  await page.goto('/app/sector')
  await expect(page.getByTestId('hero-status')).toHaveAttribute('aria-label', '盘后正式榜')
  await expect(page.getByTestId('hero-subtitle')).toContainText('定版 2026-12-24 20:00:00')
  await page.getByLabel('对比精密制造').check()
  await page.getByLabel('对比智能设备').check()
  await page.getByRole('button', { name: /查看重叠/ }).click()
  await expect(page.getByRole('dialog')).toContainText('盘后正式榜')
  await page.getByRole('dialog').getByText('示例机电', { exact: false }).first().click()
  await expect(page.getByRole('dialog').last()).toContainText('盘后正式榜')
  await expect(page.getByText(/未定版/)).toHaveCount(0)
})

test('停牌独立复核保留研究标识和排除说明', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 1440, height: 1000 })
  const day = '2026-12-22'
  const checked = '2026-12-23T00:15:00+08:00'
  await page.clock.setFixedTime(checked)
  await page.route('**/api/app/sector?view=review&day=latest', r => {
    const version = 'e'.repeat(64)
    const data = sectorResponse(day)
    return r.fulfill({ json: { schema_version: 2, requested: 'latest', days: [day, '2026-12-21'],
      selected_day: day, result: { ...data, schema_version: 2, version, basis: 'suspension_review',
        excluded_symbol: '603360.SH', review: { ...data.review, version, checked_at: checked,
          reviewed_at: '2026-12-23T00:09:32+08:00' } } } })
  })
  await page.goto('/app/sector')
  await expect(page.getByTestId('hero-status')).toHaveAttribute('aria-label', '盘后研究 · 未定版')
  await expect(page.getByTestId('hero-subtitle')).toContainText('独立复核并排除全天停牌的 603360.SH')
  await page.getByLabel('对比精密制造').check()
  await page.getByLabel('对比智能设备').check()
  await page.getByRole('button', { name: /查看重叠/ }).click()
  await expect(page.getByRole('dialog')).toContainText('未定版')
  await expect(page.getByText(/盘后正式榜/)).toHaveCount(0)
  await page.keyboard.press('Escape')
  await expect(page.getByRole('dialog')).toHaveCount(0)
})
