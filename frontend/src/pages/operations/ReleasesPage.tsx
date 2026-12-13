import { Descriptions, Drawer, Result, Steps, Table, Tag, Typography } from 'antd'
import { useMemo, useState, type ReactNode } from 'react'
import { fetchReleases, type ReleaseEvent, type ReleasesView } from '../../api/operations'
import type { ReleaseStep } from '../../api/contracts.gen'
import { clickableRowProps } from '../../page/a11y'
import { DrawerNav } from '../../page/DrawerNav'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml } from '../../page/format'
import { Hero, type Kpi } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { dateTime, marketParts } from '../../shell/time'
import { usePalette } from '../../theme/context'
import type { Palette } from '../../theme/palette'
import type { Status } from '../../theme/status'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { shortSha, stateLabel, stateTag, type OpsState } from './common'

const PR_URL = 'https://github.com/wanlinruo/quant-trade/pull/'
const DAY_MS = 86_400_000
const pad = (n: number) => String(n).padStart(2, '0')

/** 截止快照当天（市场时区）的近 30 个自然日：返回首日 00:00 的时间戳。不画未来。 */
function windowStart(capturedAt: string) {
  const p = marketParts(new Date(capturedAt))
  return Date.parse(`${p.year}-${pad(p.month)}-${pad(p.day)}T00:00:00+08:00`) - 29 * DAY_MS
}
const mdOf = (v: number) => { const p = marketParts(new Date(v)); return `${pad(p.month)}-${pad(p.day)}` }

const stepStatus = (s: OpsState): 'finish' | 'error' | 'process' | 'wait' =>
  s === 'ok' || s === 'fixed' ? 'finish' : s === 'failed' ? 'error' : s === 'running' || s === 'warning' ? 'process' : 'wait'

function color(p: Palette, s: OpsState) {
  return s === 'ok' || s === 'fixed' ? p.ok : s === 'failed' ? p.bad : s === 'warning' ? p.warn : s === 'running' ? p.running : p.muted
}

function StepList({ steps }: { steps: ReleaseStep[] | undefined }) {
  if (!steps?.length) return <Missing why="发布记录没有步骤明细" />
  return <Steps orientation="vertical" size="small" items={steps.map((x) => ({
    title: x.label, status: stepStatus(x.state),
    content: [x.state === 'warning' ? '警告' : null, x.at ? dateTime(x.at) : null, x.detail].filter(Boolean).join(' · ') || undefined,
  }))} />
}

type Sel = { kind: 'component'; id: string } | { kind: 'event'; id: string }

export function ReleasesPage() {
  const p = usePalette()
  const { data, error } = useFetch(fetchReleases, [])
  const [sel, setSel] = useState<Sel | null>(null)
  const model = useMemo(() => data?.enabled ? build(data) : null, [data])
  const scatter = useMemo(() => data?.enabled && model ? scatterOption(p, data, model) : null, [p, data, model])
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled || !model || !scatter) return <Result status="info" title="发布与版本快照未配置" subTitle="Web 不直接读取节点白名单或部署记录。" />

  const all = data.component_count; const ok = data.consistent_components
  const known = ok != null && all != null
  // 历史失败发布已由自带补偿恢复（原型：结论条不因此变红，只在 KPI 标出失败次数）；当前状态异常才标红
  const s: Status = data.stale || data.whitelist_consistent === false || data.components.some((x) => x.state === 'failed') ? 'bad'
    : !known || ok !== all ? 'warn' : 'ok'
  const title = data.main_sha
    ? `main ${shortSha(data.main_sha)} · ${known ? `${ok}/${all} 个组件三方一致` : '三方一致性未知'}`
    : known ? `三方一致性 ${ok}/${all}` : '三方一致性未知'
  const subtitle = <span>
    {data.stale && <b style={{ color: p.bad }}>快照已过期（采集于 {dateTime(data.captured_at)}） · </b>}
    workflow、GitHub Deployment、节点 record 三者一致才算发布完成
    {data.main_sha_at && <> · main 取得于 {dateTime(data.main_sha_at)}</>}
    {!data.main_sha && <> · main <Missing why={data.missing.main_sha ?? '快照没有 main 版本'} /></>}
    {!known && <> · 三方 <Missing why={data.missing.three_way ?? '证据不完整'} /></>}
  </span>
  const rollbackOk = data.components.filter((x) => x.rollback_sha).length
  const kpis: Kpi[] = [
    { k: '近 30 日发布', v: String(model.in30.length), sub: `失败 ${model.failed30}`, color: model.failed30 ? p.bad : undefined },
    { k: '回退目标齐全', v: `${rollbackOk} / ${data.components.length}`, color: rollbackOk === data.components.length ? p.ok : p.warn,
      sub: rollbackOk === data.components.length ? undefined : `${data.components.length - rollbackOk} 个组件没有回退目标` },
    data.pending_prune == null ? { k: '待清理旧制品', v: <Missing why={data.missing.pending_prune ?? '快照没有待清理计数（旧快照或未采集）'} /> }
      : { k: '待清理旧制品', v: String(data.pending_prune), sub: '受管 prune 入口', color: data.pending_prune ? p.warn : undefined },
    data.whitelist_consistent == null ? { k: '节点白名单', v: <Missing why={data.missing.whitelist ?? '快照没有白名单比对结果（旧快照或未采集）'} /> }
      : data.whitelist_consistent ? { k: '节点白名单', v: '与 main 一致', color: p.ok } : { k: '节点白名单', v: '不一致', color: p.bad },
  ]

  const comp = sel?.kind === 'component' ? data.components.find((x) => x.id === sel.id) : undefined
  const ev = sel?.kind === 'event' ? data.events.find((x) => x.id === sel.id) : undefined
  const navRows: Sel[] = sel?.kind === 'event' ? model.in30.map((x) => ({ kind: 'event', id: x.id })) : data.components.map((x) => ({ kind: 'component', id: x.id }))
  const labelOf = (id: string) => data.components.find((x) => x.id === id)?.label ?? id
  const sha = (v: string | null | undefined, why: string, muted = false) => v
    ? <span title={v}><Num size={12} color={muted ? p.muted : undefined}>{shortSha(v)}</Num></span> : <Missing why={why} />
  const pr = (n: number | null | undefined, why: string) => n == null ? <Missing why={why} />
    : <a href={`${PR_URL}${n}`} target="_blank" rel="noreferrer" onClick={(e) => e.stopPropagation()}>#{n}</a>

  const onChartClick = (raw: unknown) => {
    const id = (raw as { data?: { id?: string } }).data?.id
    if (id) setSel({ kind: 'event', id })
  }

  let drawer: ReactNode = null
  if (comp) {
    drawer = <>
      <Descriptions size="small" column={1} bordered items={[
        { key: 'at', label: '时间', children: comp.released_at ? <Num>{dateTime(comp.released_at)}</Num> : <Missing why="快照没有发布时间" /> },
        { key: 'sha', label: 'target SHA', children: comp.current_sha ? <Typography.Text code copyable>{comp.current_sha}</Typography.Text> : <Missing why="current 指针没有可信版本记录" /> },
        { key: 'run', label: 'run-id', children: comp.record_id ? <Typography.Text code copyable>{comp.record_id}</Typography.Text> : <Missing why="发布摘要没有该组件的成功记录" /> },
        { key: 'pr', label: 'PR', children: pr(comp.pr_number, '发布记录没有 PR 编号') },
        { key: 'rb', label: '回退目标', children: sha(comp.rollback_sha, data.missing.rollback ?? '发布记录没有回退目标') },
        { key: 'wf', label: 'workflow', children: comp.workflow_id ?? <Missing why={data.missing.three_way ?? '没有 workflow 证据'} /> },
        { key: 'dep', label: 'GitHub Deployment', children: comp.deployment_id ?? <Missing why={data.missing.three_way ?? '没有 Deployment 证据'} /> },
        { key: 'three', label: '三方一致', children: three(comp.three_way_consistent, data) },
      ]} />
      <Typography.Title level={5} style={{ marginTop: 18 }}>发布步骤</Typography.Title>
      <StepList steps={comp.steps} />
    </>
  } else if (ev) {
    drawer = <>
      <Descriptions size="small" column={1} bordered items={[
        { key: 'at', label: '时间', children: <Num>{dateTime(ev.at)}</Num> },
        { key: 'state', label: '结果', children: <span>{stateTag(ev.state)}{ev.current && <Tag style={{ marginLeft: 6 }}>当前在用</Tag>}</span> },
        { key: 'sha', label: 'target SHA', children: ev.sha ? <Typography.Text code copyable>{ev.sha}</Typography.Text> : <Missing why="发布记录没有 source SHA" /> },
        { key: 'run', label: 'run-id', children: ev.run_id ? <Typography.Text code copyable>{ev.run_id}</Typography.Text> : <Missing why="快照没有该次发布的 run-id（旧快照）" /> },
        { key: 'pr', label: 'PR / 说明', children: ev.detail ?? <Missing why="发布记录没有 PR 编号" /> },
      ]} />
      <Typography.Title level={5} style={{ marginTop: 18 }}>发布步骤</Typography.Title>
      <StepList steps={ev.steps} />
    </>
  }
  const selSha = comp?.current_sha ?? ev?.sha
  const selState = comp?.state ?? ev?.state

  return <>
    <Hero s={s} title={title} subtitle={subtitle} kpis={kpis} />
    <Panel title="最近 30 天每个组件发布了什么？"
      info={`每个点一次组件成功或失败的发布记录（截止快照当天 ${mdOf(Date.parse(data.captured_at))}，不画未来）；● 成功，▲ 失败（原失败记录保留），描边＝当前在用的那次。点击看发布记录。`}
      extra={<span style={{ fontSize: 11, color: p.muted }}>● 成功　▲ 失败　◯ 描边＝当前</span>}>
      {model.in30.length ? <>
        <div style={{ minWidth: 640 }}><EChart height={Math.max(220, model.rows.length * 22 + 50)} option={scatter} onClick={onChartClick} label="最近 30 天组件发布记录散点图" /></div>
        <details style={{ marginTop: 8, fontSize: 12 }}>
          <summary style={{ cursor: 'pointer', color: p.muted }}>以列表查看近 30 天发布事件（{model.in30.length} 条，支持键盘操作）</summary>
          <ul style={{ margin: '6px 0 0', paddingLeft: 18, display: 'grid', gap: 4 }}>
            {model.in30.map((e) => (
              <li key={e.id}>
                <button type="button" onClick={() => setSel({ kind: 'event', id: e.id })} style={{ background: 'transparent', border: 'none', color: p.accent, cursor: 'pointer', padding: 0, font: 'inherit', textAlign: 'left' }}>
                  {e.component_id} · {dateTime(e.at).slice(5, 16)} · {e.sha ? shortSha(e.sha) : '版本未知'} · {stateLabel(e.state)}{e.current ? '（当前）' : ''}
                </button>
              </li>
            ))}
          </ul>
        </details>
      </>
        : <MissingBlock height={200} why={data.missing.events ?? '近 30 日快照没有发布记录'} />}
    </Panel>
    <Panel flush title="组件当前版本" info="当前＝current 指针对应的 release.json 记录；回退目标供失败补偿使用（独立组件只前进不回退）。点行看发布证据。">
      <Table size="small" pagination={false} rowKey="id" dataSource={data.components} className="qs-click" scroll={{ x: 'max-content' }}
        onRow={(r) => clickableRowProps(() => setSel({ kind: 'component', id: r.id }))} rowClassName={(r) => (comp?.id === r.id ? 'qs-row-sel' : '')}
        locale={{ emptyText: <Missing why={data.missing.components ?? '快照没有组件记录'} /> }} columns={[
          { title: '组件', dataIndex: 'label', render: (v, r) => <span style={{ display: 'inline-flex', gap: 6, alignItems: 'center' }}><Num color={p.head}>{v}</Num>{r.state !== 'ok' && stateTag(r.state)}</span> },
          { title: '当前', dataIndex: 'current_sha', render: (v: string | null) => v ? <Tag title={v} style={{ fontFamily: 'monospace' }} color={v === data.main_sha ? 'orange' : undefined}>{shortSha(v)}</Tag> : <Missing why="current 指针没有可信版本记录" /> },
          { title: '回退目标', dataIndex: 'rollback_sha', render: (v: string | null) => sha(v, data.missing.rollback ?? '发布记录没有回退目标', true) },
          { title: '发布时间', dataIndex: 'released_at', render: (v: string | null) => v ? <Num size={12} color={p.muted}>{dateTime(v).slice(5, 16)}</Num> : <Missing why="快照没有发布时间" /> },
          { title: 'PR', dataIndex: 'pr_number', render: (v: number | null | undefined) => pr(v, '发布记录没有 PR 编号（旧快照）') },
          { title: '三方一致', dataIndex: 'three_way_consistent', render: (v: boolean | null) => three(v, data) },
          { title: '保留', dataIndex: 'retained_releases', align: 'right', render: (v: number | null | undefined) => v == null ? <Missing why="快照没有保留数" /> : <Num>{v} 个</Num> },
        ]} />
    </Panel>
    {sel && drawer && <Drawer open onClose={() => setSel(null)} width="min(560px, 100vw)"
      title={`${comp?.label ?? labelOf(ev!.component_id)} · ${selSha ? shortSha(selSha) : '版本未知'}`}
      extra={<span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}>
        <DrawerNav<Sel> rows={navRows} current={sel} identify={(x) => `${x.kind}:${x.id}`} onPick={(x) => setSel(x)} copyText={comp?.record_id ?? ev?.run_id ?? sel.id} />
        {selState && stateTag(selState)}</span>}>
      {drawer}
    </Drawer>}
  </>
}

function three(v: boolean | null | undefined, data: ReleasesView) {
  return v == null ? <Missing why={data.missing.three_way ?? '证据不完整'} /> : v ? <StatusTag s="ok" text="一致" /> : <StatusTag s="bad" text="不一致" />
}

function build(data: ReleasesView) {
  const start = windowStart(data.captured_at); const end = Date.parse(data.captured_at)
  const in30 = data.events.filter((e) => { const t = Date.parse(e.at); return t >= start && t <= end })
    .sort((a, b) => Date.parse(b.at) - Date.parse(a.at))
  const rows = data.components.map((x) => ({ id: x.id, label: x.label }))
  for (const e of in30) if (!rows.some((r) => r.id === e.component_id)) rows.push({ id: e.component_id, label: e.component_id })
  return { start, end, in30, rows, failed30: in30.filter((e) => e.state === 'failed').length }
}

function scatterOption(p: Palette, data: ReleasesView, m: ReturnType<typeof build>): EChartsOption {
  const index = new Map(m.rows.map((r, i) => [r.id, i]))
  const byComp = new Map(data.components.map((c) => [c.id, c]))
  const points = m.in30.map((e: ReleaseEvent) => ({
    value: [Date.parse(e.at), index.get(e.component_id)!], id: e.id, ev: e,
    symbol: e.state === 'failed' ? 'triangle' : 'circle',
    itemStyle: { color: color(p, e.state), borderColor: e.current ? p.head : 'transparent', borderWidth: e.current ? 2 : 0 },
  }))
  return {
    animation: false,
    grid: { left: 130, right: 14, top: 10, bottom: 26 },
    tooltip: { trigger: 'item', formatter: (raw: unknown) => {
      const e = (raw as { data: { ev: ReleaseEvent } }).data.ev
      const c = byComp.get(e.component_id)
      const prText = e.detail ?? (e.current && c?.pr_number != null ? `PR #${c.pr_number}` : '无 PR 记录')
      return `<b>${escapeHtml(c?.label ?? e.component_id)}</b>　${escapeHtml(dateTime(e.at))}<br/>${escapeHtml(e.sha ? shortSha(e.sha) : '版本未知')}　${e.state === 'failed' ? '▲ ' : '● '}${escapeHtml(stateLabel(e.state))}`
        + `<br/>${escapeHtml(prText)}${e.current ? '<br/><span style="opacity:.7">当前在用</span>' : ''}`
    } },
    xAxis: { type: 'time', min: m.start, max: m.end, minInterval: DAY_MS, axisLabel: { formatter: mdOf, hideOverlap: true }, splitLine: { show: false } },
    yAxis: { type: 'category', inverse: true, data: m.rows.map((r) => r.label), axisLabel: { color: p.text, fontSize: 11, fontFamily: 'Menlo, monospace', width: 118, overflow: 'truncate' },
      splitLine: { show: true, lineStyle: { color: p.grid } } },
    series: [{ type: 'scatter', symbolSize: 11, data: points }],
  }
}
