import { Reading, ResearchLink, arenaSource, fullCode } from '../stock/journey'
import { memo, useContext, useCallback, useEffect, useMemo, useState } from 'react'
import { Alert, Button, Checkbox, Select, Space, Table, Tag } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  fetchArenaBriefing,
  fetchArenaErrorLedger,
  type ArenaBoard,
  type ArenaEquityPoint,
  type ArenaErrorItem,
  type ArenaErrorLedger,
  type ArenaModelStanding,
  type ArenaMonitorPoint,
  type ArenaPickCard,
  type ArenaPoolBriefing,
  type ArenaState,
} from '../../api/ailu'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml } from '../../page/format'
import { Freshness } from '../../page/Freshness'
import { Hero } from '../../page/Hero'
import { PageHead } from '../../page/PageHead'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import type { Status } from '../../theme/status'
import { MissingBlock } from '../../ui/Missing'

const STATE: Record<ArenaState, { s: Status; text?: string }> = {
  ready: { s: 'ok' },
  empty: { s: 'idle', text: '暂无快照' },
  unavailable: { s: 'idle', text: '未启用' },
  failed: { s: 'bad', text: '读取失败' },
}

const REGIME_LABEL: Record<string, string> = {
  strong: '强势（主升接力）',
  neutral: '中性（分化接力）',
  weak: '弱势（仿真降系数）',
  freezing: '冰点（仿真停选保护）',
}

const actionLabel = (action: 'TRADE' | 'NO_TRADE'): string =>
  action === 'TRADE' ? '影子仿真入选' : '影子仿真未入选'

const fmtScale = (v: number | null | undefined): string =>
  v === null || v === undefined || !Number.isFinite(v) ? '—' : `${v.toFixed(2)}×`

const POOL_LABEL: Record<string, string> = {
  continuation: '连板接力',
  first_board: '首板反包',
}

const ENTRY_LABEL: Record<string, string> = {
  overnight_limit_queue: '隔夜排板',
  auction_limit_gate: '竞价达标',
  intraday_broken_reseal_0925: '09:25 竞价·分歧回封',
}

const EXIT_LABEL: Record<string, string> = {
  two_stage_limit_hold: '两阶段留强去弱',
  two_stage_limit_hold_next_min: '两阶段留强去弱（次分钟退出）',
  next_open: '次日开盘离场',
}

function entryLabel(mode: string): string {
  return ENTRY_LABEL[mode] ?? mode
}

function exitLabel(policy: string): string {
  return EXIT_LABEL[policy] ?? policy
}

function fillRateLabel(mode: string): string {
  if (mode === 'auction_limit_gate') return '09:25 竞价达标率 p_fill'
  if (mode === 'intraday_broken_reseal_0925') return '09:25 竞价/回封成交率 p_fill'
  if (mode === 'overnight_limit_queue') return '隔夜排板成交率 p_fill'
  return '成交率 p_fill'
}

const ATTR_METHOD_LABEL: Record<string, string> = {
  lightgbm_treeshap: 'LightGBM 原生收益头 TreeSHAP',
  perturbation: '单因子扰动归因',
  unknown: '未记录归因方法',
}

const esc = escapeHtml

const fmtPct = (v: number | null | undefined, digits = 2, signed = false): string => {
  if (v === null || v === undefined || !Number.isFinite(v)) return '—'
  const s = `${(v * 100).toFixed(digits)}%`
  return signed && v > 0 ? `+${s}` : s
}

const fmtNum = (v: number | null | undefined, digits = 3): string =>
  v === null || v === undefined || !Number.isFinite(v) ? '—' : v.toFixed(digits)

const EquityChart = memo(function EquityChart({
  series,
  standings,
  focusModelId = null,
  onPickDay,
}: {
  series: ArenaEquityPoint[]
  standings: ArenaModelStanding[]
  focusModelId?: string | null
  onPickDay(d: string): void
}) {
  const p = usePalette()
  const option = useMemo<EChartsOption>(() => {
    const days = Array.from(new Set(series.map((x) => x.prediction_date))).sort()
    const byModel = new Map<string, Map<string, ArenaEquityPoint>>()
    for (const pt of series) {
      let m = byModel.get(pt.model_id)
      if (!m) { m = new Map(); byModel.set(pt.model_id, m) }
      m.set(pt.prediction_date, pt)
    }
    const standingIds = new Set(standings.map((s) => s.model_id))
    const chartModels: { model_id: string; role: 'champion' | 'challenger' | 'retired' }[] = [
      ...standings.map((s) => ({ model_id: s.model_id, role: s.role })),
      ...Array.from(byModel.keys())
        .filter((id) => !standingIds.has(id))
        .sort()
        .map((model_id) => ({ model_id, role: 'retired' as const })),
    ]
    const primaryId = focusModelId
      ?? standings.find((s) => s.role === 'champion')?.model_id
      ?? chartModels[0]?.model_id
    const colors = [p.info, p.accent, p.ok, p.warn]
    const lineSeries = chartModels.map((st, idx) => {
      const m = byModel.get(st.model_id)
      const isPrimary = st.model_id === primaryId
      const roleTag = st.role === 'champion' ? '主' : st.role === 'retired' ? '已退役' : '挑'
      return {
        name: `${st.model_id} (${roleTag})`,
        type: 'line' as const,
        xAxisIndex: 0,
        yAxisIndex: 0,
        data: days.map((d) => {
          const pt = m?.get(d)
          return pt ? Number((pt.cum_return * 100).toFixed(2)) : null
        }),
        connectNulls: false,
        showSymbol: days.length <= 30,
        symbolSize: isPrimary ? 5 : 3,
        lineStyle: { color: colors[idx % colors.length], width: isPrimary ? 2.2 : 1.4, type: isPrimary ? 'solid' as const : 'dashed' as const },
        itemStyle: { color: colors[idx % colors.length] },
      }
    })
    const primaryMap = primaryId ? byModel.get(primaryId) : undefined
    const ddData = days.map((d) => {
      const pt = primaryMap?.get(d)
      return pt ? Number((pt.drawdown * 100).toFixed(2)) : null
    })
    return {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, left: 0, textStyle: { color: p.muted, fontSize: 11 } },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [
        { left: 48, right: 16, top: 30, height: '54%' },
        { left: 48, right: 16, top: '74%', height: '17%' },
      ],
      xAxis: [
        { type: 'category', data: days, gridIndex: 0, axisLabel: { show: false } },
        { type: 'category', data: days, gridIndex: 1, axisLabel: { color: p.muted, fontSize: 10 } },
      ],
      yAxis: [
        { type: 'value', gridIndex: 0, splitLine: { lineStyle: { color: p.grid } }, axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v}%` } },
        { type: 'value', gridIndex: 1, max: 0, splitNumber: 2, splitLine: { lineStyle: { color: p.grid } }, axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v}%` } },
      ],
      series: [
        ...lineSeries,
        {
          name: focusModelId ? '当前模型水下回撤' : '主模型水下回撤',
          type: 'line',
          xAxisIndex: 1,
          yAxisIndex: 1,
          data: ddData,
          showSymbol: false,
          lineStyle: { color: p.up, width: 1.2 },
          areaStyle: { color: `${p.up}33` },
        },
      ],
    }
  }, [series, standings, focusModelId, p])

  if (series.length === 0) {
    return <MissingBlock why="尚无已结算的前瞻交易日（首发 1–2 日结算后自动绘出净值与回撤曲线）" height={240} />
  }
  return (
    <EChart
      option={option}
      height={240}
      onClick={(raw) => {
        const d = (raw as { name?: string }).name
        if (d && /^\d{4}-\d{2}-\d{2}$/.test(d)) onPickDay(d)
      }}
    />
  )
})

const QuadrantChart = memo(function QuadrantChart({
  pool,
  selectedSymbol,
  onSelectSymbol,
}: {
  pool: ArenaPoolBriefing
  selectedSymbol: string | null
  onSelectSymbol(sym: string): void
}) {
  const p = usePalette()
  const option = useMemo<EChartsOption>(() => {
    const sel: { value: [number, number]; name: string; symbol: string; q10: number; expRet: number; itemStyle: Record<string, unknown> }[] = []
    const rej: { value: [number, number]; name: string; symbol: string; reason: string }[] = []
    for (const pt of pool.candidate_points) {
      const label = pt.name ? `${pt.name} (${pt.symbol})` : pt.symbol
      const x = Number((pt.p_fill * 100).toFixed(2))
      const y = Number((pt.utility * 100).toFixed(3))
      if (pt.selected) {
        sel.push({
          value: [x, y],
          name: pt.name || pt.symbol,
          symbol: pt.symbol,
          q10: pt.q10_return,
          expRet: pt.expected_net_return,
          itemStyle: {
            color: pt.symbol === selectedSymbol ? p.accent : p.up,
            borderColor: '#ffffff',
            borderWidth: pt.symbol === selectedSymbol ? 2 : 1,
          },
        })
      } else {
        rej.push({ value: [x, y], name: label, symbol: pt.symbol, reason: pt.filter_reason || '未入选' })
      }
    }
    const minFillPct = Number((pool.gate_thresholds.min_fill_prob * 100).toFixed(1))
    const minUtilPct = Number((pool.gate_thresholds.min_utility * 100).toFixed(2))
    const xLabel = `${fillRateLabel(pool.entry_mode)} (%)`
    return {
      tooltip: {
        trigger: 'item',
        formatter: (raw: unknown) => {
          const item = raw as { seriesName?: string; data?: { name?: string; symbol?: string; value?: [number, number]; reason?: string; expRet?: number; q10?: number } }
          const d = item.data
          if (!d || !d.value) return ''
          if (item.seriesName === '仿真入选') {
            return `${esc(d.name ?? '')} (${esc(d.symbol ?? '')})<br/>p_fill: ${esc(d.value[0])}% · 综合效用: ${esc(d.value[1])}%<br/>预期净收益: ${fmtPct(d.expRet, 2, true)} · Q10: ${fmtPct(d.q10, 2, true)}`
          }
          return `${esc(d.name ?? '')}<br/>p_fill: ${esc(d.value[0])}% · 综合效用: ${esc(d.value[1])}%<br/>拦截原因: ${esc(d.reason ?? '')}`
        },
      },
      grid: { left: 48, right: 18, top: 20, bottom: 34 },
      xAxis: {
        type: 'value',
        min: 0,
        max: 100,
        name: xLabel,
        nameLocation: 'middle',
        nameGap: 20,
        splitLine: { lineStyle: { color: p.grid } },
        axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v}%` },
      },
      yAxis: {
        type: 'value',
        name: '综合效用 (%)',
        splitLine: { lineStyle: { color: p.grid } },
        axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v}%` },
      },
      series: [
        {
          name: '门控过滤',
          type: 'scatter',
          data: rej,
          symbolSize: 7,
          itemStyle: { color: p.muted, opacity: 0.45 },
          markLine: {
            silent: true,
            symbol: 'none',
            lineStyle: { color: p.accent, type: 'dashed', width: 1 },
            data: [
              { xAxis: minFillPct, label: { formatter: `p_fill≥${minFillPct}%` } },
              { yAxis: minUtilPct, label: { formatter: `效用≥${minUtilPct}%` } },
            ],
          },
        },
        {
          name: '仿真入选',
          type: 'scatter',
          data: sel,
          symbolSize: 14,
          label: { show: true, position: 'top', formatter: '{b}', color: p.head, fontSize: 11 },
        },
      ],
    }
  }, [pool, selectedSymbol, p])

  if (pool.candidate_points.length === 0) {
    return <MissingBlock why="当前快照暂无候选点分布" height={240} />
  }
  return (
    <EChart
      option={option}
      height={240}
      onClick={(raw) => {
        const d = (raw as { seriesName?: string; data?: { symbol?: string } })
        if (d.seriesName === '仿真入选' && d.data?.symbol) onSelectSymbol(d.data.symbol)
      }}
    />
  )
})

const ShapChart = memo(function ShapChart({ pick }: { pick: ArenaPickCard }) {
  const p = usePalette()
  const items = useMemo(
    () => [
      ...pick.positive_drivers.slice(0, 3),
      ...pick.negative_drivers.slice(0, 2),
    ].reverse(),
    [pick],
  )
  const option = useMemo<EChartsOption>(() => ({
    tooltip: {
      trigger: 'axis',
      axisPointer: { type: 'shadow' },
      formatter: (raw: unknown) => {
        const arr = raw as { dataIndex?: number }[]
        const it = arr?.[0]?.dataIndex !== undefined ? items[arr[0].dataIndex] : undefined
        if (!it) return ''
        return `${esc(it.feature)}<br/>边际贡献: ${fmtPct(it.contribution, 3, true)}`
      },
    },
    grid: { left: 120, right: 44, top: 8, bottom: 20 },
    xAxis: {
      type: 'value',
      splitLine: { lineStyle: { color: p.grid } },
      axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v}%` },
    },
    yAxis: {
      type: 'category',
      data: items.map((x) => x.feature),
      axisLabel: { color: p.text, fontSize: 11 },
    },
    series: [{
      type: 'bar',
      barWidth: 13,
      data: items.map((x) => ({
        value: Number((x.contribution * 100).toFixed(3)),
        itemStyle: { color: x.contribution >= 0 ? p.up : p.down },
      })),
    }],
  }), [items, p])

  if (items.length === 0) {
    return <MissingBlock why="该标的未持久化特征归因数据" height={160} />
  }
  return <EChart option={option} height={170} />
})

const MonitorChart = memo(function MonitorChart({ points }: { points: ArenaMonitorPoint[] }) {
  const p = usePalette()
  const option = useMemo<EChartsOption>(() => {
    const sorted = points.toSorted((a, b) => a.prediction_date.localeCompare(b.prediction_date))
    return {
      tooltip: { trigger: 'axis' },
      legend: { top: 0, left: 0, textStyle: { color: p.muted, fontSize: 11 }, data: ['仿真仓位缩放系数', 'p_close 分布 PSI'] },
      grid: { left: 42, right: 42, top: 28, bottom: 24 },
      xAxis: { type: 'category', data: sorted.map((x) => x.prediction_date), axisLabel: { color: p.muted, fontSize: 10 } },
      yAxis: [
        { type: 'value', min: 0, max: 1, splitLine: { lineStyle: { color: p.grid } }, axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v.toFixed(1)}×` } },
        { type: 'value', min: 0, splitLine: { show: false }, axisLabel: { color: p.muted, fontSize: 10 } },
      ],
      series: [
        {
          name: '仿真仓位缩放系数',
          type: 'bar',
          yAxisIndex: 0,
          barMaxWidth: 12,
          data: sorted.map((x) => ({
            value: Number(x.suggested_position_scale.toFixed(2)),
            itemStyle: {
              color: x.sentiment_regime === 'strong' ? `${p.up}88`
                : x.sentiment_regime === 'weak' ? `${p.accent}88` : `${p.info}80`,
            },
          })),
        },
        {
          name: 'p_close 分布 PSI',
          type: 'line',
          yAxisIndex: 1,
          data: sorted.map((x) => (x.drift_psi !== null ? Number(x.drift_psi.toFixed(4)) : null)),
          connectNulls: false,
          lineStyle: { color: p.warn, width: 2 },
          itemStyle: { color: p.warn },
          markLine: {
            silent: true,
            symbol: 'none',
            lineStyle: { color: p.up, type: 'dashed', width: 1 },
            data: [{ yAxis: 0.2, label: { formatter: 'PSI 警戒 0.20' } }],
          },
        },
      ],
    }
  }, [points, p])

  if (points.length === 0) return <MissingBlock why="尚无历史监控序列" height={210} />
  return <EChart option={option} height={210} />
})

const AuditBarChart = memo(function AuditBarChart({ ledger }: { ledger: ArenaErrorLedger }) {
  const p = usePalette()
  const aud = ledger.no_trade_audit
  const option = useMemo<EChartsOption>(() => {
    const tVal = aud?.trade_day_mean_return !== null && aud?.trade_day_mean_return !== undefined
      ? Number((aud.trade_day_mean_return * 100).toFixed(2)) : null
    const ntVal = aud?.hypothetical_top3_mean_return !== null && aud?.hypothetical_top3_mean_return !== undefined
      ? Number((aud.hypothetical_top3_mean_return * 100).toFixed(2)) : null
    return {
      tooltip: { trigger: 'axis' },
      grid: { left: 42, right: 14, top: 14, bottom: 24 },
      xAxis: { type: 'category', data: ['仿真入选日(TRADE)均收益', '仿真未入选日(NO_TRADE)假设Top-3'], axisLabel: { color: p.muted, fontSize: 10.5 } },
      yAxis: { type: 'value', splitLine: { lineStyle: { color: p.grid } }, axisLabel: { color: p.muted, fontSize: 10, formatter: (v: number) => `${v}%` } },
      series: [{
        type: 'bar',
        barWidth: 32,
        data: [
          { value: tVal, itemStyle: { color: (tVal ?? 0) >= 0 ? p.up : p.down } },
          { value: ntVal, itemStyle: { color: (ntVal ?? 0) >= 0 ? p.up : p.down } },
        ],
      }],
    }
  }, [aud, p])

  if (!aud || (aud.trade_day_mean_return === null && aud.hypothetical_top3_mean_return === null)) {
    return <MissingBlock why="窗口内尚无足够 TRADE / NO_TRADE 已结算对比样本" height={135} />
  }
  return <EChart option={option} height={135} />
})

export function ArenaView({
  day,
  modelId = null,
  onPickDay,
  onPickModel,
}: {
  day: string | null
  modelId?: string | null
  onPickDay(d: string | null): void
  onPickModel?(m: string | null): void
}) {
  const p = usePalette()
  const fetcher = useCallback((signal: AbortSignal) => fetchArenaBriefing(day, modelId, signal), [day, modelId])
  const reading = useContext(Reading)
  const poll = usePolling(fetcher, { intervalMs: 60_000, suspended: reading })
  const [pin, setPin] = useState<{ data: ArenaBoard; at: Date | null; slot: string; model: string } | null>(null)
  useEffect(() => {
    if (poll.data?.state !== 'ready') setPin(null)
  }, [poll.data])
  const pinnedCards = pin?.data.champion_pools.find(pool => pool.slot_key === pin.slot && pool.model_id === pin.model)?.selected_cards
  const changed = pin && poll.data?.state === 'ready' && (pin.data.prediction_date !== poll.data.prediction_date ||
    pin.data.replayed_at !== poll.data.replayed_at ||
    !poll.data.champion_pools.some(pool => pool.slot_key === pin.slot && pool.model_id === pin.model &&
      JSON.stringify(pool.selected_cards) === JSON.stringify(pinnedCards)))
  const v = changed && pin ? pin.data : poll.data

  const [selectedSlot, setSelectedSlot] = useState<string | null>(null)
  const [selectedSym, setSelectedSym] = useState<string | null>(null)
  const [checked, setChecked] = useState<Record<string, boolean>>({})
  const [ledgerOpen, setLedgerOpen] = useState(false)
  const [ledger, setLedger] = useState<ArenaErrorLedger | null>(null)
  const [ledgerLoading, setLedgerLoading] = useState(false)

  const activePool = useMemo<ArenaPoolBriefing | null>(() => {
    if (!v || v.champion_pools.length === 0) return null
    if (v.selected_model_id) {
      return v.champion_pools.find((x) => x.model_id === v.selected_model_id) ?? v.champion_pools[0]
    }
    return v.champion_pools.find((x) => x.slot_key === selectedSlot) ?? v.champion_pools[0]
  }, [v, selectedSlot])

  useEffect(() => {
    if (activePool && selectedSlot !== activePool.slot_key) {
      setSelectedSlot(activePool.slot_key)
    }
  }, [activePool, selectedSlot])

  const activePick = useMemo<ArenaPickCard | null>(() => {
    if (!activePool || activePool.selected_cards.length === 0) return null
    return activePool.selected_cards.find((c) => c.symbol === selectedSym) ?? activePool.selected_cards[0]
  }, [activePool, selectedSym])

  const activeModelId = v?.selected_model_id ?? modelId ?? null

  useEffect(() => {
    if (reading) return
    setLedger(null)
    if (!ledgerOpen || !v || v.state !== 'ready') return
    const ctrl = new AbortController()
    setLedgerLoading(true)
    fetchArenaErrorLedger(v.prediction_date, 20, activePool?.slot_key ?? v.selected_model_slot_key ?? null, activeModelId, ctrl.signal)
      .then((res) => { if (!ctrl.signal.aborted) setLedger(res) })
      .catch(() => { if (!ctrl.signal.aborted) setLedger(null) })
      .finally(() => { if (!ctrl.signal.aborted) setLedgerLoading(false) })
    return () => ctrl.abort()
  }, [reading, ledgerOpen, v?.prediction_date, v?.state, activePool?.slot_key, v?.selected_model_slot_key, activeModelId])

  const fresh = (
    <Freshness
      at={changed && pin ? pin.at : poll.fetchedAt}
      paused={poll.paused}
      onTogglePause={() => poll.setPaused(!poll.paused)}
      onRefresh={poll.refresh}
      error={poll.error}
    />
  )

  const head = (
    <>
      {changed && <Alert type="warning" title={`榜单已变化，保留 ${v?.prediction_date} 原简报。切换股票或池将载入更新`}
        action={<Button onClick={() => setPin(null)}>查看更新</Button>} />}
      <PageHead>
        <Space size={8} wrap>
          {v && v.history.length > 0 && (
            <Select
              size="small"
              aria-label="历史简报日期"
              style={{ width: 220, maxWidth: '100%' }}
              value={v.prediction_date ?? undefined}
              onChange={(val) => onPickDay(val === v.history[0]?.prediction_date ? null : val)}
              options={v.history.map((h) => ({
                value: h.prediction_date,
                label: `${h.prediction_date} · ${h.action === 'TRADE' ? '仿真入选' : '仿真未入选'} (${h.action} · ${h.selected_count})`,
              }))}
            />
          )}
          {fresh}
        </Space>
      </PageHead>
      {(day || activeModelId) && (
        <div style={{ marginBottom: 8 }}>
          <Space size={8} wrap>
            {day && (
              <>
                <span style={{ color: p.warn }}>▲ 正在回看 {day} 的历史 PIT 隔夜简报</span>
                <Button size="small" onClick={() => onPickDay(null)}>回到最新</Button>
              </>
            )}
            {activeModelId && (
              <>
                <span style={{ color: p.info }}>
                  ● 当前查看模型：<b style={{ color: p.head }}>{activeModelId}</b>
                </span>
                {v?.selected_model_role === 'retired' && <Tag color="red" style={{ marginInlineEnd: 0 }}>已退役</Tag>}
                {v?.selected_model_role === 'challenger' && <Tag color="blue" style={{ marginInlineEnd: 0 }}>Challenger 视角</Tag>}
                {v?.selected_model_role === 'champion' && <Tag color="green" style={{ marginInlineEnd: 0 }}>Champion</Tag>}
                {onPickModel && <Button size="small" onClick={() => onPickModel(null)}>切回现役主模型</Button>}
              </>
            )}
          </Space>
        </div>
      )}
    </>
  )

  if (!v) {
    return (
      <>
        {head}
        {poll.error
          ? <Hero s="bad" title="隔夜简报 & 赛马场接口无法访问" subtitle={poll.error} />
          : <Hero s="running" title="加载中" />}
      </>
    )
  }

  const st = STATE[v.state]
  if (v.state !== 'ready') {
    return (
      <>
        {head}
        <Hero s={st.s} statusText={st.text} title={v.message} subtitle="仅读取隔离 AI 预测涨停赛马场 SQLite，不影响实盘与模拟账户。" />
      </>
    )
  }

  const currentSlotKey = activePool?.slot_key ?? v.selected_model_slot_key ?? null
  const currentViewingModelId = activePool?.model_id ?? v.selected_model_id ?? null
  const slotStandings = currentSlotKey ? v.standings.filter((s) => s.slot_key === currentSlotKey) : v.standings
  const briefingSlotKeys = new Set(v.champion_pools.map((c) => c.slot_key))
  const allStandings = v.standings.toSorted((a, b) => {
    const aActive = currentSlotKey && a.slot_key === currentSlotKey ? 0 : 1
    const bActive = currentSlotKey && b.slot_key === currentSlotKey ? 0 : 1
    if (aActive !== bActive) return aActive - bActive
    if (a.slot_key !== b.slot_key) return a.slot_key.localeCompare(b.slot_key)
    const aRole = a.role === 'champion' ? 0 : 1
    const bRole = b.role === 'champion' ? 0 : 1
    if (aRole !== bRole) return aRole - bRole
    return a.model_id.localeCompare(b.model_id)
  })
  const slotEquity = v.equity_series.filter((e) => (
    (currentSlotKey && e.slot_key === currentSlotKey)
    || (currentViewingModelId && e.model_id === currentViewingModelId)
  ))
  const slotMonitor = v.selected_model_id
    ? v.monitor_series.filter((m) => (m.model_id ? m.model_id === v.selected_model_id : (currentSlotKey ? m.slot_key === currentSlotKey : true)))
    : (currentSlotKey ? v.monitor_series.filter((m) => m.slot_key === currentSlotKey) : v.monitor_series)
  const champEquity = currentViewingModelId ? slotEquity.filter((e) => e.model_id === currentViewingModelId) : []

  const posSpark = slotMonitor.length >= 2 ? slotMonitor.slice(-20).map((m) => m.suggested_position_scale) : undefined
  const ddSpark = champEquity.length >= 2 ? champEquity.slice(-20).map((e) => e.drawdown) : undefined
  const psiVals = slotMonitor.slice(-20).map((m) => m.drift_psi)
  const psiSpark = psiVals.filter((x) => x !== null).length >= 2 ? psiVals : undefined

  const isTrade = activePool?.action === 'TRADE'
  const fillColTitle = fillRateLabel(activePool?.entry_mode ?? '')

  const studyDay = v.prediction_date && activePool && !changed &&
    (reading || arenaSource(v.prediction_date, modelId)) && isTrade && v.selected_model_id === modelId &&
    (!modelId || activePool.model_id === modelId) && !v.selected_model_missing_reason &&
    (!v.selected_model_slot_key || activePool.slot_key === v.selected_model_slot_key)
    ? v.prediction_date : null
  const pickCols: ColumnsType<ArenaPickCard> = [
    { title: '排名', dataIndex: 'rank', width: 56, render: (r: number) => `#${r}` },
    {
      title: '标的（PIT 名称 / 行业）',
      key: 'sym',
      render: (_, r) => (
        <div>
          <span style={{ fontWeight: 600, color: p.head }}>{r.name || r.symbol}</span>
          {r.name_is_fallback && <Tag style={{ marginLeft: 4 }}>现名回退</Tag>}
          {r.sw_l1_name && <Tag color="default" style={{ marginLeft: 4 }}>{r.sw_l1_name}</Tag>}
          <div style={{ fontSize: 11, color: p.muted }}>{r.symbol}</div>
          {studyDay && activePool && fullCode.test(r.symbol) &&
            <ResearchLink day={studyDay} symbol={r.symbol} label="AI 涨停" arena={{ busy: poll.loading || !!poll.error, model: modelId, select() {
              setSelectedSym(r.symbol)
              setPin({ data: v, at: poll.fetchedAt, slot: activePool.slot_key, model: activePool.model_id })
            } }} />}
        </div>
      ),
    },
    { title: '分层', dataIndex: 'pool_tier', width: 88, render: (t: string) => <Tag color="blue">{t || '—'}</Tag> },
    { title: fillColTitle, dataIndex: 'p_fill', align: 'right', render: (x: number) => fmtPct(x, 1) },
    { title: '预期净收益', dataIndex: 'expected_net_return', align: 'right', render: (x: number) => <span style={{ color: x >= 0 ? p.up : p.down, fontWeight: 600 }}>{fmtPct(x, 2, true)}</span> },
    { title: 'Q10 左尾', dataIndex: 'q10_return', align: 'right', render: (x: number) => <span style={{ color: p.down }}>{fmtPct(x, 2, true)}</span> },
    { title: '收盘封板率', dataIndex: 'p_close', align: 'right', render: (x: number) => fmtPct(x, 1) },
    { title: '综合效用', dataIndex: 'utility', align: 'right', render: (x: number) => <span style={{ fontWeight: 600, color: p.head }}>{fmtPct(x, 2, true)}</span> },
    {
      title: '专家共识',
      dataIndex: 'uncertainty_level',
      width: 82,
      render: (u: ArenaPickCard['uncertainty_level']) => (
        <Tag color={u === 'low' ? 'green' : u === 'medium' ? 'orange' : 'red'}>
          {u === 'low' ? '低分歧' : u === 'medium' ? '中分歧' : '高分歧'}
        </Tag>
      ),
    },
  ]

  const standingCols: ColumnsType<ArenaModelStanding> = [
    {
      title: '参赛模型',
      key: 'id',
      render: (_, r) => {
        const showNoBriefingTag = !v.historical && !v.selected_model_id && !briefingSlotKeys.has(r.slot_key)
        const isViewing = r.model_id === currentViewingModelId
        return (
          <div>
            <div style={{ fontWeight: 600, color: p.head }}>
              {r.model_id}
              {isViewing && <Tag color="blue" style={{ marginLeft: 6 }}>查看中</Tag>}
              {showNoBriefingTag && <Tag color="cyan" style={{ marginLeft: 6 }}>当前日暂无简报</Tag>}
            </div>
            <div style={{ fontSize: 11, color: p.muted }}>
              {POOL_LABEL[r.pool] ?? r.pool} · {entryLabel(r.entry_mode)} · {exitLabel(r.exit_policy)}
            </div>
          </div>
        )
      },
    },
    {
      title: '角色',
      dataIndex: 'role',
      width: 96,
      render: (role: string) => (
        <Tag color={role === 'champion' ? 'green' : role === 'retired' ? 'red' : 'default'}>
          {role === 'champion' ? 'Champion' : role === 'retired' ? '已退役' : 'Challenger'}
        </Tag>
      ),
    },
    {
      title: '已结算日数 / 区间',
      key: 'sess',
      render: (_, r) => (
        <div>
          <div>{r.settled_sessions} / {r.min_sessions_required}</div>
          <div style={{ fontSize: 11, color: p.muted }}>
            {r.settled_start && r.settled_end ? `${r.settled_start} ~ ${r.settled_end}` : '暂无已结算日'}
            {r.comparable_sessions_vs_champion !== null && r.comparable_sessions_vs_champion !== undefined
              ? ` · 与主模型共评 ${r.comparable_sessions_vs_champion} 日`
              : ''}
          </div>
        </div>
      ),
    },
    { title: '限槽成交', key: 'fills', render: (_, r) => `${r.settled_fills} / ${r.min_fills_required}` },
    { title: '累计收益', dataIndex: 'cum_return', align: 'right', render: (x: number | null) => <span style={{ color: (x ?? 0) >= 0 ? p.up : p.down, fontWeight: 600 }}>{fmtPct(x, 2, true)}</span> },
    { title: '最大回撤', dataIndex: 'max_drawdown', align: 'right', render: (x: number | null) => <span style={{ color: p.down }}>{x !== null ? fmtPct(-Math.abs(x), 2) : '—'}</span> },
    { title: '夏普', dataIndex: 'sharpe', align: 'right', render: (x: number | null) => fmtNum(x, 2) },
    { title: 'Brier(成/封)', key: 'brier', align: 'right', render: (_, r) => `${fmtNum(r.brier_fill, 3)} / ${fmtNum(r.brier_close, 3)}` },
    { title: '最新 PSI', dataIndex: 'latest_drift_psi', align: 'right', render: (x: number | null) => fmtNum(x, 3) },
    {
      title: '评估状态',
      key: 'st',
      render: (_, r) => {
        const insufficient = r.settled_sessions < r.min_sessions_required
        if (r.role === 'champion') {
          return (
            <Space size={4} wrap>
              <Tag color="blue">现役 Champion</Tag>
              {insufficient && <Tag color="orange">样本不足({r.settled_sessions}/{r.min_sessions_required})</Tag>}
            </Space>
          )
        }
        return (
          <Tag color={insufficient ? 'orange' : 'default'}>
            {r.proposal_status ? `提案: ${r.proposal_status}` : insufficient ? `样本不足(${r.settled_sessions}/${r.min_sessions_required}，暂不可评价)` : `观察中(${r.settled_sessions}/${r.min_sessions_required})`}
          </Tag>
        )
      },
    },
  ]

  const errorCols: ColumnsType<ArenaErrorItem> = [
    { title: '日期', dataIndex: 'prediction_date', width: 92 },
    { title: '标的', key: 's', render: (_, r) => `${r.name || r.symbol} (${r.symbol})` },
    { title: '效用', dataIndex: 'utility', align: 'right', render: (x: number) => fmtPct(x, 2, true) },
    { title: '原因', dataIndex: 'filter_reason', render: (x: string) => x || '—' },
    { title: '实际净收益', dataIndex: 'outcome_net_return', align: 'right', render: (x: number) => <span style={{ color: x >= 0 ? p.up : p.down, fontWeight: 600 }}>{fmtPct(x, 2, true)}</span> },
  ]

  const standingsPanel = (
    <Panel
      title="影子赛马场排行榜（Champion vs Challengers）"
      flush
      extra={onPickModel ? (
        <Space size={6}>
          <span style={{ fontSize: 11, color: p.muted }}>点击模型行切换详情</span>
          {activeModelId && <Button size="small" onClick={() => onPickModel(null)}>切回现役主模型</Button>}
        </Space>
      ) : undefined}
      info="按（专家池 · 入场 · 退出）槽位分组展示全部活跃参赛模型（截至当前最新累计）；晋级硬门槛（已结算 ≥ 60 日且限槽成交 ≥ 30 笔且累计净收益显著优于主模型）仅在同槽位内生效，样本不足时暂不可评价模型表现（纯只读）。"
    >
      <Table
        className={onPickModel ? 'qs-click' : undefined}
        size="small"
        rowKey="model_id"
        pagination={false}
        scroll={{ x: 'max-content' }}
        columns={standingCols}
        dataSource={allStandings}
        rowClassName={(r) => (r.model_id === currentViewingModelId ? 'qs-row-sel' : '')}
        onRow={onPickModel ? (r) => clickableRowProps(() => onPickModel(r.model_id)) : undefined}
      />
    </Panel>
  )

  if (!activePool) {
    return (
      <>
        {head}
        <Hero
          s="idle"
          statusText="暂无快照"
          title={v.selected_model_missing_reason ?? v.message}
          subtitle="该模型当前预测日尚无评分快照，可从下方排行榜切换其他已登记模型或一键切回现役主模型。"
        />
        <div className="qs-grid-32" style={{ marginBottom: 10 }}>
          {standingsPanel}
          <Panel title="仿真仓位缩放系数 & p_close 分布 PSI 监控" info="研究仿真缩放系数（非真实账户绝对仓位），独立于已结算净值序列，当日及未结算快照也会实时展示；警戒虚线 0.20。">
            <MonitorChart points={slotMonitor} />
          </Panel>
        </div>
      </>
    )
  }

  const checkedCount = activePool.checklist.filter((_, idx) => checked[`${activePool.slot_key}_${idx}`]).length
  const champStanding = slotStandings.find((s) => s.model_id === activePool.model_id)
    ?? slotStandings.find((s) => s.role === 'champion')
    ?? null
  const activeCount = activePool.active_model_count ?? slotStandings.length
  const compSessions = activePool.comparable_sessions ?? 0
  const comparableText = activeCount === 0
    ? '当前槽位无活跃模型（已退役或尚无在役模型）'
    : activeCount === 1
      ? (champStanding?.settled_start && champStanding?.settled_end
        ? `单模型槽位（无 Challenger 对比）· 自身 ${champStanding.settled_start} ~ ${champStanding.settled_end}（含 ${champStanding.settled_sessions} 日）`
        : '单模型槽位（无 Challenger 对比）· 暂无已结算日')
      : (compSessions > 0 && activePool.comparable_window_start && activePool.comparable_window_end
        ? `同槽位全员共同可比 ${compSessions} 日（${activePool.comparable_window_start} ~ ${activePool.comparable_window_end}）`
        : `同槽位全员共同可比 0 日（含未结算新模型或区间无重叠，共 ${activeCount} 个活跃模型）`)
  const sampleInsufficient = champStanding !== null && champStanding.settled_sessions < champStanding.min_sessions_required
  const poolRolePrefix = activePool.model_role === 'retired'
    ? '已退役模型 · '
    : activePool.model_role === 'challenger'
      ? 'Challenger 视角 · '
      : ''

  return (
    <>
      {head}
      <Hero
        s={isTrade ? 'ok' : 'warn'}
        statusText={v.replayed_at
          ? `事后重评 · ${activePool.action} · ${actionLabel(activePool.action)}`
          : `${activePool.action} · ${actionLabel(activePool.action)}`}
        title={`预测 ${v.prediction_date} → 目标 ${activePool.target_session}`}
        subtitle={`${poolRolePrefix}${v.replayed_at ? `事后重评快照（${dateTime(v.replayed_at)}） · ` : '原始盘后快照 · '}模型版本 ${activePool.model_id} · ${POOL_LABEL[activePool.pool] ?? activePool.pool} · ${ENTRY_LABEL[activePool.entry_mode] ?? activePool.entry_mode} · 候选池 ${activePool.eligible_count} 只`}
        kpis={[
          { k: '市场情绪周期', v: REGIME_LABEL[activePool.sentiment_regime] ?? activePool.sentiment_regime, sub: `regime: ${activePool.sentiment_regime}` },
          { k: '仿真仓位缩放系数', v: fmtScale(activePool.suggested_position_scale), sub: `仿真基准 ${fmtPct(activePool.suggested_position_scale, 0)} · 非账户绝对仓位`, spark: posSpark, sparkColor: p.info },
          { k: '近 20 日 PIT 回撤', v: activePool.recent_20d_drawdown !== null ? fmtPct(-Math.abs(activePool.recent_20d_drawdown), 2) : '冷启动', color: p.down, sub: '限槽仿真口径', spark: ddSpark, sparkColor: p.up },
          { k: 'p_close 分布 PSI', v: fmtNum(activePool.drift_psi, 3), color: (activePool.drift_psi ?? 0) < 0.2 ? p.ok : p.warn, sub: '警戒线 0.20', spark: psiSpark, sparkColor: p.ok },
        ]}
      />

      {/* 研究元数据与样本评估边界条（区分当前快照元信息与截至当前最新累计评估进度） */}
      <div
        data-region="ailu-meta-strip"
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
          <span style={{ color: p.muted }}>模型版本：</span>
          <b style={{ color: p.head }}>{activePool.model_id}</b>
          {activePool.model_role === 'retired' && <Tag color="red" style={{ marginLeft: 6, marginInlineEnd: 0 }}>已退役</Tag>}
          {activePool.model_role === 'challenger' && <Tag color="blue" style={{ marginLeft: 6, marginInlineEnd: 0 }}>Challenger 视角</Tag>}
        </span>
        <span>
          <span style={{ color: p.muted }}>重评标记：</span>
          {v.replayed_at
            ? <Tag color="purple" style={{ marginInlineEnd: 0 }}>事后重评快照 · {dateTime(v.replayed_at)}</Tag>
            : <Tag style={{ marginInlineEnd: 0 }}>原始盘后快照（当前无事后重评记录）</Tag>}
        </span>
        <span>
          <span style={{ color: p.muted }}>前瞻已结算日数（截至当前累计）：</span>
          <b style={{ color: p.head }}>
            {champStanding ? `${champStanding.settled_sessions} / ${champStanding.min_sessions_required} 日` : '暂无统计'}
          </b>
          {champStanding && <span style={{ color: p.muted }}>（限槽成交 {champStanding.settled_fills}/{champStanding.min_fills_required}）</span>}
          {sampleInsufficient && <Tag color="orange" style={{ marginLeft: 6, marginInlineEnd: 0 }}>样本不足，尚无法评价模型表现</Tag>}
        </span>
        <span><span style={{ color: p.muted }}>可比区间（截至当前累计）：</span><span style={{ color: p.text }}>{comparableText}</span></span>
        {v.historical && (
          <span style={{ color: p.muted, fontSize: 11 }}>
            注：累计已结算日数与可比区间为截至当前最新累计，非 {v.prediction_date} 历史当日 PIT。
          </span>
        )}
      </div>

      {/* 多槽位切换条 */}
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 10, marginBottom: 10 }}>
        {v.champion_pools.map((pool) => {
          const active = pool.slot_key === activePool.slot_key
          return (
            <div
              key={pool.slot_key}
              role="button"
              tabIndex={0}
              aria-pressed={active}
              onClick={() => { setPin(null); setSelectedSlot(pool.slot_key); setSelectedSym(null) }}
              onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setPin(null); setSelectedSlot(pool.slot_key); setSelectedSym(null) } }}
              style={{
                background: active ? `${p.accent}14` : p.panel,
                border: `1px solid ${active ? p.accent : p.border}`,
                borderLeft: active ? `3px solid ${p.accent}` : `1px solid ${p.border}`,
                borderRadius: 4,
                padding: '10px 14px',
                cursor: 'pointer',
                display: 'flex',
                flexWrap: 'wrap',
                gap: 8,
                justifyContent: 'space-between',
                alignItems: 'center',
                minWidth: 0,
              }}
            >
              <div style={{ minWidth: 0 }}>
                <Space size={8} wrap>
                  <span style={{ fontWeight: 600, color: p.head }}>{POOL_LABEL[pool.pool] ?? pool.pool} · {ENTRY_LABEL[pool.entry_mode] ?? pool.entry_mode}</span>
                  {pool.model_role === 'retired' && <Tag color="red">已退役</Tag>}
                  {pool.model_role === 'challenger' && <Tag color="blue">Challenger</Tag>}
                  <Tag color={pool.action === 'TRADE' ? 'green' : 'orange'}>{actionLabel(pool.action)} · {pool.action} ({pool.selected_cards.length}/{pool.eligible_count})</Tag>
                </Space>
                <div style={{ fontSize: 11, color: p.muted, marginTop: 2, overflowWrap: 'anywhere' }}>{pool.slot_key} · {EXIT_LABEL[pool.exit_policy] ?? pool.exit_policy}</div>
              </div>
              <div style={{ textAlign: 'right' }}>
                <div style={{ fontSize: 11, color: p.muted }}>仿真仓位缩放系数</div>
                <div style={{ fontWeight: 600, color: p.head }}>{fmtScale(pool.suggested_position_scale)}</div>
                <div style={{ fontSize: 10, color: p.muted }}>非账户仓位</div>
              </div>
            </div>
          )
        })}
      </div>

      {/* 跨槽位申万一级行业集中度提示 */}
      {v.sector_overlaps.length > 0 && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 10 }}
          title={`跨池行业集中度提示：${v.sector_overlaps.map((o) => `${o.sw_l1_name}（${o.symbols.join('、')}）`).join('；')} 在多个专家池同时入选（仅影子仿真研究提示，不构成实盘调仓指令）。`}
        />
      )}

      {/* Row 1: 净值与水下回撤 + 风险收益门控象限 */}
      <div className="qs-grid-32" style={{ marginBottom: 10 }}>
        <Panel title="Champion vs Challengers 累计净值与水下回撤" info="与晋级门禁共享同一套限槽并发仿真口径（截至当前最新累计）；点击曲线日期可切换对应历史 PIT 简报。">
          <EquityChart series={slotEquity} standings={slotStandings} focusModelId={v.selected_model_id ?? activePool.model_id} onPickDay={onPickDay} />
        </Panel>
        <Panel
          title="今日候选池 · 风险收益门控象限"
          extra={<span style={{ fontSize: 11, color: p.muted }}>全池 {activePool.eligible_count} 只 · 展示前沿 {activePool.frontier_count} 只</span>}
          info="横轴为成交概率 p_fill，纵轴为综合效用；虚线取自该模型真实 gate_policy 门槛，点击高亮气泡联动下方详情。"
        >
          <QuadrantChart pool={activePool} selectedSymbol={activePick?.symbol ?? null} onSelectSymbol={sym => { setPin(null); setSelectedSym(sym) }} />
        </Panel>
      </div>

      {/* Row 2: 影子仿真入选标的 + 归因解释与盘后复核 */}
      <div className="qs-grid-32" style={{ marginBottom: 10 }}>
        <Panel
          title={`${POOL_LABEL[activePool.pool] ?? activePool.pool} · 影子仿真入选标的`}
          flush
          extra={<span style={{ fontSize: 11, color: p.muted }}>仿真退出假设：{EXIT_LABEL[activePool.exit_policy] ?? activePool.exit_policy}</span>}
        >
          {activePool.selected_cards.length === 0 ? (
            <div style={{ padding: '28px 16px', textAlign: 'center', color: p.muted }}>
              影子仿真未入选（NO_TRADE）：当前无满足成交率、效用、左尾风险与情绪门控的候选标的（仅研究仿真，非实盘空仓指令）。
            </div>
          ) : (
            <Table
              className="qs-click"
              size="small"
              rowKey="symbol"
              pagination={false}
              scroll={{ x: 'max-content' }}
              columns={pickCols}
              dataSource={activePool.selected_cards}
              rowClassName={(r) => (r.symbol === activePick?.symbol ? 'qs-row-sel' : '')}
              onRow={(r) => clickableRowProps(() => { setPin(null); setSelectedSym(r.symbol) })}
            />
          )}
        </Panel>

        <Panel
          title="特征归因解释与盘后人工排雷"
          extra={activePick && (
            <span style={{ fontSize: 11, color: p.muted }}>
              {ATTR_METHOD_LABEL[activePick.attribution_method] ?? activePick.attribution_method}
              {activePick.attribution_scope === 'primary_expert' ? ' · 主专家归因' : ''}
            </span>
          )}
        >
          {activePick ? (
            <>
              <div style={{ marginBottom: 6, fontWeight: 600, color: p.head }}>
                {activePick.name || activePick.symbol} <span style={{ color: p.muted, fontWeight: 400 }}>{activePick.symbol}</span>
              </div>
              <ShapChart pick={activePick} />
            </>
          ) : (
            <MissingBlock why="影子仿真未入选日无标的归因" height={140} />
          )}
          <div style={{ borderTop: `1px solid ${p.border}`, marginTop: 10, paddingTop: 8 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: p.muted, marginBottom: 6 }}>
              <span>盘后研究复核清单（仅本地勾选，不写后端）</span>
              <span>{checkedCount} / {activePool.checklist.length}</span>
            </div>
            <Space orientation="vertical" size={4} style={{ width: '100%' }}>
              {activePool.checklist.map((item, idx) => {
                const k = `${activePool.slot_key}_${idx}`
                return (
                  <Checkbox
                    key={k}
                    checked={!!checked[k]}
                    onChange={(e) => setChecked((prev) => ({ ...prev, [k]: e.target.checked }))}
                  >
                    <span style={{ fontSize: 12, textDecoration: checked[k] ? 'line-through' : undefined, color: checked[k] ? p.muted : p.text }}>{item}</span>
                  </Checkbox>
                )
              })}
            </Space>
          </div>
        </Panel>
      </div>

      {/* Row 3: 赛马场排行榜 + 仿真仓位缩放系数 & PSI 双轴监控 */}
      <div className="qs-grid-32" style={{ marginBottom: 10 }}>
        {standingsPanel}
        <Panel title="仿真仓位缩放系数 & p_close 分布 PSI 监控" info="研究仿真缩放系数（非真实账户绝对仓位），独立于已结算净值序列，当日及未结算快照也会实时展示；警戒虚线 0.20。">
          <MonitorChart points={slotMonitor} />
        </Panel>
      </div>

      {/* Row 4: 近 20 日误差复盘账本（按需展开） */}
      <Panel
        title="近 20 日误差复盘账本（高分大面 / 错失大涨 / 未入选日避坑审计）"
        extra={<Button size="small" onClick={() => setLedgerOpen((x) => !x)}>{ledgerOpen ? '收起' : '展开复盘'}</Button>}
      >
        {!ledgerOpen ? (
          <div style={{ fontSize: 12, color: p.muted }}>点击右侧「展开复盘」按需加载当前槽位近 20 日结算误差账本。</div>
        ) : ledgerLoading ? (
          <div style={{ fontSize: 12, color: p.muted }}>正在加载误差复盘账本...</div>
        ) : !ledger || ledger.state !== 'ready' ? (
          <MissingBlock why={ledger?.message ?? '窗口内尚无完整结算交易日'} height={120} />
        ) : (
          <>
            <div style={{ fontSize: 12, color: p.muted, marginBottom: 8 }}>
              复盘区间：{ledger.window_start ?? '—'} ~ {ledger.window_end ?? '—'} · 覆盖已结算 {ledger.sessions_covered} 日
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(300px, 1fr))', gap: 12 }}>
              <div>
                <div style={{ fontWeight: 600, color: p.head, marginBottom: 6 }}>高分大面 Top-5</div>
                <Table size="small" rowKey={(r) => `${r.prediction_date}-${r.symbol}`} pagination={false} scroll={{ x: 'max-content' }} columns={errorCols} dataSource={ledger.worst_selected_losses_top5} />
              </div>
              <div>
                <div style={{ fontWeight: 600, color: p.head, marginBottom: 6 }}>未入选大涨 Top-5</div>
                <Table size="small" rowKey={(r) => `${r.prediction_date}-${r.symbol}`} pagination={false} scroll={{ x: 'max-content' }} columns={errorCols} dataSource={ledger.missed_topk_winners_top5} />
              </div>
              <div>
                <div style={{ fontWeight: 600, color: p.head, marginBottom: 6 }}>仿真入选日(TRADE) vs 仿真未入选日(NO_TRADE)假设 Top-3</div>
                <AuditBarChart ledger={ledger} />
              </div>
            </div>
          </>
        )}
      </Panel>
    </>
  )
}
