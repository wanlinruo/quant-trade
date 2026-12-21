import { getJson } from '../../api/client'
import type { StockLookup, StockUnavailable } from '../../api/contracts.gen'
import { createContext, useContext, useRef, useState, useLayoutEffect, useSyncExternalStore } from 'react'
import { Button } from 'antd'
import { hrefFor, navigate } from '../../shell/router'

export const Reading = createContext(false)
const path = hrefFor('stock')
const sources = ['news', 'sector', 'board', 'ailu']
export const fullCode = /^[0-9]{6}\.(SH|SZ|BJ)$/
const validVersion = /^[0-9a-f]{64}$/
const scrollable = '.ant-table-body,.ant-table-content,.ant-table-tbody-virtual-holder,.ant-drawer-body'

interface Origin {
  id: number; route: string; address: string; label: string; top: number; day: string; version?: string
  scroll: [HTMLElement, number, number][]; focus: HTMLElement | null
}
let origin: Origin | undefined
let serial = 0

export function parseStudy() {
  const q = new URLSearchParams(location.search)
  const symbol = q.get('symbol') ?? '', day = q.get('day') ?? '', version = q.get('version')
  if (location.pathname !== path || location.hash || !fullCode.test(symbol)
      || !/^\d{4}-\d{2}-\d{2}$/.test(day) || !Number.isFinite(Date.parse(day))
      || new Date(day).toISOString().slice(0, 10) !== day || version !== null && !validVersion.test(version)
      || [...q.keys()].some(k => !['symbol', 'day', 'version'].includes(k) || q.getAll(k).length !== 1)) return null
  return { symbol, day, version }
}

function go(symbol: string, day: string, version: string | null, replace: boolean) {
  const params = new URLSearchParams({ symbol, day })
  if (version) params.set('version', version)
  const url = path + '?' + params
  if (replace) history.replaceState(history.state, '', url)
  else history.pushState({ study: origin?.id }, '', url)
  window.dispatchEvent(new PopStateEvent('popstate'))
}
export function switchStudy(symbol: string, day: string, version: string | null) {
  const current = parseStudy()
  if (!current) return
  // 带版本直达或刷新后仍沿用原交易日版本。来源页和 DOM 只留在内存中。
  const pin = history.state?.studyPin ?? (current.version ? { day: current.day, version: current.version } : null)
  if (pin && !history.state?.studyPin) history.replaceState({ ...history.state, studyPin: pin }, '', location.href)
  const source = origin && history.state?.study === origin.id && origin.day === day ? origin.version : null
  const pinned = pin?.day === day && validVersion.test(pin.version) ? pin.version : null
  go(symbol, day, source ?? pinned ?? version, true)
}

export function arenaSource(day: string, model: string | null) {
  const q = new URLSearchParams(location.search)
  return location.pathname === hrefFor('ailu') && !location.hash &&
    [...q.keys()].every(k => (k === 'day' || k === 'model_id') && q.getAll(k).length === 1) &&
    (!q.has('day') || q.get('day') === day) && q.get('model_id') === model
}

function enter(route: string, label: string, symbol: string, day: string, version?: string) {
  origin = {
    id: ++serial, route, label, day, version, address: location.href, top: window.scrollY,
    focus: document.activeElement instanceof HTMLElement ? document.activeElement : null,
    scroll: [...document.querySelectorAll<HTMLElement>(scrollable)].map(el => [el, el.scrollTop, el.scrollLeft]),
  }
  go(symbol, day, version ?? null, false)
}

let pendingStudy: AbortController | null = null

export function LiveStudy({ symbol, session, snapshot, busy, board = false }: {
  board?: boolean
  symbol: string; session: string; snapshot: object; busy: boolean
}) {
  const reading = useContext(Reading)
  const [reason, setReason] = useState('')
  const active = useRef<AbortController | null>(null)
  useLayoutEffect(() => {
    setReason('')
    return () => { active.current?.abort(); active.current = null }
  }, [symbol, session, snapshot, busy, reading])

  const route = board ? 'board' : 'market'
  const validSource = () => location.pathname === hrefFor(route) && !location.hash &&
    (!location.search || (board && location.search === '?view=live'))
  if (!fullCode.test(symbol) || (!reading && !validSource())) return symbol
  async function resolve() {
    if (busy || reading || !validSource() || active.current) return
    pendingStudy?.abort()
    const address = location.href
    const deadline = performance.now() + 6000
    const ctrl = new AbortController()
    const cancel = () => ctrl.abort()
    window.addEventListener('popstate', cancel, { once: true, signal: ctrl.signal })
    pendingStudy = active.current = ctrl
    ctrl.signal.addEventListener('abort', () => {
      if (active.current === ctrl) {
        active.current = null
        setReason('')
      }
    })
    setReason('核验中…')
    const timer = setTimeout(() => { if (active.current === ctrl) {
      ctrl.abort()
      active.current = null
      setReason('核验超时，请重试')
    } }, 6000)
    try {
      const result = await getJson<StockLookup | StockUnavailable>(
        '/api/app/stock/resolve?' + new URLSearchParams({ symbol, session }), ctrl.signal)
      if (active.current !== ctrl || location.href !== address) return
      if (performance.now() >= deadline) return setReason('核验超时，请重试')
      if (result.scope === 'unavailable') return setReason(result.reason)
      if (result.scope !== 'matches' || result.items.length !== 1 || result.items[0].symbol !== symbol ||
          !/^\d{4}-\d{2}-\d{2}$/.test(result.day) || !(result.day <= session) || !(Date.parse(result.expires) > Date.now())) return setReason('核验失效，请重试')
      setReason('')
      enter(route, board ? '打板看板' : '市场总览', symbol, result.day)
    } catch {
      if (!ctrl.signal.aborted) setReason('暂时无法核验盘后研究')
    } finally {
      window.removeEventListener('popstate', cancel)
      clearTimeout(timer)
      if (pendingStudy === ctrl) pendingStudy = null
      if (active.current === ctrl) active.current = null
    }
  }
  return <><Button size="small" type="link" onClick={resolve} aria-disabled={busy}
    aria-label={symbol + ' 查看盘后研究'}>{board ? '查看最近已收盘交易日研究 →' : symbol}</Button>{reason && <small role="status">{reason}</small>}</>
}

export function ResearchLink({ symbol, day, label, version, compact, arena }: {
  symbol: string; day: string; label: string; version?: string; compact?: boolean
  arena?: { busy: boolean; model: string | null; select(): void }
}) {
  function open() {
    const route = sources.find(k => hrefFor(k) === location.pathname)
    if (!route || location.hash || !fullCode.test(symbol)) return
    const q = new URLSearchParams(location.search)
    if (route === 'news' && q.size) return
    if (route === 'sector' && (!version || !validVersion.test(version))) return
    if (q.has('day') && q.get('day') !== day && !(route === 'sector' && q.get('day') === 'latest')) return
    if (route === 'ailu') {
      if (!arena || arena.busy || !arenaSource(day, arena.model)) return
      arena.select()
    } else if (arena || [...q.keys()].some(k => q.getAll(k).length !== 1 ||
        (k !== 'day' && !(route === 'board' && k === 'view' && q.get(k) === 'final')))) return
    enter(route, label, symbol, day, version)
  }
  if (compact && [0, 6].includes(new Date(day).getUTCDay())) {
    return <small>{symbol} · {day} 周末休市，无当日盘后研究</small>
  }
  return <Button aria-disabled={arena?.busy} onClick={open} type={compact ? 'link' : 'primary'} size={compact ? 'small' : 'middle'}>
    {compact ? symbol + ' · ' + day + ' 盘后研究（交易日待核验）' : '查看个股研究 →'}
  </Button>
}

// 搜索不保活任意业务页。仅本次 SPA 会话创建的历史项可以后退。
const searchSession = performance.timeOrigin
export function fromSearch() {
  return history.state?.stockSearch === searchSession
}

export function searchStudy(symbol: string, day: string) {
  if (!fullCode.test(symbol)) return
  const parent = location.pathname === path ? history.state?.study ?? history.state?.parentStudy : undefined
  history.pushState({ stockSearch: searchSession, parentStudy: parent }, '', path + '?' + new URLSearchParams({ symbol, day }))
  window.dispatchEvent(new PopStateEvent('popstate'))
}

export function returnToSource() {
  if (fromSearch()) return history.back()
  if (origin && history.state?.study === origin.id) history.back()
  else navigate('sector')
}

function subscribe(update: () => void) {
  window.addEventListener('popstate', update)
  return () => window.removeEventListener('popstate', update)
}

export function useJourney() {
  const address = useSyncExternalStore(subscribe, () => location.href)
  const reading = location.pathname === path
  const source = reading && origin && history.state?.study === origin.id ? origin : null
  useLayoutEffect(() => {
    if (reading) {
      const old = history.scrollRestoration
      history.scrollRestoration = 'manual'
      window.scrollTo(0, 0)
      return () => { history.scrollRestoration = old }
    }
    const entry = origin
    if (!entry || address !== entry.address) { origin = undefined; return }
    const restore = () => {
      if (location.href !== address) return
      window.scrollTo(0, entry.top)
      for (const [el, top, left] of entry.scroll) {
        if (el.isConnected) { el.scrollTop = top; el.scrollLeft = left }
      }
      if (entry.focus?.isConnected) entry.focus.focus({ preventScroll: true })
    }
    restore()
    const frame = requestAnimationFrame(restore)
    return () => cancelAnimationFrame(frame)
  }, [reading, address])
  const mounted = source ?? (reading && fromSearch() && origin?.id === history.state.parentStudy ? origin : null)
  return { reading, source, mounted, address }
}
