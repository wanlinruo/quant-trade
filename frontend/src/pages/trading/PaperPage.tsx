import { Button, Dropdown, Input, Modal, Result, Segmented, Table, Tabs } from 'antd'
import { MoreOutlined } from '@ant-design/icons'
import { useId, useMemo, useRef, useState } from 'react'
import { fetchPaper, fetchPaperAccounts, paperAction, paperNotify, type PaperAccountDetail } from '../../api/trading'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { pct } from '../../page/format'
import { useFetch } from '../../page/useFetch'
import { setSearch, useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { Spark } from '../../ui/Spark'
import { StatusTag } from '../../ui/StatusTag'
import { dayNote, label } from './common'

const text = (v: unknown) => v == null || v === '' ? '—' : String(v)
const status = (v: string) => v === 'running' ? ['ok', '运行中'] : v === 'error' ? ['bad', '出错'] : v === 'ended' ? ['closed', '已结束'] : ['warn', ({ scheduled: '待生效', paused: '已暂停' } as Record<string, string>)[v] ?? v]

function isValidWebhookUrl(raw: string): boolean {
  try {
    const u = new URL(raw)
    return u.protocol === 'http:' || u.protocol === 'https:'
  } catch {
    return false
  }
}

function Detail({ id, day, rev }: { id: string; day: string | null; rev: number }) {
  const p = usePalette()
  const [detailRev, setDetailRev] = useState(0)
  const { data, error } = useFetch((s) => fetchPaper(id, day, s), [id, day, rev, detailRev])
  const [hook, setHook] = useState('')
  const [busy, setBusy] = useState(false)
  const savingRef = useRef(false)
  const [hookErr, setHookErr] = useState<string | null>(null)
  const [hookMsg, setHookMsg] = useState<string | null>(null)
  const [range, setRange] = useState(40)
  const [tab, setTab] = useState('positions')
  const hookId = useId()
  const hookHelpId = useId()
  const hookErrId = useId()
  /** 原型：实线＝模拟净值，虚线＝来源回测；下方为偏离（bp），只在两边都有值的日子画（纯派生）。 */
  const charts = useMemo(() => {
    if (!data?.enabled || !data.equity.length) return null
    const srcByDay = new Map(data.source_backtest.map((b) => [b.day, b.return_ratio]))
    const rows = data.equity.slice(-range).map((x) => ({ day: x.day, sim: x.strategy_ratio, src: srcByDay.get(x.day) ?? null }))
    const pctAxis = (v: number) => `${(v * 100).toFixed(1)}%`
    const nav: EChartsOption = {
      grid: { left: 56, right: 12, top: 24, bottom: 8 }, legend: { top: 0, right: 0, data: ['模拟净值', '来源回测'], textStyle: { color: p.muted } }, tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', data: rows.map((x) => x.day), axisLabel: { show: false } }, yAxis: { type: 'value', scale: true, axisLabel: { formatter: pctAxis } },
      series: [{ name: '模拟净值', type: 'line', showSymbol: false, data: rows.map((x) => x.sim), connectNulls: false, lineStyle: { color: p.line } },
        { name: '来源回测', type: 'line', showSymbol: false, data: rows.map((x) => x.src), connectNulls: false, lineStyle: { color: p.muted, type: 'dashed' } }],
    }
    const diff: EChartsOption = {
      grid: { left: 56, right: 12, top: 6, bottom: 22 }, tooltip: { trigger: 'axis', valueFormatter: (v) => typeof v === 'number' ? `${v.toFixed(0)} bp` : '—' },
      xAxis: { type: 'category', data: rows.map((x) => x.day) }, yAxis: { type: 'value', splitNumber: 2, axisLabel: { formatter: '{value}bp' } },
      series: [{ name: '偏离', type: 'bar', data: rows.map((x) => x.sim == null || x.src == null ? null : { value: (x.sim - x.src) * 1e4, itemStyle: { color: Math.abs((x.sim - x.src) * 1e4) > 30 ? p.warn : p.idle } }) }],
    }
    return { nav, diff }
  }, [data, p, range])
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载账户'} />
  if (!data.enabled) return <Result status="info" title="模拟账户未启用" />
  const d = data as PaperAccountDetail; const st = status(d.status)
  const commitSave = async (val: string) => {
    setBusy(true)
    setHookErr(null)
    setHookMsg(null)
    try {
      await paperNotify(id, val)
      setHook('')
      setHookMsg(val ? '已保存通知 Webhook。' : '已关闭该模拟账户的通知 Webhook。')
      setDetailRev((x) => x + 1)
    } catch (e) {
      setHookErr((e as Error).message || '保存通知失败')
    } finally {
      savingRef.current = false
      setBusy(false)
    }
  }
  const save = async () => {
    if (savingRef.current || busy) return
    const val = hook.trim()
    setHookErr(null)
    setHookMsg(null)
    if (val && !isValidWebhookUrl(val)) {
      setHookErr('请输入以 http:// 或 https:// 开头的有效 URL，或留空关闭')
      return
    }
    savingRef.current = true
    if (!val && d.notify_mask) {
      Modal.confirm({
        title: `确认关闭「${d.name}」的通知 Webhook？`,
        content: '留空保存将清除当前已配置的 Webhook，只影响这个模拟账户，不影响实盘。',
        okText: '确认关闭',
        okType: 'danger',
        onOk: () => commitSave(''),
        onCancel: () => { savingRef.current = false },
      })
      return
    }
    await commitSave(val)
  }
  const table = (rows: Record<string, unknown>[], keys: [string, string][]) => <Table size="small" pagination={{ pageSize: 30, hideOnSinglePage: true }} rowKey={(_, i) => String(i)} dataSource={rows} scroll={{ x: 'max-content' }} columns={keys.map(([k, name]) => ({ title: name, dataIndex: k, render: k.endsWith('_at') || k === 'at' || k === 'created_at' || k === 'filled_at' ? dateTime : (v: unknown) => text(v) }))} />
  return <>
    {d.error && <div role="alert" style={{ border: `1px solid ${p.bad}`, padding: 10, color: p.bad, marginBottom: 12 }}><b>运行异常：</b>{d.error}<br /><small>{d.missing.recovery}</small></div>}
    <Panel title={`${d.name}：净值和来源回测对得上吗？`} info="同区间叠加：实线＝模拟净值，虚线＝来源回测；下方为偏离（bp，超过 30bp 标黄）。两条线各自按初始资金计；缺来源回测的日子断开。"
      extra={<Segmented size="small" value={range} onChange={(v) => setRange(Number(v))} options={[{ label: '近 10 日', value: 10 }, { label: '近 20 日', value: 20 }, { label: '近 40 日', value: 40 }]} />}>
      <div style={{ fontSize: 12, color: p.muted, marginBottom: 2 }}><StatusTag s={st[0] as 'ok' | 'bad' | 'warn' | 'closed'} text={st[1]} /> {d.strategy_name} · 版本 {d.version_id.slice(0, 12)} · {dayNote(d.day)}</div>
      {charts ? <><EChart option={charts.nav} height={200} /><EChart option={charts.diff} height={90} /></> : <MissingBlock why="没有权益记录" height={290} />}
    </Panel>
    <Panel title="账户明细">
      <Tabs size="small" activeKey={tab} onChange={setTab} items={[
        { key: 'positions', label: `持仓 ${d.positions.length}`, children: table(d.positions, [['symbol', '标的'], ['total_qty', '总量'], ['available_qty', '可卖'], ['last_price', '最新价'], ['updated_at', '更新']]) },
        { key: 'orders', label: `委托 ${d.orders.length}`, children: table(d.orders, [['created_at', '时间'], ['symbol', '标的'], ['side', '方向'], ['qty', '数量'], ['remaining_qty', '剩余'], ['status', '状态']]) },
        { key: 'fills', label: `成交 ${d.fills.length}`, children: table(d.fills, [['filled_at', '时间'], ['symbol', '标的'], ['side', '方向'], ['qty', '数量'], ['price', '价格'], ['fee', '费用']]) },
        { key: 'rejects', label: `拒单 ${d.rejects.length}`, children: table(d.rejects, [['at', '时间'], ['symbol', '标的'], ['qty', '数量'], ['reason', '原因']]) },
        { key: 'events', label: `事件 ${d.events.length}`, children: table(d.events, [['scheduled_at', '计划'], ['phase', '阶段'], ['status', '状态'], ['detail', '详情']]) },
        { key: 'notify', label: '通知设置', children: <form onSubmit={(e) => { e.preventDefault(); void save() }} noValidate style={{ display: 'grid', gap: 8, padding: '4px 0' }}>
          <label htmlFor={hookId} style={{ color: p.head, fontSize: 12, fontWeight: 500 }}>通知 Webhook</label>
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
            <Input.Password
              id={hookId}
              autoComplete="off"
              value={hook}
              aria-invalid={!!hookErr}
              aria-describedby={hookErr ? `${hookHelpId} ${hookErrId}` : hookHelpId}
              onChange={(e) => { setHook(e.target.value); if (hookErr) setHookErr(null) }}
              placeholder={d.notify_mask ?? 'https://…；留空关闭'}
              style={{ maxWidth: 480 }}
            />
            <Button htmlType="submit" loading={busy}>保存通知</Button>
          </div>
          <span id={hookHelpId} style={{ color: p.muted, fontSize: 12 }}>{d.notify_mask ? `已配置 ${d.notify_mask}` : '未配置'}（原值不回显）。只影响这个模拟账户的通知，不影响实盘。</span>
          {hookErr && <div id={hookErrId} role="alert" style={{ color: p.bad, fontSize: 12 }}>{hookErr}</div>}
          <div role="status" aria-live="polite" style={{ color: p.ok, fontSize: 12, minHeight: hookMsg ? undefined : 0 }}>{hookMsg}</div>
        </form> },
        { key: 'runs', label: `运行 ${d.runs.length}`, children: <Table size="small" pagination={false} rowKey="event_key" dataSource={d.runs} columns={[{ title: '事件', dataIndex: 'event_key' }, { title: '开始', dataIndex: 'started_at', render: dateTime }, { title: '结果', dataIndex: 'status', render: label }, { title: '摘要', dataIndex: 'summary' }]} /> },
      ]} />
      <div style={{ marginTop: 8, color: p.muted }}>{d.missing.fill_reference}</div>
    </Panel>
  </>
}

export function PaperPage() {
  const p = usePalette()
  const q = useSearch(); const id = q.get('id'); const rawDay = q.get('day'); const day = rawDay && /^\d{4}-\d{2}-\d{2}$/.test(rawDay) ? rawDay : null; const [rev, setRev] = useState(0)
  const [actionErr, setActionErr] = useState<string | null>(null)
  const [actionMsg, setActionMsg] = useState<string | null>(null)
  const { data, error } = useFetch(fetchPaperAccounts, [rev])
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="模拟账户未启用" />
  const selected = id && data.accounts.some((a) => a.id === id) ? id : data.accounts[0]?.id
  if (!selected) return <Hero s="idle" title="还没有模拟账户" />
  const rows = data.accounts
  // 原型：操作在行尾菜单里，每个操作都有确认框并写明不影响实盘
  const act = (target: string, name: string, action: 'pause' | 'resume' | 'end') => Modal.confirm({
    title: action === 'end' ? `确认结束「${name}」？` : `确认${action === 'pause' ? '暂停' : '恢复'}「${name}」？`,
    content: action === 'end' ? '结束后账户只读，且不会自动平仓。只影响这个模拟账户，不影响实盘。' : '只影响这个模拟账户，不影响实盘和其他模拟账户。',
    okType: action === 'end' ? 'danger' : 'primary',
    onOk: async () => {
      setActionErr(null)
      setActionMsg(null)
      try {
        await paperAction(target, action)
        const verb = action === 'end' ? '已结束' : action === 'pause' ? '已暂停' : '已恢复'
        setActionMsg(`${verb}模拟账户「${name}」。`)
        setRev((x) => x + 1)
      } catch (e) {
        setActionErr(`「${name}」操作失败：${(e as Error).message || '未知错误'}`)
      }
    } })
  const n = (k: string) => rows.filter((a) => a.status === k).length
  const live = n('running') + n('scheduled')
  const returns = rows.map((a) => a.return_ratio).filter((x): x is number => x != null)
  return <>
    <Hero s={n('error') ? 'bad' : live ? 'ok' : 'idle'} title={`${rows.length} 个模拟账户 · ${live} 个运行中${n('error') ? ` · ${n('error')} 个出错` : ''}`}
      subtitle="模拟账户只影响自身，不影响实盘；收益与回撤取各账户最新权益快照。"
      kpis={[
        { k: '运行中', v: live, color: live ? p.ok : undefined, sub: n('scheduled') ? `含待生效 ${n('scheduled')}` : undefined },
        { k: '已暂停 / 已结束', v: `${n('paused')} / ${n('ended')}` },
        { k: '出错', v: n('error'), color: n('error') ? p.bad : p.ok },
        { k: '最好 / 最差收益', v: returns.length ? `${pct(Math.max(...returns))} / ${pct(Math.min(...returns))}` : '—', sub: returns.length < rows.length ? `${rows.length - returns.length} 个无权益快照` : undefined },
      ]} />
    <Panel title="账户列表" info="点击一行查看该账户明细。">
      {actionErr && <div role="alert" style={{ color: p.bad, marginBottom: 8 }}>{actionErr}</div>}
      <div role="status" aria-live="polite" style={{ color: p.ok, marginBottom: actionMsg ? 8 : 0 }}>{actionMsg}</div>
      <Table size="small" rowKey="id" pagination={false} dataSource={rows} scroll={{ x: 'max-content' }}
        onRow={(r) => clickableRowProps(() => setSearch({ id: r.id }), { style: { background: r.id === selected ? p.panel2 : undefined } })}
        columns={[
          { title: '账户', dataIndex: 'name', render: (v, r) => <span style={{ color: p.head }}>{r.id === selected ? '▸ ' : ''}{v}</span> },
          { title: '策略 / 版本', key: 'sv', render: (_, r) => <span style={{ color: p.muted }}>{r.strategy_name} · {r.version_id.slice(0, 8)}</span> },
          { title: '状态', dataIndex: 'status', render: (v: string) => { const x = status(v); return <StatusTag s={x[0] as 'ok' | 'bad' | 'warn' | 'closed'} text={x[1]} /> } },
          { title: '收益', dataIndex: 'return_ratio', align: 'right', render: (v) => v == null ? <Missing why="无权益快照" /> : <Num color={v > 0 ? p.up : v < 0 ? p.down : undefined}>{pct(v)}</Num> },
          { title: '最大回撤', dataIndex: 'max_drawdown_ratio', align: 'right', render: (v) => v == null ? <Missing why="无权益快照" /> : <Num>{pct(v)}</Num> },
          { title: '持仓', dataIndex: 'position_count', align: 'right', render: (v) => v ?? '—' },
          { title: '近 40 日净值', key: 'nav', width: 150, render: (_, r) => r.recent_nav.length < 2
            ? <Missing why="该账户收盘结算后的总资产不足两天" />
            : <Spark data={r.recent_nav} color={r.recent_nav[r.recent_nav.length - 1] >= r.recent_nav[0] ? p.up : p.down} label="近 40 个交易日收盘结算后的总资产" /> },
          { title: '启用日', dataIndex: 'activation_date', render: (v) => <Num color={p.muted}>{v}</Num> },
          { title: '', key: 'ops', width: 44, render: (_, r) => {
            const items = [
              ...(['scheduled', 'running', 'error'].includes(r.status) ? [{ key: 'pause', label: '暂停账户…' }] : []),
              ...(r.status === 'paused' ? [{ key: 'resume', label: '恢复账户…' }] : []),
              ...(r.status !== 'ended' ? [{ key: 'end', label: '结束账户…', danger: true }] : []),
            ]
            return items.length ? <Dropdown trigger={['click']} menu={{ items, onClick: (e) => { e.domEvent.stopPropagation(); act(r.id, r.name, e.key as 'pause' | 'resume' | 'end') } }}>
              <Button size="small" type="text" aria-label={`${r.name} 操作`} icon={<MoreOutlined />} onClick={(e) => e.stopPropagation()} />
            </Dropdown> : null } },
        ]} />
    </Panel>
    <Detail key={selected} id={selected} day={day} rev={rev} />
  </>
}
