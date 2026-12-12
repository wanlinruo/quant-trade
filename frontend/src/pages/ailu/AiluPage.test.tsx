import { render, screen } from '@testing-library/react'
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
    champion_pools: [
      {
        slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
        pool: 'continuation', entry_mode: 'overnight_limit_queue', exit_policy: 'two_stage_limit_hold',
        model_id: 'cont_h120', target_session: '2026-12-04',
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
        checklist: ['核对晚间公告'],
      },
      {
        slot_key: 'first_board:auction_limit_gate:next_open',
        pool: 'first_board', entry_mode: 'auction_limit_gate', exit_policy: 'next_open',
        model_id: 'fb_h120', target_session: '2026-12-04',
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
        checklist: ['核对晚间公告'],
      },
    ],
    standings: [{
      slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
      model_id: 'cont_h120', role: 'champion', pool: 'continuation', entry_mode: 'overnight_limit_queue',
      exit_policy: 'two_stage_limit_hold', settled_sessions: 0, min_sessions_required: 60,
      settled_fills: 0, min_fills_required: 30, cum_return: null, max_drawdown: null,
      sharpe: null, brier_fill: null, brier_close: null, latest_drift_psi: 0.084, proposal_status: null,
    }],
    equity_series: [],
    monitor_series: [{
      prediction_date: '2026-12-03', slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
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
      cum_return: null, max_drawdown: null, sharpe: null, brier_fill: null, brier_close: null,
      latest_drift_psi: null, proposal_status: null,
    },
    {
      slot_key: 'continuation:intraday_broken_reseal_0925:two_stage_limit_hold_next_min',
      model_id: 'cont_route_b_m95_top5', role: 'challenger' as const, pool: 'continuation' as const,
      entry_mode: 'intraday_broken_reseal_0925' as const, exit_policy: 'two_stage_limit_hold_next_min' as const,
      settled_sessions: 0, min_sessions_required: 60, settled_fills: 0, min_fills_required: 30,
      cum_return: null, max_drawdown: null, sharpe: null, brier_fill: null, brier_close: null,
      latest_drift_psi: null, proposal_status: null,
    },
    {
      slot_key: 'continuation:intraday_broken_reseal_0925:two_stage_limit_hold_next_min',
      model_id: 'cont_route_b_m95_top3', role: 'champion' as const, pool: 'continuation' as const,
      entry_mode: 'intraday_broken_reseal_0925' as const, exit_policy: 'two_stage_limit_hold_next_min' as const,
      settled_sessions: 0, min_sessions_required: 60, settled_fills: 0, min_fills_required: 30,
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
