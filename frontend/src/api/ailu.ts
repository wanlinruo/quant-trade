import { getJson } from './client'
import type { AiluLedger, AiluOverview, AiluTickTrace, KplWorkbench } from './contracts.gen'

export type {
  AiluEquityPoint,
  AiluFunnelStep,
  AiluGateStatus,
  AiluLedger,
  AiluLiveReconcile,
  AiluOverview,
  AiluSentimentSummary,
  AiluSignalItem,
  AiluThemeItem,
  AiluTickPoint,
  AiluTickTrace,
  AiluTimelineStep,
  AiluTradeItem,
} from './contracts.gen'

export type AiluBook = AiluOverview['book']
export type AiluStage = AiluOverview['stage']

export const fetchAiluOverview = (
  day?: string | null,
  book: AiluBook = 'expanded',
  signal?: AbortSignal,
) => {
  const params = new URLSearchParams()
  if (day) params.set('day', day)
  params.set('book', book)
  return getJson<AiluOverview>(`/api/app/ailu/overview?${params.toString()}`, signal)
}

export const fetchAiluLedger = (book: AiluBook = 'expanded', signal?: AbortSignal) => {
  return getJson<AiluLedger>(`/api/app/ailu/ledger?book=${encodeURIComponent(book)}`, signal)
}

export const fetchAiluTickTrace = (day: string, symbol: string, book: AiluBook, signal?: AbortSignal) => {
  const params = new URLSearchParams({ day, symbol, book })
  return getJson<AiluTickTrace>(`/api/app/ailu/tick-trace?${params.toString()}`, signal)
}

export async function fetchKplWorkbench(
  day: string | null, cutoff: string | null, book: AiluBook, signal: AbortSignal,
): Promise<KplWorkbench> {
  const params = new URLSearchParams({ book })
  if (day !== null) params.set('day', day)
  if (cutoff !== null) params.set('cutoff', cutoff)
  const data = await getJson<KplWorkbench>(`/api/app/ailu/workbench?${params}`, signal)
  if (data.schema_version !== 1 || data.book !== book || (day !== null && data.session !== day)
    || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00$/.test(data.cutoff)
    || data.cutoff.slice(0, 10) !== data.session || (cutoff !== null && data.cutoff.slice(11, 19) !== cutoff)) {
    throw new Error('归档响应与查询的账本、日期或时点不符')
  }
  return data
}

export async function fetchMinutes(data: KplWorkbench, symbol: string, signal: AbortSignal) {
  const cutoff = data.cutoff.slice(11, 19)
  const params = new URLSearchParams({ day: data.session, cutoff, book: data.book, symbol })
  const trace = await getJson<import('./contracts.gen').KplTrace>(`/api/app/ailu/workbench/minutes?${params}`, signal)
  if (trace.session !== data.session || trace.book !== data.book || trace.symbol !== symbol || trace.cutoff !== cutoff) {
    throw new Error('分时与当前归档不符')
  }
  return trace
}
