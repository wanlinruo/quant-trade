import { expect, test } from 'vitest'
import { stockResponse } from '../../../e2e/stockFixture'
import { candles } from './Price'

test('前复权只调整价格并以所选日为基准，缺因子保留原始序列', () => {
  const data = stockResponse()
  const earlier = { ...data.candles[0], dt: '2026-12-17', factor: 1 }
  data.candles.unshift(earlier)
  expect(candles(data, true)).toEqual([[5, 5.5, 5, 5.5], [10, 11, 10, 11]])
  expect(earlier.amount).toBe(381000000)
  data.candles[0].factor = null
  expect(candles(data, true)).toBeNull()
  expect(candles(data, false)).toEqual([[10, 11, 10, 11], [10, 11, 10, 11]])
})
