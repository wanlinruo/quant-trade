import { useCallback } from 'react'
import { domainLabel } from './labels'
import { Result, Table } from 'antd'
import { fetchArrival, fetchOverview, type DataArrival, type DataOverview, type Health } from '../../api/data'
import type { Kpi } from '../../page/Hero'
import { fetchNodes } from '../../api/operations'
import type { NodesView, OperationsDisabled } from '../../api/contracts.gen'
import { bytes } from '../operations/common'
import { useFetch } from '../../page/useFetch'
import { hms } from '../../shell/time'
import { Missing } from '../../ui/Missing'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { HealthMatrix } from './HealthMatrix'
import { LineageGraph } from './LineageGraph'
import { navigate } from '../../shell/router'
import { usePalette } from '../../theme/context'
import { StatusTag } from '../../ui/StatusTag'
import { HEALTH_ORDER, HEALTH_SHORT, HEALTH_STATUS, worst } from './healthStatus'

const fmt = (at: string | null | undefined) => { if (!at) return null; const x = new Date(at); return Number.isNaN(x.getTime()) ? null : hms(x).slice(0, 5) }

/** 原型 Hero 四格：今日已到达、最晚到达（服务登记表 + ServiceRun 纯派生）、质检规则、数据盘已用（#697 运维快照）。 */
/**
 * 数据盘已用：运维快照直取的 /data/qsys 整盘已用（statvfs，与 df 同口径）。
 * 原型此格是“仓库体量”，但整盘还含暂存区、测试快照、研究产物等，不能冒充 warehouse 目录体量；
 * 目录级体量待 storage-report 分类结果可被 Web 读取后再接（#709 偏离项）。快照缺失 / 过期 / 无字段即缺失。
 */
function dataDiskKpi(n: NodesView | OperationsDisabled | null, error: string | null): Kpi {
  const k = '数据盘已用'
  const go = () => navigate('nodes')
  if (!n) return { k, v: <Missing why={error ?? '运维快照加载中'} />, onClick: go }
  if (!n.enabled) return { k, v: <Missing why="生产运维快照未配置（#697）" />, onClick: go }
  if (n.stale) return { k, v: <Missing why={n.missing.snapshot ?? '运维快照已过期'} />, onClick: go }
  const disk = n.nodes.flatMap((x) => x.disks).find((x) => x.id === 'data')
  if (!disk || disk.used_bytes == null) {
    return { k, v: <Missing why={n.missing.disk_data ?? '运维快照没有数据盘已用统计'} />, onClick: go }
  }
  const sub = disk.free_bytes != null && disk.total_bytes ? `可用 ${bytes(disk.free_bytes)} · 共 ${bytes(disk.total_bytes)}` : `${disk.mount} 整盘`
  return { k, v: bytes(disk.used_bytes), sub, onClick: go }
}

function arrivalKpis(a: DataArrival | null, error: string | null, d: DataOverview & { enabled: true }, nodes: NodesView | OperationsDisabled | null, nodesError: string | null, ok: string, warn: string): Kpi[] {
  const why = error ?? (a ? a.message : '加载中')
  const usable = a && a.available
  const overdue = usable ? a.tables.filter((t) => t.state === 'overdue') : []
  const pending = usable ? a.tables.filter((t) => t.state === 'pending').length : 0
  const taskFailed = overdue.filter((t) => t.reason === 'task_failed').length
  const monitoringMissing = overdue.filter((t) => t.reason === 'monitoring_missing').length
  const evidenceMissing = overdue.filter((t) => t.reason === 'evidence_missing' || !t.reason).length
  const overdueParts = [
    taskFailed ? `任务未到 ${taskFailed}` : null,
    monitoringMissing ? `监测缺证 ${monitoringMissing}` : null,
    evidenceMissing ? `记录缺失 ${evidenceMissing}` : null,
  ].filter(Boolean)
  const arrivalSub = usable
    ? (overdue.length
      ? `${overdueParts.join(' · ')}（基于 ServiceRun，未证实断供）`
      : pending ? `未到截止 ${pending} 张` : '每日采集的核心表')
    : undefined
  return [
    { k: usable ? `已到达（${a.session?.slice(5)}）` : '今日已到达', v: usable ? `${a.arrived} / ${a.expected}` : <Missing why={why} />,
      color: usable ? (overdue.length ? warn : a.arrived === a.expected ? ok : undefined) : undefined,
      sub: arrivalSub },
    { k: '最晚到达', v: usable && a.latest ? fmt(a.latest.arrived_at) ?? '—' : <Missing why={usable ? '该交易日还没有表到达' : why} />,
      sub: usable && a.latest ? `${a.latest.table} · ${a.latest.by}` : undefined },
    { k: '质检规则', v: d.rule_count, sub: '已登记（字段 + 表 / 关系）', onClick: () => navigate('quality') },
    dataDiskKpi(nodes, nodesError),
  ]
}

export function DataOverviewPage() {
  const p = usePalette()
  const fetcher = useCallback((s: AbortSignal) => fetchOverview(s), [])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: false })
  const d = poll.data as DataOverview | null
  const arr = useFetch((s) => fetchArrival(s), [])
  const ops = useFetch((s) => fetchNodes(s), [])
  if (!d) return poll.error ? <Hero s="bad" title="数据接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="数据资产未启用" subTitle="当前部署没有接入数据资产服务。" />
  const count = (h: Health) => d.tables.filter((t) => t.status === h).length
  const total = d.tables.length
  const red = count('red'), yellow = count('yellow'), gray = count('gray'), green = count('green')
  const grayPct = total ? `${((gray / total) * 100).toFixed(1)}%` : '0.0%'
  const w = worst(d.tables.map((t) => t.status))
  return (
    <>
      <Hero s={w ? HEALTH_STATUS[w] : 'idle'}
        title={`${total} 张核心表 · ${green} 健康${red ? ` · ${red} 张故障` : ''}${yellow ? ` · ${yellow} 张有风险` : ''}${gray ? ` · ${gray} 张缺证据（${grayPct}）` : ''}`}
        subtitle={<>{HEALTH_ORDER.map((h) => `${HEALTH_SHORT[h]} ${count(h)}`).join(' · ')}。灰 = 缺证据（暂无可用质检结果），不等于故障也不等于健康；按状态及影响层级（实盘 → 模拟 → 研究）排序；原始层不计入核心表。</>}
        kpis={arrivalKpis(arr.data, arr.error, d, ops.data, ops.error, p.ok, p.warn)} />
      {/* 原型：健康矩阵 2/5 + 血缘 3/5，数据域通栏 */}
      <div className="qs-grid-12">
        <Panel title="每张表在五个维度上都健康吗？" info="五维：时效、完整、结构、真实、血缘；任一维缺证据即为灰（○），不等于健康。数据来自 dataset_checks 的最新有效证据。有问题的表排在最前，点格子打开表详情。">
          <div aria-label="健康图例" style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'flex-end', gap: '4px 10px', fontSize: 11, color: p.muted, marginBottom: 4 }}>
            {HEALTH_ORDER.map((h) => <span key={h}>{{ red: '✕ 故障', yellow: '▲ 有风险', gray: '○ 缺证据', green: '● 健康' }[h]}</span>)}
          </div>
          <HealthMatrix tables={d.tables} />
        </Panel>
        <Panel title="数据从哪来、被谁用？" info="数据源 → 各层数据表 → 消费者；边来自表契约中的来源、消费者与跨表依赖。悬停高亮上下游，点表打开详情。">
          <div style={{ maxHeight: 640, overflowY: 'auto' }}><LineageGraph nodes={d.lineage.nodes} edges={d.lineage.edges} /></div>
        </Panel>
      </div>
      <Panel title="按数据域" flush info="按数据域汇总核心表的健康分布与数据源数量；状态取该域最差的表。">
        <Table size="small" rowKey={(r) => domainLabel(r.domain)} pagination={false} dataSource={d.domains} scroll={{ x: 'max-content' }}
          columns={[
            { title: '数据域', key: 'domain', render: (_: unknown, r: (typeof d.domains)[number]) => <span style={{ color: p.head }}>{domainLabel(r.domain)}</span> },
            { title: '表数', dataIndex: 'tables', align: 'right', width: 80 },
            { title: '状态', key: 'state', width: 110, render: (_: unknown, r: (typeof d.domains)[number]) => {
              const w2 = HEALTH_ORDER.find((h) => (r.status_counts[h] ?? 0) > 0) ?? 'gray'
              return <StatusTag s={HEALTH_STATUS[w2]} text={{ red: '故障', yellow: '有风险', gray: '缺证据', green: '健康' }[w2]} /> } },
            { title: '说明', key: 'note', render: (_: unknown, r: (typeof d.domains)[number]) => <span style={{ color: p.muted }}>
              {HEALTH_ORDER.filter((h) => r.status_counts[h]).map((h) => `${HEALTH_SHORT[h]} ${r.status_counts[h]}`).join(' · ') || '—'} · 数据源 {r.sources}</span> },
          ]} />
      </Panel>
    </>
  )
}
