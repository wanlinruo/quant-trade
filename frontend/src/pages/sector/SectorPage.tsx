import { useEffect, useRef, useState } from 'react'
import { Button, Select } from 'antd'
import { getJson } from '../../api/client'
import type { SectorResearch, SectorUnavailable } from '../../api/contracts.gen'
import { PageHead } from '../../page/PageHead'
import { registerPageRefresh } from '../../shell/refresh'
import { setSearch, useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { SectorReview } from './SectorReview'

const days = ['2026-12-18', '2026-12-17']
const lifetime = 5 * 60_000
type Result = SectorResearch | SectorUnavailable
type Visible = (SectorResearch & { expires: number }) | SectorUnavailable
const expired = '复核结果已过期，请刷新重新核验'

export function SectorPage() {
  const params = useSearch()
  const day = params.get('day') ?? days[0]
  const invalid = params.getAll('day').length > 1 || !days.includes(day)
  const replay = [...params.keys()].some(k => k !== 'day')
  // key 变化立刻卸载表格及抽屉，旧响应即便晚于下一次切回也不能复用。
  return <Session key={params.toString()} day={day} invalid={invalid} replay={replay} />
}

function Session({ day, invalid, replay }: { day: string; invalid: boolean; replay: boolean }) {
  const seq = useRef(0)
  const cancel = useRef<(() => void) | null>(null)
  const [result, setResult] = useState<Visible>()
  const [revision, setRevision] = useState(0)
  function refresh() {
    seq.current++
    setResult(undefined)
    setRevision(n => n + 1)
  }

  useEffect(() => {
    if (invalid || replay) return
    const unregister = registerPageRefresh(refresh)
    const hide = () => { seq.current++; cancel.current?.(); setResult(undefined) }
    const visibility = () => document.hidden ? hide() : refresh()
    const restore = (e: PageTransitionEvent) => { if (e.persisted) refresh() }
    document.addEventListener('visibilitychange', visibility)
    window.addEventListener('pagehide', hide)
    window.addEventListener('pageshow', restore)
    return () => {
      unregister()
      document.removeEventListener('visibilitychange', visibility)
      window.removeEventListener('pagehide', hide)
      window.removeEventListener('pageshow', restore)
    }
  }, [invalid, replay])

  useEffect(() => {
    if (invalid || replay || document.hidden) return
    const id = ++seq.current
    const controller = new AbortController()
    const reject = (reason: string) => {
      if (seq.current !== id) return
      seq.current++
      controller.abort()
      setResult({ schema_version: 1, scope: 'unavailable', reason })
    }
    const requested = Date.now()
    const timeout = window.setTimeout(() => reject('请求超时，请刷新重试'), 20_000)
    let expiry: number | undefined
    const start = window.setTimeout(async () => {
      if (seq.current !== id || document.hidden) return
      try {
        const data = await getJson<Result>('/api/app/sector?day=' + day, controller.signal)
        if (seq.current !== id) return
        if (data.schema_version !== 1 || (data.scope !== 'unavailable' && (
          data.scope !== 'research' || data.day !== day || data.review.day !== day ||
          !data.version || data.review.version !== data.version ||
          dateTime(data.review.reviewed_at) === '未知' || dateTime(data.review.reconciled_at).slice(0, 10) !== day || dateTime(data.review.checked_at) === '未知'
        ))) return reject('日期、版本或核验状态不一致')
        if (data.scope === 'unavailable') return reject(data.reason)
        const now = Date.now()
        const checked = Date.parse(data.review.checked_at)
        const expires = Math.min(requested, checked) + lifetime
        if (now - requested >= 20_000 || checked > now + 30_000 || now >= expires) return reject(expired)
        expiry = window.setTimeout(() => reject(expired), expires - now)
        setResult({ ...data, expires })
      } catch {
        reject('无法读取复盘结果，请稍后刷新')
      } finally {
        window.clearTimeout(timeout)
      }
    }, 0)
    cancel.current = () => {
      window.clearTimeout(start)
      window.clearTimeout(timeout)
      window.clearTimeout(expiry)
      controller.abort()
    }
    return () => {
      seq.current++
      cancel.current?.()
      cancel.current = null
    }
  }, [day, invalid, replay, revision])

  function choose(value: string) {
    const changes: Record<string, string | null> = { day: value }
    for (const key of new URLSearchParams(location.search).keys()) {
      if (key !== 'day') changes[key] = null
    }
    setSearch(changes)
  }
  const ready = result?.scope === 'research' && Date.now() < result.expires ? result : null
  const r = ready?.review
  const reason = invalid ? '所选交易日没有经过核验的历史研究快照'
    : result?.scope === 'unavailable' ? result.reason : result ? expired : '正在核验历史数据'
  return <>
    <PageHead>
      <Select size="small" aria-label="复盘交易日" value={invalid ? undefined : day} placeholder="选择日期"
        style={{ width: 124, marginRight: 6 }} options={days.map(value => ({ value, label: value }))}
        onChange={choose} />
      <Button size="small" disabled={invalid || replay || !result} onClick={refresh}>刷新</Button>
    </PageHead>
    <SectorReview day={day} phase={replay ? 'intraday' : 'close'}
      eligibility={ready ? { available: true, version: ready.version } : { available: false, reason }}
      review={r ? { ...r, researchNote: [
        day + ' · 沪深非 ST · 当日成分',
        '涨停直取与盘中观测差异 ' + r.differences + ' 处',
        '对账 ' + dateTime(r.reconciled_at).slice(11), '审定 ' + dateTime(r.reviewed_at), '复核 ' + dateTime(r.checked_at),
      ].join(' · ') } : null} />
  </>
}
