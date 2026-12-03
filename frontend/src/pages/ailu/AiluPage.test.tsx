import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { EChartsOption } from '../../page/EChart'
import { AiluPage } from './AiluPage'
import { research, shadow } from './fixtures'
import type { ShadowBoard } from '../../api/ailu'

const options: EChartsOption[] = []
let onChartClick: ((p: unknown) => void) | undefined
vi.mock('../../page/EChart', () => ({
  EChart: ({ option, onClick }: { option: EChartsOption; onClick?: (p: unknown) => void }) => { options.push(option); if (onClick) onChartClick = onClick; return <div data-testid="echart" /> },
}))

function mockFetch(sh: unknown, rs: unknown = research()) {
  const f = vi.fn(async (url: string) => new Response(JSON.stringify(String(url).includes('research') ? rs : sh), { status: 200 }))
  vi.stubGlobal('fetch', f)
  return f
}

beforeEach(() => { options.length = 0; history.replaceState(null, '', '/app/ailu') })
afterEach(() => { vi.unstubAllGlobals() })

test('ailu always shows the not-a-trading-signal notice', async () => {
  mockFetch(shadow({ state: 'unavailable', message: '影子榜单数据源未配置', snapshot: null, history: [] }))
  render(<AiluPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('影子榜单数据源未配置')
  expect(screen.getByText('不是交易信号，不进入实盘或模拟决策。')).toBeInTheDocument()
})

test('ailu hero maps every view state', async () => {
  const cases: [ShadowBoard['state'], string][] = [
    ['ready', '● 正常'], ['stale', '▲ 已过期'], ['generating', '◐ 运行中'],
    ['waiting', '○ 待运行'], ['failed', '✕ 失败'], ['unavailable', '○ 待运行'],
  ]
  for (const [state, tag] of cases) {
    const base = shadow()
    const snap = state === 'ready' || state === 'stale' ? base.snapshot : null
    mockFetch(shadow({ state, message: `msg-${state}`, snapshot: snap }))
    const { unmount } = render(<AiluPage />)
    // 状态由 Hero 图标表达，可访问名称即状态文字
    expect(await screen.findByRole('img', { name: tag.slice(2) })).toBeInTheDocument()
    // 有榜单时消息与模型 ID 同在副行，其余状态消息即标题
    expect(document.body.textContent).toContain(`msg-${state}`)
    unmount()
  }
})

test('shadow table multiplies probabilities and shows 未出结果 for null outcomes', async () => {
  mockFetch(shadow())
  render(<AiluPage />)
  const table = (await screen.findByText('今日榜单')).closest('section')!
  const row1 = within(table).getByText('样本1').closest('tr')!
  expect(within(row1).getByText('50.0%')).toBeInTheDocument()
  expect(within(row1).getByText('60.0%')).toBeInTheDocument()
  expect(within(row1).getByText('29.0%')).toBeInTheDocument()
  expect(within(row1).getByText('触板 · 未封')).toBeInTheDocument()
  const row2 = within(table).getByText('样本2').closest('tr')!
  expect(within(row2).getByText('未出结果')).toBeInTheDocument()
})

test('precision chart keeps nulls and baseline shows 缺失', async () => {
  mockFetch(shadow())
  render(<AiluPage />)
  const panel = (await screen.findByText('模型最近准不准？')).closest('section')!
  const s = options.flatMap((o) => (o.series as { name?: string; data?: unknown[]; connectNulls?: boolean }[]) ?? []).find((x) => x.name === 'P@20')!
  expect(s.data).toEqual([['2026-11-12', 0.35], ['2026-11-13', null], ['2026-11-16', null]])
  expect(s.connectNulls).toBe(false)
  expect(within(panel).getAllByText('缺失').length).toBeGreaterThanOrEqual(1)
})

test('failed shadow shows error message and no table', async () => {
  mockFetch(shadow({ state: 'failed', message: '特征缺失：bars_daily 2026-11-16', snapshot: null }))
  render(<AiluPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('特征缺失：bars_daily 2026-11-16')
  // 原型位置保留：今日榜单面板在，但没有表格
  const panel = screen.getByText('今日榜单').closest('section')!
  expect(panel.querySelector('table')).toBeNull()
})

test('clicking a history day loads that day and offers back to latest', async () => {
  const f = mockFetch(shadow())
  render(<AiluPage />)
  await screen.findByText('今日榜单')
  // 原型没有历史榜单列表：点“准不准”图上的某一天切换
  onChartClick!({ name: '2026-11-13' })
  await waitFor(() => expect(f.mock.calls.some(([u]) => String(u).includes('day=2026-11-13'))).toBe(true))
  expect(location.search).toContain('day=2026-11-13')
  expect(await screen.findByText(/正在查看 2026-11-13/)).toBeInTheDocument()
  await userEvent.click(screen.getByRole('button', { name: '回到最新' }))
  expect(location.search).not.toContain('day=')
})

test('research tab shows monthly hits and receipts', async () => {
  mockFetch(shadow())
  render(<AiluPage />)
  await screen.findByText('今日榜单')
  await userEvent.click(screen.getByText('研究回测'))
  expect(await screen.findByText('月度稳定吗？')).toBeInTheDocument()
  expect(location.search).toContain('tab=research')
  const bars = options.flatMap((o) => (o.series as { name?: string; data?: unknown[] }[]) ?? []).find((x) => x.name === 'OBS')!
  expect(bars.data).toEqual([['2026-09', 118 / 420], ['2026-10', 132 / 440]])
  expect(screen.getByText(/srcsha1234/)).toBeInTheDocument()
  expect(screen.getByText(/datasha567/)).toBeInTheDocument()
})

test('market state column shows 一字 only from actual outcome and day regime in panel', async () => {
  mockFetch(shadow())
  render(<AiluPage />)
  const table = (await screen.findByText('今日榜单')).closest('section')!
  expect(within(table).getByText('预测日市场：弱势')).toBeInTheDocument()
  const row1 = within(table).getByText('样本1').closest('tr')!
  expect(within(row1).getByText('正常')).toBeInTheDocument()
  const row2 = within(table).getByText('样本2').closest('tr')!
  expect(within(row2).queryByText('正常')).toBeNull()
})

test('calibration panel plots bins against the diagonal or shows missing', async () => {
  mockFetch(shadow({ calibration: { sessions: 30, samples: 600, first_date: '2026-10-09', last_date: '2026-11-20',
    bins: [{ lo: 0.1, hi: 0.2, count: 400, mean_predicted: 0.16, actual_rate: 0.12 },
      { lo: 0.3, hi: 0.4, count: 50, mean_predicted: 0.34, actual_rate: 0.4 }] } }))
  render(<AiluPage />)
  const panel = (await screen.findByText('概率可信吗？')).closest('section')!
  expect(within(panel).getByText('2026-10-09 ~ 2026-11-20 · 30 日 · 600 条')).toBeInTheDocument()
  const s = options.flatMap((o) => (o.series as { name?: string; data?: unknown[] }[]) ?? []).find((x) => x.name === '实际')!
  expect(s.data).toEqual([[0.16, 0.12], [0.34, 0.4]])
  expect(within(panel).queryByText('缺失')).toBeNull()
})

test('calibration missing keeps the slot with reason', async () => {
  mockFetch(shadow())
  render(<AiluPage />)
  const panel = (await screen.findByText('概率可信吗？')).closest('section')!
  expect(within(panel).getByText('缺失')).toBeInTheDocument()
})

test('arena tab renders unavailable N-1 fallback gracefully', async () => {
  const f = vi.fn(async (url: string) => {
    if (String(url).includes('/arena/briefing')) {
      return new Response(JSON.stringify({
        schema_version: 1, state: 'unavailable', message: '影子赛马场未配置',
        historical: false, prediction_date: null, overall_action: null, sentiment_regime: null,
        champion_pools: [], standings: [], equity_series: [], monitor_series: [], sector_overlaps: [], history: [],
      }), { status: 200 })
    }
    return new Response(JSON.stringify(shadow()), { status: 200 })
  })
  vi.stubGlobal('fetch', f)
  render(<AiluPage />)
  await screen.findByText('今日榜单')
  await userEvent.click(screen.getByText('隔夜简报 & 赛马场'))
  expect(location.search).toContain('tab=arena')
  expect((await screen.findByTestId('hero-title')).textContent).toBe('影子赛马场未配置')
})

test('arena tab renders ready dual-pool briefing and switches slots', async () => {
  const arenaPayload = {
    schema_version: 1, state: 'ready', message: 'ok', historical: false,
    prediction_date: '2026-12-03', overall_action: 'TRADE', sentiment_regime: 'neutral',
    champion_pools: [
      {
        slot_key: 'continuation:overnight_limit_queue:two_stage_limit_hold',
        model_id: 'cont_h120', pool: 'continuation', entry_mode: 'overnight_limit_queue',
        exit_policy: 'two_stage_limit_hold', target_session: '2026-12-04', sentiment_regime: 'neutral',
        action: 'TRADE', suggested_position_scale: 0.5, recent_20d_drawdown: null,
        eligible_count: 68, frontier_count: 1, drift_psi: 0.084,
        gate_thresholds: { min_fill_prob: 0.2, min_utility: 0.002, max_tail_loss: 0.06, max_picks_per_day: 3 },
        selected_cards: [{
          rank: 1, symbol: '002156.SZ', name: '通富微电', name_is_fallback: false, sw_l1_name: '半导体',
          pool_tier: '1to2', p_fill: 0.64, expected_net_return: 0.024, q10_return: -0.031,
          p_close: 0.52, utility: 0.014, disagreement_std: 0.004, uncertainty_level: 'low',
          attribution_method: 'lightgbm_treeshap', attribution_scope: 'single_expert',
          positive_drivers: [{ feature: 'seal_ratio', contribution: 0.011 }], negative_drivers: [],
        }],
        candidate_points: [{
          symbol: '002156.SZ', name: '通富微电', p_fill: 0.64, expected_net_return: 0.024,
          q10_return: -0.031, utility: 0.014, selected: true, gate_passed: true, filter_reason: '',
        }],
        checklist: ['核查公告'],
      },
      {
        slot_key: 'first_board:auction_limit_gate:two_stage_limit_hold',
        model_id: 'fb_h120', pool: 'first_board', entry_mode: 'auction_limit_gate',
        exit_policy: 'two_stage_limit_hold', target_session: '2026-12-04', sentiment_regime: 'neutral',
        action: 'TRADE', suggested_position_scale: 0.5, recent_20d_drawdown: null,
        eligible_count: 4820, frontier_count: 1, drift_psi: 0.106,
        gate_thresholds: { min_fill_prob: 0.2, min_utility: 0.002, max_tail_loss: 0.06, max_picks_per_day: 3 },
        selected_cards: [{
          rank: 1, symbol: '002371.SZ', name: '北方华创', name_is_fallback: false, sw_l1_name: '半导体',
          pool_tier: 'recent_pullback', p_fill: 0.72, expected_net_return: 0.018, q10_return: -0.026,
          p_close: 0.33, utility: 0.010, disagreement_std: 0.003, uncertainty_level: 'low',
          attribution_method: 'lightgbm_treeshap', attribution_scope: 'single_expert',
          positive_drivers: [{ feature: 'vol_ratio', contribution: 0.008 }], negative_drivers: [],
        }],
        candidate_points: [],
        checklist: ['核查套牢盘'],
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
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string) =>
    new Response(JSON.stringify(String(url).includes('/arena/briefing') ? arenaPayload : shadow()), { status: 200 }),
  ))
  history.replaceState(null, '', '/app/ailu?tab=arena')
  render(<AiluPage />)
  expect(await screen.findByText(/跨池行业集中度提示/)).toBeInTheDocument()
  expect(screen.getAllByText('通富微电').length).toBeGreaterThanOrEqual(1)
  await userEvent.click(screen.getByText(/首板反包 · 竞价达标/))
  expect(await screen.findAllByText('北方华创')).toBeTruthy()
})
