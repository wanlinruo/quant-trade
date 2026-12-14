import { Alert } from 'antd'
import { setSearch, useSearch } from '../../shell/router'
import { ArenaView } from './ArenaView'

export const NOTICE = '不是交易信号，不进入实盘或模拟决策。'
const DAY = /^\d{4}-\d{2}-\d{2}$/
const MODEL_ID = /^[A-Za-z0-9._-]{1,100}$/

/** AI 预测涨停（limit_up_v2 隔夜简报 & 赛马场）；旧 tab 查询参数静默回落至新版默认视图。 */
export function AiluPage() {
  const q = useSearch()
  const rawDay = q.get('day')
  const day = rawDay && DAY.test(rawDay) ? rawDay : null
  const rawModel = q.get('model_id')
  const modelId = rawModel && MODEL_ID.test(rawModel) ? rawModel : null
  const pickDay = (d: string | null) => setSearch({ day: d, model_id: modelId, tab: null })
  const pickModel = (m: string | null) => setSearch({ day: null, model_id: m, tab: null })
  return (
    <>
      <div data-region="ailu-notice"><Alert type="info" showIcon banner title={NOTICE} style={{ marginBottom: 10 }} /></div>
      <ArenaView
        key={`${day ?? 'latest'}::${modelId ?? 'default'}`}
        day={day}
        modelId={modelId}
        onPickDay={pickDay}
        onPickModel={pickModel}
      />
    </>
  )
}
