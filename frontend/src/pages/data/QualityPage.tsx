import { useCallback, useMemo, useState } from 'react'
import { dateTime } from '../../shell/time'
import { WARNING_SOURCE_LABEL } from './labels'
import { Descriptions, Drawer, Result, Segmented, Table, Tag } from 'antd'
import { fetchQuality, fetchRule, qualitySampleUrl, type QualityRun, type QualitySummary, type RuleRow } from '../../api/data'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml } from '../../page/format'
import { DrawerNav } from '../../page/DrawerNav'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { usePolling } from '../../page/usePolling'
import { setSearch, useSearch } from '../../shell/router'
import { usePalette } from '../../theme/context'
import type { Status } from '../../theme/status'
import { MONO } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { MissingBlock } from '../../ui/Missing'

export const ISSUE_BASE = 'https://github.com/wanlinruo/quant-trade/issues/'
const RULE_STATUS: Record<RuleRow['latest_status'], [Status, string]> = { blocking: ['bad', '阻断'], warning: ['warn', '警告'], unknown: ['idle', '无结果'], passed: ['ok', '通过'] }
const RANK: Record<RuleRow['latest_status'], number> = { blocking: 0, warning: 1, unknown: 2, passed: 3 }

/** 按字段 / 表 / 必需关系三层落盘证据聚合整体展示状态（#852）；仅反映落盘证据，不等同流水线运行门禁。 */
export function overallQualityStatus(last: QualityRun | undefined): Status {
  if (!last) return 'idle'
  const f = last.fields
  const t = last.tables
  const r = last.relations_required ?? null
  if ((f?.blocking ?? 0) > 0 || (t?.red ?? 0) > 0 || (r?.red ?? 0) > 0) return 'bad'
  if (!f || !t || !r) return 'warn'
  if (f.warning > 0 || (t.yellow ?? 0) > 0 || (t.gray ?? 0) > 0 || (r.yellow ?? 0) > 0 || (r.gray ?? 0) > 0) return 'warn'
  return 'ok'
}

function RuleDrawer({ id, rows, onPick, onClose }: { id: string; rows: RuleRow[]; onPick(id: string): void; onClose(): void }) {
  const p = usePalette()
  const { data: d, error } = useFetch((s) => fetchRule(id, s), [id])
  const current = rows.find((x) => x.id === id)
  return (
    <Drawer open onClose={onClose} size="large" title={`规则 ${id}`} destroyOnHidden
      extra={current ? <DrawerNav rows={rows} current={current} identify={(x) => x.id} onPick={(x) => onPick(x.id)} copyText={id} /> : null}>
      {error && <div style={{ color: p.bad }}>{error}</div>}
      {!d && !error && <div style={{ color: p.muted }}>加载中</div>}
      {d && d.enabled && (
        <>
          <Descriptions size="small" bordered column={1} items={[
            { key: 'n', label: '名称', children: d.name }, { key: 'c', label: '类别', children: d.category },
            { key: 'cond', label: '通过条件', children: d.condition }, { key: 'l', label: '限制', children: d.limitation },
            { key: 'i', label: '实现', children: <span style={{ fontFamily: MONO, fontSize: 11 }}>{d.implementation}</span> },
            { key: 't', label: '目标', children: d.targets.join('、') || '—' },
          ]} />
          <div style={{ margin: '12px 0 6px', fontWeight: 600 }}>最新结果</div>
          {d.latest.length === 0 ? <div style={{ color: p.muted }}>没有结果</div> : (
            <Table size="small" pagination={false} rowKey={(_, i) => String(i)} dataSource={d.latest} scroll={{ x: 'max-content' }}
              columns={[
                ...['metric_id', 'dataset_id', 'checked_at', 'passed', 'status', 'severity', 'known_issue', 'violations', 'checked_rows', 'detail']
                  .filter((k) => d.latest.some((r) => k in r)).map((k) => ({ title: k, dataIndex: k, render: (v: unknown) => String(v ?? '') })),
                { title: '样本', key: 's', render: (_: unknown, r: (typeof d.latest)[number]) => r.sample_file ? <a href={qualitySampleUrl(r.sample_file)}>下载违规样本</a> : '—' },
              ]} />
          )}
          <div style={{ marginTop: 8, fontSize: 12, color: p.muted }}>历史结果 {d.history.length} 条</div>
        </>
      )}
    </Drawer>
  )
}

/** 数据质量（§8.13）：近 30 次质检结构、警告来源归类、规则表与规则抽屉。 */
export function QualityPage() {
  const p = usePalette()
  const [layer, setLayer] = useState('全部')
  const q = useSearch()
  const rule = q.get('rule')
  const fetcher = useCallback((s: AbortSignal) => fetchQuality(s), [])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: false })
  const d = poll.data as QualitySummary | null
  const option = useMemo<EChartsOption | null>(() => {
    if (!d || !d.enabled) return null
    const runs = d.runs.filter((r) => r.fields != null).toReversed()
    if (runs.length === 0) return null
    const bar = (name: string, key: 'passed' | 'warning' | 'blocking', color: string) => ({ name, type: 'bar' as const, stack: 'fields', data: runs.map((r) => r.fields![key]), itemStyle: { color } })
    return {
      grid: { left: 40, right: 12, top: 28, bottom: 40 }, legend: { top: 0, textStyle: { color: p.muted } },
      tooltip: { trigger: 'axis', formatter: (x: unknown) => {
        const items = x as { dataIndex: number }[]; const r = runs[items[0]?.dataIndex ?? 0]
        if (!r || !r.fields) return ''
        const t = r.tables ? `表级 红${escapeHtml(r.tables.red)} 黄${escapeHtml(r.tables.yellow)} 灰${escapeHtml(r.tables.gray)} 绿${escapeHtml(r.tables.green)}` : '无表级记录'
        const rel = r.relations_required
          ? `必需关系 红${escapeHtml(r.relations_required.red)} 黄${escapeHtml(r.relations_required.yellow)} 灰${escapeHtml(r.relations_required.gray)} 绿${escapeHtml(r.relations_required.green)}`
          : '无必需关系记录'
        return `${escapeHtml(r.run_id)}<br/>${escapeHtml(dateTime(r.checked_at))}<br/>字段 通过${escapeHtml(r.fields.passed)} 警告${escapeHtml(r.fields.warning)} 阻断${escapeHtml(r.fields.blocking)}<br/>${t}<br/>${rel}`
      } },
      xAxis: { type: 'category', data: runs.map((r) => String(r.checked_at).slice(5, 16).replace('T', ' ')), axisLabel: { color: p.muted, rotate: 30 } },
      yAxis: { type: 'value', minInterval: 1, splitLine: { lineStyle: { color: p.grid } } },
      series: [bar('通过', 'passed', p.ok), bar('警告', 'warning', p.warn), bar('阻断', 'blocking', p.bad)],
    }
  }, [d, p])
  if (!d) return poll.error ? <Hero s="bad" title="数据质量接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="数据资产未启用" />
  const last = d.runs[0]
  const unclassified = d.warning_sources.find((w) => w.key === 'unclassified')?.count ?? 0
  const missingTables = d.runs.filter((r) => r.tables === null).length
  const missingRelReq = d.runs.filter((r) => (r.relations_required ?? null) === null).length
  const blockingRuns = d.runs.filter((r) => (r.fields?.blocking ?? 0) > 0 || (r.tables?.red ?? 0) > 0 || (r.relations_required?.red ?? 0) > 0).length
  const layerOf = (r: RuleRow) => r.category === 'dataset/relation' ? (r.id.startsWith('R') ? '关系' : '表') : '字段'
  const rules = d.rules.toSorted((a, b) => RANK[a.latest_status] - RANK[b.latest_status] || a.id.localeCompare(b.id))
  const shownRules = layer === '全部' ? rules : rules.filter((r) => layerOf(r) === layer)
  const relReq = last?.relations_required ?? null
  const tableSummary = !last ? '' : last.tables
    ? `表级 红 ${last.tables.red ?? 0} / 黄 ${last.tables.yellow ?? 0} / 灰 ${last.tables.gray ?? 0} / 绿 ${last.tables.green ?? 0}`
    : '表级 缺证'
  const relSummary = !last ? '' : relReq
    ? `必需关系 红 ${relReq.red ?? 0} / 黄 ${relReq.yellow ?? 0} / 灰 ${relReq.gray ?? 0} / 绿 ${relReq.green ?? 0}`
    : '必需关系 缺证'
  return (
    <>
      <Hero s={overallQualityStatus(last)}
        title={!last ? '还没有质检记录'
          : last.fields
            ? `最近一次字段质检：阻断 ${last.fields.blocking} · 警告 ${last.fields.warning} · 通过 ${last.fields.passed}`
            : '最近一次质检：无字段级记录'}
        subtitle={last ? `${last.checked_at ? dateTime(last.checked_at) : '时间未记录'} · ${last.run_id} · ${tableSummary} · ${relSummary}（仅反映已落盘证据，不等同流水线运行门禁）` : '暂无字段、表或关系级落盘质检记录'}
        kpis={last ? [
          { k: '字段级 阻断 / 警告', v: last.fields ? `${last.fields.blocking} / ${last.fields.warning}` : '缺证', color: !last.fields ? p.warn : last.fields.blocking ? p.bad : last.fields.warning ? p.warn : p.ok, sub: last.fields ? `共 ${last.fields.total} 条` : '本次没有字段级记录' },
          { k: '表级 红 / 黄 / 灰', v: last.tables ? `${last.tables.red ?? 0} / ${last.tables.yellow ?? 0} / ${last.tables.gray ?? 0}` : '缺证', color: !last.tables ? p.warn : (last.tables.red ?? 0) ? p.bad : ((last.tables.yellow ?? 0) || (last.tables.gray ?? 0)) ? p.warn : p.ok, sub: last.tables ? `绿 ${last.tables.green ?? 0} 张` : '本次没有表级记录' },
          { k: '关系级（必需）红 / 黄 / 灰', v: relReq ? `${relReq.red ?? 0} / ${relReq.yellow ?? 0} / ${relReq.gray ?? 0}` : '缺证', color: !relReq ? p.warn : (relReq.red ?? 0) ? p.bad : ((relReq.yellow ?? 0) || (relReq.gray ?? 0)) ? p.warn : p.ok, sub: relReq ? `绿 ${relReq.green ?? 0} 条` : '本次没有必需关系记录' },
          { k: '待归类警告', v: unclassified, color: unclassified ? p.warn : p.ok, sub: unclassified ? '未登记 Issue 或已知问题' : '均已归类' },
        ] : []} />
      <div className="qs-grid-32">
      <Panel title="近 30 次质检的结果构成" info="按字段/表/关系三层 run_id 并集汇总；柱图仅绘制有字段记录的 run，表级与必需关系缺证不按 0 计。">
        {option ? <EChart option={option} height={220} /> : <MissingBlock why="还没有字段级质检记录" height={220} />}
        {d.runs.length > 0 && <div style={{ fontSize: 12, color: p.muted }}>近 {d.runs.length} 次中有阻断/红项 {blockingRuns} 次{missingTables > 0 ? ` · ${missingTables} 次无表级记录` : ''}{missingRelReq > 0 ? ` · ${missingRelReq} 次无必需关系记录` : ''}（缺证不按 0 计）。</div>}
      </Panel>
      <Panel title="警告都来自哪？" info="只看最近一次质检中未通过且非阻断的记录：上游自相矛盾（#653）、已登记缺口（#594）、待归类。">
        <div data-region="warning-sources" style={{ display: 'grid', gap: 8 }}>
          {d.warning_sources.map((g) => (
            <div key={g.key} data-source={g.key} style={{ border: `1px solid ${p.border}`, borderRadius: 4, padding: 10, minWidth: 0 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                <span style={{ color: p.head }}>{WARNING_SOURCE_LABEL[g.key]}</span>
                {g.issue && <a href={`${ISSUE_BASE}${g.issue.slice(1)}`} target="_blank" rel="noreferrer">{g.issue}</a>}
              </div>
              <div style={{ fontSize: 20, color: g.key === 'unclassified' && g.count ? p.warn : p.text }}>{g.count}</div>
              {g.samples.map((s, i) => <div key={i} style={{ fontSize: 11, color: p.muted, overflowWrap: 'anywhere' }}>{s.metric_id} · {s.check_id}</div>)}
            </div>
          ))}
        </div>
      </Panel>
      </div>
      <Panel title="规则" flush info="点击行查看该规则的违规样本与历史。层：dataset/relation 类规则按编号前缀分为表级（T）与关系级（R），其余为字段级。"
        extra={<Segmented size="small" value={layer} onChange={(v) => setLayer(String(v))} options={['全部', '字段', '表', '关系']} />}>
        <Table size="small" rowKey="id" dataSource={shownRules} scroll={{ x: 'max-content' }} pagination={{ pageSize: 30, hideOnSinglePage: true, showSizeChanger: false }}
          rowClassName={(r) => (r.id === rule ? 'qs-row-sel' : '')}
          onRow={(r) => clickableRowProps(() => setSearch({ rule: r.id }))}
          columns={[
            { title: '规则', dataIndex: 'id', render: (v: string, r) => <div><span style={{ fontFamily: MONO, color: p.head }}>{v}</span><div style={{ color: p.muted, fontSize: 12 }}>{r.name}</div></div> },
            { title: '对象', dataIndex: 'scope', render: (v: string) => <span style={{ color: p.muted }}>{v}</span> },
            { title: '层', key: 'layer', render: (_, r) => layerOf(r) },
            { title: '违规 / 行数', key: 'v', align: 'right', render: () => <span title="点开查看该规则的违规明细" style={{ color: p.muted }}>—</span> },
            { title: '结果', dataIndex: 'latest_status', render: (v: RuleRow['latest_status']) => <StatusTag s={RULE_STATUS[v][0]} text={RULE_STATUS[v][1]} /> },
            { title: '已知问题', dataIndex: 'known_issues', render: (v: string[], r) => v.length ? <span>{r.upstream_self_consistency && <Tag>上游自相矛盾</Tag>}{v.join('；')}</span> : '—' },
            { title: 'Issue', key: 'issue', render: (_, r) => { const ids = r.known_issues.join(' ').match(/#\d+/g) ?? []
              return ids.length ? ids.map((x) => <a key={x} href={`${ISSUE_BASE}${x.slice(1)}`} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()} style={{ marginRight: 6 }}>{x}</a>) : '—' } },
          ]} />
      </Panel>
      {rule && <RuleDrawer key={rule} id={rule} rows={rules} onPick={(id) => setSearch({ rule: id })} onClose={() => setSearch({ rule: null })} />}
    </>
  )
}
