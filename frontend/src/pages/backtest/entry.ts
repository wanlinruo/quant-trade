export const researchWarning = '仅供研究，整段推迟到 09:32 撮合，可能改变成交、仓位和收益。不能用于创建模拟账户。'

export function entryLabel(mode: unknown, model?: string | null) {
  if (mode === 'continuous_0932') return '09:32 连续竞价 · 近似研究'
  if (mode === 'continuous') return model === 'continuous-qmt-0931-v1'
    ? '09:31 连续竞价 · 严格' : '连续竞价判定（09:31 分钟线）' + (model ? '' : ' · 版本未记录')
  if (mode === 'open') return '开盘价成交（原口径）'
  return '入场口径未记录'
}

export function selectionLabel(params: Record<string, unknown>) {
  const required = params.require_auction_volume
  return required === true ? '选股要求竞价量' : required === false ? '选股未要求竞价量，选股也有近似' : ''
}
