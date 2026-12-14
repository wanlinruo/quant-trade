import { Button, Dropdown, Input, Modal, Result, Segmented, Table, Tabs, Tag } from 'antd'
import { MoreOutlined } from '@ant-design/icons'
import { useId, useMemo, useRef, useState } from 'react'
import { fetchPaper, fetchPaperAccounts, paperAction, paperNotify, type PaperAccountDetail, type PaperAccountRow } from '../../api/trading'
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
import { MONO, Num } from '../../ui/Num'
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

/** 账户短 ID：默认前 8 位；若同屏不同账户前 8 位碰撞，则自动延长至可区分。 */
export function shortAccountId(id: string, allIds: string[]): string {
  const others = allIds.filter((x) => x !== id)
  let len = Math.min(8, id.length)
  while (len < id.length && others.some((x) => x.slice(0, len) === id.slice(0, len))) {
    len += 2
  }
  return id.slice(0, len)
}

function formatAccountIdentity(
  acc: Pick<PaperAccountRow, 'id' | 'name' | 'activation_date' | 'version_id'>,
  allIds: string[],
): string {
  const sid = shortAccountId(acc.id, allIds)
  return `「${acc.name}」（模拟 · #${sid} · 启用 ${acc.activation_date} · 版本 ${acc.version_id.slice(0, 8)}）`
}

interface TranslatedReject {
  zh: string
  raw: string | null
  known: boolean
}

const CONSTRAINT_PREFIX = /^(?:lot_size|no_short|cash|settlement|suspension|price_limit):\s*/i

/** 可验证的模拟拒单中文映射（全部源自 core/constraints.py、live/safety.py、paper/broker.py、paper/runtime.py、paper/store.py）。 */
export function translatePaperRejectReason(rawValue: unknown): TranslatedReject {
  const raw = typeof rawValue === 'string' ? rawValue.trim() : rawValue == null ? '' : String(rawValue).trim()
  if (!raw) return { zh: '原因缺失', raw: null, known: false }
  const core = raw.replace(CONSTRAINT_PREFIX, '')

  const exact: Record<string, string> = {
    'paper account paused': '模拟账户已暂停，未成交委托撤单',
    'paper account ended': '模拟账户已结束，未成交委托撤单',
    'session ended: unfilled order cancelled': '收盘未成交撤单',
    cancelled: '已撤单',
    'no direct limit-up price: buy refused': '缺少当日直取涨停价，拒绝买入',
    'unresolved dispatch blocks new opening intents': '未完成派发，阻断新的开仓委托',
    'market_access: bse opening orders are disabled': '北交所新开仓受限',
    'market_access: invalid order identity': '委托标的或方向标识无效',
    'market_access: unknown security identity': '无法识别的证券标识，拒绝交易',
  }
  const exactHit = exact[core.toLowerCase()]
  if (exactHit) return { zh: exactHit, raw, known: true }

  const patterns: [RegExp, (...args: string[]) => string][] = [
    [/^limit up at\s+(\d+(?:\.\d+)?):\s*buy cannot fill$/i, (_, price) => `触及涨停价（${price}），买单无法成交`],
    [/^limit down at\s+(\d+(?:\.\d+)?):\s*sell cannot fill$/i, (_, price) => `触及跌停价（${price}），卖单无法成交`],
    [/^([0-9]{6}\.[A-Z]{2})\s+is suspended$/i, (_, sym) => `标的停牌（${sym}），禁止交易`],
    [/^insufficient cash:\s*(\d+(?:\.\d+)?)\s+cannot buy one share$/i, (_, cash) => `可用资金不足（剩余 ${cash}，不足买入 1 股）`],
    [/^clamped by cash to\s+(\d+)$/i, (_, qty) => `受可用资金限制夹取至 ${qty} 股`],
    [/^invalid reference price:\s*(.+)$/i, (_, price) => `参考价格无效（${price}）`],
    [/^buy qty\s+(\d+)\s+below one lot\s*\((\d+)\)$/i, (_, qty, lot) => `买入数量不足一手（${qty} 股 < ${lot} 股）`],
    [/^rounded down to lot multiple\s*\((\d+)\)$/i, (_, lot) => `按整手（${lot} 股）向下取整`],
    [/^no position to sell in\s+([0-9]{6}\.[A-Z]{2})$/i, (_, sym) => `无可用持仓（${sym}），禁止做空`],
    [/^clamped to holding\s+(\d+)$/i, (_, qty) => `受总持仓限制夹取至 ${qty} 股`],
    [/^no settled shares in\s+([0-9]{6}\.[A-Z]{2})$/i, (_, sym) => `无 T+1 已交收可卖份额（${sym}）`],
    [/^clamped to settled\s+(\d+)$/i, (_, qty) => `受 T+1 已交收份额限制夹取至 ${qty} 股`],
  ]
  for (const [re, fmt] of patterns) {
    const m = core.match(re)
    if (m) return { zh: fmt(...m), raw, known: true }
  }
  return { zh: '未映射原因（见原文）', raw, known: false }
}

function Detail({ id, day, rev, allIds }: { id: string; day: string | null; rev: number; allIds: string[] }) {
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

  /** 共同有效区间统计与净值/偏离图表：偏离按窗口首个共同交易日归一化计算，避免不同起点直接做差误导。 */
  const comparison = useMemo(() => {
    if (!data?.enabled || !data.equity.length) return null
    const srcByDay = new Map(
      data.source_backtest
        .filter((b) => b.return_ratio != null && Number.isFinite(b.return_ratio))
        .map((b) => [b.day, b.return_ratio as number]),
    )
    const sortedEquity = [...data.equity].sort((a, b) => a.day.localeCompare(b.day))
    const allOverlap = sortedEquity.filter(
      (x) => x.strategy_ratio != null && Number.isFinite(x.strategy_ratio) && srcByDay.has(x.day),
    )
    const rows = sortedEquity.slice(-range).map((x) => {
      const sim = x.strategy_ratio != null && Number.isFinite(x.strategy_ratio) ? x.strategy_ratio : null
      const src = srcByDay.get(x.day) ?? null
      return { day: x.day, sim, src }
    })
    const windowOverlap = rows.filter((x): x is { day: string; sim: number; src: number } => x.sim != null && x.src != null)
    const pctAxis = (v: number) => `${(v * 100).toFixed(1)}%`
    const nav: EChartsOption = {
      grid: { left: 56, right: 12, top: 24, bottom: 8 },
      legend: { top: 0, right: 0, data: ['模拟累计收益', '来源回测累计收益'], textStyle: { color: p.muted } },
      tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', data: rows.map((x) => x.day), axisLabel: { show: false } },
      yAxis: { type: 'value', scale: true, axisLabel: { formatter: pctAxis } },
      series: [
        { name: '模拟累计收益', type: 'line', showSymbol: false, data: rows.map((x) => x.sim), connectNulls: false, lineStyle: { color: p.line } },
        { name: '来源回测累计收益', type: 'line', showSymbol: false, data: rows.map((x) => x.src), connectNulls: false, lineStyle: { color: p.muted, type: 'dashed' } },
      ],
    }

    let diff: EChartsOption | null = null
    let diffOmitReason: 'insufficient_overlap' | 'invalid_base' | null = null
    if (windowOverlap.length < 2) {
      diffOmitReason = 'insufficient_overlap'
    } else {
      const base = windowOverlap[0]
      const simDenom = 1 + base.sim
      const srcDenom = 1 + base.src
      if (simDenom > 0 && srcDenom > 0) {
        diff = {
          grid: { left: 56, right: 12, top: 6, bottom: 22 },
          tooltip: { trigger: 'axis', valueFormatter: (v) => typeof v === 'number' ? `${v.toFixed(0)} bp` : '—' },
          xAxis: { type: 'category', data: rows.map((x) => x.day) },
          yAxis: { type: 'value', splitNumber: 2, axisLabel: { formatter: '{value}bp' } },
          series: [{
            name: '共同区间归一化偏离',
            type: 'bar',
            data: rows.map((x) => {
              if (x.sim == null || x.src == null) return null
              const relSim = (1 + x.sim) / simDenom - 1
              const relSrc = (1 + x.src) / srcDenom - 1
              const bp = (relSim - relSrc) * 1e4
              return { value: bp, itemStyle: { color: Math.abs(bp) > 30 ? p.warn : p.idle } }
            }),
          }],
        }
      } else {
        diffOmitReason = 'invalid_base'
      }
    }
    return {
      nav,
      diff,
      diffOmitReason,
      windowOverlapDays: windowOverlap.length,
      windowStart: windowOverlap[0]?.day ?? null,
      windowEnd: windowOverlap[windowOverlap.length - 1]?.day ?? null,
      allOverlapDays: allOverlap.length,
      allStart: allOverlap[0]?.day ?? null,
      allEnd: allOverlap[allOverlap.length - 1]?.day ?? null,
    }
  }, [data, p, range])

  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载账户'} />
  if (!data.enabled) return <Result status="info" title="模拟账户未启用" />
  const d = data as PaperAccountDetail
  const st = status(d.status)
  const sid = shortAccountId(d.id, allIds)
  const identity = formatAccountIdentity(d, allIds)

  const commitSave = async (val: string) => {
    setBusy(true)
    setHookErr(null)
    setHookMsg(null)
    try {
      await paperNotify(id, val)
      setHook('')
      setHookMsg(val ? `已保存通知 Webhook（${identity}）。` : `已关闭通知 Webhook（${identity}）。`)
      setDetailRev((x) => x + 1)
    } catch (e) {
      setHookErr(`${identity} 保存通知失败：${(e as Error).message || '未知错误'}`)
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
        title: `确认关闭 ${identity} 的通知 Webhook？`,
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
  const table = (rows: Record<string, unknown>[], keys: [string, string][]) => (
    <Table size="small" pagination={{ pageSize: 30, hideOnSinglePage: true }} rowKey={(_, i) => String(i)} dataSource={rows} scroll={{ x: 'max-content' }}
      columns={keys.map(([k, name]) => ({
        title: name,
        dataIndex: k,
        render: k.endsWith('_at') || k === 'at' || k === 'created_at' || k === 'filled_at' ? dateTime : (v: unknown) => text(v),
      }))} />
  )
  const rejectsTable = (
    <Table size="small" pagination={{ pageSize: 30, hideOnSinglePage: true }} rowKey={(_, i) => String(i)} dataSource={d.rejects} scroll={{ x: 'max-content' }}
      columns={[
        { title: '时间', dataIndex: 'at', render: dateTime },
        { title: '标的', dataIndex: 'symbol', render: (v: unknown) => text(v) },
        { title: '数量', dataIndex: 'qty', render: (v: unknown) => text(v) },
        {
          title: '原因',
          dataIndex: 'reason',
          render: (v: unknown) => {
            const tr = translatePaperRejectReason(v)
            return (
              <div data-testid="paper-reject-reason">
                <div style={{ color: tr.known ? p.text : p.warn }}>{tr.zh}</div>
                {tr.raw && (
                  <div style={{ fontFamily: MONO, fontSize: 11, color: p.muted, wordBreak: 'break-all' }}>{tr.raw}</div>
                )}
              </div>
            )
          },
        },
      ]} />
  )

  const simCost = d.cost_assumption ?? null
  const srcCost = d.source_cost_assumption ?? null
  const costMismatch = !simCost || !srcCost || simCost !== srcCost

  const overlapText = !comparison
    ? '没有权益记录'
    : comparison.diffOmitReason === 'invalid_base'
      ? `共同交易日 ${comparison.windowStart} ~ ${comparison.windowEnd}（共 ${comparison.windowOverlapDays} 日），但共同起点净值无效（≤ 0），无法归一化对比`
      : comparison.windowOverlapDays >= 2
        ? `共同可比区间：${comparison.windowStart} ~ ${comparison.windowEnd}（当前窗口 ${comparison.windowOverlapDays} 日${comparison.allOverlapDays > comparison.windowOverlapDays ? ` · 全量 ${comparison.allOverlapDays} 日` : ''}）`
        : comparison.windowOverlapDays === 1
          ? `当前窗口仅单日重合（${comparison.windowStart}），不足构成可比区间`
          : '当前窗口无共同可比区间（来源回测不可读或日期无交集）'

  return <>
    {d.error && <div role="alert" style={{ border: `1px solid ${p.bad}`, padding: 10, color: p.bad, marginBottom: 12 }}><b>运行异常：</b>{d.error}<br /><small>{d.missing.recovery}</small></div>}
    <Panel title={`${d.name}：净值和来源回测对得上吗？`} info="主图展示模拟与来源回测各自按初始资金计算的累计收益（起点可能不同，不可直接比较优劣）；下方偏离仅在窗口内共同有效交易日 ≥ 2 日时，以共同区间首日归一化计算（bp）。"
      extra={<Segmented size="small" value={range} onChange={(v) => setRange(Number(v))} options={[{ label: '近 10 日', value: 10 }, { label: '近 20 日', value: 20 }, { label: '近 40 日', value: 40 }]} />}>
      <div data-testid="paper-detail-identity" style={{ fontSize: 12, color: p.muted, marginBottom: 6, display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '4px 8px' }}>
        <Tag color="blue" style={{ marginInlineEnd: 0 }}>模拟</Tag>
        <StatusTag s={st[0] as 'ok' | 'bad' | 'warn' | 'closed'} text={st[1]} />
        <span title={d.id} style={{ fontFamily: MONO, color: p.head }}>#{sid}</span>
        <span>启用 {d.activation_date}</span>
        <span>{d.strategy_name} · 版本 {d.version_id.slice(0, 12)}</span>
        <span>{dayNote(d.day)}</span>
      </div>
      <div data-testid="paper-compare-meta" style={{
        fontSize: 12, padding: '8px 10px', marginBottom: 8, background: p.panel2, border: `1px solid ${p.border}`,
        borderRadius: 4, display: 'flex', flexDirection: 'column', gap: 4,
      }}>
        <div style={{ color: p.text }}>{overlapText}</div>
        <div style={{ color: p.muted }}>
          模拟费用假设：{simCost ?? '未记录（不可确认）'} · 来源回测费用假设：{srcCost ?? '未记录（不可确认）'}
        </div>
        {costMismatch && (
          <div style={{ color: p.warn }}>
            费用口径{!simCost || !srcCost ? '未完整记录（不可确认是否一致）' : '不一致'}；不同起点或不同费用下的累计收益不可直接评判策略优劣。
          </div>
        )}
      </div>
      {comparison ? (
        <>
          <EChart option={comparison.nav} height={200} />
          {comparison.diff ? (
            <EChart option={comparison.diff} height={90} />
          ) : (
            <div data-testid="paper-diff-omitted" style={{ fontSize: 12, color: p.muted, padding: '8px 10px', background: p.panel2, borderRadius: 4, marginTop: 4 }}>
              {comparison.diffOmitReason === 'invalid_base'
                ? '共同起点净值无效（≤ 0），无法归一化计算偏离。'
                : '当前窗口共同有效交易日不足 2 日，不绘制偏离柱（避免将不同起点的累计收益直接做差）。'}
            </div>
          )}
        </>
      ) : (
        <MissingBlock why="没有权益记录" height={290} />
      )}
    </Panel>
    <Panel title="账户明细">
      <Tabs size="small" activeKey={tab} onChange={setTab} items={[
        { key: 'positions', label: `持仓 ${d.positions.length}`, children: table(d.positions, [['symbol', '标的'], ['total_qty', '总量'], ['available_qty', '可卖'], ['last_price', '最新价'], ['updated_at', '更新']]) },
        { key: 'orders', label: `委托 ${d.orders.length}`, children: table(d.orders, [['created_at', '时间'], ['symbol', '标的'], ['side', '方向'], ['qty', '数量'], ['remaining_qty', '剩余'], ['status', '状态']]) },
        { key: 'fills', label: `成交 ${d.fills.length}`, children: table(d.fills, [['filled_at', '时间'], ['symbol', '标的'], ['side', '方向'], ['qty', '数量'], ['price', '价格'], ['fee', '费用']]) },
        { key: 'rejects', label: `拒单 ${d.rejects.length}`, children: rejectsTable },
        { key: 'events', label: `事件 ${d.events.length}`, children: table(d.events, [['scheduled_at', '计划'], ['phase', '阶段'], ['status', '状态'], ['detail', '详情']]) },
        { key: 'notify', label: '通知设置', children: <form onSubmit={(e) => { e.preventDefault(); void save() }} noValidate style={{ display: 'grid', gap: 8, padding: '4px 0' }}>
          <label htmlFor={hookId} style={{ color: p.head, fontSize: 12, fontWeight: 500 }}>通知 Webhook</label>
          <span style={{ color: p.muted, fontSize: 12 }}>适用账户：{identity}</span>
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
  const allIds = rows.map((a) => a.id)
  const nameCounts = rows.reduce<Record<string, number>>((acc, a) => {
    acc[a.name] = (acc[a.name] ?? 0) + 1
    return acc
  }, {})
  const uniqueActivationDates = new Set(rows.map((a) => a.activation_date))
  const hasMixedStarts = uniqueActivationDates.size > 1

  // 原型：操作在行尾菜单里，每个操作都有确认框并写明完整身份且不影响实盘
  const act = (row: PaperAccountRow, action: 'pause' | 'resume' | 'end') => {
    const sid = shortAccountId(row.id, allIds)
    const identity = formatAccountIdentity(row, allIds)
    const statusLabel = status(row.status)[1]
    Modal.confirm({
      title: action === 'end' ? `确认结束 ${identity}？` : `确认${action === 'pause' ? '暂停' : '恢复'} ${identity}？`,
      content: action === 'end'
        ? `当前状态：${statusLabel}。结束后账户只读，且不会自动平仓。只影响这个模拟账户（#${sid}），不影响实盘。`
        : action === 'resume'
          ? `当前状态：${statusLabel}，当前启用日 ${row.activation_date}（恢复后启用日将更新为下一生效日）。只影响这个模拟账户（#${sid}），不影响实盘和其他模拟账户。`
          : `当前状态：${statusLabel}。只影响这个模拟账户（#${sid}），不影响实盘和其他模拟账户。`,
      okType: action === 'end' ? 'danger' : 'primary',
      onOk: async () => {
        setActionErr(null)
        setActionMsg(null)
        try {
          await paperAction(row.id, action)
          const verb = action === 'end' ? '已结束' : action === 'pause' ? '已暂停' : '已恢复'
          setActionMsg(
            action === 'resume'
              ? `${verb}模拟账户「${row.name}」（模拟 · #${sid} · 版本 ${row.version_id.slice(0, 8)}），启用日已按恢复规则更新。`
              : `${verb}模拟账户 ${identity}。`,
          )
          setRev((x) => x + 1)
        } catch (e) {
          setActionErr(`${identity} 操作失败：${(e as Error).message || '未知错误'}`)
        }
      },
    })
  }
  const n = (k: string) => rows.filter((a) => a.status === k).length
  const live = n('running') + n('scheduled')
  const returns = rows.map((a) => a.return_ratio).filter((x): x is number => x != null)
  const missingNavCount = rows.length - returns.length
  const returnKpiSub = [
    hasMixedStarts ? '不同启用日不可直比策略优劣' : null,
    missingNavCount > 0 ? `${missingNavCount} 个无权益快照` : null,
  ].filter(Boolean).join(' · ') || undefined

  return <>
    <Hero s={n('error') ? 'bad' : live ? 'ok' : 'idle'} title={`${rows.length} 个模拟账户 · ${live} 个运行中${n('error') ? ` · ${n('error')} 个出错` : ''}`}
      subtitle={`模拟账户只影响自身，不影响实盘；收益与回撤按各账户各自启用日与初始资金计算${hasMixedStarts ? '，不同启用日收益不可直接作为策略优劣比较' : ''}。`}
      kpis={[
        { k: '运行中', v: live, color: live ? p.ok : undefined, sub: n('scheduled') ? `含待生效 ${n('scheduled')}` : undefined },
        { k: '已暂停 / 已结束', v: `${n('paused')} / ${n('ended')}` },
        { k: '出错', v: n('error'), color: n('error') ? p.bad : p.ok },
        { k: '最好 / 最差收益', v: returns.length ? `${pct(Math.max(...returns))} / ${pct(Math.min(...returns))}` : '—', sub: returnKpiSub },
      ]} />
    <Panel title="账户列表" info="点击一行查看该账户明细；第一列固定展示模拟标识、短 ID 与启用日，便于窄屏区分同名账户。不同启用日收益不可直接比较策略优劣。">
      {actionErr && <div role="alert" style={{ color: p.bad, marginBottom: 8 }}>{actionErr}</div>}
      <div role="status" aria-live="polite" style={{ color: p.ok, marginBottom: actionMsg ? 8 : 0 }}>{actionMsg}</div>
      <Table size="small" rowKey="id" pagination={false} dataSource={rows} scroll={{ x: 'max-content' }}
        onRow={(r) => clickableRowProps(() => setSearch({ id: r.id }), { style: { background: r.id === selected ? p.panel2 : undefined } })}
        columns={[
          {
            title: '账户',
            dataIndex: 'name',
            render: (v, r) => {
              const sid = shortAccountId(r.id, allIds)
              return (
                <div data-testid={`paper-account-cell-${r.id}`} style={{ minWidth: 168 }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                    <span style={{ color: p.head }}>{r.id === selected ? '▸ ' : ''}{v}</span>
                    <Tag color="blue" style={{ marginInlineEnd: 0, fontSize: 11, lineHeight: '16px', paddingInline: 4 }}>模拟</Tag>
                  </div>
                  <div style={{ color: p.muted, fontSize: 11, fontFamily: MONO }}>
                    <span title={r.id}>#{sid}</span> · 启用 {r.activation_date} · 版本 {r.version_id.slice(0, 8)}
                  </div>
                </div>
              )
            },
          },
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
            const sid = shortAccountId(r.id, allIds)
            const items = [
              ...(['scheduled', 'running', 'error'].includes(r.status) ? [{ key: 'pause', label: '暂停账户…' }] : []),
              ...(r.status === 'paused' ? [{ key: 'resume', label: '恢复账户…' }] : []),
              ...(r.status !== 'ended' ? [{ key: 'end', label: '结束账户…', danger: true }] : []),
            ]
            return items.length ? <Dropdown trigger={['click']} menu={{ items, onClick: (e) => { e.domEvent.stopPropagation(); act(r, e.key as 'pause' | 'resume' | 'end') } }}>
              <Button size="small" type="text" aria-label={nameCounts[r.name] > 1 ? `${r.name} #${sid}（启用 ${r.activation_date}）操作` : `${r.name} 操作`} icon={<MoreOutlined />} onClick={(e) => e.stopPropagation()} />
            </Dropdown> : null } },
        ]} />
    </Panel>
    <Detail key={selected} id={selected} day={day} rev={rev} allIds={allIds} />
  </>
}
