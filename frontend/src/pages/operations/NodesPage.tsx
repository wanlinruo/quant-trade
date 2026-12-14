import { Descriptions, Drawer, Result, Table, Tag, Timeline } from 'antd'
import { memo, useMemo, useState, type ReactNode } from 'react'
import { fetchAlerts, type AlertItem } from '../../api/alerts'
import { fetchNodes, type LinkInfo, type NodeInfo, type NodesView, type ProcessInfo } from '../../api/operations'
import type { DiskInfo, MetricPoint } from '../../api/contracts.gen'
import { clickableRowProps } from '../../page/a11y'
import { DrawerNav } from '../../page/DrawerNav'
import { EChart, type EChartsOption } from '../../page/EChart'
import { pct } from '../../page/format'
import { Hero, type Kpi } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { Link } from '../../shell/router'
import { axisHm, dateTime, marketParts } from '../../shell/time'
import { usePalette } from '../../theme/context'
import type { Palette } from '../../theme/palette'
import type { Status } from '../../theme/status'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { Spark } from '../../ui/Spark'
import { bytes, elapsed, memBytes, stateLabel, stateTag, type OpsState } from './common'

/** 节点资源采样约每分钟一点；相邻两点间隔超过 3 分钟视为缺口，断开不连线（§9）。 */
const NODE_GAP_MS = 3 * 60_000
const pad = (n: number) => String(n).padStart(2, '0')
const md = (iso: string) => dateTime(iso).slice(5, 19)

/** 按时间断开：间隔超过 gap 的两点之间插入 null，图表在此断开；值原样保留，不插值。 */
function withGaps(points: MetricPoint[], gapMs: number, scale = 1): [number, number | null][] {
  const out: [number, number | null][] = []
  let last: number | null = null
  for (const pt of points) {
    const t = Date.parse(pt.at)
    if (!Number.isFinite(t)) continue
    if (last !== null && t - last > gapMs) out.push([last + 1, null])
    out.push([t, pt.value == null ? null : pt.value * scale])
    last = t
  }
  return out
}

/** 链路序列的采样间隔不固定：取中位间隔的 3 倍为缺口阈值（至少 3 分钟）。 */
function linkGap(points: MetricPoint[]) {
  const ts = points.map((x) => Date.parse(x.at)).filter(Number.isFinite)
  const diffs = ts.slice(1).map((t, i) => t - ts[i]).sort((a, b) => a - b)
  const median = diffs.length ? diffs[Math.floor(diffs.length / 2)] : 0
  return Math.max(NODE_GAP_MS, median * 3)
}

/** 交易时段灰底：按市场时区钟点 09:15–11:30、13:00–15:00，跳过周六周日；节假日没有日历，不推断。 */
function sessionAreas(from: number, to: number) {
  const areas: [{ xAxis: number }, { xAxis: number }][] = []
  const seen = new Set<string>()
  for (let t = from; t <= to + 86_400_000; t += 3_600_000) {
    const p = marketParts(new Date(t))
    const day = `${p.year}-${pad(p.month)}-${pad(p.day)}`
    if (seen.has(day)) continue
    seen.add(day)
    if (p.weekday === 0 || p.weekday === 6) continue
    for (const [a, b] of [['09:15', '11:30'], ['13:00', '15:00']]) {
      const s = Math.max(from, Date.parse(`${day}T${a}:00+08:00`)); const e = Math.min(to, Date.parse(`${day}T${b}:00+08:00`))
      if (s < e) areas.push([{ xAxis: s }, { xAxis: e }])
    }
  }
  return areas
}

function smallChart(p: Palette, title: string, points: MetricPoint[], warnAt: number, color: string, capturedAt: string): EChartsOption {
  const data = withGaps(points, NODE_GAP_MS, 100)
  const from = data.length ? data[0][0] : Date.parse(capturedAt)
  // 不画未来：横轴止于最后一个采样与快照时刻中较晚者
  const to = Math.max(data.length ? data[data.length - 1][0] : from, Date.parse(capturedAt))
  return {
    animation: false,
    title: { text: title, left: 0, top: 0, textStyle: { color: p.muted, fontSize: 11, fontWeight: 'normal' } },
    grid: { left: 34, right: 8, top: 22, bottom: 20 },
    tooltip: { trigger: 'axis', valueFormatter: (v) => typeof v === 'number' ? `${v.toFixed(1)}%` : '缺失' },
    xAxis: { type: 'time', min: from, max: to, axisLabel: { formatter: axisHm, hideOverlap: true }, splitLine: { show: false } },
    yAxis: { type: 'value', min: 0, max: 100, splitNumber: 2 },
    series: [{
      type: 'line', data, showSymbol: false, connectNulls: false, lineStyle: { color, width: 1.4 }, itemStyle: { color }, areaStyle: { color, opacity: 0.12 },
      markLine: { silent: true, symbol: 'none', label: { show: false }, lineStyle: { color: p.warn, type: 'dashed' }, data: [{ yAxis: warnAt }] },
      markArea: { silent: true, itemStyle: { color: p.idle, opacity: 0.18 }, label: { show: false }, data: sessionAreas(from, to) },
    }],
  }
}

const ISSUE_126_URL = 'https://github.com/wanlinruo/quant-trade/issues/126'

function formatAbsBytes(abs: number): string {
  if (abs >= 2 ** 30) return `${(abs / 2 ** 30).toFixed(1)} GiB`
  if (abs === 0) return '0 MiB'
  const mib = Math.round(abs / 2 ** 20)
  return mib === 0 ? '< 1 MiB' : `${mib} MiB`
}

function formatHeadroom(free: number, failBelow: number): { text: string; below: boolean; zero: boolean } {
  const delta = free - failBelow
  if (delta === 0) return { text: '恰好在失败线上（0 MiB）', below: false, zero: true }
  if (delta > 0) return { text: `距失败线余 +${formatAbsBytes(delta)}`, below: false, zero: false }
  return { text: `低于失败线 ${formatAbsBytes(-delta)}`, below: true, zero: false }
}

/** Linux 磁盘由本轮 ops-snapshot 直采；Windows 磁盘取自最新 host 心跳采样时刻，不冒用 captured_at。 */
function diskSampleAt(node: NodeInfo | undefined, capturedAt: string): string | null {
  if (!node) return null
  if (node.platform === 'linux') return capturedAt
  return node.cpu.at(-1)?.at ?? node.memory.at(-1)?.at ?? null
}

function isDiskAlert(item: AlertItem): boolean {
  if (item.status !== 'unhandled') return false
  const key = item.key.trim().toLowerCase()
  const subj = item.subject.trim().toLowerCase()
  return key.startsWith('infra.disk.') || key.includes('disk') || key.includes('storage')
    || subj === '/data' || subj.startsWith('/data/') || subj === '/' || /^c:/i.test(subj)
}

function DiskBar({ d, p, sampledAt, source }: { d: DiskInfo; p: Palette; sampledAt: string | null; source: string }) {
  const used = d.used_bytes ?? (d.total_bytes != null && d.free_bytes != null ? d.total_bytes - d.free_bytes : null)
  const isUnknown = d.state === 'unknown'
  const hr = !isUnknown && d.free_bytes != null && d.fail_below_bytes != null ? formatHeadroom(d.free_bytes, d.fail_below_bytes) : null
  const tone = d.state === 'failed' || hr?.below ? p.bad : d.state === 'warning' || hr?.zero ? p.warn : isUnknown ? p.muted : p.info
  return <div data-testid="disk-bar" style={{ marginBottom: 12 }}>
    <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8, fontSize: 12, flexWrap: 'wrap' }}>
      <span>{d.label} <span style={{ color: p.muted }}>{d.mount}</span></span>
      <span>
        {isUnknown ? <span style={{ color: p.muted }}>观测已过期/状态未知{d.free_bytes != null ? `（旧值 ${bytes(d.free_bytes)}）` : ''}</span>
          : d.free_bytes == null ? <Missing why="快照没有可用空间" />
          : <Num color={d.state === 'ok' && !hr?.below && !hr?.zero ? p.text : tone}>{hr ? `${hr.text} · ` : ''}余 {bytes(d.free_bytes)}</Num>}
        <span style={{ color: p.muted }}> / {d.total_bytes == null ? '总量未知' : bytes(d.total_bytes)}</span>
      </span>
    </div>
    {d.total_bytes != null && used != null ? <div style={{ position: 'relative', height: 8, background: p.idle, borderRadius: 2, marginTop: 4 }}
      title={`${d.used_bytes != null ? `已用 ${bytes(used)}（df 口径）` : `总量 − 可用 ${bytes(used)}（纯派生，不是 df 已用口径）`} / 总量 ${bytes(d.total_bytes)}${d.fail_below_bytes != null ? ` · 失败线：余量低于 ${bytes(d.fail_below_bytes)}` : ''}`}>
      <div style={{ width: `${Math.min(100, used / d.total_bytes * 100)}%`, height: '100%', background: tone, borderRadius: 2 }} />
      {d.fail_below_bytes != null && <div data-testid="fail-line" style={{ position: 'absolute', left: `${Math.max(0, (d.total_bytes - d.fail_below_bytes) / d.total_bytes * 100)}%`, top: -3, bottom: -3, width: 2, background: p.bad }} />}
    </div> : <div style={{ marginTop: 4 }}><Missing why="快照没有总量或已用量" /></div>}
    <div style={{ fontSize: 11, color: p.muted, marginTop: 2 }}>
      失败线 {d.fail_below_bytes == null ? <Missing why="快照没有失败线" /> : bytes(d.fail_below_bytes)}
      {' · '}采样 {sampledAt ? dateTime(sampledAt) : '采样时刻未知'}（{source}）
    </div>
  </div>
}

const NodePanel = memo(function NodePanel({ n, data, p }: { n: NodeInfo; data: NodesView; p: Palette }) {
  const why = data.missing[`${n.id}_metrics`] ?? data.missing[`${n.platform}_metrics`] ?? '快照没有该节点的资源序列'
  const hasSeries = n.cpu.length + n.memory.length + n.io.length > 0
  const cpuOpt = useMemo(() => (n.cpu.length ? smallChart(p, 'CPU %', n.cpu, 85, p.line, data.captured_at) : null), [p, n.cpu, data.captured_at])
  const memOpt = useMemo(() => (n.memory.length ? smallChart(p, '内存 %', n.memory, 85, p.line2, data.captured_at) : null), [p, n.memory, data.captured_at])
  const ioOpt = useMemo(() => (n.io.length ? smallChart(p, '磁盘 IO 忙 %', n.io, 70, p.info, data.captured_at) : null), [p, n.io, data.captured_at])
  const chart = (title: string, opt: EChartsOption | null) => <div style={{ flex: '1 1 200px', minWidth: 0 }}>{opt
    ? <EChart height={130} option={opt} />
    : <MissingBlock height={130} why={`${title}：${why}`} />}</div>
  const sampledAt = diskSampleAt(n, data.captured_at)
  const diskSource = n.platform === 'linux' ? 'ops-snapshot' : '网关 host 心跳'
  const disks = n.disks.length
    ? <div>
      <div style={{ color: p.muted, fontSize: 11, marginBottom: 6 }}>磁盘距失败线裕量（红线＝失败线 · 不预测耗尽日期）</div>
      {n.disks.map((d) => <DiskBar key={d.id} d={d} p={p} sampledAt={sampledAt} source={diskSource} />)}
    </div>
    : null
  return <Panel title={`${n.label} 的资源够用吗？`} extra={<span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}>{stateTag(n.state)}<span style={{ color: p.muted, fontSize: 12 }}>{n.platform}</span></span>}
    info="USE 方法：使用率（曲线，采样为 0–1 比例 ×100）、饱和度（虚线＝提醒线 CPU 85% / 内存 85% / 磁盘 IO 70%）。灰底＝交易时段（按钟点，不含节假日判断）；相邻采样超过 3 分钟断开，不插值。">
    {!hasSeries && !disks ? <MissingBlock height={130} why={why} />
      : <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10 }}>
        {hasSeries ? <>{chart('CPU %', cpuOpt)}{chart('内存 %', memOpt)}{chart('磁盘 IO 忙 %', ioOpt)}</>
          : <div style={{ flex: '3 1 420px', minWidth: 0 }}><MissingBlock height={130} why={why} /></div>}
        <div style={{ flex: '1.1 1 220px', minWidth: 0 }}>{disks ?? <MissingBlock height={130} why={`磁盘：${data.missing.disks ?? why}`} />}</div>
      </div>}
  </Panel>
})

type IssueGroups = { failed: string[]; warning: string[]; unobserved: string[] }

function collectIssues(d: NodesView): IssueGroups {
  const out: IssueGroups = { failed: [], warning: [], unobserved: [] }
  const seenUnobserved = new Set<string>()
  const push = (s: OpsState, text: string) => {
    if (s === 'failed') out.failed.push(text)
    else if (s === 'warning') out.warning.push(text)
    else if (s === 'unknown' && !seenUnobserved.has(text)) {
      seenUnobserved.add(text)
      out.unobserved.push(text)
    }
  }
  const issueSeverity = (s: OpsState) => (s === 'failed' ? 3 : s === 'warning' ? 2 : s === 'unknown' ? 1 : 0)
  for (const n of d.nodes) {
    const diskIssues = n.disks.filter((x) => x.state !== 'ok')
    diskIssues.forEach((x) => push(x.state, `${n.label} ${x.label}`))
    // 仅当磁盘子项已覆盖同等或更严重状态时才省略节点汇总，避免低级别磁盘状态遮蔽节点 failed 故障
    const maxDiskSev = diskIssues.reduce((m, x) => Math.max(m, issueSeverity(x.state)), 0)
    if (issueSeverity(n.state) > maxDiskSev) push(n.state, n.label)
  }
  d.links.forEach((x) => push(x.state, x.label))
  d.processes.forEach((x) => push(x.state, x.label))
  d.security.forEach((x) => push(x.state, `安全核验 ${x.label}`))

  // 纳入 data.missing 中的无观测项（避免漏计安全核验/Windows 资源等空数组缺失，同时防重复）
  for (const [k] of Object.entries(d.missing)) {
    if (k === 'snapshot') continue
    if (k === 'security' && d.security.length === 0) push('unknown', '安全核验')
    else if (k === 'windows_metrics' && !out.unobserved.some((x) => /Windows/i.test(x))) push('unknown', 'Windows 资源指标')
    else if (k === 'linux_metrics' && !out.unobserved.some((x) => /Linux/i.test(x))) push('unknown', 'Linux 资源指标')
    else if (k === 'disks' && d.nodes.every((n) => n.disks.length === 0)) push('unknown', '节点磁盘')
    else if (k === 'links' && d.links.length === 0) push('unknown', '节点链路')
    else if (k === 'processes' && d.processes.length === 0) push('unknown', '常驻进程')
    else if (k === 'nodes' && d.nodes.length === 0) push('unknown', '节点列表')
  }
  return out
}

function lastValue(points: MetricPoint[]) {
  for (let i = points.length - 1; i >= 0; i--) if (points[i].value != null) return points[i]
  return null
}

type Sel = { kind: 'link'; id: string } | { kind: 'proc'; id: string }

export function NodesPage() {
  const p = usePalette()
  const { data, error } = useFetch(fetchNodes, [])
  const { data: alertsData, error: alertsError } = useFetch((s) => fetchAlerts(null, s), [])
  const [sel, setSel] = useState<Sel | null>(null)
  const issues = useMemo(() => data?.enabled ? collectIssues(data) : { failed: [], warning: [], unobserved: [] }, [data])
  const links = data?.enabled ? data.links : []
  const linkSparks = useMemo(() => new Map(links.map((r) => [r.id, withGaps(r.latency_ms, linkGap(r.latency_ms)).map((x) => x[1])])), [links])
  const diskAlerts = useMemo(
    () => (alertsData && alertsData.enabled && Array.isArray(alertsData.items) ? alertsData.items.filter(isDiskAlert) : []),
    [alertsData],
  )
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="节点与链路快照未配置" subTitle="Web 不回退现场探测。" />

  const { failed, warning: warned, unobserved } = issues
  const online = data.nodes.filter((n) => ['ok', 'warning', 'fixed', 'running'].includes(n.state)).length
  const s: Status = data.stale || failed.length ? 'bad' : warned.length ? 'warn' : unobserved.length ? 'idle' : 'ok'
  const summary = [
    `${online} 个节点在线`,
    failed.length ? `${failed.length} 项故障` : null,
    warned.length ? `${warned.length} 项警告` : null,
    unobserved.length ? `${unobserved.length} 项无观测` : null,
    !failed.length && !warned.length && !unobserved.length ? '无异常' : null,
  ].filter(Boolean).join(' · ')
  const detail = [
    failed.length ? `故障：${failed.join('、')}` : null,
    warned.length ? `警告：${warned.join('、')}` : null,
    unobserved.length ? `无观测：${unobserved.join('、')}` : null,
  ].filter(Boolean).join(' · ')
  const title = data.stale ? `快照已过期（采集于 ${dateTime(data.captured_at)}）` : summary
  const subtitle = [data.stale ? summary : null, detail || null, `采样 ${dateTime(data.captured_at)}（ops-snapshot）`].filter(Boolean).join(' · ')

  const linux = data.nodes.find((n) => n.platform === 'linux')
  const windows = data.nodes.find((n) => n.platform === 'windows')
  const linuxWhy = data.missing.linux_metrics ?? '快照没有 Linux 节点'
  const winWhy = data.missing.windows_metrics ?? '快照没有 Windows 节点磁盘'
  const linuxSampledAt = diskSampleAt(linux, data.captured_at)
  const winSampledAt = diskSampleAt(windows, data.captured_at)
  const diskKpi = (k: string, disk: DiskInfo | undefined, why: string, sampledAt: string | null): Kpi => {
    if (!disk || disk.free_bytes == null) return { k, v: <Missing why={why} /> }
    if (disk.state === 'unknown') {
      return {
        k,
        v: '观测未知',
        sub: `旧值 ${bytes(disk.free_bytes)} · ${sampledAt ? `采样 ${dateTime(sampledAt).slice(11, 16)}` : '采样时刻未知'}`,
        color: p.muted,
      }
    }
    const hr = disk.fail_below_bytes != null ? formatHeadroom(disk.free_bytes, disk.fail_below_bytes) : null
    const timeText = sampledAt ? `采样 ${dateTime(sampledAt).slice(11, 16)}` : '采样时刻未知'
    const subParts = [
      hr ? hr.text : null,
      `失败线 ${disk.fail_below_bytes == null ? '未知' : bytes(disk.fail_below_bytes)}`,
      timeText,
    ].filter(Boolean)
    return {
      k,
      v: bytes(disk.free_bytes),
      sub: subParts.join(' · '),
      color: disk.state === 'failed' || hr?.below ? p.bad : disk.state === 'warning' || hr?.zero ? p.warn : undefined,
    }
  }
  const mem = linux ? lastValue(linux.memory) : null
  const kpis: Kpi[] = [
    diskKpi('Linux 系统盘余量', linux?.disks.find((x) => x.id === 'system'), linuxWhy, linuxSampledAt),
    diskKpi('Linux 数据盘余量', linux?.disks.find((x) => x.id === 'data'), linuxWhy, linuxSampledAt),
    diskKpi('Windows C: 余量', windows?.disks.find((x) => /^c:?$/i.test(x.id) || /^C:/i.test(x.mount)), winWhy, winSampledAt),
    mem ? { k: 'Linux 内存', v: pct(mem.value, 0)!, sub: `采样 ${dateTime(mem.at).slice(11, 16)}`, color: mem.value! >= 0.85 ? p.warn : undefined }
      : { k: 'Linux 内存', v: <Missing why={linuxWhy} /> },
  ]
  const linuxValidDisks = (linux?.disks ?? []).filter((d) => d.state !== 'unknown' && d.free_bytes != null && d.fail_below_bytes != null)
  const tightestDisk = linuxValidDisks.length
    ? linuxValidDisks.reduce((a, b) => ((a.free_bytes! - a.fail_below_bytes!) <= (b.free_bytes! - b.fail_below_bytes!) ? a : b))
    : null
  const tightestHr = tightestDisk ? formatHeadroom(tightestDisk.free_bytes!, tightestDisk.fail_below_bytes!) : null

  const nodeLabel = new Map(data.nodes.map((n) => [n.id, n.label]))
  const sharedLabel = [...new Set(data.links.map((x) => x.series_label).filter(Boolean))]
  const valueHead = sharedLabel.length === 1 ? sharedLabel[0]! : '最近值'
  const link = sel?.kind === 'link' ? data.links.find((x) => x.id === sel.id) : undefined
  const proc = sel?.kind === 'proc' ? data.processes.find((x) => x.id === sel.id) : undefined

  const linkTable = data.links.length ? <Table size="small" pagination={false} rowKey="id" dataSource={data.links} className="qs-click" scroll={{ x: 'max-content' }}
    onRow={(r) => clickableRowProps(() => setSel({ kind: 'link', id: r.id }))} rowClassName={(r) => (link?.id === r.id ? 'qs-row-sel' : '')} columns={[
      { title: '链路', dataIndex: 'label', render: (v, r) => <div><span style={{ color: p.head }}>{v}</span>
        {(r.direction || r.note) && <div style={{ color: p.muted, fontSize: 11 }}>{[r.direction, r.note].filter(Boolean).join(' · ')}</div>}</div> },
      { title: '状态', dataIndex: 'state', width: 90, render: stateTag },
      { title: valueHead, key: 'value', align: 'right', width: 100, render: (_, r) => { const v = lastValue(r.latency_ms)
        return v ? <Num>{Math.round(v.value!)} ms</Num> : <Missing why={r.series_label ? '序列没有有效值' : '快照没有该链路的时序（旧快照或未采集）'} /> } },
      { title: '近 24h', key: 'spark', width: 130, render: (_, r) => { const pts = linkSparks.get(r.id) ?? []
        return pts.filter((x) => x != null).length >= 2 ? <Spark data={pts} color={r.state === 'ok' ? p.line : r.state === 'failed' ? p.bad : p.warn} label={`${r.label} 近 24 小时`} /> : <Missing why="少于两个有效采样" /> } },
      { title: '最近检查', key: 'check', width: 110, render: (_, r) => { const at = r.last_check_at ?? r.last_ok_at
        return at ? <span title={r.last_check_at ? '最近检查' : '最近正常（快照未给出最近检查时刻）'}><Num size={12} color={p.muted}>{md(at)}</Num></span> : <Missing why="快照没有检查时刻" /> } },
    ]} /> : <MissingBlock height={120} why={data.missing.links ?? '快照没有链路记录'} />

  const procTable = data.processes.length ? <Table size="small" pagination={false} rowKey="id" dataSource={data.processes} className="qs-click" scroll={{ x: 'max-content' }}
    onRow={(r) => clickableRowProps(() => setSel({ kind: 'proc', id: r.id }))} rowClassName={(r) => (proc?.id === r.id ? 'qs-row-sel' : '')} columns={[
      { title: '进程', dataIndex: 'label', render: (v, r) => <span title={r.id} style={{ color: p.head }}>{v}</span> },
      { title: '节点', dataIndex: 'node_id', width: 80, render: (v: string) => nodeLabel.get(v)?.replace(/\s*(主|交易)?节点$/, '') ?? v },
      { title: '状态', dataIndex: 'state', width: 86, render: stateTag },
      { title: '重启', dataIndex: 'restart_count', align: 'right', width: 56, render: (v: number | null) => v == null ? <Missing why="快照没有重启计数" /> : <Num color={v ? p.warn : p.muted}>{v}</Num> },
      { title: '内存', dataIndex: 'memory_bytes', align: 'right', width: 80, render: (v: number | null | undefined) => v == null ? <Missing why="快照没有当前内存" /> : <Num>{memBytes(v)}</Num> },
      { title: '运行', key: 'up', width: 70, render: (_, r) => uptime(r, data.captured_at) },
    ]} /> : <MissingBlock height={120} why={data.missing.processes ?? '快照没有常驻进程记录'} />

  const security = data.security.length ? <Table size="small" pagination={false} rowKey="id" dataSource={data.security} scroll={{ x: 'max-content' }} columns={[
    { title: '检查', dataIndex: 'label' }, { title: '状态', dataIndex: 'state', render: stateTag },
    { title: '不一致项', dataIndex: 'mismatches', render: (v: string[]) => v.length ? v.join('、') : '—' },
    { title: '失败登录 24h', dataIndex: 'failed_logins_24h', align: 'right', render: (v) => v ?? <Missing why="未采集" /> },
    { title: '拒绝未认证连接 24h', dataIndex: 'rejected_unauthenticated_24h', align: 'right', render: (v) => v ?? <Missing why="未采集" /> },
  ]} /> : <MissingBlock height={90} why={data.missing.security ?? '快照没有安全核验结果'} />

  const navRows: Sel[] = sel?.kind === 'link' ? data.links.map((x) => ({ kind: 'link', id: x.id })) : data.processes.map((x) => ({ kind: 'proc', id: x.id }))
  return <>
    <Hero s={s} title={title} subtitle={subtitle} kpis={kpis} />
    <div
      data-region="nodes-capacity-strip"
      style={{
        background: p.panel,
        border: `1px solid ${p.border}`,
        borderRadius: 4,
        padding: '8px 12px',
        marginBottom: 10,
        fontSize: 12,
        display: 'flex',
        flexWrap: 'wrap',
        gap: '6px 16px',
        alignItems: 'center',
      }}
    >
      <span>
        <span style={{ color: p.muted }}>采样来源：</span>
        <b style={{ color: data.stale ? p.bad : p.head }}>ops-snapshot</b>（{dateTime(data.captured_at)}{data.stale ? ' · 快照已过期' : ''}）
      </span>
      {!data.stale && tightestDisk && tightestHr && (
        <span>
          <span style={{ color: p.muted }}>Linux 最紧磁盘裕量：</span>
          <b style={{ color: tightestHr.below ? p.bad : tightestDisk.state === 'warning' || tightestHr.zero ? p.warn : p.head }}>
            {tightestDisk.label} {tightestHr.text}
          </b>
        </span>
      )}
      <span>
        <span style={{ color: p.muted }}>活跃磁盘告警：</span>
        {alertsError ? <Missing why="告警中心读取失败，无法确认当前是否有活跃磁盘告警" />
          : !alertsData ? <span style={{ color: p.muted }}>告警加载中…</span>
          : !alertsData.enabled || !Array.isArray(alertsData.items) ? <span style={{ color: p.muted }}>告警中心未启用</span>
          : diskAlerts.length > 0 ? diskAlerts.map((a) => (
            <Tag key={`${a.key}-${a.subject}`} color={a.severity === 'CRITICAL' ? 'error' : 'warning'} style={{ marginInlineEnd: 6 }}>
              来源 {a.source} · {dateTime(a.last_at).slice(5, 16)} · {a.title}{a.detail ? `（${a.detail}）` : ''}
            </Tag>
          )) : <span style={{ color: p.muted }}>当前无未处理磁盘告警</span>}
        <Link to="alerts" style={{ marginLeft: 4 }}>查看告警中心</Link>
      </span>
      <span style={{ color: p.muted }}>
        无足够同口径历史不预测耗尽日期 · 页面只读，不执行清理/扩容/重启 ·{' '}
        <a href={ISSUE_126_URL} target="_blank" rel="noopener noreferrer">容量观察与处置记录 #126</a>
      </span>
    </div>
    {data.nodes.map((n) => <NodePanel key={n.id} n={n} data={data} p={p} />)}
    {!data.nodes.length && <Panel title="节点的资源够用吗？"><MissingBlock height={130} why={data.missing.nodes ?? '快照没有节点记录'} /></Panel>}
    <div className="qs-grid-32">
      <Panel flush title="节点之间的链路通吗？" info="状态、序列与检查时刻取自运维快照；最近值为序列最后一个有效点（毫秒），口径见列头 / 抽屉标题。点行看近 24 小时序列与最近异常。">{linkTable}</Panel>
      <Panel flush title="常驻进程" info="运行时长＝快照采集时刻 − 本次启动时刻（纯派生）。页面只读：重启、停用不在网页提供。">{procTable}</Panel>
    </div>
    <Panel title="安全核验结论是什么？" info="只展示结论、项名和计数，不展示 key、指纹、地址或配置原文。">{security}</Panel>
    {sel && (link || proc) && <Drawer open onClose={() => setSel(null)} width="min(560px, 100vw)" title={link?.label ?? proc?.label}
      extra={<span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}>
        <DrawerNav<Sel> rows={navRows} current={sel} identify={(x) => `${x.kind}:${x.id}`} onPick={(x) => setSel(x)} copyText={sel.id} />{stateTag((link ?? proc)!.state)}</span>}>
      {link && <LinkDetail l={link} p={p} />}
      {proc && <ProcDetail r={proc} p={p} node={nodeLabel.get(proc.node_id) ?? proc.node_id} capturedAt={data.captured_at} />}
    </Drawer>}
  </>
}

function uptime(r: ProcessInfo, capturedAt: string): ReactNode {
  if (!r.started_at) return <Missing why={r.state === 'paused' ? '进程未运行' : '快照没有本次启动时刻'} />
  return elapsed(r.started_at, capturedAt) ?? <Missing why="启动时刻晚于快照时刻，无法计算" />
}

const orMissing = (v: ReactNode | null | undefined, why: string) => v == null || v === '' ? <Missing why={why} /> : v

function LinkDetail({ l, p }: { l: LinkInfo; p: Palette }) {
  const { series, option } = useMemo(() => {
    const s = withGaps(l.latency_ms, linkGap(l.latency_ms))
    const opt: EChartsOption = {
      animation: false, grid: { left: 44, right: 10, top: 10, bottom: 22 },
      tooltip: { trigger: 'axis', valueFormatter: (v) => typeof v === 'number' ? `${Math.round(v)} ms` : '缺失' },
      xAxis: { type: 'time', axisLabel: { formatter: axisHm, hideOverlap: true }, splitLine: { show: false } },
      yAxis: { type: 'value', axisLabel: { formatter: (v: number) => `${v}` } },
      series: [{ type: 'line', data: s, showSymbol: false, connectNulls: false, lineStyle: { width: 1.4 }, areaStyle: { opacity: 0.1 } }],
    }
    return { series: s, option: opt }
  }, [l.latency_ms])
  const label = l.series_label ?? '近 24 小时序列'
  const events = l.events as LinkInfo['events'] | undefined
  return <>
    <Descriptions size="small" column={1} bordered items={[
      { key: 'dir', label: '方向', children: orMissing(l.direction, '快照没有方向说明') },
      { key: 'method', label: '检查方式', children: orMissing(l.method, '快照没有检查方式说明') },
      { key: 'check', label: '最近检查', children: l.last_check_at ? <Num>{dateTime(l.last_check_at)}</Num> : <Missing why="快照没有最近检查时刻" /> },
      { key: 'ok', label: '最近正常', children: l.last_ok_at ? <Num>{dateTime(l.last_ok_at)}</Num> : <Missing why="快照没有最近正常时刻" /> },
      { key: 'note', label: '说明', children: l.note || '—' },
      ...(l.last_error ? [{ key: 'err', label: '最近错误', children: l.last_error }] : []),
    ]} />
    <div style={{ color: p.head, fontWeight: 600, margin: '14px 0 4px' }}>近 24 小时 · {label}（ms）</div>
    {series.filter((x) => x[1] != null).length ? <EChart height={160} option={option} />
      : <MissingBlock height={120} why={l.series_label ? '序列没有有效值' : '快照没有该链路的时序（旧快照或未采集）'} />}
    <div style={{ color: p.head, fontWeight: 600, margin: '14px 0 4px' }}>最近异常</div>
    {events == null ? <Missing why="快照没有异常事件记录（旧快照）" />
      : events.length ? <Timeline items={events.map((e) => ({ color: e.state === 'failed' ? p.bad : e.state === 'ok' || e.state === 'fixed' ? p.ok : p.warn,
        content: <span><Num size={12}>{md(e.at)}</Num> {stateLabel(e.state)} · {e.detail}</span> }))} />
        : <div style={{ color: p.muted }}>近 24 小时没有异常</div>}
  </>
}

function ProcDetail({ r, p, node, capturedAt }: { r: ProcessInfo; p: Palette; node: string; capturedAt: string }) {
  return <>
    <Descriptions size="small" column={2} bordered items={[
      { key: 'node', label: '节点', children: node },
      { key: 'pid', label: 'PID', children: r.pid == null ? <Missing why={r.state === 'paused' ? '进程未运行' : '快照没有 PID'} /> : <Num>{r.pid}</Num> },
      { key: 'up', label: '已运行', children: uptime(r, capturedAt) },
      { key: 'rs', label: '重启次数', children: r.restart_count == null ? <Missing why="快照没有重启计数" /> : <Num color={r.restart_count ? p.warn : undefined}>{r.restart_count}</Num> },
      { key: 'mem', label: '内存', children: r.memory_bytes == null ? <Missing why="快照没有当前内存" /> : <Num>{memBytes(r.memory_bytes)}</Num> },
      { key: 'lim', label: '资源上限', children: orMissing(r.resource_limit, '快照没有资源上限') },
      { key: 'id', label: '运行身份', children: r.identity ? <Num size={12}>{r.identity}</Num> : <Missing why="快照没有运行身份" />, span: 2 },
      { key: 'src', label: '来源', children: orMissing(r.source, '快照没有采集来源说明'), span: 2 },
    ]} />
    <div style={{ color: p.head, fontWeight: 600, margin: '14px 0 4px' }}>最近日志（已脱敏）</div>
    {r.last_log ? <pre style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 4, padding: 10, fontSize: 11, color: p.text, whiteSpace: 'pre-wrap', margin: 0 }}>{r.last_log}</pre>
      : <Missing why="快照没有最近日志" />}
    <div style={{ color: p.muted, fontSize: 12, marginTop: 8 }}>页面只读：重启、停用不在网页提供。</div>
  </>
}
