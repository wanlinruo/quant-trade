import { createContext, useLayoutEffect, useSyncExternalStore } from 'react'
import { Button } from 'antd'
import { hrefFor, navigate } from '../../shell/router'

export const Reading = createContext(false)
const path = hrefFor('stock')
const sources = ['news', 'sector', 'board']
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

export function ResearchLink({ symbol, day, label, version, compact }: {
  symbol: string; day: string; label: string; version?: string; compact?: boolean
}) {
  function open() {
    const route = sources.find(k => hrefFor(k) === location.pathname)
    if (!route || location.hash || !fullCode.test(symbol)) return
    const q = new URLSearchParams(location.search)
    if (route === 'news' && q.size) return
    if (route === 'sector' && (!version || !validVersion.test(version))) return
    if (q.has('day') && q.get('day') !== day && !(route === 'sector' && q.get('day') === 'latest')) return
    if ([...q.keys()].some(k => q.getAll(k).length !== 1 ||
        (k !== 'day' && !(route === 'board' && k === 'view' && q.get(k) === 'final')))) return
    origin = {
      id: ++serial, route, label, day, version, address: location.href, top: window.scrollY,
      focus: document.activeElement instanceof HTMLElement ? document.activeElement : null,
      scroll: [...document.querySelectorAll<HTMLElement>(scrollable)].map(el => [el, el.scrollTop, el.scrollLeft]),
    }
    go(symbol, day, version ?? null, false)
  }
  if (compact && [0, 6].includes(new Date(day).getUTCDay())) {
    return <small>{symbol} · {day} 周末休市，无当日盘后研究</small>
  }
  return <Button onClick={open} type={compact ? 'link' : 'primary'} size={compact ? 'small' : 'middle'}>
    {compact ? symbol + ' · ' + day + ' 盘后研究（交易日待核验）' : '查看个股研究 →'}
  </Button>
}

export function returnToSource() {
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
  return { reading, source, address }
}
