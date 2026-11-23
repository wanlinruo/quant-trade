import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'

/** 11-23 维护者反馈：约 1000–1450 像素宽的窗口里看不到顶栏 QMT 与发布页入口，服务看板固定列盖住停机闸标签。 */
const QMT_ONLINE = {
  schema_version: 1, checked_at: '2026-11-23T16:20:00+08:00',
  kill: { state: 'clear', label: '未触发', message: '', sources: [] },
  live: { state: 'trading', label: '实盘运行' }, agent_heartbeat_at: '2026-11-23T16:19:58+08:00',
  qmt: { state: 'ok', label: '在线', captured_at: '2026-11-23T16:19:30+08:00',
    links: [{ id: 'agent', label: '执行网关心跳', state: 'ok', last_ok_at: null }, { id: 'executor', label: 'QMT 执行器心跳', state: 'ok', last_ok_at: null }] },
  alerts_open: 0, missing: {},
}

for (const width of [1000, 1450]) {
  test(`top bar keeps QMT visible and above page content at ${width}`, async ({ page }) => {
    await mockApi(page)
    await page.route('**/api/app/shell/status', (r) => r.fulfill({ json: QMT_ONLINE }))
    await page.setViewportSize({ width, height: 600 })
    await page.goto('/app/services')
    const qmt = page.getByTestId('stat-qmt')
    await expect(qmt).toBeVisible()
    await expect(qmt).toContainText('在线')
    // 页面里层级再高的 sticky 元素（如 antd 固定列 z-index 10/11）也不能画到顶栏上
    await page.evaluate(() => {
      const el = document.createElement('div')
      el.id = 'qs-probe'
      Object.assign(el.style, { position: 'sticky', top: '0', zIndex: '9999', height: '400px', background: 'red' })
      document.querySelector('.qs-content')!.prepend(el)
    })
    await page.evaluate(() => window.scrollTo(0, 0))
    for (const id of ['live-pill', 'kill-pill', 'stat-qmt']) {
      const covered = await page.evaluate((testId) => {
        const box = document.querySelector(`[data-testid="${testId}"]`)!.getBoundingClientRect()
        const hit = document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)
        return hit?.closest('#qs-probe') !== null
      }, id)
      expect(covered, `${id} covered by page content`).toBe(false)
    }
    // 顶栏不撑出横向滚动
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
  })
}

test('sidebar scrolls to the last ops entry and it is clickable at 1000x600', async ({ page }) => {
  await mockApi(page)
  await page.setViewportSize({ width: 1000, height: 600 })
  await page.goto('/app/services')
  const item = page.locator('.ant-layout-sider .ant-menu-item', { hasText: '发布与版本' })
  await page.locator('.ant-layout-sider').evaluate((el) => { el.scrollTop = el.scrollHeight })
  const clickable = await item.evaluate((el) => {
    const b = el.getBoundingClientRect()
    return el.contains(document.elementFromPoint(b.x + b.width / 2, b.y + b.height / 2))
  })
  expect(clickable, '发布与版本 hidden behind the collapse trigger').toBe(true)
  await item.click()
  await expect(page).toHaveURL(/\/app\/releases/)
})
