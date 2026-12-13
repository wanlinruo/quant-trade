import { useMemo } from 'react'
import { Collapse, Descriptions, Result, Select, Table } from 'antd'
import { fetchCatalog, fetchMetric, type CatalogList, type MetricRow } from '../../api/data'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { setSearch, useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { KIND_LABEL as KIND, METRIC_STATUS, METRIC_STATUS_ORDER, lineageText } from './labels'
import { MONO } from '../../ui/Num'
import { MissingBlock } from '../../ui/Missing'


function MetricDetail({ id }: { id: string }) {
  const p = usePalette()
  const { data: d, error } = useFetch((s) => fetchMetric(id, s), [id])
  const option = useMemo<EChartsOption | null>(() => {
    if (!d || !d.enabled || d.history.length === 0) return null
    const rows = d.history.toSorted((a, b) => String(a.checked_at).localeCompare(String(b.checked_at)))
    return {
      grid: { left: 40, right: 12, top: 12, bottom: 24 },
      xAxis: { type: 'category', data: rows.map((r) => dateTime(r.checked_at).slice(0, 16)) },
      yAxis: { type: 'value', minInterval: 1, splitLine: { lineStyle: { color: p.grid } } },
      series: [{ name: '违规数', type: 'line', connectNulls: false, data: rows.map((r) => (typeof r.violations === 'number' ? r.violations : null)), lineStyle: { color: p.bad } }],
    }
  }, [d, p])
  if (error) return <Panel title="指标详情"><div style={{ color: p.bad }}>{error}</div></Panel>
  if (!d || !d.enabled) return <Panel title="指标详情"><div style={{ color: p.muted }}>加载中</div></Panel>
  const r = d.row
  const join = (v: string[]) => (v.length ? v.join('、') : '—')
  // 原型：一个详情面板内依次是口径、近 30 次违规走势、人工与第三方证据；最近检查明细折叠
  return (
    <Panel title={<span><span style={{ fontFamily: MONO }}>{r.id}</span> <span style={{ color: p.muted, fontWeight: 400, fontSize: 12 }}>{r.meaning ?? '含义待查'}</span></span>}
      info="来源：直取 = 数据源接口原值；纯派生 = 直取列的确定性算术（数据铁律）。"
      extra={<span style={{ color: METRIC_STATUS[r.status].pill === 'bad' ? p.bad : METRIC_STATUS[r.status].pill === 'warn' ? p.warn : METRIC_STATUS[r.status].pill === 'ok' ? p.ok : p.muted, fontSize: 12 }}>
        {METRIC_STATUS[r.status].pill === 'warn' || METRIC_STATUS[r.status].pill === 'bad' ? '▲ ' : ''}{METRIC_STATUS[r.status].label}{r.issues.length ? `：${r.issues[0]}` : ''}</span>}>
      <Descriptions size="small" bordered column={1} items={[
        { key: 'def', label: '定义', children: r.meaning ?? '含义待查' },
        { key: 'u_v', label: '单位 / 有效性', children: `单位未登记 · ${r.validity}` },
        { key: 'k', label: '来源类型', children: KIND[r.kind] ?? r.kind },
        { key: 'chk', label: '最后检查 / 状态', children: `${r.last_checked_at ? dateTime(r.last_checked_at) : '尚无检查记录'} · ${METRIC_STATUS[r.status].label}${r.issues.length ? `（${r.issues.join('；')}）` : ''}` },
      ]} />
      <Collapse size="small" style={{ marginTop: 8 }} items={[{
        key: 'lineage',
        label: '来源与血缘详情（直取 / 公式 / 上下游）',
        children: (
          <Descriptions size="small" bordered column={1} items={[
            { key: 'src', label: '来源明细', children: lineageText(r) },
            { key: 'f', label: '公式', children: d.formula ? <span style={{ fontFamily: MONO }}>{d.formula}</span> : '—' },
            { key: 'pa', label: '参数', children: Object.keys(d.params).length ? Object.entries(d.params).map(([k, v]) => `${k}=${String(v)}`).join(', ') : '—' },
            { key: 'u', label: '上游 / 根数据源', children: `${join(d.upstream)} · ${join(r.roots)}` },
            { key: 'd', label: '下游 / 外部消费者', children: `${join(d.downstream)} · ${join(d.ext_consumers)}` },
          ]} />
        ),
      }]} />
      <div style={{ margin: '12px 0 4px', color: p.head, fontWeight: 600 }}>近期违规数</div>
      {option ? <EChart option={option} height={150} /> : <MissingBlock why="这个指标还没有检查历史" height={150} />}
      <div style={{ margin: '12px 0 4px', color: p.head, fontWeight: 600 }}>人工与第三方证据</div>
      <Table size="small" pagination={false} rowKey={(_, i) => String(i)} dataSource={d.evidence} scroll={{ x: 'max-content' }} locale={{ emptyText: '暂无人工抽样记录' }}
        columns={[
          { title: '日期', dataIndex: 'dt' }, { title: '标的', dataIndex: 'symbol' }, { title: '本系统值', dataIndex: 'our_value' },
          { title: '参考值', dataIndex: 'reference_value' }, { title: '参考来源', dataIndex: 'reference_source' }, { title: '核验人', dataIndex: 'checked_by' },
          { title: '结论', dataIndex: 'verdict' }, { title: '时间', dataIndex: 'checked_at', render: (v: string | null) => dateTime(v) }, { title: '备注', dataIndex: 'note' },
        ]} />
      {d.checks.length > 0 && <Collapse size="small" style={{ marginTop: 10 }} items={[{ key: 'c', label: `最近检查明细（${d.checks.length}）`, children:
        <Table size="small" pagination={false} rowKey={(_, i) => String(i)} dataSource={d.checks} scroll={{ x: 'max-content' }}
          columns={['check_id', 'checked_at', 'passed', 'severity', 'known_issue', 'violations', 'checked_rows', 'detail'].map((k) => ({ title: k, dataIndex: k, render: (v: unknown) => (k === 'checked_at' ? dateTime(v as string | null) : String(v ?? '')) }))} /> }]} />}
    </Panel>
  )
}

/** 指标字典（§8.13）：口径、来源（直取/纯派生）、检查与人工抽样验真。筛选写进 URL。 */
export function CatalogPage() {
  const p = usePalette()
  const q = useSearch()
  const f = { dataset: q.get('dataset'), kind: q.get('kind'), status: q.get('status') }
  const id = q.get('id')
  const { data, error } = useFetch((s) => fetchCatalog(f, s), [f.dataset, f.kind, f.status])
  const d = data as CatalogList | null
  if (error) return <Hero s="bad" title="指标字典接口无法访问" subtitle={error} />
  if (!d) return <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="指标字典未启用" />
  const s = d.summary
  const isCount = (v: unknown): v is number => typeof v === 'number' && Number.isInteger(v) && v >= 0
  const hasBuckets = isCount(s.passed) && isCount(s.failed) && isCount(s.known_issue)
    && isCount(s.unverified) && isCount(s.uncovered) && isCount(s.unknown)
    && s.passed + s.failed + s.known_issue + s.unverified + s.uncovered + s.unknown === s.total
  const passed = hasBuckets ? s.passed : 0
  const failed = hasBuckets ? s.failed : 0
  const knownIssue = hasBuckets ? s.known_issue : 0
  const unverified = hasBuckets ? s.unverified : 0
  const uncovered = hasBuckets ? s.uncovered : 0
  const unknown = hasBuckets ? s.unknown : 0
  const waitCount = hasBuckets ? unverified + uncovered + unknown : s.pending
  const heroStatus = !s.latest_run || s.total === 0
    ? 'idle'
    : !hasBuckets
      ? 'warn'
      : failed > 0
        ? 'bad'
        : (knownIssue + waitCount > 0)
          ? 'warn'
          : 'ok'
  const heroTitle = hasBuckets
    ? [
      `${s.total} 个指标`,
      `通过 ${passed}`,
      failed ? `已检查且失败 ${failed}` : null,
      knownIssue ? `已知缺陷 ${knownIssue}` : null,
      waitCount ? `待验/未覆盖 ${waitCount}` : null,
    ].filter(Boolean).join(' · ')
    : `${s.total} 个指标 · 已覆盖 ${s.covered}${s.pending ? ` · 待处理 ${s.pending}` : ''}`
  // 原型：默认展开第一个指标（列表已按问题优先排序）；URL 指定 id 时以 URL 为准
  const shown = id ?? d.rows[0]?.id ?? null
  return (
    <>
      <Hero s={heroStatus} title={heroTitle}
        subtitle={`${hasBuckets ? '覆盖（有检查记录）≠ 全部通过' : '旧接口未提供互斥状态分桶，无法确认全部通过'} · 覆盖 ${s.covered}/${s.total} · 最近一次质检 ${s.latest_run ? dateTime(s.latest_run) : '无记录'}`}
        kpis={[
          ...Object.entries(s.by_kind).map(([k, n]) => ({ k: KIND[k] ?? k, v: n })),
          hasBuckets
            ? { k: '检查结果（通 / 败 / 知）', v: `${passed} / ${failed} / ${knownIssue}`, color: failed ? p.bad : (knownIssue + waitCount) ? p.warn : p.ok, sub: `覆盖 ${s.covered}/${s.total} · 待验/未覆盖 ${waitCount}` }
            : { k: '已覆盖 / 待验证', v: `${s.covered} / ${s.pending}`, color: s.pending ? p.warn : p.ok },
        ]} />
      <div className="qs-master-detail">
      <Panel title="指标" flush extra={
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, maxWidth: '100%', minWidth: 0 }}>
          <Select size="small" allowClear showSearch aria-label="按表筛选" placeholder="按表" style={{ width: 180, maxWidth: '100%' }} value={f.dataset ?? undefined} onChange={(v) => setSearch({ dataset: v ?? null })} options={d.datasets.map((x) => ({ value: x, label: x }))} />
          <Select size="small" allowClear aria-label="按来源筛选" placeholder="按来源" style={{ width: 120, maxWidth: '100%' }} value={f.kind ?? undefined} onChange={(v) => setSearch({ kind: v ?? null })} options={d.kinds.map((x) => ({ value: x, label: KIND[x] ?? x }))} />
          <Select size="small" allowClear aria-label="按状态筛选" placeholder="按状态" style={{ width: 120, maxWidth: '100%' }} value={f.status ?? undefined} onChange={(v) => setSearch({ status: v ?? null })} options={METRIC_STATUS_ORDER.map((v) => ({ value: v, label: METRIC_STATUS[v].label }))} />
        </div>}>
        <Table size="small" rowKey="id" dataSource={d.rows} scroll={{ x: 'max-content' }} pagination={{ pageSize: 30, hideOnSinglePage: true, showSizeChanger: false }}
          rowClassName={(r) => (r.id === shown ? 'ant-table-row-selected' : '')}
          onRow={(r) => clickableRowProps(() => setSearch({ id: r.id }))}
          columns={[
            // 主从布局：列表只留指标、类型、状态；含义与问题在右侧详情
            { title: '指标', dataIndex: 'id', render: (v: string, r) => <div style={{ minWidth: 0 }}>
              <div style={{ fontFamily: MONO, color: p.head, fontSize: 12 }}>{v}</div>
              <div style={{ color: p.muted, fontSize: 11, maxWidth: 260, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={r.meaning ?? undefined}>{r.meaning ?? '含义待查'}</div></div> },
            { title: '类型', key: 'k', render: (_, r) => <span title={lineageText(r)} style={{ fontSize: 12 }}>{KIND[r.kind] ?? r.kind}</span> },
            { title: '状态', dataIndex: 'status', render: (v: MetricRow['status'], r) => { const pill = METRIC_STATUS[v].pill; return <span title={r.issues.join('；') || undefined} style={{ color: pill === 'bad' ? p.bad : pill === 'warn' ? p.warn : pill === 'ok' ? p.ok : p.muted, whiteSpace: 'nowrap' }}>{METRIC_STATUS[v].label}{r.issues.length ? ' ⓘ' : ''}</span> } },
          ]} />
      </Panel>
      <div className="qs-detail-pane" style={{ minWidth: 0 }}>{shown ? <MetricDetail key={shown} id={shown} /> : null}</div>
      </div>
    </>
  )
}
