// 仅供正式路由的结构和请求测试。
import type { SectorResearch } from '../src/api/contracts.gen'

export function sectorResponse(day = '2026-12-18'): SectorResearch {
  const version = 'test-' + day
  const leader = { symbols: ['990001.SH'], missing: null }
  const one = { value: 1, rank: 1 }
  const zero = { value: 0, rank: 1 }
  return {
    schema_version: 1, scope: 'research', day, version,
    review: {
      day, version, headline: '精密制造等 2 个概念并列第一，各 1 家涨停',
      checked_at: new Date().toISOString(), reviewed_at: '2026-12-19T19:44:15+08:00',
      reconciled_at: day + 'T19:10:08+08:00', differences: 2,
      summary: { withUp: 2, majority: 2, advancing: 1, valid: 1, ratio: 1, up: 1, broken: 0 },
      concepts: ['精密制造', '智能设备'].map((name, i) => ({
        code: 'TEST0' + (i + 1), name, members: 1, valid: 1, excluded: 0, missing: 0, advancing: 1,
        comparable: null, rotation: null, metrics: {
          up: one, broken: zero, advance: one, highest: one,
          change: { value: null, rank: null, missing: '缺相邻交易日同概念样本' },
        },
        history: [{ day, ratio: 1, available: true }], earliest: leader, highest: leader, largest: leader,
      })),
      stocks: [{ symbol: '990001.SH', name: '示例机电', kind: 'U', firstSeal: '09:31:22',
        height: 1, opens: 0, amount: 381000000, concepts: ['TEST01', 'TEST02'] }],
    },
  }
}
