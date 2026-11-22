import { useCallback } from 'react'
import { domainLabel } from './labels'
import { Result, Table } from 'antd'
import { fetchOverview, type DataOverview, type Health } from '../../api/data'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { HealthMatrix } from './HealthMatrix'
import { LineageGraph } from './LineageGraph'
import { navigate } from '../../shell/router'
import { usePalette } from '../../theme/context'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { HEALTH_ORDER, HEALTH_SHORT, HEALTH_STATUS, worst } from './healthStatus'

export function DataOverviewPage() {
  const p = usePalette()
  const fetcher = useCallback((s: AbortSignal) => fetchOverview(s), [])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: false })
  const d = poll.data as DataOverview | null
  if (!d) return poll.error ? <Hero s="bad" title="数据接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="数据资产未启用" subTitle="当前部署没有接入数据资产服务。" />
  const count = (h: Health) => d.tables.filter((t) => t.status === h).length
  const w = worst(d.tables.map((t) => t.status))
  return (
    <>
      <Hero s={w ? HEALTH_STATUS[w] : 'idle'}
        title={`${d.tables.length} 张核心表 · ${count('green')} 健康${count('red') ? ` · ${count('red')} 张故障` : ''}${count('yellow') ? ` · ${count('yellow')} 张有风险` : ''}`}
        subtitle={<>灰 = 缺证据（没有可用的质检结果），不等于健康。原始层不计入核心表。· 已登记质检规则 <Num>{d.rule_count}</Num> 条（<a onClick={() => navigate('quality')}>数据质量</a>）</>}
        kpis={HEALTH_ORDER.map((h) => ({
          k: { red: '故障（红）', yellow: '有风险（黄）', gray: '缺证据（灰）', green: '健康（绿）' }[h], v: count(h),
          color: count(h) ? { red: p.bad, yellow: p.warn, gray: p.muted, green: p.ok }[h] : undefined,
          sub: h === 'gray' ? '没有可用质检结果' : undefined,
        }))} />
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
