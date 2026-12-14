import AxeBuilder from '@axe-core/playwright'
import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'

const ROUTES = [
  { path: '/app/today', ready: '已收盘' },
  { path: '/app/alerts', ready: '近 14 日窗口未处理：严重 2' },
  { path: '/app/live', ready: '可下单' },
  { path: '/app/recon', ready: '核对' },
  { path: '/app/market', ready: '涨停 54' },
  { path: '/app/dataov', ready: '核心表' },
  { path: '/app/services', ready: '定时任务' },
]

test.beforeEach(async ({ page }) => {
  await mockApi(page)
})

for (const mode of ['dark', 'light'] as const) {
  test(`core pages have zero critical/serious axe violations in ${mode} mode`, async ({ page }) => {
    test.setTimeout(60_000)
    const errors: string[] = []
    page.on('pageerror', (err) => errors.push(err.message))
    await page.addInitScript((m) => localStorage.setItem('qs-theme', m), mode)
    await page.setViewportSize({ width: 1280, height: 900 })

    for (const r of ROUTES) {
      await page.goto(r.path)
      await expect(page.getByTestId('hero-title')).toContainText(r.ready)
      await page.waitForLoadState('networkidle', { timeout: 3000 }).catch(() => {})
      const results = await new AxeBuilder({ page })
        .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
        .analyze()
      const blocking = results.violations.filter((v) => v.impact === 'critical' || v.impact === 'serious')
      expect(blocking, `${mode} ${r.path}: ${blocking.map((v) => `${v.id}(${v.nodes.length})`).join(', ')}`).toEqual([])
    }
    expect(errors).toEqual([])
  })
}

test('prefers-reduced-motion disables page fade animation and keyboard navigation works on alerts table', async ({ page }) => {
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto('/app/alerts')
  await expect(page.getByTestId('hero-title')).toContainText('近 14 日窗口未处理：严重 2')

  const anim = await page.locator('.qs-page').evaluate((el) => getComputedStyle(el).animationName)
  expect(anim).toBe('none')

  const firstRow = page.locator('[data-testid="alerts-table"] tbody tr.ant-table-row').first()
  await firstRow.focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog')).toBeVisible()
})
