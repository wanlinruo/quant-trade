import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'
import { sectorResponse } from './sectorFixture'
import { stockResponse, version } from './stockFixture'
import board from './fixtures/board.json' with { type: 'json' }

test.beforeEach(async ({ page }) => { await mockApi(page) })

for (const width of [390, 1440]) {
  test('研究后保留板块日期、筛选与原抽屉 ' + width, async ({ page }) => {
    const result = sectorResponse()
    result.version = result.review.version = version
    await page.route('**/api/app/sector?*', r => r.fulfill({ json: {
      schema_version: 2, selected_day: result.day, requested: result.day, days: [result.day], result,
    } }))
    await page.setViewportSize({ width, height: 880 })
    await page.goto('/app/sector?day=' + result.day)
    const search = page.getByLabel('搜索概念')
    await search.fill('精密')
    await page.locator('.sector-rank').getByText('精密制造').click()
    await page.locator('.sector-stocks [data-row-key]').first().click()
    const dialog = page.getByRole('dialog')
    await dialog.getByText('查看个股研究', { exact: false }).click()
    await expect(page).toHaveURL(new RegExp('stock.*990001.SH&day=2026-12-18&version=' + version))
    await expect(dialog).toHaveCount(0)
    await expect(page.getByRole('menuitem', { name: '个股研究' })).toHaveCount(0)
    await page.getByText('前复权', { exact: true }).click()
    await expect(page.getByLabel('前复权走势及成交额')).toBeVisible()
    await page.getByRole('button', { name: '合成同业' }).click()
    await expect(page.locator('.stock-study h2')).toContainText('990002.SZ')
    if (width === 1440) {
      for (const day of ['2026-12-17', '2026-12-18']) {
        await page.getByLabel('研究交易日').click()
        await page.locator('.ant-picker-cell-in-view[title="' + day + '"]').click()
        await expect(page.locator('.stock-study')).toContainText(day)
        expect(new URL(page.url()).searchParams.get('version')).toBe(day === result.day ? version : null)
      }
    }
    if (width === 390) await page.goBack()
    else await page.getByText(/返回精密制造/).click()
    await expect(page).toHaveURL(/sector\?day=2026-12-18$/)
    await expect(dialog).toContainText('示例机电')
    await page.keyboard.press('Escape')
    if (width === 390) await page.locator('.sector-back').click()
    await expect(search).toHaveValue('精密')
  })
}

test('公开公告展开后进入对应披露日，后退保留原筛选', async ({ page }) => {
  await page.goto('/app/news')
  await page.getByText('公司公告', { exact: true }).click()
  await page.getByLabel('公告证券代码').fill('002506')
  await page.locator('.event-line summary').first().click()
  await page.getByRole('button', { name: /002506.SZ.*盘后研究/ }).click()
  await expect(page).toHaveURL(/stock\?symbol=002506.SZ&day=2026-12-16$/)
  await page.goBack()
  await expect(page.getByLabel('公告证券代码')).toHaveValue('002506')
  await expect(page.locator('details.event-line[open]')).toHaveCount(1)
})

test('打板只从盘后定版进入，拒绝回放', async ({ page }) => {
  await page.route(/\/api\/app\/board(\?.*)?$/, r => r.fulfill({ json: { ...board, reconciled: true } }))
  for (const suffix of ['&at=10:00', '&at=invalid', '']) {
    await page.goto('/app/board?day=' + board.day + suffix)
    await page.locator('[data-card]').first().click()
    const dialog = page.getByRole('dialog')
    await expect(dialog).toBeVisible()
    const open = dialog.getByText(/查看个股研究/)
    if (suffix) await expect(open).toHaveCount(0)
    else {
      await open.click()
      await expect(page.locator('.stock-study')).toContainText(board.day)
      await page.goBack()
      await expect(dialog).toBeVisible()
    }
  }
})

test('直达无假来源，额外参数和错误日期不显示证券数据', async ({ page }) => {
  const url = '/app/stock?symbol=990001.SH&day=2026-12-18'
  let requests = 0
  await page.route('**/api/app/stock?*', r => { requests++; return r.fulfill({ json: stockResponse('990001.SH', '2026-12-17') }) })
  for (const extra of ['&day=2026-12-17', '&at=11:30', '&symbol=990001.SH']) {
    await page.goto(url + extra)
    await expect(page.getByText('证券或日期无效')).toBeVisible()
  }
  expect(requests).toBe(0)
  await page.goto(url)
  await expect(page.getByText(/版本不一致/)).toBeVisible()
  await expect(page.locator('.stock-study')).toHaveCount(0)
})

test('核验时间无效、过期或超前均停止展示', async ({ page }) => {
  for (const checked of ['bad', new Date(Date.now() - 310000).toISOString(), new Date(Date.now() + 900000).toISOString()]) {
    await page.route('**/api/app/stock?*', r => r.fulfill({ json: { ...stockResponse(), checked } }))
    await page.goto('/app/stock?symbol=990001.SH&day=2026-12-18')
    await expect(page.getByText('核验时间无效或已过期')).toBeVisible()
    await expect(page.locator('.stock-study')).toHaveCount(0)
  }
})

test('周末公告保留披露日并说明休市', async ({ page }) => {
  await page.goto('/app/news')
  await page.getByText('公司公告', { exact: true }).click()
  await page.getByLabel('公告证券代码').fill('002305')
  await page.locator('.event-line summary').first().click()
  await expect(page.getByText(/002305.SZ.*2026-12-12 周末休市/)).toBeVisible()
})

test('带版本直达，换日刷新后回到原日仍需原板块版本', async ({ page }) => {
  await page.goto('/app/stock?symbol=990001.SH&day=2026-12-18&version=' + version)
  await expect(page.locator('.stock-study')).toBeVisible()
  for (const day of ['2026-12-17', '2026-12-18']) {
    await page.getByLabel('研究交易日').click()
    await page.locator('.ant-picker-cell-in-view[title="' + day + '"]').click()
    await expect(page.locator('.stock-study')).toContainText(day)
    expect(new URL(page.url()).searchParams.get('version')).toBe(day === '2026-12-18' ? version : null)
    await page.reload()
  }
})

for (const width of [390, 1440]) {
  test('全局搜索代码后返回原 URL ' + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 880 })
    await page.route('**/api/app/stock/search?*', r => r.fulfill({ json: {
      scope: 'matches', day: '2026-12-18', expires: new Date(Date.now() + 30000).toISOString(),
      items: [{ symbol: '990001.SH', name: '合成股票' }],
    } }))
    await page.goto('/app/sector?day=2026-12-18')
    await page.getByRole('button', { name: '搜索', exact: true }).click()
    const input = page.getByLabel('全局搜索输入框')
    await input.fill('990001')
    await expect(page.getByRole('option', { name: /合成股票/ })).toBeVisible()
    await input.press('Enter')
    await expect(page.locator('.stock-study h2')).toContainText('990001.SH')
    await page.getByText(/返回上一页/).click()
    await expect(page).toHaveURL(/sector\?day=2026-12-18$/)
  })
}

test('市场核对样本按来源交易日查询并返回，名录外无入口', async ({ page }) => {
  await page.route('**/api/app/stock/resolve?*', r => {
    const q = new URL(r.request().url()).searchParams
    expect(q.get('session')).toBe('2026-11-17')
    return r.fulfill({ json: { scope: 'matches', day: '2026-11-16', expires: new Date(Date.now() + 30000).toISOString(),
      items: [{ symbol: q.get('symbol'), name: '合成股票' }] } })
  })
  await page.goto('/app/market')
  await page.getByRole('button', { name: '600000.SH 查看盘后研究' }).click()
  await expect(page).toHaveURL(/stock\?symbol=600000.SH&day=2026-11-16$/)
  await page.getByText(/返回市场总览/).click()
  await expect(page.getByRole('button', { name: '600000.SH 查看盘后研究' })).toBeVisible()
  await expect(page.getByRole('button', { name: /900901/ })).toHaveCount(0)
})

for (const width of [390, 1440]) {
  test('实时打板仅从当前非回放帧进入前一收盘日 ' + width, async ({ page }) => {
    await page.setViewportSize({ width, height: 880 })
    await page.route(/\/api\/app\/board(\?.*)?$/, r => r.fulfill({ json: {
      ...board, mode: 'live', is_replay: false, reconciled: false,
    } }))
    await page.route('**/api/app/stock/resolve?*', r => {
      const q = new URL(r.request().url()).searchParams
      expect(q.get('session')).toBe(board.day)
      return r.fulfill({ json: { scope: 'matches', day: '2026-11-12', expires: new Date(Date.now() + 30000).toISOString(),
        items: [{ symbol: q.get('symbol'), name: '合成股票' }] } })
    })
    for (const suffix of ['?at=invalid', '?day=' + board.day, '?view=live']) {
      await page.goto('/app/board' + suffix)
      await page.locator('[data-card]').first().click()
      const dialog = page.getByRole('dialog')
      await expect(dialog).toBeVisible()
      const open = dialog.getByText(/查看最近已收盘/)
      if (suffix !== '?view=live') await expect(open).toHaveCount(0)
      else {
        await open.click()
        await expect(page.locator('.stock-study')).toContainText('2026-11-12')
        await page.goBack()
        await expect(dialog).toBeVisible()
      }
    }
  })
}
