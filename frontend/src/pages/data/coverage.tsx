import type { DataTableRow } from '../../api/data'
import { int } from '../../page/format'
import { dateTime } from '../../shell/time'
import { Missing } from '../../ui/Missing'

type CoverageRow = Pick<DataTableRow, 'coverage' | 'coverage_state' | 'has_time_column'>

/** 覆盖起止单元格：区分无日期列、未检出、统计中/失败与旧结果，不显示模糊“未知 ~”。 */
export function CoverageBoundary({ row, bound }: { row: CoverageRow; bound: 'start' | 'end' }) {
  const c = row.coverage
  const label = bound === 'start' ? '起点' : '截止'
  if (!c) {
    if (row.coverage_state === 'pending') return <span>统计中</span>
    if (row.coverage_state === 'failed') return <Missing why="覆盖统计失败，暂无结果" />
    return <Missing why="尚未执行覆盖统计" />
  }
  const value = bound === 'start' ? c.first_dt : c.last_dt
  if (value) return <span>{String(value)}</span>
  if (row.has_time_column === false) return <span>不适用（无日期列）</span>
  return <Missing why={`有日期列但未检出覆盖${label}（可能为空表）`} />
}

/** 覆盖统计时间单元格（measured_at），与业务覆盖截止（last_dt）严格分开，并标注旧结果状态。 */
export function CoverageMeasuredAt({ row }: { row: CoverageRow }) {
  const c = row.coverage
  if (!c) {
    if (row.coverage_state === 'pending') return <span>统计中</span>
    if (row.coverage_state === 'failed') return <Missing why="覆盖统计失败，暂无结果" />
    return <Missing why="尚未执行覆盖统计" />
  }
  const stateNote = row.coverage_state === 'pending'
    ? '（统计中，上次结果）'
    : row.coverage_state === 'failed'
      ? '（统计失败，上次结果）'
      : ''
  if (c.measured_at) return <span>{dateTime(c.measured_at)}{stateNote}</span>
  return (
    <span>
      <Missing why="覆盖记录未提供统计时间（measured_at 缺失）" />
      {stateNote}
    </span>
  )
}

/** 详情概览覆盖摘要：明确拆分行数、标的、覆盖起点、覆盖截止与统计时间。 */
export function CoverageText({ row }: { row: CoverageRow }) {
  const c = row.coverage
  if (row.coverage_state === 'failed' && !c) return <Missing why="覆盖统计失败，暂无结果" />
  if (row.coverage_state === 'pending' && !c) return <span>统计中</span>
  if (!c) return <Missing why="尚未执行覆盖统计" />
  return (
    <span>
      {int(c.rows)} 行 · {int(c.symbols)} 标的 · 起点：<CoverageBoundary row={row} bound="start" /> · 截止：<CoverageBoundary row={row} bound="end" /> · 统计时间：<CoverageMeasuredAt row={row} />
    </span>
  )
}
