import { fullCode, searchStudy } from '../pages/stock/journey'
import { getJson } from '../api/client'
import type { StockLookup, StockUnavailable } from '../api/contracts.gen'
import { useEffect, useMemo, useRef, useState } from 'react'
import { Input, Modal } from 'antd'
import { usePalette } from '../theme/context'
import { APP_PAGES } from './nav'
import { fetchSearchIndex, type SearchItem } from '../api/search'

interface PaletteItem { expires?: number; kind: string; key: string; label: string; hint: string; page: string; params: Record<string, string> }
type IndexState = 'idle' | 'loading' | 'ready' | 'failed'

export const SEARCH_PLACEHOLDER = '搜索股票代码或简称、页面、委托、服务、策略、数据表、指标、告警、节点…'

/** ⌘K 全局搜索：页面与只读业务索引分组展示。 */
export function SearchPalette({ open, recent, onClose, onPick }: { open: boolean; recent: string[]; onClose(): void; onPick(key: string, params?: Record<string, string>): void }) {
  const p = usePalette()
  const [q, setQ] = useState('')
  const [selection, select] = useState<PaletteItem>()
  const resetSelection = () => select(undefined)
  const [remote, setRemote] = useState<SearchItem[]>([])
  const [missing, setMissing] = useState<string[]>([])
  const [indexState, setIndexState] = useState<IndexState>('idle')
  const triggerRef = useRef<HTMLElement | null>(null)
  const didPickRef = useRef(false)

  useEffect(() => {
    if (!open) return
    triggerRef.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
    didPickRef.current = false
    setQ(''); resetSelection(); setRemote([]); setMissing([]); setIndexState('loading')
    const ctl = new AbortController()
    fetchSearchIndex(ctl.signal).then(
      (x) => {
        if (ctl.signal.aborted) return
        setRemote(x.items)
        setMissing(Object.values(x.missing))
        setIndexState('ready')
      },
      () => {
        if (ctl.signal.aborted) return
        setMissing(['业务索引不可访问'])
        setIndexState('failed')
      },
    )
    return () => ctl.abort()
  }, [open])

  const term = q.trim().toUpperCase()
  const [stocks, setStocks] = useState<{ term: string; items: PaletteItem[]; message?: string }>()
  const lookup = open && /^(?:[0-9]{6}(?:\.(?:SH|SZ|BJ))?|[A-Z*\u3400-\u9fff][A-Z*0-9\u3400-\u9fff-]{0,31})$/.test(term)
  useEffect(() => {
    setStocks(undefined)
    if (!lookup) return
    const ctl = new AbortController()
    const timeout = setTimeout(() => {
      ctl.abort()
      setStocks({ term, items: [], message: '股票查询超时' })
    }, 6000)
    const timer = setTimeout(async () => {
      try {
        const result = await getJson<StockLookup | StockUnavailable>('/api/app/stock/search?q=' + encodeURIComponent(term), ctl.signal)
        if (ctl.signal.aborted) return
        if (result.scope === 'unavailable') return setStocks({ term, items: [], message: result.reason })
        const expires = Date.parse(result.expires)
        if (result.scope !== 'matches' || !(expires > Date.now())) throw new Error()
        const items = result.items.filter(x => fullCode.test(x.symbol)).map(x => ({
          expires, kind: '股票', key: x.symbol, label: x.name + ' ' + x.symbol, hint: result.day + ' 盘后',
          page: 'stock', params: { symbol: x.symbol, day: result.day },
        }))
        setStocks({ term, items })
      } catch {
        if (!ctl.signal.aborted) setStocks({ term, items: [], message: '股票查询暂不可用' })
      } finally {
        clearTimeout(timeout)
      }
    }, 250)
    return () => { clearTimeout(timer); clearTimeout(timeout); ctl.abort() }
  }, [lookup, term])

  const pages = useMemo<PaletteItem[]>(
    () => APP_PAGES.map((x) => ({ kind: '页面', key: x.key, label: x.label, hint: x.group, page: x.key, params: {} })),
    [],
  )
  const items = useMemo(() => {
    const s = q.trim().toLowerCase()
    if (!s) return recent.map((k) => pages.find((x) => x.key === k)).filter((x): x is PaletteItem => x !== undefined)
    const business = [...pages, ...remote].filter((x) => `${x.kind} ${x.label} ${x.hint} ${x.key}`.toLowerCase().includes(s)).slice(0, 80)
    return lookup && stocks?.term === term ? [...stocks.items, ...business] : business
  }, [q, recent, remote, pages, lookup, stocks, term])

  const i = Math.max(0, items.findIndex(x => x.kind === selection?.kind && x.key === selection.key))
  const setI = (index: number) => select(items[index])

  useEffect(() => {
    if (!open || items.length === 0) return
    document.getElementById(`qs-search-opt-${i}`)?.scrollIntoView?.({ block: 'nearest' })
  }, [open, i, items.length])

  const pick = (x: PaletteItem) => {
    if (x.expires && x.expires <= Date.now()) {
      setStocks({ term, items: [], message: '股票结果已过期，请重新输入' })
      return
    }
    didPickRef.current = true
    if (x.expires) searchStudy(x.params.symbol, x.params.day)
    else onPick(x.page, x.params)
    onClose()
  }

  const handleAfterClose = () => {
    if (didPickRef.current) {
      const main = document.getElementById('qs-main-content') ?? document.querySelector<HTMLElement>('main[tabindex="-1"]')
      main?.focus()
    } else if (triggerRef.current?.isConnected) {
      triggerRef.current.focus()
    }
  }

  const hasQuery = q.trim().length > 0
  const hasIndexGap = indexState === 'failed' || missing.length > 0
  const emptyText = !hasQuery
    ? '还没有访问记录'
    : indexState === 'loading'
      ? '正在加载业务索引，请稍候…'
      : hasIndexGap
        ? '未找到匹配结果（部分或全部业务索引缺失，无法排除缺失范围中的对象）'
        : '没有匹配的页面或业务对象'

  return (
    <Modal
      open={open}
      onCancel={onClose}
      afterClose={handleAfterClose}
      aria-label="全局搜索"
      footer={null}
      closable={false}
      width="min(520px, calc(100vw - 24px))"
      destroyOnHidden
      styles={{ body: { padding: 0 } }}
    >
      <Input autoFocus size="large" variant="borderless" placeholder={SEARCH_PLACEHOLDER} value={q}
        role="combobox" aria-label="全局搜索输入框" aria-expanded={open} aria-controls="qs-search-listbox"
        aria-activedescendant={items[i] ? `qs-search-opt-${i}` : undefined}
        onChange={(e) => { setQ(e.target.value); resetSelection() }}
        onKeyDown={(e) => {
          if (e.nativeEvent.isComposing || e.keyCode === 229) return
          if (e.key === 'ArrowDown') { e.preventDefault(); if (items.length > 0) setI(Math.min(i + 1, items.length - 1)) }
          else if (e.key === 'ArrowUp') { e.preventDefault(); if (items.length > 0) setI(Math.max(i - 1, 0)) }
          else if (e.key === 'Home') { e.preventDefault(); if (items.length > 0) setI(0) }
          else if (e.key === 'End') { e.preventDefault(); if (items.length > 0) setI(items.length - 1) }
          else if (e.key === 'Enter' && items[i]) {
            e.preventDefault()
            if (!/^[0-9]{6}(?:\.(SH|SZ|BJ))?$/.test(term) || stocks?.term === term) pick(items[i])
          }
        }} />
      <div style={{ borderTop: `1px solid ${p.border}`, maxHeight: 360, overflow: 'auto', padding: 4 }}>
        <div style={{ color: p.muted, fontSize: 11, padding: '6px 10px' }}>
          {hasQuery ? '对象范围：股票、页面、委托、服务、策略、数据表、指标、告警、节点' : '最近访问'}
        </div>
        <div aria-live="polite" aria-atomic="true">
          {lookup && (stocks?.term !== term ? <small>正在查询股票…</small> : <small>{stocks.message}</small>)}
          {indexState === 'loading' && (
            <div style={{ color: p.info, fontSize: 11, padding: '2px 10px' }}>索引加载中…</div>
          )}
          {indexState !== 'loading' && missing.length > 0 && (
            <div style={{ color: p.warn, fontSize: 11, padding: '2px 10px' }}>
              <span aria-hidden="true">▲ </span>
              {indexState === 'failed' ? '业务索引不可访问（页面与股票独立查询）' : `部分索引缺失：${missing.join('；')}`}
            </div>
          )}
          {items.length === 0 && (!lookup || stocks?.term === term) && <div style={{ color: p.muted, padding: '8px 10px' }}>{emptyText}</div>}
        </div>
        <div id="qs-search-listbox" role="listbox" aria-label="搜索结果">
          {items.map((x, n) => (
            <div key={`${x.kind}-${x.key}`} id={`qs-search-opt-${n}`} role="option" aria-selected={n === i} onMouseEnter={() => setI(n)} onClick={() => pick(x)}
              style={{ display: 'flex', justifyContent: 'space-between', gap: 8, padding: '7px 10px', borderRadius: 3, cursor: 'pointer', background: n === i ? 'rgba(127,127,127,.14)' : undefined }}>
              <span style={{ color: p.head, minWidth: 0, overflowWrap: 'anywhere' }}><small style={{ color: p.muted, marginRight: 8 }}>{x.kind}</small>{x.label}</span>
              <span style={{ color: p.muted, fontSize: 12, flexShrink: 0 }}>{x.hint}</span>
            </div>
          ))}
        </div>
      </div>
    </Modal>
  )
}
