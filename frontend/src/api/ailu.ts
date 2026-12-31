import { getJson } from './client'
import type { AiluLedger, AiluOverview, AiluTickTrace } from './contracts.gen'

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
