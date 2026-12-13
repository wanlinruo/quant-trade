import { useCallback, useMemo, useState } from 'react'
import { Button, Descriptions, Drawer, Result, Segmented, Table, Tag } from 'antd'
import { ackAlert, fetchAlertDetail, fetchAlerts, type AlertCenter, type AlertItem } from '../../api/alerts'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { DrawerNav } from '../../page/DrawerNav'
import { Freshness } from '../../page/Freshness'
import { Hero } from '../../page/Hero'
import { PageHead } from '../../page/PageHead'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { usePolling } from '../../page/usePolling'
import { useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import type { Status } from '../../theme/status'
import { MONO, Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'

const DAY = /^\d{4}-\d{2}-\d{2}$/
const STATUS: Record<AlertItem['status'], [Status, string]> = {
  unhandled: ['bad', '未处理'], acknowledged: ['warn', '已确认'], resolved: ['ok', '已恢复'], notice: ['idle', '通知'],
}
const SEVERITY: Record<AlertItem['severity'], [Status, string]> = { CRITICAL: ['bad', '严重'], WARNING: ['warn', '警告'], INFO: ['idle', '提示'] }
const TABS = [
  { key: 'unhandled', label: '未处理', pick: (i: AlertItem) => i.status === 'unhandled' },
  { key: 'acknowledged', label: '已确认', pick: (i: AlertItem) => i.status === 'acknowledged' },
  { key: 'resolved', label: '已恢复', pick: (i: AlertItem) => i.status === 'resolved' },
  { key: 'all', label: '全部', pick: () => true },
] as const
export const ACK_NOTE = '只记录已知悉，不改变任何交易状态'

function AlertDrawer({ item, rows, day, onPick, onClose, onAcked }: {
  item: AlertItem; rows: AlertItem[]; day: string | null; onPick(item: AlertItem): void; onClose(): void; onAcked(title: string): void
}) {
  const p = usePalette()
  const { data: d, error } = useFetch((s) => fetchAlertDetail(item.key, item.subject, day, s), [item.key, item.subject, day])
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const ack = async () => {
    setBusy(true); setErr(null)
    try { await ackAlert(item.key, item.subject, item.last_at); onAcked(item.title); onClose() } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  const canAck = !day && (item.status === 'unhandled')
  return (
    <Drawer open onClose={onClose} size="large" title={item.title} destroyOnHidden
      extra={<DrawerNav rows={rows} current={item} identify={(x) => `${x.key}|${x.subject}`} onPick={onPick} copyText={item.key} />}>
      <Descriptions size="small" bordered column={1} items={[
        { key: 'k', label: '告警键', children: <span style={{ fontFamily: MONO }}>{item.key}</span> },
        { key: 'd', label: '说明', children: item.description ?? '未登记键：受管清单中没有说明' },
        { key: 's', label: '对象', children: item.subject || '—' }, { key: 'src', label: '来源', children: item.source },
        { key: 'st', label: '状态', children: <StatusTag s={STATUS[item.status][0]} text={STATUS[item.status][1]} /> },
        { key: 'a', label: '最近确认', children: item.ack ? `${item.ack.by} · ${dateTime(item.ack.acked_at)}（确认到 ${dateTime(item.ack.through)}）` : '无' },
      ]} />
      <div style={{ margin: '12px 0', display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        {canAck && <Button type="primary" loading={busy} onClick={ack}>确认已知悉</Button>}
        {canAck && <span style={{ fontSize: 12, color: p.muted }}>{ACK_NOTE}</span>}
        {day && <span style={{ fontSize: 12, color: p.warn }}>回看 {day}：只读，不能确认</span>}
        {err && <span role="alert" style={{ color: p.bad }}>{err}</span>}
      </div>
      <h4 style={{ fontSize: 13, fontWeight: 600, margin: '0 0 6px' }}>时间线</h4>
      {error && <div role="alert" style={{ color: p.bad }}>{error}</div>}
      {!d && !error && <div style={{ color: p.muted }}>加载中</div>}
      {d && (
        <Table size="small" pagination={false} rowKey="event_id" dataSource={d.events} scroll={{ x: 'max-content' }}
          columns={[
            { title: '时间', dataIndex: 'occurred_at', render: (v: string) => dateTime(v) },
            { title: '状态', dataIndex: 'state', render: (v: string) => ({ firing: '发生', resolved: '恢复', notice: '通知' } as Record<string, string>)[v] ?? v },
            { title: '标题', dataIndex: 'title' }, { title: '详情', dataIndex: 'detail', render: (v: string) => <span style={{ whiteSpace: 'pre-wrap' }}>{v}</span> },
            { title: '投递', key: 'dv', render: (_: unknown, e) => e.failed.length ? <span style={{ color: p.bad }}>失败：{e.failed.join('、')}</span> : `${e.delivered} 个通道` },
          ]} />
      )}
    </Drawer>
  )
}

/** 告警中心（§8.2）：未处理结论、14 日趋势、分标签告警表、抽屉与“确认已知悉”（只记录）。 */
export function AlertsPage() {
  const p = usePalette()
  const q = useSearch()
  const rawDay = q.get('day')
  const day = rawDay && DAY.test(rawDay) ? rawDay : null
  const fetcher = useCallback((s: AbortSignal) => fetchAlerts(day, s), [day])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: !day })
  const [tab, setTab] = useState<string>('unhandled')
  const [pickedId, setPickedId] = useState<string | null>(null)
  const [ackMsg, setAckMsg] = useState<string | null>(null)
  const d = poll.data
  const option = useMemo<EChartsOption | null>(() => {
    if (!d || !d.enabled || d.trend.length === 0) return null
    const days = d.trend.map((t) => t.day.slice(5))
    const bar = (name: string, k: 'critical' | 'warning' | 'info' | 'resolved', color: string) =>
      ({ name, type: 'bar' as const, stack: k === 'resolved' ? 'r' : 'a', data: d.trend.map((t) => t[k]), itemStyle: { color } })
    return { grid: { left: 32, right: 12, top: 28, bottom: 24 }, legend: { top: 0, textStyle: { color: p.muted } }, tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', data: days }, yAxis: { type: 'value', minInterval: 1, splitLine: { lineStyle: { color: p.grid } } },
      series: [bar('严重', 'critical', p.bad), bar('警告', 'warning', p.warn), bar('通知', 'info', p.muted), bar('已恢复', 'resolved', p.ok)] }
  }, [d, p])
  if (!d) return poll.error ? <Hero s="bad" title="告警中心接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="告警中心未启用" />
  const c = d as AlertCenter
  const hero = c.state === 'unknown'
    ? <Hero s="idle" title="告警存储不可读" subtitle={Object.values(c.missing).join('；')} />
    : <Hero s={c.unhandled_critical ? 'bad' : c.unhandled ? 'warn' : 'ok'}
        title={`${c.unhandled} 条未处理 · ${c.unhandled_critical ? `${c.unhandled_critical} 条严重` : '无严重告警'}`}
        subtitle={`窗口 ${c.window_start} ~ ${c.window_end} · 同一问题自动合并计数${day ? ' · 回看只读' : ''}`}
        kpis={[
          { k: '未处理', v: c.unhandled ?? '—', color: c.unhandled_critical ? p.bad : c.unhandled ? p.warn : p.ok, onClick: () => setTab('unhandled') },
          { k: '已确认', v: c.acknowledged ?? '—', onClick: () => setTab('acknowledged') },
          { k: '窗口内已恢复', v: c.trend.reduce((n, t) => n + t.resolved, 0), color: p.ok, onClick: () => setTab('resolved') },
          { k: '窗口内严重', v: c.trend.reduce((n, t) => n + t.critical, 0), color: c.trend.some((t) => t.critical) ? p.bad : undefined, sub: `通知 ${c.notices ?? '—'} 条` },
        ]} />
  const current = TABS.find((t) => t.key === tab) ?? TABS[0]
  const rows = c.items.filter(current.pick)
  const alertId = (x: AlertItem) => `${x.key}|${x.subject}`
  const picked = pickedId ? c.items.find((x) => alertId(x) === pickedId) ?? null : null
  return (
    <>
      <PageHead><Freshness at={poll.fetchedAt} paused={poll.paused} onTogglePause={() => poll.setPaused(!poll.paused)} onRefresh={poll.refresh} error={poll.error} /></PageHead>
      {hero}
      <div role="status" aria-live="polite" style={{ color: p.ok, fontSize: 12, marginBottom: ackMsg ? 8 : 0 }}>{ackMsg}</div>
      {/* 原型：趋势在左、列表在右；窄屏改单栏 */}
      <div className="qs-grid-12">
      <Panel title="告警是在变多还是变少？" info="近 14 日按天堆叠：严重、警告、通知；已恢复单独一列。同一问题自动合并计数。">{option ? <EChart option={option} height={240} /> : <div style={{ color: p.muted }}>没有趋势数据</div>}</Panel>
      <Panel title="告警" info="同一问题自动合并计数；点击行查看详情与处理记录。确认只记录已知悉，不改变任何交易状态。" flush
        extra={<Segmented size="small" value={current.key} onChange={(v) => setTab(String(v))}
          options={TABS.map((t) => ({ value: t.key, label: `${t.label}${c.items.filter(t.pick).length ? ` ${c.items.filter(t.pick).length}` : ''}` }))} />}>
        <div data-testid="alerts-table">
          <Table<AlertItem> size="small" rowKey={alertId} dataSource={rows} scroll={{ x: 'max-content' }}
            pagination={{ pageSize: 30, hideOnSinglePage: true }} locale={{ emptyText: `没有${current.label}的告警` }}
            rowClassName={(r) => (picked && alertId(r) === alertId(picked) ? 'qs-row-sel' : '')}
            onRow={(r) => clickableRowProps(() => { setPickedId(alertId(r)); setAckMsg(null) })}
            columns={[
              { title: '告警', dataIndex: 'title', render: (v: string, r) => <div>
                <div style={{ color: p.head }}>{v}{r.kind === 'unregistered' && <Tag color="red" style={{ marginLeft: 6 }}>未登记键</Tag>}</div>
                <div style={{ color: p.muted, fontSize: 11 }}>{[r.subject, r.source].filter(Boolean).join(' · ')}</div></div> },
              { title: '级别', dataIndex: 'severity', width: 90, render: (v: AlertItem['severity']) => <StatusTag s={SEVERITY[v][0]} text={SEVERITY[v][1]} /> },
              { title: '状态', dataIndex: 'status', width: 90, render: (v: AlertItem['status']) => <StatusTag s={STATUS[v][0]} text={STATUS[v][1]} /> },
              { title: '首次 / 最近', key: 'at', width: 170, render: (_, r) => <Num size={12} color={p.muted}>{dateTime(r.first_at).slice(5, 16)} → {dateTime(r.last_at).slice(5, 16)}</Num> },
              { title: '次数', dataIndex: 'count', align: 'right', width: 60, render: (v) => <Num>{v}</Num> },
            ]} />
        </div>
      </Panel>
      </div>
      {picked && <AlertDrawer key={alertId(picked)} item={picked} rows={rows} day={day} onPick={(x) => setPickedId(alertId(x))} onClose={() => setPickedId(null)}
        onAcked={(title) => { setAckMsg(`已确认已知悉「${title}」（${ACK_NOTE}）。`); poll.refresh() }} />}
    </>
  )
}
