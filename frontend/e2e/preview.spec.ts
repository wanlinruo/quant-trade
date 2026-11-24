import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'

test('production read-only preview is unmistakably labeled', async ({ page }) => {
  await mockApi(page)
  await page.route('**/healthz', (route) => route.fulfill({
    status: 200,
    contentType: 'application/json',
    body: JSON.stringify({
      status: 'ok', mode: 'production-read-only-preview', candidate_sha: '18e8142' + '0'.repeat(33),
    }),
  }))
  await page.setViewportSize({ width: 1280, height: 900 })
  await page.goto('/app/today')

  const banner = page.getByTestId('preview-banner')
  await expect(banner).toContainText('生产数据只读预览')
  await expect(banner).toContainText('候选版本 18e8142')
  await expect(banner).toContainText('所有写操作由网关拒绝')
  await expect.poll(() => page.evaluate(
    () => document.documentElement.scrollWidth - document.documentElement.clientWidth,
  )).toBe(0)
})
