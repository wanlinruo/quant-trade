import { fireEvent, render, screen } from '@testing-library/react'
import { expect, test, vi } from 'vitest'
import type { KplReview } from '../../api/contracts.gen'
import { ModeProvider } from '../../theme/context'
import { MarketReview } from './KplReview'

vi.mock('../../page/EChart', () => ({ EChart: () => null }))

test('板块按全榜检索，选点后区分领涨缺证与零只', () => {
  const sectors = Array.from({ length: 25 }, (_, i) => ({
    name: '主题' + i, code: String(i), size: 50, seen: 50, rise: 1 - i / 25, strong: i < 5,
  }))
  const review: KplReview = {
    source: '盘后分钟重建 · 非实收', total: 100, metrics: {},
    points: ['09:32', '09:35', '09:40', '09:45', '10:00', '14:30', '14:55', '14:57', '15:00'].map((clock, i) => ({
      clock, sectors, rise: .5, fall: .3, seen: 100, locked: false, cap: null, leaders: i === 1 ? null : [],
    })),
  }
  const { container } = render(<ModeProvider value="dark"><MarketReview review={review} pick={() => {}} /></ModeProvider>)
  expect(container.querySelectorAll('.kp-heat button')).toHaveLength(20)
  expect(screen.getByText('领涨证据不足')).toBeVisible()
  fireEvent.change(screen.getByLabelText('搜索板块'), { target: { value: '主题12' } })
  fireEvent.click(screen.getByText('主题12'))
  expect(screen.getByText(/第 13 名/)).toBeVisible()
  fireEvent.click(screen.getByText('14:30'))
  expect(screen.getByText('前五强板块领涨榜无匹配')).toBeVisible()
})
