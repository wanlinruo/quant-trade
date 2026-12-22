import { expect, test } from '@playwright/test'
import { mockApi } from './mocks'
import strategy from './fixtures/strategy.json' with { type: 'json' }
import backtests from './fixtures/backtests.json' with { type: 'json' }
import backtest from './fixtures/backtest.json' with { type: 'json' }

const mode = 'continuous_0932'
const id = 'r32-0123456789abcdef'

test('研究入口默认关闭，启用后每次打开仍默认 09:31，确认内容与入队一致', async ({ page }) => {
  await mockApi(page)
  let enabled = false
  const sent: unknown[] = []
  const parameters = [...strategy.parameters,
    { ...strategy.parameters[0], name: 'auction_at', type: 'string', default: '09:25:10' },
    { ...strategy.parameters[0], name: 'require_auction_volume', type: 'bool', default: false },
  ]
  await page.route('**/api/app/strategies/*', r => r.fulfill({ json: {
    ...strategy, parameters, research_0932_enabled: enabled,
    backtest_coverage: { minute_start: '2025-01-01', minute_end: '2026-12-01', checkpoint_requires_minute: false },
  } }))
  await page.route('**/api/app/backtests', r => {
    if (r.request().method() === 'POST') {
      sent.push(r.request().postDataJSON())
      return r.fulfill({ json: { id } })
    }
    return r.fulfill({ json: backtests })
  })
  await page.goto('/app/strategies?id=' + strategy.id)
  const open = page.getByRole('button', { name: '用此版本回测' })
  await open.click()
  const dialog = page.getByRole('dialog').first()
  const select = dialog.locator('.ant-select').first()
  await select.click()
  const option = page.locator('.ant-select-item-option').filter({ hasText: '09:32' })
  await expect(page.locator('.ant-select-item-option').filter({ hasText: '09:31' })).toBeVisible()
  await expect(option).toHaveCount(0)
  enabled = true
  await page.reload()
  await open.click()
  await dialog.getByLabel('开始日期').fill('2025-01-01')
  await dialog.getByLabel('结束日期').fill('2026-12-01')
  await select.click()
  await option.click()
  await expect(dialog.getByTestId('bt-minute-coverage')).toBeVisible()
  await expect(dialog).toContainText('仅供研究')
  await dialog.getByRole('button', { name: /取\s*消/ }).click()
  await open.click()
  await expect(select).toContainText('09:31')
  await select.click()
  await option.click()
  await dialog.getByRole('button', { name: '提交回测' }).click()
  const confirm = page.getByRole('dialog').last()
  for (const text of ['09:32', '09:25:10', '选股未要求竞价量', '实盘档位费用', '100000']) {
    await expect(confirm).toContainText(text)
  }
  await confirm.getByRole('button', { name: /确\s*认/ }).click()
  await expect(page).toHaveURL('/app/backtest?id=' + id)
  expect(sent).toEqual([expect.objectContaining({
    strategy_id: strategy.id, entry_fill: mode, cash: 100000, jq_compat: false,
    start: '2025-01-01', end: '2026-12-01',
    params: expect.objectContaining({ auction_at: '09:25:10', require_auction_volume: false }),
  })])
})

test('默认选择常规报告，指定研究报告显示独立用途', async ({ page }) => {
  await mockApi(page)
  const ordinary = { ...backtests.rows[0], status: 'succeeded', has_report: true }
  const research = { ...ordinary, id, entry_fill_mode: mode, status: 'research_completed' }
  await page.route('**/api/app/backtests', r => r.fulfill({ json: { ...backtests, rows: [research, ordinary] } }))
  await page.route('**/api/app/backtests/' + id, r => r.fulfill({ json: {
    ...backtest, summary: { ...backtest.summary, entry_fill_mode: mode, execution_model: 'continuous-canonical-0932-v1' },
  } }))
  const loaded = page.waitForResponse(r => r.url().endsWith('/api/app/backtests/' + ordinary.id))
  await page.goto('/app/backtest')
  await loaded
  await expect(page.getByTestId('bt-meta-bar')).toBeVisible()
  await page.goto('/app/backtest?id=' + id)
  await expect(page.getByText('研究完成 · 09:32 近似研究')).toBeVisible()
  await expect(page.getByTestId('bt-meta-bar')).toContainText('continuous-canonical-0932-v1')
  await expect(page.getByText(/不能用于创建模拟账户/)).toBeVisible()
})
