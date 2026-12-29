import { describe, expect, it } from 'vitest'
import { parseSeries } from './ParallelPanel'

function fixture() {
  const books = [100000, 1000000].flatMap(capital => Array.from('ABCDE', variant => ({
    capital, variant, equity: capital, daily: 0, drawdown: 0, market: 0, fees: 0, buys: 0,
    rejects: 0, warning: 0, unknown: 0, possible: 0, repair: 0,
  })))
  return { schema: 'kpl-observation-v1', ledger_sha256: 'a'.repeat(64),
    days: [{ day: '2026-12-29', regime: 'strong', books }] }
}

describe('本机五组摘要', () => {
  it('按固定次序分离两档资金', () => {
    const value = fixture()
    expect(parseSeries(JSON.stringify(value)).days[0].books[5].capital).toBe(1000000)
  })
  it('拒绝带明细、资金混组、错误净值或误报拦截', () => {
    for (const changes of [{ symbol: 'x' }, { capital: 1000000 }, { daily: 0.01 }, { drawdown: -1 },
      { possible: 1 }, { unknown: 1, warning: 1 }, { repair: 1 }]) {
      const v = fixture()
      Object.assign(v.days[0].books[2], changes)
      expect(() => parseSeries(JSON.stringify(v))).toThrow()
    }
  })
  it('拒绝重复日和缺账', () => {
    const v = fixture()
    expect(() => parseSeries(JSON.stringify({ ...v, days: [...v.days, ...v.days] }))).toThrow()
    v.days[0].books.pop()
    expect(() => parseSeries(JSON.stringify(v))).toThrow()
  })
})
