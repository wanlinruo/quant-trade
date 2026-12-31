import { kplResponse } from './kplFixture'
import { stockResponse } from './stockFixture'
import { sectorResponse } from './sectorFixture'
import type { Page } from '@playwright/test'
import market from './fixtures/market.json' with { type: 'json' }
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
  await page.route('**/api/app/ailu/workbench*', r =>
    r.fulfill({ json: kplResponse(new URL(r.request().url()).searchParams) }))
  await page.route('**/api/app/ailu/overview*', (r) => r.fulfill({
    json: {
      schema_version: 2,
      stage: 'settled',
      message: '20:10 已完成盘后盲测结算与对账',
      book: 'expanded',
      session: '2026-09-11',
      available_days: ['2026-09-11', '2026-09-10'],
      frozen_at: '2026-09-11T09:00:11+08:00',
      updated_at: '2026-09-11T20:10:05+08:00',
      chain_verified: true,
      chain_message: 'PASS',
      theme_source: 'full_market_settle',
      degraded: false,
      hot_threshold: 1280,
      sentiment: { regime: 'strong', max_exposure: 0.9, max_slots: 3, per_slot_budget: 0.3, n_zt: 62, n_zb: 18, n_dt: 4, zb_rate: 0.225 },
      funnel_steps: [
        { id: 1, step: '① 监控池', count: 242, pass_count: 68, drop_count: 174, desc: '昨日涨停 + T-1 高人气池', rule: '规则1' },
        { id: 2, step: '② 静态量比排雷', count: 68, pass_count: 21, drop_count: 47, desc: '剔除一字与爆量坑', rule: '规则2' },
        { id: 3, step: '③ 09:20→25 微观', count: 21, pass_count: 5, drop_count: 16, desc: '不可撤单期拉升', rule: '规则3' },
        { id: 4, step: '④ Top5主线+人气', count: 5, pass_count: 3, drop_count: 2, desc: 'Top5 主线 & hot ≥ 1280', rule: '规则4' },
        { id: 5, step: '⑤ 最终执行买入', count: 1, pass_count: 1, drop_count: 0, desc: 'strong 档位上限 3 槽', rule: '规则5' },
      ],
      top_themes: [
        { code: 'PCB', name: 'PCB / AI硬件', score: 14, yiziban_count: 3, strong_count: 5, leader_text: '先锋：沪电股份(一字)' },
      ],
      current_signals: [
        { symbol: '000823.SZ', name: '超声电子', stage_reached: 5, passed_final: true, status: 'buy', theme_code: 'PCB', theme_name: 'PCB / AI硬件', open_pct: 4.21, bid_amt_ratio_pct: 8.6, rel_slope: 0.245, rel_tail: 0.05, hot_num: 4820, buy_price: 18.26, reason: '绿灯买入 #1', drop_note: '通过全部5层' },
      ],
      all_pool: [
        { symbol: '000823.SZ', name: '超声电子', stage_reached: 5, passed_final: true, status: 'buy', theme_code: 'PCB', theme_name: 'PCB / AI硬件', open_pct: 4.21, bid_amt_ratio_pct: 8.6, rel_slope: 0.245, rel_tail: 0.05, hot_num: 4820, buy_price: 18.26, reason: '绿灯买入 #1', drop_note: '通过全部5层' },
      ],
      equity_curve: [
        { session: '2026-09-11', expanded_cum_return: 0.0842, zt_only_cum_return: 0.0501, bench_regime_cum_return: -0.1087, bench_mkt_cum_return: -0.1674 },
      ],
      gate: { settled_days: 24, min_days: 60, closed_trades: 41, min_trades: 50, cum_return: 0.0842, excess_vs_regime: 0.1929, max_drawdown: 0.0615, profit_factor: 1.46, win_rate: 0.462 },
      live_reconcile: null,
    },
  }))
  await page.route('**/api/app/ailu/ledger*', (r) => r.fulfill({
    json: { book: 'expanded', chain_verified: true, chain_message: 'PASS', total_trades: 0, open_count: 0, win_count: 0, loss_count: 0, trades: [] },
  }))
  await page.route('**/api/app/ailu/tick-trace*', (r) => r.fulfill({
    json: {
      schema_version: 2, book: 'expanded',
      session: '2026-09-11', symbol: '000823.SZ', name: '超声电子', found: true,
      points: [{ t: '09:15:00', price: 17.8, vol: 1200 }, { t: '09:20:00', price: 17.95, vol: 2500 }, { t: '09:25:00', price: 18.26, vol: 6800 }],
      brothers: ['沪电股份 (+10.00% · 一字助攻)'],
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
