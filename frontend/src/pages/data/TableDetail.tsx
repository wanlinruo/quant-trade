import { useEffect, useRef, useState } from 'react'
import { Button, Descriptions, Table, Tabs } from 'antd'
import { ArrowLeftOutlined } from '@ant-design/icons'
import { fetchTable, type DependencyInfo as Dependency, type Dim, type Health, type TableDetail as Detail } from '../../api/data'
import { Panel } from '../../page/Panel'
import { goTo, setSearch } from '../../shell/router'
import { usePalette } from '../../theme/context'
import { MONO } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { CoverageText } from './coverage'
import { DIMENSION_LABEL, domainLabel, sourceText } from './labels'
import { shouldHandleSpaClick } from '../../page/a11y'
import { dateTime } from '../../shell/time'
import { HEALTH_LABEL, HEALTH_STATUS } from './healthStatus'
import { TableSample } from './TableSample'
import { Dots } from './TablesPage'

const TABS = ['overview', 'fields', 'quality', 'lineage', 'sample'] as const
type TabKey = (typeof TABS)[number]
const list = (v: string[]) => (v.length ? v.join('、') : '—')

function hasOpenOverlay(): boolean {
  return Boolean(document.querySelector(
    '.ant-modal-wrap:not([style*="display: none"]), .ant-drawer-open, .ant-select-dropdown:not(.ant-select-dropdown-hidden), .ant-dropdown:not(.ant-dropdown-hidden), .ant-popover:not(.ant-popover-hidden), .ant-tooltip:not(.ant-tooltip-hidden)',
  ))
}

function isEditableTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

/** 数据表详情：概览、字段、质量、血缘、样本（§8.13）。子标签写进 ?tab=。 */
export function TableDetail({
  id,
  tab,
  onBackToList,
  focusBackToken = 0,
  outsideFilter = false,
}: {
  id: string
  tab: string | null
  onBackToList?: () => void
  focusBackToken?: number
  outsideFilter?: boolean
}) {
  const p = usePalette()
  const [d, setD] = useState<Detail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const backBtnRef = useRef<HTMLButtonElement | null>(null)
  const sectionRef = useRef<HTMLDivElement | null>(null)
  useEffect(() => {
    const c = new AbortController()
    setD(null); setError(null)
    fetchTable(id, c.signal).then(setD, (e: Error) => { if (e.name !== 'AbortError') setError(e.message) })
    return () => c.abort()
  }, [id])
  useEffect(() => {
    if (focusBackToken > 0 && d?.enabled) {
      backBtnRef.current?.focus()
    }
  }, [focusBackToken, d?.enabled, id])
  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'Escape' || !onBackToList || e.defaultPrevented) return
    if (isEditableTarget(e.target) || hasOpenOverlay()) return
    e.preventDefault()
    onBackToList()
  }
  const backBtn = onBackToList ? (
    <Button ref={backBtnRef} size="small" icon={<ArrowLeftOutlined />} onClick={onBackToList}>
      返回列表
    </Button>
  ) : null
  if (error) return <div ref={sectionRef} onKeyDown={onKeyDown}><Panel title="数据表详情" extra={backBtn}><div style={{ color: p.bad }}>{error}</div></Panel></div>
  if (!d) return <div ref={sectionRef} onKeyDown={onKeyDown}><Panel title="数据表详情" extra={backBtn}><div style={{ color: p.muted }}>加载中</div></Panel></div>
  if (!d.enabled) return null
  const ds = d.contract
  const active: TabKey = (TABS as readonly string[]).includes(tab ?? '') ? (tab as TabKey) : 'overview'
  const health = (h: Health) => <StatusTag s={HEALTH_STATUS[h]} text={HEALTH_LABEL[h]} />

  const overview = (
    <Descriptions size="small" column={1} bordered items={[
      { key: 'p', label: '用途', children: ds.purpose }, { key: 'g', label: '粒度', children: ds.grain },
      { key: 'k', label: '主键', children: list(ds.primary_key) }, { key: 't', label: '时间列', children: list(ds.time_columns) },
      { key: 'pk', label: '分区键', children: list(ds.partition_keys) },
      { key: 's', label: 'schema', children: ds.schema_id ? `${ds.schema_id} v${ds.schema_version}` : '逻辑视图' },
      { key: 'b', label: '构建入口', children: <span style={{ fontFamily: MONO, fontSize: 11 }}>{ds.builder}</span> },
      { key: 'u', label: '更新方式', children: ds.update_mode }, { key: 'l', label: '生命周期', children: ds.lifecycle },
      { key: 'c', label: '覆盖', children: <CoverageText row={d.row} /> },
    ]} />
  )
  const fields = (
    <Table size="small" pagination={false} rowKey={(r) => r.name} dataSource={d.fields} scroll={{ x: 'max-content' }}
      columns={[{ title: '字段', render: (_, r) => <span style={{ fontFamily: MONO }}>{r.name}</span> }, { title: '类型', render: (_, r) => r.type }, { title: '说明', render: (_, r) => r.meaning ?? '尚无字段说明' }]} />
  )
  const quality = (
    <>
      <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 8 }}>
        {(Object.entries(d.dimensions) as [Dim, Health][]).map(([dim, h]) => <span key={dim}>{DIMENSION_LABEL[dim]} {health(h)}</span>)}
      </div>
      {d.reasons.length > 0 && <ul style={{ margin: '0 0 8px', paddingLeft: 18 }}>{d.reasons.map((r, i) => <li key={i}>{r.message}{r.check_id ? `（${r.check_id}）` : ''}</li>)}</ul>}
      {d.evidence.length === 0 ? <div style={{ color: p.muted, marginBottom: 8 }}>没有可用的质检证据</div> : (
        <Table size="small" pagination={false} rowKey={(_, i) => String(i)} dataSource={d.evidence} scroll={{ x: 'max-content' }}
          columns={['check_id', 'dimension', 'status', 'evidence_at', 'violations', 'checked_rows'].map((k) => ({ title: k, dataIndex: k, render: (v: unknown) => (k === 'evidence_at' ? dateTime(v as string | null) : String(v ?? '')) }))} />
      )}
      <div style={{ marginTop: 8, fontSize: 12 }}>适用规则：{d.rules.length === 0 ? '—' : d.rules.map((r) => (
        <a key={r} href={`/app/quality?rule=${encodeURIComponent(r)}`} style={{ marginRight: 10 }} onClick={(e) => { if (!shouldHandleSpaClick(e)) return; e.preventDefault(); goTo('quality', { rule: r }) }}>{r}</a>
      ))}</div>
    </>
  )
  const deps = (rows: Dependency[], dir: '上游' | '下游') => rows.length === 0 ? <div style={{ color: p.muted }}>没有{dir}依赖</div> : (
    <Table size="small" pagination={false} rowKey={(r) => `${r.upstream}->${r.downstream}`} dataSource={rows} scroll={{ x: 'max-content' }}
      columns={[
        { title: dir, render: (_, r) => {
          const target = dir === '上游' ? r.upstream : r.downstream
          return <a href={`/app/tables?id=${encodeURIComponent(target)}&tab=lineage`} onClick={(e) => { if (!shouldHandleSpaClick(e)) return; e.preventDefault(); setSearch({ id: target, tab: 'lineage' }) }}>{target}</a>
        } },
        { title: '关系', dataIndex: 'kind' }, { title: '连接键', render: (_, r) => r.join_keys.map(([a, b]) => `${a}=${b}`).join(', ') || '—' },
        { title: '基数', dataIndex: 'cardinality' }, { title: '要求', dataIndex: 'requirement' }, { title: '允许滞后', dataIndex: 'allowed_lag' },
      ]} />
  )
  const lineage = (
    <>
      <div style={{ marginBottom: 8 }}>数据源：{d.sources.length === 0 ? '—' : d.sources.map((s) => <span key={s.id} style={{ marginRight: 10 }}>{sourceText(s)}</span>)}</div>
      <div style={{ marginBottom: 8, color: p.muted, fontSize: 12 }}>根数据源：{d.root_sources.map(sourceText).join('、') || '—'} · 消费者：{list(ds.consumers)}</div>
      {deps(d.upstream, '上游')}
      <div style={{ height: 8 }} />
      {deps(d.downstream, '下游')}
    </>
  )
  const content: Record<TabKey, React.ReactNode> = { overview, fields, quality, lineage, sample: <TableSample id={ds.id} /> }
  return (
    <div ref={sectionRef} data-testid="table-detail-section" onKeyDown={onKeyDown}>
      <Panel title={<span><span style={{ fontFamily: MONO }}>{ds.id}</span> <span style={{ color: p.muted, fontWeight: 400, fontSize: 12 }}>{ds.name} · {domainLabel(ds.domain)} · {ds.layer} · {ds.status}</span></span>}
        extra={<span style={{ display: 'inline-flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>{backBtn}{health(d.row.status)}<Dots dims={d.dimensions as unknown as Record<string, Health>} /></span>}>
        {outsideFilter && (
          <div role="status" style={{ fontSize: 12, color: p.warn, marginBottom: 8 }}>
            当前列表筛选条件未包含此表，点击“返回列表”可回到当前筛选视图。
          </div>
        )}
        <Tabs size="small" activeKey={active} onChange={(k) => setSearch({ tab: k === 'overview' ? null : k })}
          items={[['overview', '概览'], ['fields', '字段'], ['quality', '质量'], ['lineage', '血缘'], ['sample', '样本']].map(([k, label]) => ({
            key: k, label, children: active === k ? content[k as TabKey] : null,
          }))} />
      </Panel>
    </div>
  )
}
