import { stockResponse } from './stockFixture'
import { sectorResponse } from './sectorFixture'
import type { Page } from '@playwright/test'
import market from './fixtures/market.json' with { type: 'json' }
import ailuArena from './fixtures/ailu-arena.json' with { type: 'json' }
import board from './fixtures/board.json' with { type: 'json' }
import boardSeries from './fixtures/board-series.json' with { type: 'json' }
import boardRelay from './fixtures/board-relay.json' with { type: 'json' }
import boardSentiment from './fixtures/board-sentiment.json' with { type: 'json' }
import strategies from './fixtures/strategies.json' with { type: 'json' }
import strategy from './fixtures/strategy.json' with { type: 'json' }
import backtests from './fixtures/backtests.json' with { type: 'json' }
import backtest from './fixtures/backtest.json' with { type: 'json' }
import researchJobs from './fixtures/research-jobs.json' with { type: 'json' }
import dOverview from './fixtures/data-overview.json' with { type: 'json' }
import dTables from './fixtures/data-tables.json' with { type: 'json' }
import dTable from './fixtures/data-table.json' with { type: 'json' }
import dSample from './fixtures/data-sample.json' with { type: 'json' }
import dCatalog from './fixtures/data-catalog.json' with { type: 'json' }
import dMetric from './fixtures/data-metric.json' with { type: 'json' }
import dQuality from './fixtures/data-quality.json' with { type: 'json' }
import dRule from './fixtures/data-rule.json' with { type: 'json' }
import alerts from './fixtures/alerts.json' with { type: 'json' }
import trading from './fixtures/trading.json' with { type: 'json' }
import dataArrival from './fixtures/data-arrival.json' with { type: 'json' }
import operations from './fixtures/operations.json' with { type: 'json' }
import today from './fixtures/today.json' with { type: 'json' }

const CLEAR = {
  schema_version: 1, checked_at: '2026-11-17T10:40:00+08:00',
  kill: { state: 'clear', label: '未触发', message: '', sources: [] },
  live: { state: 'trading', label: '实盘运行' }, agent_heartbeat_at: '2026-11-17T10:39:58+08:00',
  qmt: null, alerts_open: null, missing: { qmt: '后续计划接入', alerts_open: '后续计划接入' },
}

/** 所有页面接口的生产形状夹具；e2e 用例共用。 */
export async function mockApi(page: Page) {
  await page.route('**/api/app/stock?*', r => {
    const q = new URL(r.request().url()).searchParams
    return r.fulfill({ json: stockResponse(q.get('symbol') ?? '', q.get('day') ?? '') })
  })
  await page.route('**/healthz', (r) => r.fulfill({ json: { status: 'ok' } }))
  await page.route('**/api/app/shell/status', (r) => r.fulfill({ json: CLEAR }))
  await page.route('**/api/app/news*', r => r.fulfill({ json: { schema_version: 1, reason: '资讯源尚未配置' } }))
  await page.route('**/api/app/sector?*', r => {
    const params = new URL(r.request().url()).searchParams
    const requested = params.get('day')!
    const days = ['2026-12-18', '2026-12-17']
    const selected = requested === 'latest' ? days[0] : requested
    const result = sectorResponse(selected)
    return r.fulfill({ json: params.get('view') === 'review'
      ? { schema_version: 2, days, requested, selected_day: selected, result } : result })
  })
  await page.route('**/api/app/market', (r) => r.fulfill({ json: market }))
  await page.route('**/api/app/ailu/arena/briefing*', (r) => r.fulfill({ json: ailuArena }))
  await page.route('**/api/app/ailu/arena/error-ledger*', (r) => r.fulfill({
    json: {
      schema_version: 1, state: 'empty', message: '窗口内尚无完整结算交易日',
      slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
      model_id: 'cont_h120', lookback_days: 20, settled_days: 0,
      worst_selected_losses_top5: [], missed_topk_winners_top5: [], no_trade_audits: [],
    },
  }))
  await page.route('**/api/app/board/series*', (r) => r.fulfill({ json: boardSeries }))
  await page.route('**/api/app/data/arrival', (r) => r.fulfill({ json: dataArrival }))
  await page.route('**/api/app/board/relay', (r) => r.fulfill({ json: boardRelay }))
  await page.route('**/api/app/board/sentiment', (r) => r.fulfill({ json: boardSentiment }))
  await page.route(/\/api\/app\/board(\?.*)?$/, (r) => r.fulfill({ json: board }))
  await page.route('**/api/app/strategies', (r) => r.fulfill({ json: strategies }))
  await page.route('**/api/app/strategies/*', (r) => r.fulfill({ json: strategy }))
  await page.route('**/api/app/backtests', (r) => r.fulfill({ json: backtests }))
  await page.route('**/api/app/backtests/*', (r) => r.fulfill({ json: backtest }))
  await page.route('**/api/app/research-jobs', (r) => r.fulfill({ json: researchJobs }))
  await page.route(/\/api\/app\/alerts(\?.*)?$/, (r) => r.fulfill({ json: alerts }))
  await page.route('**/api/app/data/overview', (r) => r.fulfill({ json: dOverview }))
  await page.route(/\/api\/app\/data\/tables(\?.*)?$/, (r) => r.fulfill({ json: dTables }))
  await page.route('**/api/app/data/tables/*/sample', (r) => r.fulfill({ json: dSample }))
  await page.route(/\/api\/app\/data\/tables\/[^/]+$/, (r) => r.fulfill({ json: dTable }))
  await page.route(/\/api\/app\/data\/catalog(\?.*)?$/, (r) => r.fulfill({ json: dCatalog }))
  await page.route(/\/api\/app\/data\/catalog\/[^/?]+$/, (r) => r.fulfill({ json: dMetric }))
  await page.route('**/api/app/data/quality', (r) => r.fulfill({ json: dQuality }))
  await page.route('**/api/app/data/quality/rules/*', (r) => r.fulfill({ json: dRule }))
  await page.route(/\/api\/app\/trading\/live(\?.*)?$/, (r) => r.fulfill({ json: trading.live }))
  await page.route(/\/api\/app\/trading\/orders(\?.*)?$/, (r) => r.fulfill({ json: trading.orders }))
  await page.route(/\/api\/app\/trading\/reconciliation(\?.*)?$/, (r) => r.fulfill({ json: trading.reconciliation }))
  await page.route(/\/api\/app\/trading\/runs(\?.*)?$/, (r) => r.fulfill({ json: trading.runs }))
  await page.route(/\/api\/app\/trading\/paper$/, (r) => r.fulfill({ json: trading.paperAccounts }))
  await page.route(/\/api\/app\/trading\/paper\/[^/?]+(\?.*)?$/, (r) => r.fulfill({ json: trading.paper }))
  await page.route(/\/api\/app\/operations\/services(\?.*)?$/, (r) => r.fulfill({ json: operations.services }))
  await page.route('**/api/app/operations/nodes', (r) => r.fulfill({ json: operations.nodes }))
  await page.route('**/api/app/operations/releases', (r) => r.fulfill({ json: operations.releases }))
  await page.route(/\/api\/app\/today(\?.*)?$/, (r) => r.fulfill({ json: today }))
}
