import { getJson } from './client'
import type { ArenaBoard, ArenaErrorLedger } from './contracts.gen'

export type {
  ArenaBoard, ArenaCandidatePoint, ArenaDriver, ArenaEquityPoint, ArenaErrorItem, ArenaErrorLedger,
  ArenaGateThresholds, ArenaHistoryDay, ArenaModelStanding, ArenaMonitorPoint, ArenaNoTradeAudit,
  ArenaPickCard, ArenaPoolBriefing, ArenaSectorOverlap,
} from './contracts.gen'
export type ArenaState = ArenaBoard['state']

export const fetchArenaBriefing = (
  day?: string | null,
  modelId?: string | null,
  signal?: AbortSignal,
) => {
  const params = new URLSearchParams()
  if (day) params.set('day', day)
  if (modelId) params.set('model_id', modelId)
  const qs = params.toString()
  return getJson<ArenaBoard>(`/api/app/ailu/arena/briefing${qs ? `?${qs}` : ''}`, signal)
}

export const fetchArenaErrorLedger = (
  day?: string | null,
  lookback = 20,
  slotKey?: string | null,
  modelId?: string | null,
  signal?: AbortSignal,
) => {
  const params = new URLSearchParams()
  if (day) params.set('day', day)
  params.set('lookback', String(lookback))
  if (slotKey && !modelId) params.set('slot_key', slotKey)
  if (modelId) params.set('model_id', modelId)
  const qs = params.toString()
  return getJson<ArenaErrorLedger>(`/api/app/ailu/arena/error-ledger${qs ? `?${qs}` : ''}`, signal)
}
