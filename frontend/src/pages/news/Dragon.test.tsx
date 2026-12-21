import { fireEvent, render, screen } from '@testing-library/react'
import { expect, it } from 'vitest'
import type { DragonReport } from '../../api/contracts.gen'
import { DragonReview } from './Dragon'

it('保留同名席位与未披露金额，筛选后不残留旧事项', () => {
  const seat = { side: '0' as const, exalter: '机构专用', buy: '1200', sell: null }
  const row = { symbol: '000001.SZ', name: '甲', reason: '日涨幅', period: '单日' as const,
    buy: '2400', sell: null, seats: [seat, seat] }
  const data: DragonReport = { schema_version: 1, session: '2026-12-17', start: '2026-11-01',
    created: '2026-12-17T21:35:00+08:00', fingerprint: 'a'.repeat(64), windows: [],
    entries: [row, { ...row, period: '多日', reason: '连续三个交易日', seats: [{ ...seat, exalter: '营业部' }] }],
    directory: [{ name: '乙', orgs: ['名录资料'] }] }
  render(<DragonReview data={data} />)
  expect(screen.getAllByText('机构专用')).toHaveLength(2)
  expect(screen.getAllByText('未披露')).toHaveLength(2)
  fireEvent.click(screen.getByRole('button', { name: '多日' }))
  expect(screen.queryByText('机构专用')).toBeNull()
  expect(screen.getByText('营业部')).toBeVisible()
  fireEvent.change(screen.getByPlaceholderText('代码、简称、原因或席位'), { target: { value: '名录资料' } })
  expect(screen.queryByText('营业部')).toBeNull()
  expect(screen.getByText('没有匹配的上榜事项')).toBeVisible()
})
