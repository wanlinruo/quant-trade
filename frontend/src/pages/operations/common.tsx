import { StatusTag } from '../../ui/StatusTag'

export type OpsState = 'ok' | 'warning' | 'failed' | 'running' | 'fixed' | 'paused' | 'unknown' | 'not_due'
const labels: Record<OpsState, string> = { ok: '正常', warning: '警告', failed: '失败', running: '运行中', fixed: '已修复', paused: '已暂停', unknown: '未知', not_due: '未到期' }
export const stateLabel = (s: OpsState) => labels[s]
export const stateTag = (s: OpsState) => <StatusTag s={s === 'ok' || s === 'fixed' ? 'ok' : s === 'warning' ? 'warn' : s === 'failed' ? 'bad' : s === 'running' ? 'running' : 'idle'} text={labels[s]} />
export const bytes = (v: number | null | undefined) => v == null ? '—' : `${(v / 2 ** 30).toFixed(1)} GiB`

/** 进程内存这类较小的量：按量级选 MiB / GiB。 */
export const memBytes = (v: number) => v >= 2 ** 30 ? `${(v / 2 ** 30).toFixed(1)} GiB` : `${Math.round(v / 2 ** 20)} MiB`

/** 7 位短 SHA（纯截取）。 */
export const shortSha = (sha: string) => sha.slice(0, 7)

/** 两个时刻之差（纯派生），取整到最大单位：“5 天”“3 小时”“12 分钟”。 */
export function elapsed(fromIso: string, toIso: string): string | null {
  const ms = Date.parse(toIso) - Date.parse(fromIso)
  if (!Number.isFinite(ms) || ms < 0) return null
  const min = Math.floor(ms / 60_000)
  if (min >= 1440) return `${Math.floor(min / 1440)} 天`
  if (min >= 60) return `${Math.floor(min / 60)} 小时`
  return `${min} 分钟`
}
