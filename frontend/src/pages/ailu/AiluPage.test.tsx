import { Reading } from '../stock/journey'
import { fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, test, vi } from 'vitest'
import type { ArenaBoard } from '../../api/ailu'
import { AiluPage, NOTICE } from './AiluPage'

vi.mock('../../page/EChart', () => ({
  EChart: () => <div data-testid="chart" />,
}))

function arenaFixture(overrides: Partial<ArenaBoard> = {}): ArenaBoard {
  return {
    schema_version: 1,
    state: 'ready',
    message: '已加载 2026-12-03 隔夜简报与赛马场只读视图',
    historical: false,
    prediction_date: '2026-12-03',
    overall_action: 'TRADE',
    sentiment_regime: 'neutral',
    replayed_at: null,
    selected_model_id: null,
    selected_model_role: null,
    selected_model_slot_key: null,
    selected_model_missing_reason: null,
    champion_pools: [
      {
        slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
        pool: 'continuation', entry_mode: 'overnight_limit_queue', exit_policy: 'two_stage_limit_hold',
        model_id: 'cont_h120', model_role: 'champion', target_session: '2026-12-04',
        sentiment_regime: 'neutral', action: 'TRADE', suggested_position_scale: 0.5,
        recent_20d_drawdown: null, drift_psi: 0.084, eligible_count: 48, frontier_count: 1,
        gate_thresholds: { min_fill_prob: 0.2, min_utility: 0.002, max_tail_loss: 0.06, max_picks_per_day: 3 },
        selected_cards: [{
          rank: 1, symbol: '002156.SZ', name: '通富微电', name_is_fallback: false, sw_l1_name: '半导体', pool_tier: 'main',
          p_fill: 0.52, expected_net_return: 0.021, q10_return: -0.032, p_close: 0.317,
          utility: 0.013, disagreement_std: 0.018, uncertainty_level: 'low',
          attribution_method: 'lightgbm_treeshap', attribution_scope: 'primary_expert',
          positive_drivers: [{ feature: '封单强度', contribution: 0.14 }],
          negative_drivers: [{ feature: '换手率', contribution: -0.05 }],
        }],
        candidate_points: [{
          symbol: '002156.SZ', name: '通富微电', p_fill: 0.52, utility: 0.013,
          expected_net_return: 0.021, q10_return: -0.032,
          selected: true, gate_passed: true, filter_reason: '',
        }],
        checklist: ['复核晚间公告'],
        comparable_window_start: null,
        comparable_window_end: null,
        comparable_sessions: 0,
        active_model_count: 1,
      },
      {
        slot_key: 'first_board:auction_limit_gate:next_open',
        pool: 'first_board', entry_mode: 'auction_limit_gate', exit_policy: 'next_open',
        model_id: 'fb_h120', model_role: 'champion', target_session: '2026-12-04',
        sentiment_regime: 'neutral', action: 'TRADE', suggested_position_scale: 0.5,
        recent_20d_drawdown: null, drift_psi: 0.062, eligible_count: 30, frontier_count: 1,
        gate_thresholds: { min_fill_prob: 0.2, min_utility: 0.002, max_tail_loss: 0.06, max_picks_per_day: 3 },
        selected_cards: [{
          rank: 1, symbol: '002371.SZ', name: '北方华创', name_is_fallback: false, sw_l1_name: '半导体', pool_tier: 'main',
          p_fill: 0.61, expected_net_return: 0.018, q10_return: -0.028, p_close: 0.265,
          utility: 0.011, disagreement_std: 0.015, uncertainty_level: 'low',
          attribution_method: 'lightgbm_treeshap', attribution_scope: 'primary_expert',
          positive_drivers: [{ feature: '竞价强度', contribution: 0.11 }],
          negative_drivers: [],
        }],
        candidate_points: [{
          symbol: '002371.SZ', name: '北方华创', p_fill: 0.61, utility: 0.011,
          expected_net_return: 0.018, q10_return: -0.028,
          selected: true, gate_passed: true, filter_reason: '',
        }],
        checklist: ['复核晚间公告'],
        comparable_window_start: null,
        comparable_window_end: null,
        comparable_sessions: 0,
        active_model_count: 1,
      },
    ],
    standings: [{
      slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
      model_id: 'cont_h120', role: 'champion', pool: 'continuation', entry_mode: 'overnight_limit_queue',
      exit_policy: 'two_stage_limit_hold', settled_sessions: 0, min_sessions_required: 60,
      settled_fills: 0, min_fills_required: 30,
      settled_start: null, settled_end: null, comparable_sessions_vs_champion: null,
      cum_return: null, max_drawdown: null,
      sharpe: null, brier_fill: null, brier_close: null, latest_drift_psi: 0.084, proposal_status: null,
    }],
    equity_series: [],
    monitor_series: [{
      prediction_date: '2026-12-03', slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
      model_id: 'cont_h120',
      sentiment_regime: 'neutral', action: 'TRADE', suggested_position_scale: 0.5, drift_psi: 0.084,
    }],
    sector_overlaps: [{ sw_l1_name: '半导体', slots: ['continuation:...', 'first_board:...'], symbols: ['002156.SZ', '002371.SZ'] }],
    history: [{ prediction_date: '2026-12-03', target_session: '2026-12-04', sentiment_regime: 'neutral', action: 'TRADE', selected_count: 2 }],
    ...overrides,
  }
}

beforeEach(() => { history.replaceState(null, '', '/app/ailu') })
afterEach(() => { vi.unstubAllGlobals() })

test('ailu defaults directly to arena view without legacy shadow or research tabs', async () => {
  const urls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    urls.push(String(url))
    return new Response(JSON.stringify(arenaFixture()), { status: 200 })
  }))
  render(<AiluPage />)
  expect(screen.getByText(NOTICE)).toBeInTheDocument()
  expect(await screen.findByText(/跨池行业集中度提示/)).toBeInTheDocument()
  expect(screen.queryByText('今日影子榜单')).not.toBeInTheDocument()
  expect(screen.queryByText('研究回测')).not.toBeInTheDocument()
  expect(urls.every((u) => u.includes('/api/app/ailu/arena/'))).toBe(true)
  expect(screen.getAllByText('通富微电').length).toBeGreaterThanOrEqual(1)
  await userEvent.click(screen.getByText(/首板反包 · 竞价达标/))
  expect(await screen.findAllByText('北方华创')).toBeTruthy()
})

test.each(['shadow', 'research'])('legacy ?tab=%s bookmark silently renders arena view', async (legacyTab) => {
  history.replaceState(null, '', `/app/ailu?tab=${legacyTab}&day=2026-12-03`)
  const urls: string[] = []
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    urls.push(String(url))
    return new Response(JSON.stringify(arenaFixture()), { status: 200 })
  }))
  render(<AiluPage />)
  expect(await screen.findByText(/预测 2026-12-03/)).toBeInTheDocument()
  expect(urls.some((u) => u.includes('/api/app/ailu/arena/briefing?day=2026-12-03'))).toBe(true)
  expect(urls.some((u) => u.includes('/ailu/shadow') || u.includes('/ailu/research'))).toBe(false)
})

test.each([
  ['empty', '暂无快照'],
  ['unavailable', '未启用'],
  ['failed', '读取失败'],
] as const)('ailu arena non-ready state %s shows clear status and keeps notice', async (state, label) => {
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(arenaFixture({ state, message: `状态 ${state}`, champion_pools: [] })), { status: 200 }),
  ))
  render(<AiluPage />)
  expect(screen.getByText(NOTICE)).toBeInTheDocument()
  expect(await screen.findByText(new RegExp(label))).toBeInTheDocument()
})

test('multi-slot standings show Route B models with Chinese labels and no false tag on historical day', async () => {
  const multiStandings = [
    {
      slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
      model_id: 'cont_overnight_no_vsc', role: 'challenger' as const, pool: 'continuation' as const,
      entry_mode: 'overnight_limit_queue' as const, exit_policy: 'two_stage_limit_hold' as const,
      settled_sessions: 0, min_sessions_required: 60, settled_fills: 0, min_fills_required: 30,
      settled_start: null, settled_end: null, comparable_sessions_vs_champion: 0,
      cum_return: null, max_drawdown: null, sharpe: null, brier_fill: null, brier_close: null,
      latest_drift_psi: null, proposal_status: null,
    },
    {
      slot_key: 'continuation:intraday_broken_reseal_0925:two_stage_limit_hold_next_min',
      model_id: 'cont_route_b_m95_top5', role: 'challenger' as const, pool: 'continuation' as const,
      entry_mode: 'intraday_broken_reseal_0925' as const, exit_policy: 'two_stage_limit_hold_next_min' as const,
      settled_sessions: 0, min_sessions_required: 60, settled_fills: 0, min_fills_required: 30,
      settled_start: null, settled_end: null, comparable_sessions_vs_champion: 0,
      cum_return: null, max_drawdown: null, sharpe: null, brier_fill: null, brier_close: null,
      latest_drift_psi: null, proposal_status: null,
    },
    {
      slot_key: 'continuation:intraday_broken_reseal_0925:two_stage_limit_hold_next_min',
      model_id: 'cont_route_b_m95_top3', role: 'champion' as const, pool: 'continuation' as const,
      entry_mode: 'intraday_broken_reseal_0925' as const, exit_policy: 'two_stage_limit_hold_next_min' as const,
      settled_sessions: 0, min_sessions_required: 60, settled_fills: 0, min_fills_required: 30,
      settled_start: null, settled_end: null, comparable_sessions_vs_champion: null,
      cum_return: null, max_drawdown: null, sharpe: null, brier_fill: null, brier_close: null,
      latest_drift_psi: null, proposal_status: null,
    },
  ]

  // Latest view (!historical): Route B models visible with Chinese labels and 当前日暂无简报 tag
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(arenaFixture({
      historical: false,
      champion_pools: [arenaFixture().champion_pools[0]],
      standings: multiStandings,
    })), { status: 200 }),
  ))
  const { unmount } = render(<AiluPage />)
  expect(await screen.findByText('cont_route_b_m95_top3')).toBeInTheDocument()
  expect(screen.getByText('cont_route_b_m95_top5')).toBeInTheDocument()
  expect(screen.getAllByText(/09:25 竞价·分歧回封 · 两阶段留强去弱（次分钟退出）/).length).toBe(2)
  expect(screen.getAllByText('当前日暂无简报').length).toBe(2)
  unmount()

  // Historical view (historical: true): must NOT show 当前日暂无简报 tag
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(arenaFixture({
      historical: true,
      champion_pools: [arenaFixture().champion_pools[0]],
      standings: multiStandings,
    })), { status: 200 }),
  ))
  render(<AiluPage />)
  expect(await screen.findByText('cont_route_b_m95_top3')).toBeInTheDocument()
  expect(screen.queryByText('当前日暂无简报')).not.toBeInTheDocument()
})

test('ailu unifies shadow simulation wording, scale factor, sample insufficiency, comparable window and replay marker', async () => {
  // NO_TRADE + 多模型槽位含 0 日新 Challenger + 事后重评 + 历史回看
  const noTradePool = {
    ...arenaFixture().champion_pools[0],
    action: 'NO_TRADE' as const,
    suggested_position_scale: 0,
    selected_cards: [],
    comparable_window_start: null,
    comparable_window_end: null,
    comparable_sessions: 0,
    active_model_count: 2,
  }
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(arenaFixture({
      historical: true,
      overall_action: 'NO_TRADE',
      replayed_at: '2026-12-04T07:30:00+00:00',
      champion_pools: [noTradePool],
      standings: [
        {
          ...arenaFixture().standings[0],
          settled_sessions: 5,
          settled_start: '2026-11-27',
          settled_end: '2026-12-03',
          comparable_sessions_vs_champion: null,
        },
        {
          ...arenaFixture().standings[0],
          model_id: 'cont_challenger_new',
          role: 'challenger' as const,
          settled_sessions: 0,
          settled_start: null,
          settled_end: null,
          comparable_sessions_vs_champion: 0,
        },
      ],
    })), { status: 200 }),
  ))
  const { unmount } = render(<AiluPage />)
  expect(await screen.findByText(/NO_TRADE · 影子仿真未入选/)).toBeInTheDocument()
  const text = document.body.textContent ?? ''
  expect(text).toContain('仿真仓位缩放系数')
  expect(text).toContain('0.00×')
  expect(text).toContain('非账户绝对仓位')
  expect(text).toContain('样本不足，尚无法评价模型表现')
  expect(text).toContain('同槽位全员共同可比 0 日（含未结算新模型或区间无重叠，共 2 个活跃模型）')
  expect(text).toContain('事后重评快照')
  expect(text).toContain('15:30')
  expect(text).toContain('非 2026-12-03 历史当日 PIT')
  // 负例：绝不能出现实盘指令或建议空仓/建议仓位措辞
  for (const forbidden of ['建议空仓', '建议仓位', '允许按门控参与', '控制单主线总仓位', '触发介入']) {
    expect(text).not.toContain(forbidden)
  }
  unmount()

  // 历史退役槽位（active_model_count === 0）不得误标为单模型槽位
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(arenaFixture({
      historical: true,
      champion_pools: [{ ...noTradePool, active_model_count: 0, comparable_sessions: 0 }],
      standings: [],
    })), { status: 200 }),
  ))
  const retiredView = render(<AiluPage />)
  expect(await screen.findByText(/当前槽位无活跃模型/)).toBeInTheDocument()
  expect(document.body.textContent ?? '').not.toContain('单模型槽位')
  retiredView.unmount()

  // TRADE 态也不呈现为实盘指令，且无重评时标明原始盘后快照
  vi.stubGlobal('fetch', vi.fn(async () =>
    new Response(JSON.stringify(arenaFixture()), { status: 200 }),
  ))
  render(<AiluPage />)
  expect(await screen.findByText(/TRADE · 影子仿真入选/)).toBeInTheDocument()
  const tradeText = document.body.textContent ?? ''
  expect(tradeText).toContain('0.50×')
  expect(tradeText).toContain('原始盘后快照（当前无事后重评记录）')
  for (const forbidden of ['建议空仓', '建议仓位', '允许按门控参与', '控制单主线总仓位']) {
    expect(tradeText).not.toContain(forbidden)
  }
})

test('ailu allows clicking leaderboard model to switch view, shows retired tag, and preserves leaderboard on missing snapshot', async () => {
  const urls: string[] = []
  const base = arenaFixture({
    champion_pools: [{
      ...arenaFixture().champion_pools[0],
      model_id: 'cont_legacy_retired',
      model_role: 'retired',
    }],
    standings: [
      { ...arenaFixture().standings[0], model_id: 'cont_route_b_top3', role: 'champion' },
      { ...arenaFixture().standings[0], model_id: 'cont_challenger_1', role: 'challenger' },
    ],
  })
  const challengerBoard = arenaFixture({
    prediction_date: '2026-12-14',
    selected_model_id: 'cont_challenger_1',
    selected_model_role: 'challenger',
    selected_model_slot_key: base.champion_pools[0].slot_key,
    champion_pools: [{
      ...arenaFixture().champion_pools[0],
      model_id: 'cont_challenger_1',
      model_role: 'challenger',
    }],
    standings: base.standings,
  })
  const missingBoard = arenaFixture({
    selected_model_id: 'cont_route_b_top3',
    selected_model_role: 'champion',
    selected_model_slot_key: base.champion_pools[0].slot_key,
    selected_model_missing_reason: '模型 cont_route_b_top3 尚未产生首份预测快照',
    champion_pools: [],
    standings: base.standings,
  })

  vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
    const url = String(input)
    urls.push(url)
    if (url.includes('model_id=cont_challenger_1')) {
      return new Response(JSON.stringify(challengerBoard), { status: 200 })
    }
    if (url.includes('model_id=cont_route_b_top3')) {
      return new Response(JSON.stringify(missingBoard), { status: 200 })
    }
    return new Response(JSON.stringify(base), { status: 200 })
  }))

  window.history.replaceState(null, '', '/app/ailu')
  const { unmount } = render(<AiluPage />)

  // 1) 默认视图展示已退役模型标签
  expect((await screen.findAllByText('已退役')).length).toBeGreaterThanOrEqual(1)

  // 2) 点击排行榜里的 Challenger 行切换视图
  fireEvent.click(await screen.findByText('cont_challenger_1'))
  expect((await screen.findAllByText(/Challenger 视角/)).length).toBeGreaterThanOrEqual(1)
  expect(urls.some((u) => u.includes('/api/app/ailu/arena/briefing?model_id=cont_challenger_1'))).toBe(true)

  // 3) 点击尚无快照的 Champion 行：展示明确空状态，且排行榜依然保留可继续点击
  fireEvent.click(screen.getByText('cont_route_b_top3'))
  expect(await screen.findByText('模型 cont_route_b_top3 尚未产生首份预测快照')).toBeInTheDocument()
  expect(screen.getByText('cont_challenger_1')).toBeInTheDocument()

  // 4) 点击「切回现役主模型」清除 model_id
  const backBtns = screen.getAllByRole('button', { name: '切回现役主模型' })
  fireEvent.click(backBtns[0])
  expect((await screen.findAllByText('已退役')).length).toBeGreaterThanOrEqual(1)
  expect(window.location.search).not.toContain('model_id=')
  unmount()
})

test('入选股研究绑定预测日，不使用目标日', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(arenaFixture()))))
  render(<AiluPage />)
  fireEvent.click(await screen.findByText('查看个股研究 →'))
  expect(location.pathname + location.search).toBe('/app/stock?symbol=002156.SZ&day=2026-12-03')
})

test('不得从回退的模型池打开研究', async () => {
  history.replaceState(null, '', '/app/ailu?model_id=missing')
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(arenaFixture({ selected_model_id: 'missing' })))))
  render(<AiluPage />)
  await screen.findByText(/跨池行业集中度提示/)
  expect(screen.queryByText('查看个股研究 →')).toBeNull()
})

test('返回研究来源时提示跨日，失败状态优先于旧简报', async () => {
  let data = arenaFixture()
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(data))))
  const view = (reading: boolean) => <Reading.Provider value={reading}><AiluPage /></Reading.Provider>
  const { rerender } = render(view(false))
  fireEvent.click(await screen.findByText('查看个股研究 →'))
  rerender(view(true))
  history.replaceState(null, '', '/app/ailu')
  data = arenaFixture({ prediction_date: '2026-12-04' })
  rerender(view(false))
  expect(await screen.findByText(/榜单已变化/)).toBeVisible()
  rerender(view(true))
  data = arenaFixture({ state: 'failed', champion_pools: [], message: '样本不可用' })
  rerender(view(false))
  expect(await screen.findByText('样本不可用')).toBeVisible()
  expect(screen.queryByText(/榜单已变化/)).toBeNull()
})
