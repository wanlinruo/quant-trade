import type { KplWorkbench } from '../src/api/contracts.gen'

/** 仅浏览器测试的两只虚构标的。扩大池有完整筛选，原池只留盘前名单。 */
export function kplResponse(q: URLSearchParams): KplWorkbench {
  const session = q.get('day') ?? '2026-11-17'
  const cutoff = session + 'T' + (q.get('cutoff') ?? '15:00:00') + '+08:00'
  const book = q.get('book') === 'zt_only' ? 'zt_only' : 'expanded'
  const base = { session, cutoff, book, schema_version: 1, stage: 'missing', message: '缺少名单', pool: null,
    recorded_at: null, candidates: null, themes: null, funnel: null, frozen_at: null, prev_day: null,
    sentiment: null, review: null, tail: null, shadow_balance: null } satisfies KplWorkbench
  if (session !== '2026-11-17' || cutoff <= session + 'T09:00:00+08:00') return base
  const pool = book === 'expanded' ? ['990001.SH', '990002.SH'] : ['990001.SH']
  const frozen = { ...base, stage: 'premarket', message: '筛选缺证', pool, prev_day: '2026-11-16',
    frozen_at: session + 'T09:00:00+08:00', sentiment: { regime: 'neutral', max_slots: 2, max_exposure: 0.5,
      n_zt: 32, n_zb: 8, n_dt: 15, per_slot_budget: 0.25, zb_rate: 0.2 } } satisfies KplWorkbench
  const recorded_at = session + 'T09:25:16+08:00'
  if (book === 'zt_only' || cutoff <= recorded_at) return frozen
  return { ...frozen, recorded_at, stage: 'intraday', message: '仅盘中留存', funnel: [2, 1, 1, 1, 1],
    themes: [{ code: 'T', name: '示例主题', leader_text: '先锋：990002.SH', score: 3, strong_count: 0, yiziban_count: 1 }],
    candidates: [
      { symbol: '990002.SH', status: 'buy', stage_reached: 5, theme_code: 'T', theme_name: '示例主题',
        open_pct: 2, bid_amt_ratio_pct: 4, rel_slope: 0.3, rel_tail: 0, reason: '入选' },
      { symbol: '990001.SH', status: 'drop', stage_reached: 1, theme_code: '', theme_name: '',
        open_pct: null, bid_amt_ratio_pct: null, rel_slope: null, rel_tail: null, reason: '竞价数据缺失' },
    ] }
}
