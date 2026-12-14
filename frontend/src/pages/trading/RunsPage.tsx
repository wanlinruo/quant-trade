import { Button, Collapse, Descriptions, Drawer, Input, Result, Segmented, Space, Table, Tag } from 'antd'
import { CopyOutlined, DownloadOutlined, DownOutlined, RightOutlined } from '@ant-design/icons'
import type { RunBinding, StrategyRunInfo } from '../../api/contracts.gen'
import { clickableRowProps } from '../../page/a11y'
import { DrawerNav } from '../../page/DrawerNav'
import { useEffect, useMemo, useState } from 'react'
import { fetchRuns, reportUrl } from '../../api/trading'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { goTo, Link, navigate } from '../../shell/router'
import { axisHm, dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { dayNote, label, riskReasonLabel, useTradingDay } from './common'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml } from '../../page/format'

interface RunDetailItem {
  idx: number
  symbol: string
  name: string | null
  step: string
  reason: string
  routed_tag: string | null
  order_id: string | null
  reject_order_id: string | null
  reject_reason: string | null
  order_side: string | null
  order_status: string | null
  qty: number | null
  limit_price: number | null
}

type DetailBucket = 'ordered' | 'rejected' | 'allowed' | 'gate' | 'route' | 'excluded'
type DetailFilter = 'all' | 'outcome' | 'allowed' | 'gate' | 'route' | 'excluded'

const BUCKET_RANK: Record<DetailBucket, number> = {
  ordered: 0,
  rejected: 1,
  allowed: 2,
  gate: 3,
  route: 4,
  excluded: 5,
}

function normalizeDetail(raw: Record<string, unknown>, idx: number): RunDetailItem {
  const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : null)
  const str = (v: unknown) => (typeof v === 'string' && v.trim() ? v : null)
  return {
    idx,
    symbol: str(raw.symbol) ?? '',
    name: str(raw.name),
    step: str(raw.step) ?? 'unknown',
    reason: str(raw.reason) ?? '',
    routed_tag: str(raw.routed_tag),
    order_id: str(raw.order_id),
    reject_order_id: str(raw.reject_order_id),
    reject_reason: str(raw.reject_reason),
    order_side: str(raw.order_side),
    order_status: str(raw.order_status),
    qty: num(raw.qty),
    limit_price: num(raw.limit_price),
  }
}

function bucketOf(r: RunDetailItem): DetailBucket {
  if (r.order_status === 'rejected' || r.order_status === 'failed' || r.reject_reason || r.reject_order_id) {
    return 'rejected'
  }
  if (r.order_id) return 'ordered'
  if (r.step === 'allowed') return 'allowed'
  if (r.step === 'gate') return 'gate'
  if (r.step === 'route' || r.step === 'input') return 'route'
  return 'excluded'
}

function StepBadge({ row }: { row: RunDetailItem }) {
  const b = bucketOf(row)
  if (b === 'rejected') return <StatusTag s="bad" text="下单被拒" />
  if (b === 'ordered' || b === 'allowed') return <StatusTag s="ok" text="闸门通过" />
  if (b === 'gate') return <StatusTag s="warn" text="闸门拦截" />
  if (b === 'route') return <StatusTag s="idle" text="入档前过滤" />
  if (row.step === 'excluded') return <StatusTag s="idle" text="候选池排除" />
  return <StatusTag s="idle" text={row.step || '未知'} />
}

interface ReasonSummary {
  label: string
  stage?: string
  count: number
}

type StageDrop = number | 'invalid' | null

interface FunnelAnalysis {
  hasSelectionScope: boolean
  hasInvalidCounts: boolean
  drops: {
    toRouted: StageDrop
    toPassed: StageDrop
    toOrders: StageDrop
  }
  detailReasons: ReasonSummary[]
  aggregateReasons: ReasonSummary[]
  stopStage: string | null
  reasonMissing: boolean
  reasonMissingText: string | null
}

function stageDrop(upstream: number | null, downstream: number | null): StageDrop {
  if (upstream == null || downstream == null) return null
  if (upstream < 0 || downstream < 0 || downstream > upstream) return 'invalid'
  return upstream - downstream
}

const EXCLUDE_STAGE_LABEL: Partial<Record<DetailBucket, string>> = {
  excluded: '候选池排除',
  route: '入档前过滤',
  gate: '闸门拦截',
  rejected: '风控拦截',
}

/** 统一计算漏斗流失、双源排除原因与零发单停止环节（Hero、展开行、抽屉共用，fail-closed）。 */
function analyzeFunnel(run: StrategyRunInfo): FunnelAnalysis {
  const raw = (run.details ?? []) as Record<string, unknown>[]
  const detailMap = new Map<string, ReasonSummary>()
  for (let i = 0; i < raw.length; i += 1) {
    const item = normalizeDetail(raw[i], i)
    const bucket = bucketOf(item)
    const stage = EXCLUDE_STAGE_LABEL[bucket]
    if (!stage) continue
    const rawReason = bucket === 'rejected'
      ? (item.reject_reason ? riskReasonLabel(item.reject_reason) : (item.reason && item.reason !== 'allowed' ? item.reason : ''))
      : (item.reason && item.reason !== 'allowed' ? item.reason : '')
    const text = rawReason.trim()
    if (!text) continue
    const key = `${stage}|${text}`
    const prev = detailMap.get(key)
    if (prev) prev.count += 1
    else detailMap.set(key, { label: text, stage, count: 1 })
  }
  const detailReasons = [...detailMap.values()].sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))

  const aggregateReasons: ReasonSummary[] = Object.entries(run.reasons ?? {})
    .filter(([k, n]) => k.trim().length > 0 && typeof n === 'number' && n > 0)
    .map(([k, n]) => ({ label: k.trim(), count: n }))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label))

  const { candidates, routed, passed, orders, rejects } = run
  const drops = {
    toRouted: stageDrop(candidates, routed),
    toPassed: stageDrop(routed, passed),
    toOrders: stageDrop(passed, orders),
  }
  const hasInvalidCounts = [candidates, routed, passed, orders, rejects].some((v) => v != null && v < 0)
    || drops.toRouted === 'invalid' || drops.toPassed === 'invalid' || drops.toOrders === 'invalid'
  const hasAnyReason = detailReasons.length > 0 || aggregateReasons.length > 0
  const hasSelectionScope = candidates != null || routed != null || passed != null
    || orders > 0 || rejects > 0 || hasAnyReason || run.status === 'failed'

  if (orders > 0) {
    return {
      hasSelectionScope,
      hasInvalidCounts,
      drops,
      detailReasons,
      aggregateReasons,
      stopStage: null,
      reasonMissing: false,
      reasonMissingText: null,
    }
  }

  let stopStage: string | null = null
  let reasonMissing = false
  if (run.status === 'failed') {
    stopStage = '执行失败'
    reasonMissing = !run.error.trim() && !hasAnyReason
  } else if (hasInvalidCounts) {
    stopStage = '计数异常（无法定位停止环节）'
    reasonMissing = !hasAnyReason
  } else if (!hasSelectionScope) {
    stopStage = '未记录选股计数'
    reasonMissing = false
  } else if (candidates === 0) {
    stopStage = '无候选'
    reasonMissing = !hasAnyReason
  } else if (candidates == null) {
    if (rejects > 0 && routed == null && passed == null) {
      stopStage = `过闸 → 发单（记录到 ${rejects} 笔风控拦截）`
    } else {
      stopStage = '上游候选计数未记录（无法定位停止环节）'
    }
    reasonMissing = !hasAnyReason
  } else if (candidates > 0 && routed == null) {
    stopStage = '入档计数未记录（无法定位停止环节）'
    reasonMissing = !hasAnyReason
  } else if (candidates > 0 && routed === 0) {
    stopStage = '候选 → 入档（全部未入档）'
    reasonMissing = !hasAnyReason
  } else if (routed != null && routed > 0 && passed == null) {
    stopStage = '过闸计数未记录（无法定位停止环节）'
    reasonMissing = !hasAnyReason
  } else if (routed != null && routed > 0 && passed === 0) {
    stopStage = '入档 → 过闸（全部未过闸）'
    reasonMissing = !hasAnyReason
  } else if (passed != null && passed > 0) {
    stopStage = rejects > 0 ? `过闸 → 发单（记录到 ${rejects} 笔风控拦截）` : '过闸 → 发单（未发单）'
    reasonMissing = !hasAnyReason
  } else {
    stopStage = '计数不完整（无法定位停止环节）'
    reasonMissing = !hasAnyReason
  }

  let reasonMissingText: string | null = null
  if (reasonMissing) {
    if (stopStage === '无候选') {
      reasonMissingText = '候选数为 0，但未记录无候选原因（保持未知），不推定为主动空仓。'
    } else if (rejects > 0) {
      reasonMissingText = `已记录 ${rejects} 笔风控拦截，但本条运行未留存具体拦截原因（保持未知），请查看同日委托页拒单明细。`
    } else if (stopStage === '执行失败') {
      reasonMissingText = '运行状态为失败，但未记录具体错误信息（保持未知）。'
    } else {
      reasonMissingText = '原因未记录（保持未知），不推定为主动空仓。'
    }
  }

  return {
    hasSelectionScope,
    hasInvalidCounts,
    drops,
    detailReasons,
    aggregateReasons,
    stopStage,
    reasonMissing,
    reasonMissingText,
  }
}

function ordersRoute(selectedDay: string | null, focusRejects = false): string {
  const qs = new URLSearchParams()
  if (selectedDay) qs.set('day', selectedDay)
  if (focusRejects) qs.set('focus', 'rejects')
  const s = qs.toString()
  return s ? `orders?${s}` : 'orders'
}

function strategyLinkText(binding: RunBinding): string {
  const ver = binding.version_id ? ` · 当前实盘版本 ${binding.version_id.slice(0, 8)}` : ''
  const name = binding.strategy_name ? ` ${binding.strategy_name}` : ''
  return `查看当前绑定策略${name}${ver}（非历史运行快照）`
}

function FunnelExplanation({
  run,
  analysis,
  binding,
  selectedDay,
  onOpenDrawer,
  onPickStage,
  showLinks = true,
}: {
  run: StrategyRunInfo
  analysis: FunnelAnalysis
  binding: RunBinding
  selectedDay: string | null
  onOpenDrawer?: () => void
  onPickStage?: (filter: DetailFilter) => void
  showLinks?: boolean
}) {
  const p = usePalette()
  const dropText = (v: StageDrop) => (v == null ? '流失未记录' : v === 'invalid' ? '计数异常' : `-${v}`)
  const stageBtn = (text: React.ReactNode, filter: DetailFilter, ariaLabel: string) => (
    onPickStage
      ? <button type="button" aria-label={ariaLabel} onClick={() => onPickStage(filter)} style={{ background: 'none', border: 'none', padding: 0, cursor: 'pointer', font: 'inherit', color: 'inherit', textDecoration: 'underline dotted' }}>{text}</button>
      : <span>{text}</span>
  )
  return (
    <div data-testid="funnel-explanation" onClick={(e) => e.stopPropagation()} style={{ display: 'flex', flexDirection: 'column', gap: 8, fontSize: 12 }}>
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '6px 10px' }}>
        <span style={{ color: p.muted }}>阶段变化</span>
        {stageBtn(<>候选 <Num color={p.head}>{run.candidates ?? '未记录'}</Num></>, 'all', '筛选全部候选')}
        <span style={{ color: analysis.drops.toRouted === 'invalid' ? p.bad : p.muted }}>
          →（{stageBtn(dropText(analysis.drops.toRouted), 'route', '筛选入档前过滤')}）→
        </span>
        <span>入档 <Num color={p.head}>{run.routed ?? '未记录'}</Num></span>
        <span style={{ color: analysis.drops.toPassed === 'invalid' ? p.bad : p.muted }}>
          →（{stageBtn(dropText(analysis.drops.toPassed), 'gate', '筛选闸门拦截')}）→
        </span>
        {stageBtn(<>过闸 <Num color={p.ok}>{run.passed ?? '未记录'}</Num></>, 'allowed', '筛选闸门通过')}
        <span style={{ color: analysis.drops.toOrders === 'invalid' ? p.bad : p.muted }}>→（{dropText(analysis.drops.toOrders)}）→</span>
        {stageBtn(<>发单 <Num color={run.orders ? p.info : p.muted}>{run.orders}</Num> · 风控拦截 <Num color={run.rejects ? p.bad : p.muted}>{run.rejects}</Num></>, 'outcome', '筛选下单与风控拦截')}
      </div>

      {analysis.stopStage && (
        <div data-testid="zero-order-stop" style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 8 }}>
          <Tag color={run.status === 'failed' ? 'error' : analysis.reasonMissing ? 'warning' : 'default'} style={{ marginInlineEnd: 0 }}>
            零发单停止环节：{analysis.stopStage}
          </Tag>
          {analysis.reasonMissingText && (
            <span data-testid="reason-missing-notice" style={{ color: p.warn }}>
              {analysis.reasonMissingText}
            </span>
          )}
        </div>
      )}

      {(analysis.detailReasons.length > 0 || analysis.aggregateReasons.length > 0) && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
          {analysis.detailReasons.length > 0 && (
            <div data-testid="detail-reasons" style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 }}>
              <span style={{ color: p.muted }}>逐标的排除原因：</span>
              {analysis.detailReasons.slice(0, 6).map((item) => (
                <Tag key={`${item.stage}-${item.label}`} style={{ marginInlineEnd: 0 }}>
                  {item.stage} · {item.label}（{item.count}）
                </Tag>
              ))}
              {analysis.detailReasons.length > 6 && <span style={{ color: p.muted }}>等 {analysis.detailReasons.length} 项</span>}
            </div>
          )}
          {analysis.aggregateReasons.length > 0 && (
            <div data-testid="aggregate-reasons" style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6 }}>
              <span style={{ color: p.muted }}>运行聚合原因：</span>
              {analysis.aggregateReasons.slice(0, 6).map((item) => (
                <Tag key={item.label} style={{ marginInlineEnd: 0 }}>
                  {item.label}（{item.count}）
                </Tag>
              ))}
              {analysis.aggregateReasons.length > 6 && <span style={{ color: p.muted }}>等 {analysis.aggregateReasons.length} 项</span>}
            </div>
          )}
        </div>
      )}

      {(run.error || run.note || run.summary) && (
        <div style={{ color: p.muted }}>
          运行备注（辅助上下文）：{run.error || run.note || run.summary}
        </div>
      )}

      {showLinks && (
        <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 12 }}>
          {onOpenDrawer && (
            <Button size="small" type="link" style={{ padding: 0, height: 'auto' }} onClick={onOpenDrawer}>
              打开完整抽屉
            </Button>
          )}
          <Link to={ordersRoute(selectedDay, run.orders === 0 && run.rejects > 0)}>
            {run.orders === 0 && run.rejects > 0 ? '查看当日风控拦截' : '查看当日委托'}
          </Link>
          {binding.strategy_id ? (
            <Link to={`strategies?id=${encodeURIComponent(binding.strategy_id)}`}>
              {strategyLinkText(binding)}
            </Link>
          ) : (
            <span style={{ color: p.muted }}>当前绑定策略 ID 未记录</span>
          )}
        </div>
      )}
    </div>
  )
}

export function RunsPage() {
  const p = usePalette()
  const day = useTradingDay()
  const [copied, setCopied] = useState(false)
  const [sel, setSel] = useState<StrategyRunInfo | null>(null)
  const [detailFilter, setDetailFilter] = useState<DetailFilter>('all')
  const [detailQuery, setDetailQuery] = useState('')
  const { data, error } = useFetch((s) => fetchRuns(day, s), [day])

  useEffect(() => {
    setDetailFilter('all')
    setDetailQuery('')
  }, [sel?.event_key])

  /** 计划（空心）与实际（实心）分开画，连线表示偏差；午间休市以阴影带标出；没有计划时刻不补点。 */
  const timing = useMemo<EChartsOption | null>(() => {
    if (!data?.enabled || !data.runs.length || !data.day.selected) return null
    const selectedDay = data.day.selected
    const at = (hm: string) => Date.parse(`${selectedDay}T${hm}:00+08:00`)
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
        return `<b>${escapeHtml(label(r.phase))}</b> <span style="opacity:.6">${escapeHtml(r.event_key)}</span><br/>计划 ${r.scheduled_at ? escapeHtml(dateTime(r.scheduled_at).slice(11)) : '未记录'}<br/>实际 ${r.started_at ? escapeHtml(dateTime(r.started_at).slice(11)) : '未记录'}${lag == null ? '' : `（${lag >= 0 ? '+' : ''}${lag.toFixed(1)}s）`}<br/>耗时 ${(r.duration_ms / 1000).toFixed(1)}s · ${r.status === 'failed' ? '失败' : '完成'}`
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

  const baseDetail = useMemo(() => {
    const raw = (sel?.details ?? []) as Record<string, unknown>[]
    const tagged = raw.map((item, idx) => {
      const norm = normalizeDetail(item, idx)
      return { item: norm, bucket: bucketOf(norm) }
    })
    tagged.sort((a, b) => {
      const diff = BUCKET_RANK[a.bucket] - BUCKET_RANK[b.bucket]
      return diff !== 0 ? diff : a.item.idx - b.item.idx
    })
    const counts = { all: tagged.length, outcome: 0, allowed: 0, gate: 0, route: 0, excluded: 0 }
    for (const { bucket: b } of tagged) {
      if (b === 'ordered' || b === 'rejected') counts.outcome += 1
      if (b === 'ordered' || b === 'rejected' || b === 'allowed') counts.allowed += 1
      if (b === 'gate') counts.gate += 1
      if (b === 'route') counts.route += 1
      if (b === 'excluded') counts.excluded += 1
    }
    return { tagged, items: tagged.map((x) => x.item), counts }
  }, [sel])

  const detailState = useMemo(() => {
    const q = detailQuery.trim().toLowerCase()
    const filtered = baseDetail.tagged
      .filter(({ item, bucket: b }) => {
        if (detailFilter === 'outcome' && b !== 'ordered' && b !== 'rejected') return false
        if (detailFilter === 'allowed' && b !== 'ordered' && b !== 'rejected' && b !== 'allowed') return false
        if (detailFilter === 'gate' && b !== 'gate') return false
        if (detailFilter === 'route' && b !== 'route') return false
        if (detailFilter === 'excluded' && b !== 'excluded') return false
        if (!q) return true
        return [item.symbol, item.name ?? '', item.reason, item.reject_reason ?? '', item.order_id ?? '']
          .some((v) => v.toLowerCase().includes(q))
      })
      .map((x) => x.item)
    return { items: baseDetail.items, counts: baseDetail.counts, filtered }
  }, [baseDetail, detailFilter, detailQuery])

  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="运行记录未启用" />
  const d = data
  const failed = d.runs.filter((r) => r.status === 'failed').length
  const auction = d.runs.find((r) => r.phase === 'auction')
  const orders = d.runs.reduce((n, r) => n + r.orders, 0)
  const rejects = d.runs.reduce((n, r) => n + r.rejects, 0)
  const slowest = d.runs.length ? d.runs.reduce((a, b) => (b.duration_ms > a.duration_ms ? b : a)) : null
  const analyses = new Map(d.runs.map((r) => [r.event_key, analyzeFunnel(r)]))
  const zeroOrderRuns = orders === 0
    ? d.runs
      .map((r) => ({ run: r, analysis: analyses.get(r.event_key)! }))
      .filter(({ analysis }) => analysis.hasSelectionScope && analysis.stopStage && analysis.stopStage !== '未记录选股计数')
    : []
  const zeroOrderSummary = (() => {
    if (!zeroOrderRuns.length) return ''
    const parts = [...new Set(zeroOrderRuns.map(({ run, analysis }) => `${label(run.phase)}：${analysis.stopStage}`))]
    const head = parts.length > 3 ? `${parts.slice(0, 3).join('；')} 等 ${parts.length} 项` : parts.join('；')
    const anyMissing = zeroOrderRuns.some(({ analysis }) => analysis.reasonMissing)
    return ` · 当日零发单（技术完成不代表业务已解释）：${head}${anyMissing ? '；存在未记录原因，不推定为主动空仓' : ''}`
  })()
  const copy = async () => { if (!d.report_text) return; await navigator.clipboard.writeText(d.report_text); setCopied(true) }
  const openOrder = (orderId: string) => {
    const params: Record<string, string> = { order: orderId }
    if (d.day.selected) params.day = d.day.selected
    goTo('orders', params)
  }
  const openDayOrders = () => {
    const params: Record<string, string> = {}
    if (d.day.selected) params.day = d.day.selected
    goTo('orders', params)
  }
  const openRejects = () => {
    const params: Record<string, string> = { focus: 'rejects' }
    if (d.day.selected) params.day = d.day.selected
    goTo('orders', params)
  }
  const openBindingStrategy = () => {
    if (d.binding.strategy_id) goTo('strategies', { id: d.binding.strategy_id })
    else navigate('strategies')
  }
  const selAnalysis = sel ? (analyses.get(sel.event_key) ?? analyzeFunnel(sel)) : null

  const filterOptions: { label: string; value: DetailFilter }[] = [
    { label: `全部 (${detailState.counts.all})`, value: 'all' },
    { label: `下单/被拒 (${detailState.counts.outcome})`, value: 'outcome' },
    { label: `闸门通过 (${detailState.counts.allowed})`, value: 'allowed' },
    { label: `闸门拦截 (${detailState.counts.gate})`, value: 'gate' },
    { label: `入档前 (${detailState.counts.route})`, value: 'route' },
    ...(detailState.counts.excluded > 0 ? [{ label: `候选池 (${detailState.counts.excluded})`, value: 'excluded' as const }] : []),
  ]

  return <>
    <Hero s={failed ? 'bad' : d.runs.length ? 'ok' : 'idle'} title={failed ? `${failed} 个策略事件失败` : d.runs.length ? `${d.runs.length} 个策略事件全部完成` : '当日没有运行记录'}
      subtitle={`${dayNote(d.day)} · 计划时刻与实际开始分别展示；缺计划记录时不推算。${zeroOrderSummary}`}
      kpis={[
        // 运行记录本身不带版本：这里是读取时刻实盘核心的**当前**绑定（承袭模拟账户的策略版本 + live-core 发布）
        { k: '策略 / 发布', v: <span title="当前绑定，不是这一天运行时的版本">
            {d.binding.version_id ? d.binding.version_id.slice(0, 8) : <Missing why={d.missing.binding_version ?? '未读到策略版本'} />} · {d.binding.release_sha ? d.binding.release_sha.slice(0, 7) : <Missing why={d.missing.binding_release ?? '未读到发布记录'} />}
          </span>,
          sub: `当前绑定${d.binding.paper_account_name ? ` · ${d.binding.paper_account_name}` : ''}${d.binding.released_at ? ` · 发布于 ${dateTime(d.binding.released_at).slice(5, 16)}` : ''} · 非历史快照${d.binding.strategy_id ? '' : '（策略列表）'}`,
          onClick: openBindingStrategy },
        { k: '候选（竞价）', v: auction?.candidates ?? '—', sub: auction ? `入档 ${auction.routed ?? '—'} · 闸门通过 ${auction.passed ?? '—'}` : '当日没有竞价事件' },
        { k: '发出委托 / 被拒', v: `${orders} / ${rejects}`, color: rejects ? p.warn : undefined,
          sub: orders === 0 && rejects > 0 ? '查看当日风控拦截' : '查看当日委托与拒单',
          onClick: () => (orders === 0 && rejects > 0 ? openRejects() : openDayOrders()) },
        { k: '最慢一步', v: slowest ? `${(slowest.duration_ms / 1000).toFixed(1)}s` : '—', sub: slowest ? label(slowest.phase) : undefined },
      ]} />
    <Panel title="今天每个时点按时触发了吗？" info="空心圈＝计划时间，实心点＝实际触发，连线表示偏差；午间休市以阴影标出。没有计划时刻不补点。点击点或行看这次运行的候选与过滤。">
      {timing ? <EChart option={timing} height={Math.max(220, d.runs.length * 32 + 50)}
        onClick={(raw) => { const i = (raw as { data?: unknown }).data; const idx = Array.isArray(i) ? Number(i[1]) : Number((i as { value?: number[] })?.value?.[1]); if (Number.isFinite(idx) && d.runs[idx]) setSel(d.runs[idx]) }} />
        : <MissingBlock why="当日没有可绘制的计划 / 实际时点" height={220} />}
    </Panel>
    <Panel title="运行明细" flush info="展开行可查看候选→入档→过闸→发单数量变化与零发单停止环节；点击行打开完整抽屉。计划时刻缺失不补。">
      <Table size="small" pagination={false} rowKey="event_key" dataSource={d.runs} scroll={{ x: 'max-content' }}
        rowClassName={(r) => (r.event_key === sel?.event_key ? 'qs-row-sel' : '')}
        expandable={{
          rowExpandable: (r) => Boolean(analyses.get(r.event_key)?.hasSelectionScope),
          expandIcon: ({ expanded, onExpand, record, expandable }) => (
            expandable ? (
              <button
                type="button"
                aria-label={expanded ? '收起漏斗说明' : '展开漏斗说明'}
                aria-expanded={expanded}
                onClick={(e) => { e.stopPropagation(); onExpand(record, e) }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.stopPropagation()
                  }
                }}
                style={{ background: 'none', border: 'none', padding: '0 4px', cursor: 'pointer', color: p.muted }}
              >
                {expanded ? <DownOutlined /> : <RightOutlined />}
              </button>
            ) : null
          ),
          expandedRowRender: (r) => (
            <FunnelExplanation
              run={r}
              analysis={analyses.get(r.event_key)!}
              binding={d.binding}
              selectedDay={d.day.selected}
              onOpenDrawer={() => setSel(r)}
            />
          ),
        }}
        onRow={(r) => clickableRowProps(() => setSel(r))} columns={[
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
    {sel && selAnalysis && <Drawer open title={`${label(sel.phase)} · ${sel.scheduled_at ? dateTime(sel.scheduled_at).slice(11, 16) : '计划未记录'}`} size="large" onClose={() => setSel(null)}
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
        {
          key: 'i',
          label: '同日入口',
          span: 2,
          children: (
            <Space wrap size={12}>
              <Link to={ordersRoute(d.day.selected, false)}>查看当日委托</Link>
              {sel.rejects > 0 && <Link to={ordersRoute(d.day.selected, true)}>查看当日风控拦截（{sel.rejects}）</Link>}
              {d.binding.strategy_id ? (
                <Link to={`strategies?id=${encodeURIComponent(d.binding.strategy_id)}`}>{strategyLinkText(d.binding)}</Link>
              ) : (
                <span style={{ color: p.muted }}>当前绑定策略 ID 未记录</span>
              )}
            </Space>
          ),
        },
      ]} />

      {selAnalysis.hasSelectionScope && (
        <div data-region="funnel-summary" style={{
          marginTop: 12, padding: '10px 12px', background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 4,
        }}>
          <FunnelExplanation
            run={sel}
            analysis={selAnalysis}
            binding={d.binding}
            selectedDay={d.day.selected}
            onPickStage={detailState.items.length > 0 ? setDetailFilter : undefined}
            showLinks={false}
          />
        </div>
      )}

      <div style={{ margin: '14px 0 8px', display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8 }}>
        <span style={{ color: p.head, fontWeight: 600 }}>候选如何被过滤？</span>
        {detailState.items.length > 0 && (
          <Input size="small" allowClear aria-label="按代码、名称或原因筛选" placeholder="按代码、名称或原因筛选" spellCheck={false} value={detailQuery}
            onChange={(e) => setDetailQuery(e.target.value)} style={{ width: 210 }} />
        )}
      </div>

      {detailState.items.length > 0 ? <>
        <div style={{ marginBottom: 8, overflowX: 'auto' }}>
          <Segmented size="small" value={detailFilter} onChange={(v) => setDetailFilter(v as DetailFilter)} options={filterOptions} />
        </div>
        <Table size="small"
          rowKey={(r) => `${r.symbol}-${r.step}-${r.idx}`}
          dataSource={detailState.filtered}
          scroll={{ x: 'max-content', y: 400 }}
          pagination={{ pageSize: 20, showSizeChanger: false, hideOnSinglePage: detailState.filtered.length <= 20, showTotal: (t) => `共 ${t} 条` }}
          locale={{ emptyText: '当前筛选条件下没有匹配标的' }}
          columns={[
            {
              title: '代码', dataIndex: 'symbol', width: 120,
              render: (v: string, r: RunDetailItem) => (
                <div>
                  <Num color={p.head}>{v || '—'}</Num>
                  {r.name && <div style={{ color: p.muted, fontSize: 12 }}>{r.name}</div>}
                </div>
              ),
            },
            {
              title: '步骤', dataIndex: 'step', width: 112,
              render: (_: string, r: RunDetailItem) => <StepBadge row={r} />,
            },
            {
              title: '原因', dataIndex: 'reason',
              render: (v: string, r: RunDetailItem) => {
                const primary = r.reject_reason ? riskReasonLabel(r.reject_reason) : (v === 'allowed' ? '闸门通过' : (v || (r.step === 'allowed' ? '闸门通过' : '—')))
                return (
                  <div>
                    <span title={r.reject_reason ?? v} style={{ color: r.reject_reason ? p.bad : p.text }}>{primary}</span>
                    {r.reject_reason && v && v !== r.reject_reason && (
                      <div style={{ color: p.muted, fontSize: 12 }}>原阶段：{v === 'allowed' ? '闸门通过' : v}</div>
                    )}
                    {r.routed_tag && !r.reject_reason && (
                      <span style={{ color: p.muted, fontSize: 12, marginLeft: 6 }}>[{r.routed_tag}]</span>
                    )}
                  </div>
                )
              },
            },
            {
              title: '产出', key: 'output', width: 196,
              render: (_: unknown, r: RunDetailItem) => {
                const sideColor = r.order_side === 'buy' ? p.up : r.order_side === 'sell' ? p.down : p.text
                const sideText = r.order_side ? label(r.order_side) : ''
                if (r.order_id) {
                  return (
                    <div style={{ fontSize: 12 }}>
                      <div>
                        {sideText && <span style={{ color: sideColor, marginRight: 4 }}>{sideText}</span>}
                        <Num>{r.qty ?? '—'} 股</Num>
                        {r.limit_price != null && <span style={{ color: p.muted }}> @ <Num color={p.muted}>{r.limit_price.toFixed(2)}</Num></span>}
                      </div>
                      <a href={`/app/orders?order=${encodeURIComponent(r.order_id)}`}
                        onClick={(e) => { e.preventDefault(); openOrder(r.order_id!) }}
                        style={{ color: p.info }}>
                        委托 {r.order_id}
                      </a>
                      {r.order_status && r.order_status !== 'pending' && r.order_status !== 'terminal' && (
                        <span style={{ marginLeft: 6, color: r.order_status === 'rejected' || r.order_status === 'failed' || r.order_status === 'unknown' ? p.bad : p.muted }}>
                          ({label(r.order_status)})
                        </span>
                      )}
                    </div>
                  )
                }
                if (r.reject_reason || r.reject_order_id) {
                  return (
                    <div style={{ fontSize: 12 }}>
                      <div style={{ color: p.bad }}>
                        {sideText && <span style={{ marginRight: 4 }}>{sideText}</span>}
                        {r.qty != null ? <Num color={p.bad}>{r.qty} 股</Num> : '未发出委托'}
                      </div>
                      <a href="/app/orders?focus=rejects"
                        onClick={(e) => { e.preventDefault(); openRejects() }}
                        style={{ color: p.warn }}>
                        查看风控拦截{r.reject_order_id ? ` (${r.reject_order_id})` : ''}
                      </a>
                    </div>
                  )
                }
                return <span style={{ color: p.muted }}>—</span>
              },
            },
          ]} />
      </> : Object.keys(sel.reasons).length ? <>
        <div role="status" data-testid="details-missing-notice" style={{
          marginBottom: 8, padding: '8px 10px', background: p.panel2, border: `1px solid ${p.border}`,
          borderLeft: `3px solid ${p.warn}`, borderRadius: 3, fontSize: 12, color: p.text,
        }}>
          逐标的证据未记录：该次运行未留存逐标的漏斗明细，以下仅展示历史聚合原因，不从汇总计数反推。
        </div>
        <Table size="small" pagination={false} rowKey="k" dataSource={Object.entries(sel.reasons).map(([k, n]) => ({ k, n }))}
          columns={[{ title: '过滤原因', dataIndex: 'k' }, { title: '只数', dataIndex: 'n', align: 'right', render: (v) => <Num>{v}</Num> }]} />
      </> : (sel.candidates ?? 0) > 0 ? (
        <div role="status" data-testid="details-missing-notice" style={{
          padding: '8px 10px', background: p.panel2, border: `1px solid ${p.border}`,
          borderLeft: `3px solid ${p.warn}`, borderRadius: 3, fontSize: 12, color: p.text,
        }}>
          逐标的证据未记录（本次有 {sel.candidates} 只候选，但未留存逐标的漏斗明细）。
        </div>
      ) : (
        <span style={{ color: p.muted }}>这一步不选股或没有候选过滤记录</span>
      )}
      {(sel.note || sel.error) && <div style={{ marginTop: 10, color: sel.error ? p.bad : p.muted }}>{sel.error || sel.note}</div>}
    </Drawer>}
  </>
}
