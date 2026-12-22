// 组件输入，非 API 契约。调用方提供同批次结果、独立全榜名次及已获准展示的历史点。
export const metrics = [
  ['up', '涨停', '哪些概念涨停最多？', '14%'],
  ['broken', '炸板', '哪些概念炸板最多？', '9%'],
  ['highest', '最高板', '哪些概念连板最高？', '11%'],
  ['advance', '上涨占比', '哪些概念上涨占比最高？', '14%'],
  ['change', '成交额变化', '哪些概念成交额增幅最大？', '16%'],
] as const
export type SortKey = typeof metrics[number][0]
export type Kind = 'U' | 'Z'
export type Metric = { value: number; rank: number } | { value: null; rank: null; missing: string }
type Leaders = { symbols: string[]; missing?: string | null }

export interface Concept {
  code: string
  name: string
  members: number
  valid: number
  excluded: number
  missing: number
  advancing: number
  comparable: number | null
  rotation?: import("../../api/contracts.gen").SectorRotation | null
  metrics: Record<SortKey, Metric> // 比例和变化率均为小数
  history: { day: string; ratio: number | null; available: boolean }[]
  earliest: Leaders
  highest: Leaders
  largest: Leaders
}

export interface Stock {
  symbol: string
  name: string | null
  kind: Kind | null
  firstSeal: string | null
  height: number | null
  opens: number | null
  amount: number | null // 元
  concepts: string[]
}

export interface Review {
  day: string
  version: string
  headline: string
  researchNote?: string
  official?: boolean
  summary: {
    withUp: number | null; majority: number; advancing: number; valid: number
    ratio: number | null; up: number; broken: number
  }
  concepts: Concept[]
  // 同一证券只存一条，含所有涨停、炸板及其余成交额领先股。
  stocks: Stock[]
}

export interface ReviewProps {
  day: string
  phase: 'intraday' | 'close'
  eligibility: { available: false; reason: string } | { available: true; version: string }
  review: Review | null
}

export function ranked(rows: Concept[], by: SortKey, query: string) {
  const text = query.trim().toLowerCase()
  return rows.filter(c => c.name.toLowerCase().includes(text) || c.code.toLowerCase().includes(text))
    .sort((a, b) => (a.metrics[by].rank ?? Infinity) - (b.metrics[by].rank ?? Infinity)
      || a.code.localeCompare(b.code))
}

export function compare({ stocks, concepts }: Review, selected: string[], kind: Kind) {
  const field = kind === 'U' ? 'up' : 'broken'
  for (const c of concepts) {
    const metric = c.metrics[field]
    if (selected.includes(c.code) && metric.value === null)
      return { missing: c.name + ' · ' + metric.missing } as const
  }
  const rows = stocks.filter(s => s.kind === kind).map(stock => ({
    stock, hits: selected.filter(c => stock.concepts.includes(c)),
  })).filter(r => r.hits.length > 0)
    .sort((a, b) => b.hits.length - a.hits.length || a.stock.symbol.localeCompare(b.stock.symbol))
  return { missing: null, total: rows.reduce((n, r) => n + r.hits.length, 0), rows, shared: rows.filter(r => r.hits.length > 1) }
}

// 名单和代表股都通过同一证券表下钻。缺行不能在重叠统计中静默变成零。
export function completeLists({ concepts, stocks }: Review) {
  const bySymbol = new Map(stocks.map(s => [s.symbol, s]))
  if (!concepts.length || new Set(concepts.map(c => c.code)).size !== concepts.length
      || bySymbol.size !== stocks.length) return false
  return concepts.every(c => {
    const members = stocks.filter(s => s.concepts.includes(c.code))
    const { up, broken } = c.metrics
    return (up.value === null || up.value === members.filter(s => s.kind === 'U').length)
      && (broken.value === null || broken.value === members.filter(s => s.kind === 'Z').length)
      && [...c.earliest.symbols, ...c.highest.symbols].every(s => bySymbol.get(s)?.kind === 'U')
      && [...c.earliest.symbols, ...c.highest.symbols, ...c.largest.symbols]
        .every(s => bySymbol.get(s)?.concepts.includes(c.code))
  })
}

// 只描述盘后 U 名单的时间顺序，不以题材归属推断因果。
export function sealSequence(review: Review, c: Concept) {
  const up = review.stocks.filter(s => s.kind === 'U' && s.concepts.includes(c.code))
  if (!up.length || c.metrics.up.value !== up.length) return null
  const reopened = up.every(s => s.opens !== null && Number.isInteger(s.opens) && s.opens >= 0)
    ? up.filter(s => s.opens !== null && s.opens > 0).length : null
  const times = up.map(s => s.firstSeal)
  const result = { total: up.length, reopened }
  if (!times.every((t): t is string => !!t &&
    /^(?:09:(?:2[5-9]|[3-5]\d):[0-5]\d|10:[0-5]\d:[0-5]\d|11:(?:[0-2]\d:[0-5]\d|30:00)|1[34]:[0-5]\d:[0-5]\d|15:00:00)$/.test(t)))
    return { ...result, sequence: null }
  const seconds = times.map(t => {
    const [h, m, s] = t.split(':').map(Number)
    return h * 3600 + m * 60 + s
  })
  const first = Math.min(...seconds)
  const leaders = seconds.filter(t => t === first).length
  const within = seconds.filter(t => t > first && t - first <= 1800).length
  return { ...result, sequence: { leaders, within, later: up.length - leaders - within } }
}
