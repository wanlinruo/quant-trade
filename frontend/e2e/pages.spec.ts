import { expect, test } from '@playwright/test'
import today from './fixtures/today.json' with { type: 'json' }
import { mockApi } from './mocks'

test.beforeEach(async ({ page }) => { await mockApi(page) })

// 只判稳定后的布局：首帧样式挂载前会有一两帧瞬时超宽（用户不可见），真实溢出会一直存在。
async function noOverflow(page: import('@playwright/test').Page) {
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth),
    { timeout: 2000, intervals: [100, 200, 400] }).toBe(0)
}

for (const width of [390, 1280, 1600]) {
  test(`today page has no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/today')
    await expect(page.getByTestId('hero-title')).toContainText('已收盘')
    await expect(page.locator('canvas').first()).toBeVisible()
    await noOverflow(page)
  })

  test(`market page has no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/market')
    await expect(page.getByTestId('hero-title')).toContainText('涨停 54')
    await expect(page.getByText('近 60 个交易日，短线情绪在升温还是降温？')).toBeVisible()
    await expect(page.locator('canvas').first()).toBeVisible()
    await noOverflow(page)
  })

  test(`ailu page has no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/ailu')
    await expect(page.getByText('主线共振 × 竞价微观 × E3 移动止盈')).toBeVisible()
    await expect(page.getByText('超声电子').first()).toBeVisible()
    await expect(page.getByText('研究回测', { exact: true })).toHaveCount(0)
    await noOverflow(page)
    await page.goto('/app/ailu?tab=research')
    await expect(page.getByText('超声电子').first()).toBeVisible()
    await noOverflow(page)
  })

  test(`alerts page has no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/alerts')
    await expect(page.getByTestId('hero-title')).toContainText('近 14 日窗口未处理：严重 2')
    await expect(page.getByRole('heading', { name: '告警', exact: true })).toBeVisible()
    await noOverflow(page)
  })

  test(`board page has no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/board')
    await expect(page.getByTestId('hero-title')).toContainText('涨停 72')
    await expect(page.getByRole('heading', { name: '今天的连板梯队' })).toBeVisible()
    await noOverflow(page)
    await page.getByText('昨日涨停今日表现').click()
    await expect(page).toHaveURL(/view=compare/)
    await expect(page.getByTestId('effect-avg')).toBeVisible()
    await noOverflow(page)
    await page.locator('[data-item]').first().click()
    await expect(page.locator('.ant-drawer-title')).toContainText('300500.SZ')
    await expect(page.locator('.ant-drawer canvas').first()).toBeVisible()
  })

  test(`strategies and backtest pages have no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/strategies?id=b5715c156ffc446a91c7c5fae70ff134')
    await expect(page.getByLabel('策略源码')).toBeVisible()
    await noOverflow(page)
    await page.goto('/app/backtest?id=big')
    await expect(page.getByText('跑赢基准了吗？')).toBeVisible()
    await expect(page.locator('canvas').first()).toBeVisible()
    await noOverflow(page)
    await page.goto('/app/backtest?tab=research')
    await expect(page.getByText('任务跑完了吗？')).toBeVisible()
    await noOverflow(page)
  })

  test(`data pages have no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/app/dataov')
    await expect(page.getByText('数据从哪来、被谁用？')).toBeVisible()
    await expect(page.locator('canvas').first()).toBeVisible()
    await noOverflow(page)
    await page.goto('/app/tables?id=instruments&tab=sample')
    await expect(page.getByText(/只读抽样，不代表全表/)).toBeVisible()
    await noOverflow(page)
    await page.goto('/app/catalog?id=tushare_daily.dt')
    await expect(page.getByText('人工与第三方证据')).toBeVisible()
    await noOverflow(page)
    await page.goto('/app/quality?rule=c.rule')
    await expect(page.getByRole('link', { name: '下载违规样本' })).toBeVisible()
    await noOverflow(page)
  })

  test(`trading pages have no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const pageErrors: string[] = []
    page.on('pageerror', (error) => pageErrors.push(error.stack ?? error.message))
    page.on('console', (message) => { if (message.type() === 'error') pageErrors.push(message.text()) })
    const pages: [string, string][] = [
      ['live', '可下单'], ['orders', '1 笔委托'], ['recon', '最近 30 个交易日每一层都对上了吗？'],
      ['runs', '1 个策略事件全部完成'], ['paper', '模拟一号'],
    ]
    for (const [path, text] of pages) {
      await page.goto(`/app/${path}`)
      await page.waitForTimeout(50)
      expect(pageErrors, `browser errors on /app/${path}`).toEqual([])
      await expect(page.getByText(text, { exact: false }).first()).toBeVisible()
      await noOverflow(page)
    }
  })

  test(`operations pages have no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const pages: [string, string][] = [
      ['services', '定时任务全部正常'], ['nodes', '个节点在线'], ['releases', '个组件三方一致'],
    ]
    for (const [path, text] of pages) {
      await page.goto(`/app/${path}`)
      await expect(page.getByText(text, { exact: false }).first()).toBeVisible()
      if (path === 'services') {
        await expect(page.getByTestId('service-matrix').locator('canvas').first()).toBeVisible()
        await expect(page.getByLabel('矩阵状态图例')).toContainText('— 休市 / 未到期')
        await expect(page.getByTestId('hero-kpi')).toHaveCount(4)
        await expect(page.getByText('服务清单', { exact: true })).toBeVisible()
        await page.getByText('当日时间线', { exact: true }).click()
        await expect(page.getByTestId('service-timeline').locator('canvas').first()).toBeVisible()
      }
      await noOverflow(page)
    }
  })
}

test('service row expands recent runs and opens evidence drawer', async ({ page }) => {
  await page.goto('/app/services')
  await page.getByRole('button', { name: '展开行' }).first().click()
  await page.getByText('补跑成功', { exact: true }).click()
  await expect(page.locator('.ant-drawer-title')).toContainText('tushare-sync')
  await expect(page.getByText('运行步骤与证据')).toBeVisible()
  await expect(page.getByText('输入指纹已绑定')).toBeVisible()
  await expect(page.getByRole('button', { name: /补跑|重启|停用/ })).toHaveCount(0)
})

test('live drill-down keeps the chosen session across refresh, back and forward', async ({ page }) => {
  const query = '?day=2026-11-19'
  await page.goto('/app/live' + query)
  const recon = page.getByRole('link', { name: /去对账与风控/ })
  await expect(recon).toHaveAttribute('href', '/app/recon' + query)
  await page.getByRole('button', { name: /系统当日累计/ }).click()
  await expect(page).toHaveURL('/app/orders' + query)
  const ordersRequest = page.waitForRequest('**/api/app/trading/orders' + query)
  await page.reload()
  await ordersRequest
  await expect(page.getByTestId('hero-subtitle')).toContainText('2026-11-19')
  await page.goBack()
  await expect(page).toHaveURL('/app/live' + query)
  await page.goForward()
  await expect(page).toHaveURL('/app/orders' + query)
  await page.goBack()
  const reconRequest = page.waitForRequest('**/api/app/trading/reconciliation' + query)
  await recon.click()
  await reconRequest
  await expect(page).toHaveURL('/app/recon' + query)
})

test('today keeps the selected day separate from later quotes and refresh time', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.route('**/api/app/today?day=2026-11-18', (r) => r.fulfill({ json: {
    ...today, day: '2026-11-18', title: '历史运行', market_session: today.day, is_trading_day: true,
    market_published_at: '2026-11-19T07:00:00Z', events: [], links: [], phases: [], index_intraday: null,
    kpis: { ...today.kpis, account_total: null, account_at: null },
  } }))
  await page.goto('/app/today?day=2026-11-18')
  const note = page.getByTestId('hero-subtitle')
  await expect(note).toContainText('查看日 2026-11-18')
  await expect(note).toContainText('行情快照日 2026-11-19')
  await expect(note).toContainText('指数源行情事实日未知')
  await expect(page.getByTestId('hero-kpi').nth(1)).toContainText('缺失')
  await expect(page.getByText(/截至 11-18 定版/)).toBeVisible()
  await expect(page.getByText(/页面刷新/)).toBeVisible()
  await noOverflow(page)
  await page.getByRole('button', { name: /账户总资产/ }).click()
  await expect(page).toHaveURL('/app/live?day=2026-11-18')
})
