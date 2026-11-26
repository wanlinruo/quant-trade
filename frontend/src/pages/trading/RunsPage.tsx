import { Button, Collapse, Descriptions, Drawer, Result, Space, Table } from 'antd'
import { CopyOutlined, DownloadOutlined } from '@ant-design/icons'
import type { StrategyRunInfo } from '../../api/contracts.gen'
import { DrawerNav } from '../../page/DrawerNav'
import { useMemo, useState } from 'react'
import { fetchRuns, reportUrl } from '../../api/trading'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { navigate } from '../../shell/router'
import { axisHm, dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { dayNote, label, useTradingDay } from './common'
import { EChart, type EChartsOption } from '../../page/EChart'

export function RunsPage() {
  const p = usePalette(); const day = useTradingDay(); const [copied, setCopied] = useState(false); const [sel, setSel] = useState<StrategyRunInfo | null>(null)
  const { data, error } = useFetch((s) => fetchRuns(day, s), [day])
  /** 计划（空心）与实际（实心）分开画，连线表示偏差；午间休市以阴影带标出；没有计划时刻不补点。 */
  const timing = useMemo<EChartsOption | null>(() => {
    if (!data?.enabled || !data.runs.length || !data.day.selected) return null
    const day = data.day.selected
    const at = (hm: string) => Date.parse(`${day}T${hm}:00+08:00`)
    const t = (iso: string | null) => iso ? Date.parse(iso) : null
    const times = data.runs.flatMap((x) => [t(x.scheduled_at), t(x.started_at)]).filter((x): x is number => x != null)
    const lo = Math.min(at('09:00'), ...times); const hi = Math.max(at('15:30'), ...times)
    return {
      animation: false,
      grid: { left: 130, right: 24, top: 26, bottom: 30 },
      legend: { top: 0, right: 0, textStyle: { color: p.muted }, data: ['计划', '实际'] },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => {
        const x = raw as { seriesName: string; data: [number, number, string] }
        const r = data.runs[x.data[1]]
        if (!r) return ''
        const lag = r.scheduled_at && r.started_at ? (Date.parse(r.started_at) - Date.parse(r.scheduled_at)) / 1000 : null
        return `<b>${label(r.phase)}</b> <span style="opacity:.6">${r.event_key}</span><br/>计划 ${r.scheduled_at ? dateTime(r.scheduled_at).slice(11) : '未记录'}<br/>实际 ${r.started_at ? dateTime(r.started_at).slice(11) : '未记录'}${lag == null ? '' : `（${lag >= 0 ? '+' : ''}${lag.toFixed(1)}s）`}<br/>耗时 ${(r.duration_ms / 1000).toFixed(1)}s · ${r.status === 'failed' ? '失败' : '完成'}`
      } },
      xAxis: { type: 'time', min: lo, max: hi, axisLabel: { color: p.muted, formatter: (v: number) => axisHm(v) }, axisLine: { lineStyle: { color: p.border } }, splitLine: { lineStyle: { color: p.grid } } },
      yAxis: { type: 'category', inverse: true, data: data.runs.map((x) => `${dateTime(x.scheduled_at ?? x.started_at).slice(11, 16)} ${label(x.phase)}`),
        axisLabel: { color: p.text }, axisTick: { show: false }, axisLine: { show: false } },
      series: [
        { name: '计划', type: 'scatter', symbolSize: 10, itemStyle: { color: 'transparent', borderColor: p.muted, borderWidth: 2 },
          data: data.runs.flatMap((x, i) => x.scheduled_at ? [[Date.parse(x.scheduled_at), i, x.event_key]] : []),
          markArea: { silent: true, itemStyle: { color: p.panel2 }, label: { color: p.muted, fontSize: 11, position: 'insideTop' },
            data: [[{ name: '午间休市', xAxis: at('11:30') }, { xAxis: at('13:00') }]] } },
        { name: '实际', type: 'scatter', symbolSize: 10, z: 3,
          data: data.runs.flatMap((x, i) => x.started_at ? [{ value: [Date.parse(x.started_at), i, x.event_key], itemStyle: { color: x.status === 'failed' ? p.bad : p.info } }] : []) },
        ...data.runs.flatMap((x, i) => x.scheduled_at && x.started_at ? [{ name: x.event_key, type: 'line' as const, silent: true, showSymbol: false,
          lineStyle: { color: x.status === 'failed' ? p.bad : p.muted, width: 1 }, data: [[Date.parse(x.scheduled_at), i], [Date.parse(x.started_at), i]] }] : []),
      ],
    }
  }, [data, p])
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="运行记录未启用" />
  const d = data; const failed = d.runs.filter((r) => r.status === 'failed').length
  const auction = d.runs.find((r) => r.phase === 'auction')
  const orders = d.runs.reduce((n, r) => n + r.orders, 0); const rejects = d.runs.reduce((n, r) => n + r.rejects, 0)
  const slowest = d.runs.length ? d.runs.reduce((a, b) => (b.duration_ms > a.duration_ms ? b : a)) : null
  const copy = async () => { if (!d.report_text) return; await navigator.clipboard.writeText(d.report_text); setCopied(true) }
  return <>
    <Hero s={failed ? 'bad' : d.runs.length ? 'ok' : 'idle'} title={failed ? `${failed} 个策略事件失败` : d.runs.length ? `${d.runs.length} 个策略事件全部完成` : '当日没有运行记录'}
      subtitle={`${dayNote(d.day)} · 计划时刻与实际开始分别展示；缺计划记录时不推算。`}
      kpis={[
        // 运行记录本身不带版本：这里是读取时刻实盘核心的**当前**绑定（承袭模拟账户的策略版本 + live-core 发布）
        { k: '策略 / 发布', v: <span title="当前绑定，不是这一天运行时的版本">
            {d.binding.version_id ? d.binding.version_id.slice(0, 8) : <Missing why={d.missing.binding_version ?? '未读到策略版本'} />} · {d.binding.release_sha ? d.binding.release_sha.slice(0, 7) : <Missing why={d.missing.binding_release ?? '未读到发布记录'} />}
          </span>,
          sub: `当前绑定${d.binding.paper_account_name ? ` · ${d.binding.paper_account_name}` : ''}${d.binding.released_at ? ` · 发布于 ${dateTime(d.binding.released_at).slice(5, 16)}` : ''}`,
          onClick: () => navigate('strategies') },
        { k: '候选（竞价）', v: auction?.candidates ?? '—', sub: auction ? `入档 ${auction.routed ?? '—'} · 闸门通过 ${auction.passed ?? '—'}` : '当日没有竞价事件' },
        { k: '发出委托 / 被拒', v: `${orders} / ${rejects}`, color: rejects ? p.warn : undefined },
        { k: '最慢一步', v: slowest ? `${(slowest.duration_ms / 1000).toFixed(1)}s` : '—', sub: slowest ? label(slowest.phase) : undefined },
      ]} />
    <Panel title="今天每个时点按时触发了吗？" info="空心圈＝计划时间，实心点＝实际触发，连线表示偏差；午间休市以阴影标出。没有计划时刻不补点。点击点或行看这次运行的候选与过滤。">
      {timing ? <EChart option={timing} height={Math.max(220, d.runs.length * 32 + 50)}
        onClick={(raw) => { const i = (raw as { data?: unknown }).data; const idx = Array.isArray(i) ? Number(i[1]) : Number((i as { value?: number[] })?.value?.[1]); if (Number.isFinite(idx) && d.runs[idx]) setSel(d.runs[idx]) }} />
        : <MissingBlock why="当日没有可绘制的计划 / 实际时点" height={220} />}
    </Panel>
    <Panel title="运行明细" flush info="点击行查看候选过滤、闸门与摘要。计划时刻缺失不补。">
      <Table size="small" pagination={false} rowKey="event_key" dataSource={d.runs} scroll={{ x: 'max-content' }}
        rowClassName={(r) => (r.event_key === sel?.event_key ? 'qs-row-sel' : '')}
        onRow={(r) => ({ onClick: () => setSel(r), style: { cursor: 'pointer' } })} columns={[
        { title: '计划', dataIndex: 'scheduled_at', render: (v) => v ? <Num color={p.muted}>{dateTime(v).slice(11)}</Num> : <Missing why="调度记录未关联" /> },
        { title: '实际', dataIndex: 'started_at', render: (v) => v ? <Num>{dateTime(v).slice(11)}</Num> : '—' },
        { title: '阶段', dataIndex: 'phase', render: (v) => <span style={{ color: p.head }}>{label(v)}</span> },
        { title: '结果', dataIndex: 'status', render: (v) => <StatusTag s={v === 'failed' ? 'bad' : 'ok'} text={v === 'failed' ? '失败' : '完成'} /> },
        { title: '候选', dataIndex: 'candidates', align: 'right', render: (v) => <Num>{v ?? '—'}</Num> },
        { title: '发出委托', dataIndex: 'orders', align: 'right', render: (v) => <Num>{v}</Num> },
        { title: '被风控拦截', dataIndex: 'rejects', align: 'right', render: (v) => <Num color={v ? p.bad : undefined}>{v}</Num> },
        { title: '耗时', dataIndex: 'duration_ms', align: 'right', render: (v) => <Num>{`${(v / 1000).toFixed(1)}s`}</Num> },
      ]} />
    </Panel>
    <div data-region="report">
      {/* 窄屏下标题与按钮换行，不把页面撑宽 */}
      <Collapse size="small" items={[{ key: 'r', label: d.report_text ? `当日日报（${d.day.selected ?? ''}）` : '当日日报（未生成）',
        styles: { header: { flexWrap: 'wrap', rowGap: 4 } },
        extra: <Space wrap size={6} onClick={(e) => e.stopPropagation()}>
          <Button size="small" icon={<CopyOutlined />} disabled={!d.report_text} onClick={copy}>{copied ? '已复制' : '复制'}</Button>
          {d.report_text && <Button size="small" icon={<DownloadOutlined />} href={reportUrl(d.day.selected)}>下载 .txt</Button>}
        </Space>,
        children: d.report_text ? <pre style={{ whiteSpace: 'pre-wrap', color: p.text, margin: 0, fontSize: 12 }}>{d.report_text}</pre> : <Missing why={d.missing.report ?? '没有日报'} /> }]} />
    </div>
    {sel && <Drawer open title={`${label(sel.phase)} · ${sel.scheduled_at ? dateTime(sel.scheduled_at).slice(11, 16) : '计划未记录'}`} size="large" onClose={() => setSel(null)}
      extra={<DrawerNav<StrategyRunInfo> rows={d.runs} current={sel} identify={(x) => x.event_key} onPick={(r) => setSel(r)} copyText={sel.event_key} />}>
      <Descriptions size="small" column={2} bordered items={[
        { key: 'a', label: '计划', children: sel.scheduled_at ? dateTime(sel.scheduled_at) : <Missing why="调度记录未关联" /> },
        { key: 'b', label: '实际开始', children: sel.started_at ? dateTime(sel.started_at) : '—' },
        { key: 'c', label: '完成', children: sel.finished_at ? dateTime(sel.finished_at) : '—' },
        { key: 'd', label: '耗时', children: `${(sel.duration_ms / 1000).toFixed(2)}s` },
        { key: 'e', label: '候选 / 入档 / 闸门通过', children: `${sel.candidates ?? '—'} / ${sel.routed ?? '—'} / ${sel.passed ?? '—'}` },
        { key: 'f', label: '发出 / 拦截', children: `${sel.orders} / ${sel.rejects}` },
        { key: 'g', label: '摘要', span: 2, children: sel.summary || '—' },
        { key: 'h', label: '事件', span: 2, children: <Num size={12}>{sel.event_key}</Num> },
      ]} />
      <div style={{ margin: '14px 0 6px', color: p.head, fontWeight: 600 }}>候选如何被过滤？</div>
      {sel.details?.length ? <Table size="small" pagination={{ pageSize: 20, showSizeChanger: false }} rowKey={(r) => `${r.symbol}-${r.step}-${r.reason}`} dataSource={sel.details}
        columns={[{ title: '代码', dataIndex: 'symbol', render: (v, r) => <span>{r.name ? `${r.name} ` : ''}{v || '—'}</span> },
          { title: '步骤', dataIndex: 'step', render: (v) => ({ excluded: '候选池', input: '入档前', route: '入档前', gate: '闸门', allowed: '闸门通过' } as Record<string, string>)[v] ?? v ?? '—' },
          { title: '原因', dataIndex: 'reason', render: (v, r) => v === 'allowed' ? '闸门通过' : (v || (r.step === 'allowed' ? '闸门通过' : '—')) },
          { title: '产出', render: (_, r) => r.order_id ? `${r.qty ?? '—'} 股 · 委托 ${r.order_id}` : '—' }]}
        locale={{ emptyText: '逐标的证据为空' }} />
        : Object.keys(sel.reasons).length ? <Table size="small" pagination={false} rowKey="k" dataSource={Object.entries(sel.reasons).map(([k, n]) => ({ k, n }))}
        columns={[{ title: '过滤原因', dataIndex: 'k' }, { title: '只数', dataIndex: 'n', align: 'right', render: (v) => <Num>{v}</Num> }]} />
        : <span style={{ color: p.muted }}>这一步没有过滤记录</span>}
      {(sel.note || sel.error) && <div style={{ marginTop: 10, color: sel.error ? p.bad : p.muted }}>{sel.error || sel.note}</div>}
    </Drawer>}
  </>
}
