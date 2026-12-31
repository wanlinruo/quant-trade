import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, test, vi } from 'vitest'
import type { AiluLedger, AiluOverview, AiluTickTrace } from '../../api/ailu'
import { ModeProvider } from '../../theme/context'
import { AiluPage } from './AiluPage'

const MOCK_OVERVIEW: AiluOverview = {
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
    { code: 'PCB', name: 'PCB / AI硬件', score: 14, yz: 3, yiziban_count: 3, strong_count: 5, leader_text: '先锋：沪电股份(一字)' } as unknown as AiluOverview['top_themes'][number],
  ],
  current_signals: [
    { symbol: '000823.SZ', name: '超声电子', stage_reached: 5, passed_final: true, status: 'buy', theme_code: 'PCB', theme_name: 'PCB / AI硬件', open_pct: 4.21, bid_amt_ratio_pct: 8.6, rel_slope: 0.245, rel_tail: 0.05, hot_num: 4820, buy_price: 18.26, reason: '绿灯买入 #1', drop_note: '通过全部5层' },
  ],
  all_pool: [
    { symbol: '000823.SZ', name: '超声电子', stage_reached: 5, passed_final: true, status: 'buy', theme_code: 'PCB', theme_name: 'PCB / AI硬件', open_pct: 4.21, bid_amt_ratio_pct: 8.6, rel_slope: 0.245, rel_tail: 0.05, hot_num: 4820, buy_price: 18.26, reason: '绿灯买入 #1', drop_note: '通过全部5层' },
    { symbol: '002999.SZ', name: '高开坑样本', stage_reached: 1, passed_final: false, status: 'drop', theme_code: 'PCB', theme_name: 'PCB / AI硬件', open_pct: 6.4, bid_amt_ratio_pct: 19.2, rel_slope: -0.16, rel_tail: -0.15, hot_num: 2100, buy_price: null, reason: '高开巨量坑', drop_note: '第2层淘汰' },
  ],
  equity_curve: [
    { session: '2026-09-11', expanded_cum_return: 0.0842, zt_only_cum_return: 0.0501, bench_regime_cum_return: -0.1087, bench_mkt_cum_return: -0.1674 },
  ],
  gate: { settled_days: 24, min_days: 60, closed_trades: 41, min_trades: 50, cum_return: 0.0842, excess_vs_regime: 0.1929, max_drawdown: 0.0615, profit_factor: 1.46, win_rate: 0.462 },
  live_reconcile: null,
}

const MOCK_LEDGER: AiluLedger = {
  book: 'expanded',
  chain_verified: true,
  chain_message: 'PASS',
  total_trades: 1,
  open_count: 0,
  win_count: 1,
  loss_count: 0,
  trades: [
    {
      id: 'TR-20260911-000823-expanded',
      book: 'expanded',
      state: 'win',
      state_label: '已平仓 · 盈利',
      buy_date: '2026-09-11',
      sell_date: '2026-09-15',
      symbol: '000823.SZ',
      name: '超声电子',
      theme: 'PCB / AI硬件',
      buy_price: 18.26,
      sell_price: 24.38,
      qty: 13800,
      hold_days: 2,
      net_ret: 0.3298,
      pnl_rmb: 83000,
      exit_reason: 'E3移动止盈(高+36.2%回撤3%)',
      snapshot_hash: '8f3a91c4',
      timeline: [
        { type: 'pre', time: '2026-09-11 09:00:11', title: '盘前零前视快照冻结', tag: 'strong 档位', desc: 'T-1 强情绪', pills: ['快照哈希：8f3a91c4'] },
        { type: 'sell-win', time: '2026-09-15 09:34:00', title: 'E3移动止盈(高+36.2%回撤3%)', tag: '净收益 +32.98%', desc: '严格 T+1 触发移动止盈', pills: ['卖出价：¥24.38'] },
      ],
    },
  ],
}

const MOCK_TRACE: AiluTickTrace = {
  schema_version: 2,
  book: 'expanded',
  session: '2026-09-11',
  symbol: '000823.SZ',
  name: '超声电子',
  found: true,
  points: [
    { t: '09:15:00', price: 17.8, vol: 1200 },
    { t: '09:20:00', price: 17.95, vol: 2500 },
    { t: '09:25:00', price: 18.26, vol: 6800 },
  ],
  brothers: ['沪电股份 (+10.00% · 一字助攻)'],
}

function mockFetch(ov: AiluOverview = MOCK_OVERVIEW, lg: AiluLedger = MOCK_LEDGER) {
  return vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
    const url = String(input)
    if (url.includes('/api/app/ailu/overview')) return new Response(JSON.stringify(ov), { status: 200 })
    if (url.includes('/api/app/ailu/ledger')) return new Response(JSON.stringify(lg), { status: 200 })
    if (url.includes('/api/app/ailu/tick-trace')) return new Response(JSON.stringify(MOCK_TRACE), { status: 200 })
    return new Response('{}', { status: 404 })
  })
}

describe('AiluPage v3', () => {
  beforeEach(() => {
    vi.restoreAllMocks()
    history.replaceState(null, '', '/app/ailu')
  })

  test('renders radar view, opens funnel side drawer, and opens ledger action-path drawer', async () => {
    const spy = mockFetch()
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)

    await waitFor(() => expect(screen.getByTestId('hero-title')).toHaveTextContent('强情绪'))
    expect(spy.mock.calls.some((c) => String(c[0]).includes('/api/app/ailu/overview'))).toBe(true)
    expect(spy.mock.calls.some((c) => String(c[0]).includes('/api/app/ailu/arena/'))).toBe(false)

    // Click funnel step 1 -> side drawer opens with dropped item visible
    fireEvent.click(screen.getByTestId('funnel-step-1'))
    await waitFor(() => expect(screen.getByText('高开坑样本')).toBeInTheDocument())

    // Switch to ledger view & click trade row -> action path drawer opens
    fireEvent.click(screen.getByText('历史交割单'))
    await waitFor(() => expect(screen.getByTestId('trade-row-TR-20260911-000823-expanded')).toBeInTheDocument())
    fireEvent.click(screen.getByTestId('trade-row-TR-20260911-000823-expanded'))
    await waitFor(() => expect(screen.getByText('盘前零前视快照冻结')).toBeInTheDocument())
  })

  test('switching books drops expanded signals, drawer and trace when only the original snapshot exists', async () => {
    const spy = vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => {
      const url = new URL(String(input), location.origin)
      const original = url.searchParams.get('book') === 'zt_only'
      if (url.pathname.endsWith('/ledger')) {
        return Response.json(original ? { ...MOCK_LEDGER, book: 'zt_only', trades: [] } : MOCK_LEDGER)
      }
      if (url.pathname.endsWith('/tick-trace')) return Response.json(MOCK_TRACE)
      return Response.json(original ? {
        ...MOCK_OVERVIEW, book: 'zt_only', stage: 'premarket_ready', degraded: true,
        message: '仅盘前名单，暂无该账本可核验的盘中结果', top_themes: [], current_signals: [],
        all_pool: [{ ...MOCK_OVERVIEW.all_pool[0], name: '原池样本', stage_reached: 1, reason: '盘前已冻结' }],
        funnel_steps: MOCK_OVERVIEW.funnel_steps.slice(0, 1),
      } : MOCK_OVERVIEW)
    })
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    await screen.findByText(MOCK_TRACE.brothers[0])
    fireEvent.click(screen.getByTestId('funnel-step-1'))
    await screen.findByText('高开坑样本')
    fireEvent.click(screen.getByText('原池对照 (昨涨停)'))
    await waitFor(() => expect(screen.getByTestId('hero-title')).toHaveTextContent('仅盘前名单'))
    expect(screen.queryByText('高开坑样本')).not.toBeInTheDocument()
    expect(screen.queryByText(MOCK_TRACE.brothers[0])).not.toBeInTheDocument()
    expect(spy.mock.calls.filter(([input]) => String(input).includes('tick-trace'))
      .map(([input]) => new URL(String(input), location.origin).searchParams.get('book'))).toEqual(['expanded'])
    fireEvent.click(screen.getByTestId('funnel-step-1'))
    await screen.findByText('原池样本')
    expect(screen.queryByText('✕ 本层淘汰')).not.toBeInTheDocument()
  })

  test('rejects a legacy response that only echoes the original book name', async () => {
    history.replaceState(null, '', '/app/ailu?book=zt_only')
    vi.spyOn(globalThis, 'fetch').mockImplementation(async (input) => Response.json(
      String(input).includes('/ledger') ? { ...MOCK_LEDGER, book: 'zt_only' }
        : { ...MOCK_OVERVIEW, book: 'zt_only', schema_version: undefined },
    ))
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    expect(await screen.findByText(/当前接口版本无法核实账本归属/)).toBeInTheDocument()
    expect(screen.queryByTestId('funnel-step-1')).not.toBeInTheDocument()
  })

  test.each([
    ['?day=2026-09-11', null],
    ['?day=2026-09-11', '2026-09-10'],
    ['', null],
    ['', '2026-02-30'],
  ] as const)('rejects unverifiable trading dates for %s, session %s', async (query, session) => {
    history.replaceState(null, '', '/app/ailu' + query)
    mockFetch({ ...MOCK_OVERVIEW, session, all_pool: [], current_signals: [] })
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    expect(await screen.findByText(/返回的交易日或账本不匹配/)).toBeInTheDocument()
    expect(screen.queryByTestId('funnel-step-1')).not.toBeInTheDocument()
  })

  test('does not fall back to the latest book for an invalid day in a link', async () => {
    history.replaceState(null, '', '/app/ailu?day=invalid')
    const spy = mockFetch()
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    expect(await screen.findByText(/交易日无效/)).toBeInTheDocument()
    expect(spy).not.toHaveBeenCalled()
  })

  test.each([
    [true, '名单一致'],
    [false, '名单不一致'],
    [null, '盘中对账缺证'],
  ] as const)('distinguishes reconciliation result %s', async (matched, label) => {
    const live_reconcile = matched == null ? null : {
      live_selected: matched ? ['000823.SZ'] : [], settled_selected: ['000823.SZ'],
      live_theme_source: 'full_market_quote_latest', matched,
    }
    mockFetch({ ...MOCK_OVERVIEW, live_reconcile })
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    expect(await screen.findByText(`已记账 · ${label}`)).toBeInTheDocument()
  })

  test('requests the original book and ignores an expanded trace for the same stock', async () => {
    history.replaceState(null, '', '/app/ailu?book=zt_only')
    const spy = mockFetch({ ...MOCK_OVERVIEW, book: 'zt_only' }, { ...MOCK_LEDGER, book: 'zt_only', trades: [] })
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    await waitFor(() => expect(spy.mock.calls.some(([input]) =>
      String(input).includes('tick-trace') && String(input).includes('book=zt_only'))).toBe(true))
    expect(screen.getByTestId('hero-title')).toHaveTextContent('强情绪')
    expect(screen.getByText('已记账 · 盘中对账缺证')).toBeInTheDocument()
    expect(screen.queryByText(MOCK_TRACE.brothers[0])).not.toBeInTheDocument()
  })

  test('renders premarket_ready stage gracefully without crashing', async () => {
    mockFetch({
      ...MOCK_OVERVIEW,
      stage: 'premarket_ready',
      current_signals: [],
      top_themes: [],
    })
    render(<ModeProvider value="dark"><AiluPage /></ModeProvider>)
    await waitFor(() => expect(screen.getByTestId('hero-title')).toHaveTextContent('等待 09:25 集合竞价'))
  })
})
