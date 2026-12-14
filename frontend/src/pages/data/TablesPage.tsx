import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Checkbox, Result, Segmented, Table } from 'antd'
import { fetchOverview, fetchTables, type DataOverview, type DataTableRow, type Dim, type Health, type TableList } from '../../api/data'
import { clickableRowProps, scrollBehavior } from '../../page/a11y'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { int } from '../../page/format'
import { setSearch, useSearch } from '../../shell/router'
import { usePalette } from '../../theme/context'
import { Missing } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { CoverageBoundary, CoverageMeasuredAt } from './coverage'
import { DIMS } from './HealthMatrix'
import { DIMENSION_LABEL, domainLabel } from './labels'
import { HEALTH_LABEL, HEALTH_STATUS } from './healthStatus'
import { TableDetail } from './TableDetail'

const PAGE_SIZE = 20
const SEVERITY_RANK: Record<Health, number> = { red: 0, yellow: 1, gray: 2, green: 3 }
const ISSUE_WORD: Record<Exclude<Health, 'green'>, string> = { red: '异常', yellow: '警告', gray: '缺证' }

export interface TableHealthSummary {
  worst: Health
  issues: { dim: Dim; health: Exclude<Health, 'green'>; label: string }[]
  dimsNote: string | null
}

/** 综合表总状态与五维健康度取最严重状态；overview 未加载或失败时不把未知维度伪造为 gray 缺证。 */
export function summarizeTableHealth(
  rowStatus: Health,
  dims: Record<string, Health> | undefined,
  overviewState: 'ready' | 'loading' | 'error',
): TableHealthSummary {
  if (!dims) {
    return {
      worst: rowStatus,
      issues: [],
      dimsNote: overviewState === 'error' ? '五维不可读' : overviewState === 'loading' ? '五维加载中' : null,
    }
  }
  let worst: Health = rowStatus
  const issues: TableHealthSummary['issues'] = []
  for (const dim of DIMS) {
    const h = dims[dim]
    if (!h) continue
    if (SEVERITY_RANK[h] < SEVERITY_RANK[worst]) worst = h
    if (h !== 'green') {
      issues.push({
        dim,
        health: h,
        label: `${DIMENSION_LABEL[dim]}·${ISSUE_WORD[h]}`,
      })
    }
  }
  issues.sort((a, b) => SEVERITY_RANK[a.health] - SEVERITY_RANK[b.health])
  return { worst, issues, dimsNote: null }
}

/** 五维点（原型 Dots）：● 绿 ▲ 黄 ✕ 红 ○ 灰，图形与颜色双重编码，并向读屏暴露五维摘要。 */
export function Dots({ dims }: { dims: Record<string, Health> }) {
  const p = usePalette()
  const color = (h: Health) => ({ red: p.bad, yellow: p.warn, green: p.ok, gray: p.muted }[h])
  const sym: Record<Health, string> = { red: '✕', yellow: '▲', green: '●', gray: '○' }
  const summary = DIMS.map((d) => `${DIMENSION_LABEL[d as Dim] ?? d}${HEALTH_LABEL[dims[d] ?? 'gray']}`).join('，')
  return <span role="img" aria-label={`五维健康：${summary}`} style={{ display: 'inline-flex', gap: 3, alignItems: 'center', fontSize: 10, lineHeight: 1 }}>{DIMS.map((d) => {
    const h = dims[d] ?? 'gray'
    return <span key={d} aria-hidden title={`${DIMENSION_LABEL[d as Dim] ?? d}：${HEALTH_LABEL[h]}`} style={{ color: color(h) }}>{sym[h]}</span>
  })}</span>
}

/** 数据表（原型）：上列表、下详情；分域切换；五维点取数据总览的同一组表。 */
export function TablesPage() {
  const p = usePalette()
  const q = useSearch()
  const raw = q.get('raw') === '1'
  const domain = q.get('domain')
  const id = q.get('id')
  const [page, setPage] = useState(1)
  const [focusBackToken, setFocusBackToken] = useState(0)
  const listWrapRef = useRef<HTMLDivElement | null>(null)
  const lastOpenedIdRef = useRef<string | null>(null)
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const fetcher = useCallback((s: AbortSignal) => fetchTables(raw, s), [raw])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: false })
  const ovFetcher = useCallback((s: AbortSignal) => fetchOverview(s), [])
  const ov = usePolling(ovFetcher, { intervalMs: 60_000, enabled: false })
  const d = poll.data as TableList | null

  const rows = useMemo(
    () => (d?.enabled ? (domain ? d.rows.filter((r) => domainLabel(r.domain) === domain) : d.rows) : []),
    [d, domain],
  )

  useEffect(() => () => {
    if (timerRef.current != null) clearTimeout(timerRef.current)
  }, [])

  // URL 指定 ?id= 且命中当前筛选时，自动定位到其所在页码；切换筛选后页码越界时自动夹回有效范围
  useEffect(() => {
    if (!d?.enabled) return
    if (id) {
      const idx = rows.findIndex((r) => r.id === id)
      if (idx >= 0) {
        const targetPage = Math.floor(idx / PAGE_SIZE) + 1
        setPage((prev) => (prev === targetPage ? prev : targetPage))
        return
      }
    }
    const maxPage = Math.max(1, Math.ceil(rows.length / PAGE_SIZE))
    setPage((prev) => (prev > maxPage ? 1 : prev))
  }, [d?.enabled, id, domain, raw, rows])

  if (!d) return poll.error ? <Hero s="bad" title="数据接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="数据资产未启用" />

  const ovd = ov.data as DataOverview | null
  const overviewState: 'ready' | 'loading' | 'error' = ov.error ? 'error' : ovd ? 'ready' : 'loading'
  const dims = new Map<string, Record<string, Health>>(ovd && ovd.enabled && Array.isArray(ovd.tables) ? ovd.tables.map((t) => [t.id, t.dimensions as Record<string, Health>]) : [])
  const domains = [...new Set(d.rows.map((r) => domainLabel(r.domain)))].sort()
  const shown = id ?? rows[0]?.id ?? null
  const outsideFilter = Boolean(id && !rows.some((r) => r.id === id))
  const cov = (r: DataTableRow) => r.coverage

  const openDetail = (targetId: string) => {
    lastOpenedIdRef.current = targetId
    setSearch({ id: targetId, tab: null })
    setFocusBackToken((x) => x + 1)
    if (timerRef.current != null) clearTimeout(timerRef.current)
    timerRef.current = setTimeout(() => document.getElementById('tbl-detail')?.scrollIntoView?.({ behavior: scrollBehavior() }), 50)
  }

  const backToList = () => {
    const targetId = lastOpenedIdRef.current ?? shown
    listWrapRef.current?.scrollIntoView?.({ behavior: scrollBehavior() })
    if (timerRef.current != null) clearTimeout(timerRef.current)
    timerRef.current = setTimeout(() => {
      if (targetId && listWrapRef.current) {
        const rowEl = [...listWrapRef.current.querySelectorAll<HTMLElement>('tr[data-row-key]')]
          .find((el) => el.getAttribute('data-row-key') === targetId)
        if (rowEl) {
          rowEl.focus()
          return
        }
      }
      listWrapRef.current?.focus()
    }, 30)
  }

  const issueColor = (h: Exclude<Health, 'green'>) => (h === 'red' ? p.bad : h === 'yellow' ? p.warn : p.muted)

  return (
    <>
      <div ref={listWrapRef} tabIndex={-1} style={{ outline: 'none' }}>
        <Panel title="数据表" flush info="第一列固定显示表名与最严重状态（含问题/缺证维度摘要）；覆盖起止与统计时间分开展示；点击或按回车打开详情，按 Esc 或点“返回列表”回到原页与筛选。"
          extra={<div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center', maxWidth: '100%', minWidth: 0 }}>
            <Segmented size="small" style={{ maxWidth: '100%', overflowX: 'auto' }} value={domain ?? '全部'} onChange={(v) => { setPage(1); setSearch({ domain: v === '全部' ? null : String(v), id: null }) }} options={['全部', ...domains]} />
            <Checkbox checked={raw} onChange={(e) => { setPage(1); setSearch({ raw: e.target.checked ? '1' : null, id: null }) }}>含原始层</Checkbox>
          </div>}>
          <Table size="small" rowKey="id" dataSource={rows} scroll={{ x: 'max-content' }}
            pagination={{ current: page, pageSize: PAGE_SIZE, hideOnSinglePage: true, onChange: setPage }}
            rowClassName={(r) => (r.id === shown ? 'qs-row-sel' : '')}
            onRow={(r) => clickableRowProps(() => openDetail(r.id))}
            columns={[
              {
                title: '表',
                dataIndex: 'name',
                fixed: 'left',
                width: 196,
                render: (v: string, r) => {
                  const summary = summarizeTableHealth(r.status, dims.get(r.id), overviewState)
                  const topIssues = summary.issues.slice(0, 2)
                  const extraCount = summary.issues.length - topIssues.length
                  return (
                    <div data-testid={`table-primary-${r.id}`} style={{ maxWidth: 180 }}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
                        <span title={r.id} style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', flex: '1 1 auto', minWidth: 0 }}>
                          <Num color={p.head}>{r.id}</Num>
                        </span>
                        <StatusTag s={HEALTH_STATUS[summary.worst]} text={HEALTH_LABEL[summary.worst]} />
                      </div>
                      <div title={v} style={{ color: p.muted, fontSize: 12, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{v}</div>
                      {topIssues.length > 0 && (
                        <div data-testid={`table-issues-${r.id}`} style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginTop: 2, fontSize: 11 }}>
                          {topIssues.map((it) => (
                            <span key={it.dim} style={{ color: issueColor(it.health) }}>{it.label}</span>
                          ))}
                          {extraCount > 0 && <span style={{ color: p.muted }}>+{extraCount}</span>}
                        </div>
                      )}
                      {topIssues.length === 0 && summary.dimsNote && (
                        <div style={{ fontSize: 11, color: p.muted, marginTop: 2 }}>{summary.dimsNote}</div>
                      )}
                    </div>
                  )
                },
              },
              { title: '域', key: 'domain', render: (_, r) => domainLabel(r.domain) },
              { title: '层', dataIndex: 'layer', render: (v: string) => <span style={{ fontSize: 11, padding: '0 6px', border: `1px solid ${p.border}`, borderRadius: 3, color: p.muted }}>{v}</span> },
              { title: '粒度', dataIndex: 'grain', render: (v: string) => <span style={{ color: p.text }}>{v}</span> },
              { title: '行数', key: 'rows', align: 'right', render: (_, r) => cov(r) ? <Num>{int(cov(r)!.rows)}</Num> : r.coverage_state === 'pending' ? <span style={{ color: p.muted }}>统计中</span> : <Missing why={r.coverage_state === 'failed' ? '覆盖统计失败，暂无结果' : '尚未执行覆盖统计'} /> },
              {
                title: '覆盖起点',
                key: 'cov_start',
                render: (_, r) => (
                  <div style={{ fontSize: 12 }}>
                    <CoverageBoundary row={r} bound="start" />
                    {cov(r) && <div style={{ color: p.muted, fontSize: 11 }}>{int(cov(r)!.symbols)} 标的</div>}
                  </div>
                ),
              },
              {
                title: '覆盖截止',
                key: 'cov_end',
                render: (_, r) => <span style={{ fontSize: 12 }}><CoverageBoundary row={r} bound="end" /></span>,
              },
              {
                title: '统计时间',
                key: 'measured_at',
                render: (_, r) => <span style={{ fontSize: 12, color: p.muted }}><CoverageMeasuredAt row={r} /></span>,
              },
              { title: '五维', key: 'dims', render: (_, r) => dims.has(r.id) ? <Dots dims={dims.get(r.id)!} /> : <StatusTag s={HEALTH_STATUS[r.status]} text={HEALTH_LABEL[r.status]} /> },
              { title: '角色', dataIndex: 'purpose', render: (v: string) => <span title={v} style={{ color: p.muted, fontSize: 12, display: 'inline-block', maxWidth: 220, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{v}</span> },
            ]} />
        </Panel>
      </div>
      <span id="tbl-detail" style={{ scrollMarginTop: 56 }} />
      {shown ? <TableDetail key={shown} id={shown} tab={q.get('tab')} onBackToList={backToList} focusBackToken={focusBackToken} outsideFilter={outsideFilter} /> : null}
    </>
  )
}
