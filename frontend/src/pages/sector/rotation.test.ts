import { sectorResponse } from '../../../e2e/sectorFixture'
import { sealSequence } from './review'

it('按盘后涨停名单保留并列，午休计入自然时间，炸板不计回封', () => {
  const { review } = sectorResponse()
  const c = review.concepts[0]
  const stock = review.stocks[0]
  review.stocks = ['11:00:00', '11:00:00', '11:30:00', '13:00:00'].map((firstSeal, i) =>
    ({ ...stock, firstSeal, symbol: String(i), opens: i }))
  review.stocks.push({ ...stock, kind: 'Z', opens: 2 })
  c.metrics.up = { value: 4, rank: 1 }
  expect(sealSequence(review, c)).toEqual({
    total: 4, reopened: 3, sequence: { leaders: 2, within: 1, later: 1 },
  })
  review.stocks[0].opens = null
  review.stocks[1].firstSeal = null
  expect(sealSequence(review, c)).toEqual({ total: 4, reopened: null, sequence: null })
  review.stocks = []
  expect(sealSequence(review, c)).toBeNull()
})
