import type { StockResearch } from '../src/api/contracts.gen'

export const version = 'a'.repeat(64)
export function stockResponse(symbol = '990001.SH', day = '2026-12-18'): StockResearch {
  const daily = { dt: day, open: 10, high: 11, low: 10, close: 11, volume: 123, amount: 381000000,
    pre_close: 10, pct_change: 10, factor: 2, turnover_ratio: 3, market_cap: 1000000000, pb: 1.5, pe_ttm: null }
  return {
    scope: 'close', checked: new Date().toISOString(), schema_version: 1, symbol, day, version, status: '盘后',
    name: symbol === '990001.SH' ? '示例机电' : '合成同业', daily, candles: [daily],
    minutes: Array.from({ length: 241 }, (_, i) => {
      const m = 570 + i + (i > 120 ? 90 : 0)
      return [String(Math.floor(m / 60)).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0'), i ? 11 : 10, daily.amount / 241]
    }),
    amount_diff: 0, volume_diff: 0, flow: 600000, buckets: [100000, -30000, 4000, null],
    limit: { first: '09:31:22', height: 1, opens: 0, kind: 'U' }, total: 2,
    topics: [{ code: 'TEST01', name: '精密制造', rank: 1, up: 1, broken: 0, valid: 2, advancing: 2 }],
    peers: [{ symbol: '990002.SZ', name: '合成同业', change: 5, concepts: ['TEST01'] }],
    missing: { watch: '无对应历史快照' }, watch: null, disclosures: [], news: [],
  }
}
