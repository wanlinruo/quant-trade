import { render } from '@testing-library/react'
import type { EChartsOption } from 'echarts'

const setOption = vi.fn()
const dispose = vi.fn()

vi.mock('echarts/core', () => ({
  use: vi.fn(),
  init: vi.fn(() => ({
    setOption,
    resize: vi.fn(),
    dispose,
    on: vi.fn(),
    off: vi.fn(),
  })),
}))

import { EChart } from './EChart'

beforeEach(() => {
  setOption.mockClear()
  dispose.mockClear()
})

test('animateOnce only animates the initial render', () => {
  const { rerender } = render(<EChart option={{ series: [] }} animateOnce />)
  expect(setOption).toHaveBeenCalledTimes(1)
  expect(setOption.mock.calls[0][0]).toMatchObject({ animation: true, animationDurationUpdate: 0 })

  rerender(<EChart option={{ series: [{ type: 'line', data: [1] }] }} animateOnce />)
  expect(setOption).toHaveBeenCalledTimes(2)
  expect(setOption.mock.calls[1][0]).toMatchObject({ animation: false, animationDurationUpdate: 0 })
})

test('default behavior keeps the caller animation settings', () => {
  const option: EChartsOption = { animation: true, animationDurationUpdate: 250, series: [] }
  render(<EChart option={option} />)
  expect(setOption.mock.calls[0][0]).toMatchObject({ animation: true, animationDurationUpdate: 250 })
})
