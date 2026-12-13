import { getJson } from './client'
import type { Board, BoardRelay, BoardSentimentLatest, BoardSeries, BoardUnavailable } from './contracts.gen'

/** /api/app/board 的类型由后端契约生成（src/qsys/webapp/contracts/board.py）。 */
export type {
  Board, BoardCard, BoardColumn, BoardMismatch, BoardRelay, BoardSentimentLatest, RelayDay, BoardEvent, BoardMeta, BoardSentiment, BoardSeries, BoardShadow,
  BoardUnavailable, CompareGroup, CompareItem, ConceptCurve, EffectItem, LadderRow, LayerRow, MoneyEffect,
} from './contracts.gen'

export type BoardData = Board | BoardUnavailable
export type BoardMode = Board['mode']
export type CompareStatus = Board['compare'][number]['items'][number]['status']

export function fetchBoard(day: string | null, at: string | null, signal?: AbortSignal): Promise<BoardData> {
  const q = new URLSearchParams()
  if (day) q.set('day', day)
  if (day && at) q.set('at', `${day}T${at}`)
  const s = q.toString()
  return getJson<BoardData>(`/api/app/board${s ? `?${s}` : ''}`, signal)
}

export function fetchBoardSeries(day: string, symbol: string, signal?: AbortSignal): Promise<BoardSeries> {
  const q = new URLSearchParams({ day, symbol })
  return getJson<BoardSeries>(`/api/app/board/series?${q}`, signal)
}

/** 近 20 日 1→2、2→3 晋级率（warehouse limit_list_d 直取连板数，不含 ST；#709）。 */
export const fetchBoardRelay = (signal?: AbortSignal) => getJson<BoardRelay>('/api/app/board/relay', signal)

/** 最新看板快照的情绪摘要（市场页连板高度；复用看板缓存）。 */
export const fetchBoardSentiment = (signal?: AbortSignal) => getJson<BoardSentimentLatest>('/api/app/board/sentiment', signal)
