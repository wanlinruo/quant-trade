import { Alert } from 'antd'
import { setSearch, useSearch } from '../../shell/router'
import { ArenaView } from './ArenaView'

export const NOTICE = '不是交易信号，不进入实盘或模拟决策。'
const DAY = /^\d{4}-\d{2}-\d{2}$/

/** AI 预测涨停（limit_up_v2 隔夜简报 & 赛马场）；旧 tab 查询参数静默回落至新版默认视图。 */
export function AiluPage() {
  const q = useSearch()
  const raw = q.get('day')
  const day = raw && DAY.test(raw) ? raw : null
  const pick = (d: string | null) => setSearch({ day: d, tab: null })
  return (
    <>
      <div data-region="ailu-notice"><Alert type="info" showIcon banner title={NOTICE} style={{ marginBottom: 10 }} /></div>
      <ArenaView key={day ?? 'latest'} day={day} onPickDay={pick} />
    </>
  )
}
