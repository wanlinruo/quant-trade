import { getJson } from './client'
import type { ArenaBoard, ArenaErrorLedger } from './contracts.gen'

export type {
  ArenaBoard, ArenaCandidatePoint, ArenaDriver, ArenaEquityPoint, ArenaErrorItem, ArenaErrorLedger,
  ArenaGateThresholds, ArenaHistoryDay, ArenaModelStanding, ArenaMonitorPoint, ArenaNoTradeAudit,
  ArenaPickCard, ArenaPoolBriefing, ArenaSectorOverlap,
} from './contracts.gen'
export type ArenaState = ArenaBoard['state']

const q = (day?: string | null) => (day ? `?day=${encodeURIComponent(day)}` : '')

export const fetchArenaBriefing = (day?: string | null, signal?: AbortSignal) =>
  getJson<ArenaBoard>(`/api/app/ailu/arena/briefing${q(day)}`, signal)

export const fetchArenaErrorLedger = (
  day?: string | null,
  lookback = 20,
  slotKey?: string | null,
  signal?: AbortSignal,
) => {
  const params = new URLSearchParams()
  if (day) params.set('day', day)
  params.set('lookback', String(lookback))
  if (slotKey) params.set('slot_key', slotKey)
  const qs = params.toString()
  return getJson<ArenaErrorLedger>(`/api/app/ailu/arena/error-ledger${qs ? `?${qs}` : ''}`, signal)
}
