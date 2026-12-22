import { useEffect, useMemo, useRef, useState } from 'react'
import { Button, Select } from 'antd'
import { ApiError, getJson } from '../../api/client'
import { fetchPreviewInfo } from '../../api/preview'
import type { SectorHistory, SectorOfficial, SectorResearch, SectorReviewed, SectorUnavailable } from '../../api/contracts.gen'
import { PageHead } from '../../page/PageHead'
import { registerPageRefresh } from '../../shell/refresh'
import { setSearch, useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { SectorReview } from './SectorReview'

const legacyDays = ['2026-12-18', '2026-12-17']
const validDate = (day: string) => {
  if (typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)) return false
  const stamp = Date.parse(day)
  return Number.isFinite(stamp) && new Date(stamp).toISOString().slice(0, 10) === day
}
const lifetime = 5 * 60_000
type Ranking = SectorResearch | SectorOfficial
type Result = Ranking | SectorUnavailable
type Visible = ((Ranking | SectorReviewed) & { expires: number }) | SectorUnavailable
const expired = '复核结果已过期，请刷新重新核验'

export function SectorPage() {
  const params = useSearch()
  const [focus, setFocus] = useState<string | undefined>(() => {
    const topic = history.state?.newsTopic
    return !location.search && typeof topic === 'string' ? topic : undefined
  })
  useEffect(() => {
    if (history.state?.newsTopic) history.replaceState(null, '', location.href)
    const previous = location.href
    let studying = false
    const clear = () => {
      if (location.pathname === '/app/stock') { studying = true; return }
      if (!studying || previous !== location.href) setFocus(undefined)
      studying = false
    }
    window.addEventListener('popstate', clear)
    return () => window.removeEventListener('popstate', clear)
  }, [])
  const day = params.get('day') ?? 'latest'
  const invalid = params.getAll('day').length > 1 || (day !== 'latest' && !validDate(day))
  const replay = [...params.keys()].some(k => k !== 'day')
  // key 变化立刻卸载表格及抽屉，旧响应即便晚于下一次切回也不能复用。
  return <Session focus={focus} key={params.toString()} day={day} invalid={invalid} replay={replay} />
}

function Session({ day, invalid, replay, focus }: { focus?: string; day: string; invalid: boolean; replay: boolean }) {
  const seq = useRef(0)
  const cancel = useRef<(() => void) | null>(null)
  // 仅在预览网关确认旧接口后，允许本次页面内主动点选旧日。URL 不能启用它。
  const [preview, setPreview] = useState(false)
  const [manual, setManual] = useState<string>()
  const [days, setDays] = useState<string[]>(invalid || replay ? legacyDays : [])
  const [result, setResult] = useState<Visible>()
  const [revision, setRevision] = useState(0)
  function clearSession() {
    seq.current++
    cancel.current?.()
    setResult(undefined)
    setManual(undefined)
    setPreview(false)
    setDays([])
  }

  function refresh() {
    clearSession()
    setRevision(n => n + 1)
  }

  useEffect(() => {
    if (invalid || replay) return
    const unregister = registerPageRefresh(refresh)
    const hide = clearSession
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
        let page: Result | SectorHistory
        if (manual && preview && day === 'latest' && legacyDays.includes(manual)) {
          const result = await getJson<Result>('/api/app/sector?day=' + manual, controller.signal)
          page = { schema_version: 2, requested: manual, days: legacyDays, selected_day: manual, result }
        } else {
          page = await getJson<Result | SectorHistory>('/api/app/sector?view=review&day=' + day, controller.signal)
        }
        if (seq.current !== id) return
        const mismatch = '日期、版本或核验状态不一致'
        if (page.schema_version !== 2) {
          return reject(page.schema_version === 1 && page.scope === 'unavailable' ? page.reason : mismatch)
        }
        const options = page.days
        if (!Array.isArray(options) || !options.length ||
          !options.every((d, i) => validDate(d) && (legacyDays.includes(d) || d >= '2026-12-21')
            && (i === 0 || options[i - 1] > d))) return reject(mismatch)
        const selected = manual ?? (day === 'latest' ? options[0] : day)
        if (page.requested !== (manual ?? day) || page.selected_day !== selected || !options.includes(selected))
          return reject(mismatch)
        const data = page.result
        if (data.schema_version === 2) {
          const reviewed = data.review.reviewed_at
          if (manual || data.scope !== 'research' || data.basis !== 'suspension_review' ||
            selected !== '2026-12-22' || data.excluded_symbol !== '603360.SH' ||
            typeof data.version !== 'string' || !/^[a-f0-9]{64}$/.test(data.version) ||
            typeof reviewed !== 'string' || !reviewed.endsWith('+08:00') || !Number.isFinite(Date.parse(reviewed)) ||
            Date.parse(reviewed) < Date.parse(data.review.reconciled_at) ||
            Date.parse(reviewed) > Date.parse(data.review.checked_at) ||
            data.review.stocks.some(s => s.symbol === data.excluded_symbol)) return reject(mismatch)
        } else if (data.schema_version !== 1) return reject(mismatch)
        if (data.scope === 'unavailable') {
          if (!manual) setPreview(false)
          setDays(options)
          return reject(data.reason)
        }
        if (data.scope === 'official') {
          const published = data.published_at
          const hex = (value: unknown) => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value)
          if (manual || legacyDays.includes(selected) || !hex(data.version) || !hex(data.snapshot_sha256) ||
            typeof published !== 'string' || !published.endsWith('+08:00') || !Number.isFinite(Date.parse(published)) ||
            Date.parse(published) < Date.parse(selected + 'T19:45:00+08:00') ||
            Date.parse(published) < Date.parse(data.review.reconciled_at) ||
            Date.parse(published) > Date.parse(data.review.checked_at)) return reject(mismatch)
        }
        if ((data.scope !== 'research' && data.scope !== 'official') ||
          typeof data.review.reconciled_at !== 'string' || !Number.isFinite(Date.parse(data.review.reconciled_at)) ||
          typeof data.review.checked_at !== 'string' || !Number.isFinite(Date.parse(data.review.checked_at)) ||
          data.day !== selected || data.review.day !== selected ||
          typeof data.version !== 'string' || !data.version.trim() || data.review.version !== data.version ||
          (legacyDays.includes(selected) ? dateTime(data.review.reviewed_at) === '未知'
            : (data.schema_version === 1 && data.review.reviewed_at !== null) || Date.parse(data.review.reconciled_at) > Date.parse(data.review.checked_at)) ||
          dateTime(data.review.reconciled_at).slice(0, 10) !== selected ||
          dateTime(data.review.checked_at) === '未知'
        ) return reject(mismatch)
        if (!manual) setPreview(false)
        setDays(options)
        const now = Date.now()
        const checked = Date.parse(data.review.checked_at)
        const expires = Math.min(requested, checked) + lifetime
        if (now - requested >= 20_000 || checked > now + 30_000 || now >= expires) return reject(expired)
        expiry = window.setTimeout(() => reject(expired), expires - now)
        setResult({ ...data, expires })
      } catch (err) {
        if (seq.current !== id) return
        if (!manual && day === 'latest' && err instanceof ApiError && err.status === 422) {
          const info = await fetchPreviewInfo(controller.signal).catch(() => null)
          if (seq.current !== id) return
          if (info) {
            setPreview(true)
            setDays(legacyDays)
            return reject('只读预览连接的接口暂不支持最新日，请手动选择历史研究日期')
          }
        }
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
  }, [day, invalid, replay, revision, manual])

  function choose(value: string) {
    if (preview && day === 'latest' && legacyDays.includes(value)) {
      seq.current++
      cancel.current?.()
      setResult(undefined)
      setManual(value)
      return
    }
    const changes: Record<string, string | null> = { day: value }
    for (const key of new URLSearchParams(location.search).keys()) {
      if (key !== 'day') changes[key] = null
    }
    setSearch(changes)
  }
  const ready = result && result.scope !== 'unavailable' && Date.now() < result.expires ? result : null
  const selected = manual ?? (day === 'latest' ? (preview ? '' : days[0]) : day)
  const reason = invalid ? '所选交易日没有经过核验的历史研究快照'
    : result?.scope === 'unavailable' ? result.reason : result ? expired : '正在核验历史数据'
  // 外壳每 5 秒刷新。有效期仍逐次判断，仅复用同一次核验的展示树。
  const view = useMemo(() => {
    const r = ready?.review
    return <SectorReview focus={manual ? undefined : focus} key={selected} day={selected} phase={replay ? 'intraday' : 'close'}
      eligibility={ready ? { available: true, version: ready.version } : { available: false, reason }}
      review={r ? { ...r, official: ready?.scope === 'official', researchNote: [
        selected + ' · 沪深非 ST · 当日成分',
        ...(ready?.schema_version === 2
          ? ['缺少原轮收盘凭证，已独立复核并排除全天停牌的 ' + ready.excluded_symbol] : []),
        '涨停直取与盘中观测差异 ' + r.differences + ' 处',
        '对账 ' + dateTime(r.reconciled_at).slice(11),
        ready?.scope === 'official' ? '定版 ' + dateTime(ready.published_at)
          : r.reviewed_at ? '审定 ' + dateTime(r.reviewed_at) : '按当日同步凭据复核',
        '复核 ' + dateTime(r.checked_at),
      ].join(' · ') } : null} />
  }, [ready, selected, replay, reason, focus, manual])
  return <>
    <PageHead>
      <Select size="small" aria-label="复盘交易日" value={invalid || !days.includes(selected) ? undefined : selected} placeholder="选择日期"
        style={{ width: 124, marginRight: 6 }} options={days.map(value => ({ value, label: value }))}
        onChange={choose} />
      <Button size="small" disabled={invalid || replay || !result} onClick={refresh}>刷新</Button>
    </PageHead>
    {view}
  </>
}
