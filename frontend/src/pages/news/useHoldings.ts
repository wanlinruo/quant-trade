import { useEffect, useState } from 'react'
import { getJson } from '../../api/client'
import type { HoldingSymbols, TradingDisabled } from '../../api/contracts.gen'
import { dateTime } from '../../shell/time'

export function useHoldings(active: boolean) {
  const [value, set] = useState<HoldingSymbols | null>()
  useEffect(() => {
    set(undefined)
    if (!active) return
    const c = new AbortController()
    const expire = () => { c.abort(); set(null) }
    const start = performance.now()
    let timer = setTimeout(expire, 10000)
    getJson<HoldingSymbols | TradingDisabled>('/api/app/trading/holding-symbols', c.signal).then(r => {
      if (c.signal.aborted || document.hidden || location.search) return
      clearTimeout(timer)
      if (r.schema_version !== 1 || !r.enabled || !Array.isArray(r.symbols)) return expire()
      const now = Date.now()
      const at = Date.parse(r.at)
      const midnight = Date.parse(dateTime(r.at).slice(0, 10) + 'T00:00:00+08:00') + 86400000
      const budget = r.valid_for_ms - (performance.now() - start)
      const remaining = Math.min(at + 300000 - now, midnight - now, budget)
      if (!(at <= now && remaining > 0)) return expire()
      set(r)
      timer = setTimeout(expire, remaining)
    }).catch(() => { if (!c.signal.aborted) expire() })
    return () => { c.abort(); clearTimeout(timer) }
  }, [active])
  return active ? value : undefined
}
