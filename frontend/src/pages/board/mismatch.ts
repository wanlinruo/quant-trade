import type { BoardMismatch } from '../../api/board'
import { hms, parseLocal } from '../../shell/time'

export const DIFF_FIELD_LABEL: Record<string, string> = {
  height: '高度',
  first_seal: '首封',
  open_times: '开板次数',
}

export function formatDiffField(field: string): string {
  return DIFF_FIELD_LABEL[field] ?? field
}

/** 格式化对账字段值：保留 null 的“缺失”语义，first_seal 格式化为 HH:MM:SS。 */
export function formatDiffValue(field: string, value: string | intOrNull): string {
  if (value === null || value === undefined || value === 'null') return '缺失'
  if (field === 'first_seal' && typeof value === 'string') {
    const parsed = parseLocal(value)
    return parsed ? hms(parsed) : value
  }
  return String(value)
}

type intOrNull = number | null | undefined

export function groupMismatchesBySymbol(rows: BoardMismatch[]): Map<string, BoardMismatch[]> {
  const map = new Map<string, BoardMismatch[]>()
  for (const row of rows) {
    const list = map.get(row.symbol)
    if (list) list.push(row)
    else map.set(row.symbol, [row])
  }
  return map
}
