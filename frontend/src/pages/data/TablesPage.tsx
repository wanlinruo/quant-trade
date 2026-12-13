import { useCallback } from 'react'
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
import { DIMS } from './HealthMatrix'
import { DIMENSION_LABEL, domainLabel } from './labels'
import { HEALTH_LABEL, HEALTH_STATUS } from './healthStatus'
import { TableDetail } from './TableDetail'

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
  const fetcher = useCallback((s: AbortSignal) => fetchTables(raw, s), [raw])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: false })
  const ovFetcher = useCallback((s: AbortSignal) => fetchOverview(s), [])
  const ov = usePolling(ovFetcher, { intervalMs: 60_000, enabled: false })
  const d = poll.data as TableList | null
  if (!d) return poll.error ? <Hero s="bad" title="数据接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="数据资产未启用" />
  const ovd = ov.data as DataOverview | null
  const dims = new Map<string, Record<string, Health>>(ovd && ovd.enabled && Array.isArray(ovd.tables) ? ovd.tables.map((t) => [t.id, t.dimensions as Record<string, Health>]) : [])
  const domains = [...new Set(d.rows.map((r) => domainLabel(r.domain)))].sort()
  const rows = domain ? d.rows.filter((r) => domainLabel(r.domain) === domain) : d.rows
  const shown = id ?? rows[0]?.id ?? null
  const cov = (r: DataTableRow) => r.coverage
  return (
    <>
      <Panel title="数据表" flush info="点击行在下方查看概览、字段、质量、血缘与样本。覆盖为后台统计结果，统计中或失败如实标出。"
        extra={<div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'center', maxWidth: '100%', minWidth: 0 }}>
          <Segmented size="small" style={{ maxWidth: '100%', overflowX: 'auto' }} value={domain ?? '全部'} onChange={(v) => setSearch({ domain: v === '全部' ? null : String(v), id: null })} options={['全部', ...domains]} />
          <Checkbox checked={raw} onChange={(e) => setSearch({ raw: e.target.checked ? '1' : null })}>含原始层</Checkbox>
        </div>}>
        <Table size="small" rowKey="id" dataSource={rows} scroll={{ x: 'max-content' }} pagination={{ pageSize: 20, hideOnSinglePage: true }}
          rowClassName={(r) => (r.id === shown ? 'qs-row-sel' : '')}
          onRow={(r) => clickableRowProps(() => { setSearch({ id: r.id, tab: null }); setTimeout(() => document.getElementById('tbl-detail')?.scrollIntoView({ behavior: scrollBehavior() }), 50) })}
          columns={[
            { title: '表', dataIndex: 'name', render: (v: string, r) => <div><Num color={p.head}>{r.id}</Num><div style={{ color: p.muted, fontSize: 12 }}>{v}</div></div> },
            { title: '域', key: 'domain', render: (_, r) => domainLabel(r.domain) },
            { title: '层', dataIndex: 'layer', render: (v: string) => <span style={{ fontSize: 11, padding: '0 6px', border: `1px solid ${p.border}`, borderRadius: 3, color: p.muted }}>{v}</span> },
            { title: '粒度', dataIndex: 'grain', render: (v: string) => <span style={{ color: p.text }}>{v}</span> },
            { title: '行数', key: 'rows', align: 'right', render: (_, r) => cov(r) ? <Num>{int(cov(r)!.rows)}</Num> : r.coverage_state === 'pending' ? <span style={{ color: p.muted }}>统计中</span> : <Missing why="还没有覆盖统计结果" /> },
            { title: '覆盖', key: 'cov', render: (_, r) => cov(r) ? <Num size={12} color={p.muted}>{cov(r)!.first_dt ?? '未知'} ~ · {int(cov(r)!.symbols)} 标的</Num> : <span style={{ color: p.muted }}>—</span> },
            { title: '最近更新', key: 'upd', render: (_, r) => cov(r)?.last_dt ? <Num size={12}>{cov(r)!.last_dt}</Num> : <span style={{ color: p.muted }}>—</span> },
            { title: '五维', key: 'dims', render: (_, r) => dims.has(r.id) ? <Dots dims={dims.get(r.id)!} /> : <StatusTag s={HEALTH_STATUS[r.status]} text={HEALTH_LABEL[r.status]} /> },
            { title: '角色', dataIndex: 'purpose', render: (v: string) => <span title={v} style={{ color: p.muted, fontSize: 12, display: 'inline-block', maxWidth: 220, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{v}</span> },
          ]} />
      </Panel>
      <span id="tbl-detail" style={{ scrollMarginTop: 56 }} />
      {shown ? <TableDetail key={shown} id={shown} tab={q.get('tab')} /> : null}
    </>
  )
}
