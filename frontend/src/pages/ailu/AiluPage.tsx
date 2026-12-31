import { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Drawer, Empty, Segmented, Select, Spin, Tag } from 'antd'
import {
  fetchAiluLedger,
  fetchAiluOverview,
  fetchAiluTickTrace,
  type AiluBook,
  type AiluFunnelStep,
  type AiluLedger,
  type AiluOverview,
  type AiluSignalItem,
  type AiluTickPoint,
  type AiluTickTrace,
  type AiluTradeItem,
} from '../../api/ailu'
import { Hero, type Kpi } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { KplWorkbenchPage } from './KplWorkbenchPage'
import { ParallelPanel } from './ParallelPanel'
import { goTo, isKplQuery, setSearch, useSearch } from '../../shell/router'
import { usePalette } from '../../theme/context'
import type { Status } from '../../theme/status'

type MainView = 'radar' | 'perf' | 'ledger' | 'parallel'
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/

function validSession(day: unknown): boolean {
  if (typeof day !== 'string' || !DAY_RE.test(day)) return false
  const stamp = Date.parse(day)
  return Number.isFinite(stamp) && new Date(stamp).toISOString().slice(0, 10) === day
}

function fmtPct(v: number | null | undefined, digits = 2): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${v >= 0 ? '+' : ''}${(v * 100).toFixed(digits)}%`
}

function fmtSigned(v: number | null | undefined, suffix = '%'): string {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  return `${v >= 0 ? '+' : ''}${v.toFixed(2)}${suffix}`
}

function TickChart({ points, slope, isDrop }: { points: AiluTickPoint[]; slope: number | null | undefined; isDrop: boolean }) {
  const p = usePalette()
  if (!points.length) {
    return (
      <div style={{ height: 140, display: 'flex', alignItems: 'center', justifyContent: 'center', background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3, color: p.muted, fontSize: 12 }}>
        暂无 09:15–09:25 秒级竞价轨迹
      </div>
    )
  }
  const prices = points.map((pt) => pt.price)
  const minP = Math.min(...prices)
  const maxP = Math.max(...prices)
  const span = maxP - minP || 1
  const coords = points.map((pt, i) => {
    const x = 20 + (points.length === 1 ? 180 : (i / (points.length - 1)) * 375)
    const y = 118 - ((pt.price - minP) / span) * 86
    return { x, y, pt }
  })
  const splitIdx = coords.findIndex((c) => c.pt.t >= '09:20:00')
  const cut = splitIdx >= 0 ? splitIdx : Math.floor(coords.length / 2)
  const prePts = coords.slice(0, Math.max(1, cut + 1)).map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ')
  const lockPts = coords.slice(Math.max(0, cut)).map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(' ')
  const cutX = coords[Math.max(0, cut)]?.x ?? 190
  const lockColor = isDrop ? p.down : p.up
  const maxVol = Math.max(...points.map((pt) => pt.vol), 1)

  return (
    <svg viewBox="0 0 420 148" style={{ width: '100%', height: 148, background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3 }}>
      <rect x={20} y={10} width={Math.max(0, cutX - 20)} height={116} fill={p.grid} opacity={0.45} />
      <line x1={cutX} y1={10} x2={cutX} y2={126} stroke={p.accent} strokeDasharray="3 3" />
      <text x={24} y={22} fill={p.muted} fontSize={10}>09:15–09:20 可撤单区</text>
      <text x={Math.min(cutX + 6, 250)} y={22} fill={p.accent} fontSize={10}>
        09:20 不可撤单 ({slope !== null && slope !== undefined ? `${slope >= 0 ? '+' : ''}${slope.toFixed(3)}` : '—'})
      </text>
      {coords.map((c, idx) => {
        const h = Math.max(4, (c.pt.vol / maxVol) * 34)
        return (
          <rect
            key={`${c.pt.t}-${idx}`}
            x={c.x - 3}
            y={126 - h}
            width={6}
            height={h}
            fill={idx < cut ? p.idle : lockColor}
            opacity={0.45}
          />
        )
      })}
      <polyline fill="none" stroke={p.muted} strokeWidth={1.5} points={prePts} />
      <polyline fill="none" stroke={lockColor} strokeWidth={2.2} points={lockPts} />
      <circle cx={coords[coords.length - 1].x} cy={coords[coords.length - 1].y} r={3.5} fill={lockColor} />
      <text x={18} y={142} fill={p.muted} fontSize={10}>09:15</text>
      <text x={Math.max(70, cutX - 14)} y={142} fill={p.accent} fontSize={10}>09:20</text>
      <text x={378} y={142} fill={p.muted} fontSize={10}>09:25</text>
    </svg>
  )
}

function EquityChart({ series }: { series: AiluOverview['equity_curve'] }) {
  const p = usePalette()
  if (!series.length) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无前向净值曲线数据（首个交易日 20:10 结算后自动绘制）" />
  }
  const vals: number[] = [0]
  series.forEach((pt) => {
    if (pt.expanded_cum_return != null) vals.push(pt.expanded_cum_return)
    if (pt.zt_only_cum_return != null) vals.push(pt.zt_only_cum_return)
    if (pt.bench_regime_cum_return != null) vals.push(pt.bench_regime_cum_return)
    if (pt.bench_mkt_cum_return != null) vals.push(pt.bench_mkt_cum_return)
  })
  const minV = Math.min(...vals, -0.05)
  const maxV = Math.max(...vals, 0.05)
  const span = maxV - minV || 0.1
  const toY = (v: number) => 195 - ((v - minV) / span) * 165
  const toPts = (getter: (pt: AiluOverview['equity_curve'][number]) => number | null | undefined) =>
    series
      .map((pt, i) => {
        const v = getter(pt)
        if (v == null) return null
        const x = 52 + (series.length === 1 ? 450 : (i / (series.length - 1)) * 915)
        return `${x.toFixed(1)},${toY(v).toFixed(1)}`
      })
      .filter(Boolean)
      .join(' ')
  const zeroY = toY(0)

  return (
    <svg viewBox="0 0 1000 220" style={{ width: '100%', height: 220, background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3 }}>
      <line x1={52} y1={zeroY} x2={975} y2={zeroY} stroke={p.border} />
      <text x={8} y={36} fill={p.muted} fontSize={11}>{fmtPct(maxV, 1)}</text>
      <text x={14} y={zeroY + 4} fill={p.muted} fontSize={11}>0.0%</text>
      <text x={8} y={199} fill={p.muted} fontSize={11}>{fmtPct(minV, 1)}</text>
      <polyline fill="none" stroke={p.muted} strokeWidth={1.4} strokeDasharray="4 3" points={toPts((x) => x.bench_mkt_cum_return)} />
      <polyline fill="none" stroke={p.accent} strokeWidth={1.8} points={toPts((x) => x.bench_regime_cum_return)} />
      <polyline fill="none" stroke={p.info} strokeWidth={2} points={toPts((x) => x.zt_only_cum_return)} />
      <polyline fill="none" stroke={p.up} strokeWidth={2.4} points={toPts((x) => x.expanded_cum_return)} />
    </svg>
  )
}

/** 新版 AI 涨停（KPL 主线共振 × 竞价微观 × E3 移动止盈，严格 T+1，全时段实时 + 盘后对账）。 */
export function AiluPage() {
  const q = useSearch()
  const dayParam = q.get('day')
  const bookParam: AiluBook = q.get('book') === 'zt_only' ? 'zt_only' : 'expanded'

  const [view, setView] = useState<MainView>('radar')
  if (isKplQuery(q)) {
    return <KplWorkbenchPage query={q} />
  }
  if (dayParam !== null && !validSession(dayParam)) {
    return <Alert type="error" showIcon message="交易日无效，请重新选择交易日" />
  }
  // 换日或换账时同步卸载旧选择、抽屉与请求，保留当前页签。
  return <BookPage key={`${dayParam}:${bookParam}`} {...{ dayParam, bookParam, view, setView }} />
}

function BookPage({ dayParam, bookParam, view, setView }: {
  dayParam: string | null
  bookParam: AiluBook
  view: MainView
  setView: (next: MainView) => void
}) {
  const p = usePalette()
  const [overview, setOverview] = useState<AiluOverview | null>(null)
  const [ledger, setLedger] = useState<AiluLedger | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<string | null>(null)

  const [selectedTheme, setSelectedTheme] = useState<string | null>(null)
  const [progressFilter, setProgressFilter] = useState<'all' | 'buy' | 'wait'>('all')
  const [ledgerFilter, setLedgerFilter] = useState<'all' | 'open' | 'win' | 'loss'>('all')
  const [focusedSymbol, setFocusedSymbol] = useState<string | null>(null)
  const [traceResult, setTrace] = useState<AiluTickTrace | null>(null)
  const trace = traceResult?.symbol === focusedSymbol ? traceResult : null
  const premarket = overview?.stage === 'premarket_ready'
  const unavailable = overview?.stage === 'degraded' || overview?.stage === 'uninitialized'
  const matched = overview?.live_reconcile?.matched

  // 侧边抽屉：漏斗单层明细 / 历史交割单买卖行动路线
  const [funnelDrawerStep, setFunnelDrawerStep] = useState<AiluFunnelStep | null>(null)
  const [funnelDrawerFilter, setFunnelDrawerFilter] = useState<'all' | 'pass' | 'drop'>('all')
  const [tradeDrawer, setTradeDrawer] = useState<AiluTradeItem | null>(null)

  useEffect(() => {
    const ctrl = new AbortController()
    setLoading(true)
    setErr(null)
    Promise.all([
      fetchAiluOverview(dayParam, bookParam, ctrl.signal),
      fetchAiluLedger(bookParam, ctrl.signal),
    ])
      .then(([ov, lg]) => {
        if (ctrl.signal.aborted) return
        if (ov.schema_version !== 2) throw new Error('当前接口版本无法核实账本归属')
        const needsDay = ov.stage !== 'uninitialized' && ov.stage !== 'degraded'
        if (ov.book !== bookParam || lg.book !== bookParam || (dayParam && ov.session !== dayParam)
            || (needsDay && !validSession(ov.session))) {
          throw new Error('返回的交易日或账本不匹配')
        }
        setOverview(ov)
        setLedger(lg)
        setSelectedTheme(null)
        const first = ov.current_signals[0]?.symbol ?? ov.all_pool[0]?.symbol ?? null
        setFocusedSymbol(first)
      })
      .catch((e) => {
        if (!ctrl.signal.aborted) setErr(e instanceof Error ? e.message : String(e))
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setLoading(false)
      })
    return () => ctrl.abort()
  }, [dayParam, bookParam])

  useEffect(() => {
    if (!overview?.session || !focusedSymbol || premarket || overview.stage === 'degraded') {
      setTrace(null)
      return
    }
    const ctrl = new AbortController()
    setTrace(null)
    fetchAiluTickTrace(overview.session, focusedSymbol, bookParam, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted && res.schema_version === 2 && res.book === bookParam
            && res.session === overview.session && res.symbol === focusedSymbol) setTrace(res)
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setTrace(null)
      })
    return () => ctrl.abort()
  }, [overview, focusedSymbol, bookParam, premarket])

  const currentRows = useMemo(() => {
    if (!overview) return []
    return overview.current_signals.filter((s) => {
      if (selectedTheme && s.theme_code !== selectedTheme) return false
      if (progressFilter === 'buy' && s.status !== 'buy') return false
      if (progressFilter === 'wait' && s.status !== 'wait') return false
      return true
    })
  }, [overview, selectedTheme, progressFilter])

  const focusedItem: AiluSignalItem | null = useMemo(() => {
    if (!overview || !focusedSymbol) return currentRows[0] ?? null
    return overview.all_pool.find((x) => x.symbol === focusedSymbol) ?? currentRows[0] ?? null
  }, [overview, focusedSymbol, currentRows])

  const funnelDrawerRows = useMemo(() => {
    if (!overview || !funnelDrawerStep) return []
    const stepId = funnelDrawerStep.id
    return overview.all_pool
      .filter((s) => s.stage_reached >= stepId)
      .filter((s) => {
        const passedNext = stepId === 5 ? true : s.stage_reached > stepId
        if (funnelDrawerFilter === 'pass') return passedNext
        if (funnelDrawerFilter === 'drop') return !passedNext
        return true
      })
  }, [overview, funnelDrawerStep, funnelDrawerFilter])

  const ledgerRows = useMemo(() => {
    if (!ledger) return []
    return ledger.trades.filter((t) => {
      if (ledgerFilter === 'all') return true
      return t.state === ledgerFilter
    })
  }, [ledger, ledgerFilter])

  const heroMeta = useMemo((): { s: Status; statusText: string; title: string; subtitle: string; kpis: Kpi[] } => {
    if (!overview) {
      return { s: 'idle', statusText: '加载中', title: '正在读取 AI 涨停数据…', subtitle: '', kpis: [] }
    }
    const sent = overview.sentiment
    const regimeText = sent.regime === 'strong' ? '强情绪' : sent.regime === 'neutral' ? '震荡轮动' : sent.regime === 'frozen' ? '退潮冰点' : '待初始化'
    const buyCnt = overview.current_signals.filter((x) => x.status === 'buy').length

    let s: Status = 'idle'
    let statusText = '未初始化'
    let title = overview.message || '尚未生成数据'
    if (overview.degraded && overview.stage === 'premarket_ready') {
      s = 'warn'
      statusText = '证据不完整'
    } else if (overview.stage === 'settled') {
      s = sent.regime === 'frozen' ? 'bad' : sent.regime === 'neutral' ? 'warn' : 'ok'
      statusText = '盘后'
      title = `${regimeText} · ${Math.round(sent.max_exposure * 100)}% 仓位上限 · 09:25 绿灯命中 ${buyCnt} 只`
    } else if (overview.stage === 'intraday_live') {
      s = overview.degraded ? 'warn' : 'running'
      statusText = overview.degraded ? '盘中降级' : '盘中实时'
      title = `${regimeText} · ${Math.round(sent.max_exposure * 100)}% 仓位上限 · 09:25 实时命中 ${buyCnt} 只`
    } else if (overview.stage === 'premarket_ready') {
      s = 'idle'
      statusText = '09:00 已冻结'
      title = `${regimeText} · ${Math.round(sent.max_exposure * 100)}% 仓位上限 · 等待 09:25 集合竞价`
    } else if (overview.stage === 'degraded') {
      s = 'warn'
      statusText = '数据降级'
    }

    const subtitle = overview.session
      ? `交易日 ${overview.session} · T-1 涨停 ${sent.n_zt} / 炸板率 ${(sent.zb_rate * 100).toFixed(1)}% / 客观跌停 ${sent.n_dt}${overview.frozen_at ? ` · 快照 ${overview.frozen_at}` : ''}`
      : overview.message

    const g = overview.gate
    const kpis: Kpi[] = [
      { k: '当日槽位 / 预算', v: `${sent.max_slots} 槽 · ${Math.round(sent.max_exposure * 100)}%`, sub: `单票上限 ${Math.round(sent.per_slot_budget * 100)}%` },
      { k: '前向累计净收益', v: fmtPct(g.cum_return), color: g.cum_return >= 0 ? p.up : p.down, sub: `超额同仓位大盘 ${fmtPct(g.excess_vs_regime)}` },
      { k: '最大回撤 / PF', v: `${(g.max_drawdown * 100).toFixed(2)}% · ${g.profit_factor.toFixed(2)}`, sub: `胜率 ${(g.win_rate * 100).toFixed(1)}% · E3 移动止盈` },
      { k: 'Phase 2 转正进度', v: `${g.closed_trades} / ${g.min_trades} 笔`, sub: `已跑 ${g.settled_days} / ${g.min_days} 交易日` },
    ]
    return { s, statusText, title, subtitle, kpis }
  }, [overview, p])

  if (view !== 'parallel' && loading && !overview) {
    return <div style={{ padding: 48, textAlign: 'center' }}><Spin /></div>
  }

  return (
    <div data-region="ailu-v3">
      {/* PageHead */}
      <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <h1 style={{ margin: 0, fontSize: 16, fontWeight: 600, color: p.head }}>AI 涨停</h1>
          <Button size="small" type="primary" onClick={() => goTo('ailu', {
            view: 'kpl-overview', book: bookParam, ...(dayParam ? { session: dayParam } : {}),
          })}>KPL 策略工作台 ↗</Button>
          <Tag color="orange" style={{ margin: 0 }}>主线共振 × 竞价微观 × E3 移动止盈</Tag>
          {view !== 'parallel' && overview?.chain_verified && <Tag color="green" style={{ margin: 0 }}>09:00 零前视链 PASS</Tag>}
          {view !== 'parallel' && overview?.stage === 'settled' && (
            <Tag color={matched == null ? 'default' : matched ? 'green' : 'red'} style={{ margin: 0 }}>
              {matched == null ? '已记账 · 盘中对账缺证' : matched ? '已记账 · 名单一致' : '已记账 · 名单不一致'}
            </Tag>
          )}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', maxWidth: '100%', overflowX: 'auto' }}>
          <Segmented
            size="small"
            styles={{ label: { paddingInline: 4 } }}
            value={view}
            onChange={(v) => setView(v as MainView)}
            options={[
              { label: '当日竞价雷达', value: 'radar' },
              { label: '策略收益曲线', value: 'perf' },
              { label: '历史交割单', value: 'ledger' },
              { label: '五组对照', value: 'parallel' },
            ]}
          />
          {view !== 'parallel' && overview && overview.available_days.length > 0 && (
            <Select
              size="small"
              aria-label="选择交易日"
              style={{ width: 145 }}
              value={overview.session ?? overview.available_days[0]}
              onChange={(d) => setSearch({ day: d, book: bookParam, tab: null })}
              options={overview.available_days.map((d) => ({ label: d, value: d }))}
            />
          )}
          {view !== 'parallel' && <Segmented
            size="small"
            value={bookParam}
            onChange={(v) => setSearch({ day: dayParam, book: v as AiluBook, tab: null })}
            options={[
              { label: '扩大池 (Top200)', value: 'expanded' },
              { label: '原池对照 (昨涨停)', value: 'zt_only' },
            ]}
          />}
        </div>
      </div>

      {view === 'parallel' ? <ParallelPanel /> : <>
      {err && <Alert type="error" showIcon message={`请求失败：${err}`} style={{ marginBottom: 10 }} />}
      {overview?.degraded && (
        <Alert
          type="warning"
          showIcon
          message={overview.stage !== 'intraday_live' ? overview.message : `当前处于降级模式（风口来源：${overview.theme_source}），请以 20:10 盘后全市场结算终版为准。`}
          style={{ marginBottom: 10 }}
        />
      )}

      <Hero
        s={heroMeta.s}
        statusText={heroMeta.statusText}
        title={heroMeta.title}
        subtitle={heroMeta.subtitle}
        kpis={heroMeta.kpis}
      />
      </>}

      {/* ============ 视图 1：当日竞价雷达 ============ */}
      {view === 'radar' && overview && (
        <>
          {/* 5 步漏斗卡片：点击弹出侧边抽屉，不打乱下方当前进度主表 */}
          {overview.funnel_steps.length > 0 && (
            <div data-region="ailu-funnel" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(175px, 1fr))', gap: 8, marginBottom: 10 }}>
              {overview.funnel_steps.map((step) => (
                <div
                  key={step.id}
                  role="button"
                  tabIndex={0}
                  data-testid={`funnel-step-${step.id}`}
                  onClick={() => { setFunnelDrawerStep(step); setFunnelDrawerFilter('all') }}
                  onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setFunnelDrawerStep(step); setFunnelDrawerFilter('all') } }}
                  style={{
                    background: p.panel,
                    border: `1px solid ${step.id === 5 ? p.ok : p.border}`,
                    borderTop: step.id === 5 ? `2px solid ${p.ok}` : undefined,
                    borderRadius: 4,
                    padding: '8px 11px',
                    cursor: 'pointer',
                  }}
                >
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: p.muted }}>
                    <span>{step.step}</span>
                    <span style={{ color: p.info }}>侧栏查看 ↗</span>
                  </div>
                  <div style={{ fontSize: 18, fontWeight: 600, color: p.head, margin: '2px 0', fontVariantNumeric: 'tabular-nums' }}>
                    {step.count} 只
                  </div>
                  <div style={{ fontSize: 11, color: p.muted }}>{step.desc}</div>
                </div>
              ))}
            </div>
          )}

          {/* 今日 09:25 全市场 Top 5 资金主线风口 */}
          <Panel
            region="ailu-themes"
            title="今日 09:25 全市场 Top 5 资金主线风口"
            info="按 09:25 全市场一字顶板（≥500万，+3分）与强开抢筹（≥1500万，+1分）聚合；点击风口卡片可筛选下方当前进度列表。"
            extra={selectedTheme ? <Button size="small" onClick={() => setSelectedTheme(null)}>显示全部风口</Button> : null}
          >
            {overview.top_themes.length === 0 ? (
              <div style={{ color: p.muted, fontSize: 12, padding: '6px 0' }}>
                {premarket || unavailable ? overview.message : '当日无达标（≥3分）主线风口或处于冰点防守'}
              </div>
            ) : (
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(180px, 1fr))', gap: 8 }}>
                {overview.top_themes.map((t, idx) => {
                  const maxSc = overview.top_themes[0]?.score || 1
                  const active = selectedTheme === t.code
                  return (
                    <div
                      key={t.code}
                      role="button"
                      tabIndex={0}
                      onClick={() => setSelectedTheme(active ? null : t.code)}
                      onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); setSelectedTheme(active ? null : t.code) } }}
                      style={{
                        background: active ? p.grid : p.panel2,
                        border: `1px solid ${active ? p.accent : p.border}`,
                        borderRadius: 4,
                        padding: '7px 10px',
                        cursor: 'pointer',
                      }}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                        <span style={{ fontWeight: 600, color: p.head, fontSize: 12.5 }}>#{idx + 1} {t.name}</span>
                        <span style={{ fontWeight: 600, color: p.accent, fontSize: 12 }}>热度 {t.score}</span>
                      </div>
                      <div style={{ height: 4, background: p.grid, borderRadius: 2, overflow: 'hidden', marginBottom: 4 }}>
                        <div style={{ width: `${Math.round((t.score / maxSc) * 100)}%`, height: '100%', background: p.up }} />
                      </div>
                      <div style={{ fontSize: 11, color: p.muted }}>{t.yiziban_count}只一字顶板 · {t.strong_count}只抢筹</div>
                      {t.leader_text && <div style={{ fontSize: 10.5, color: p.muted, marginTop: 2 }}>{t.leader_text}</div>}
                    </div>
                  )
                })}
              </div>
            )}
          </Panel>

          {/* Master-Detail：左主表始终聚焦当前进度标的 / 右常驻秒级竞价轨迹 */}
          <div className="qs-grid-32">
            <Panel
              region="ailu-current-signals"
              title="当前进度标的列表（最终执行 & 满槽候补）"
              flush
              extra={(
                <Segmented
                  size="small"
                  value={progressFilter}
                  onChange={(v) => setProgressFilter(v as 'all' | 'buy' | 'wait')}
                  options={[
                    { label: '全部当前进度', value: 'all' },
                    { label: '已执行买入', value: 'buy' },
                    { label: '满槽候补', value: 'wait' },
                  ]}
                />
              )}
            >
              {currentRows.length === 0 ? (
                <div style={{ padding: 24, textAlign: 'center', color: p.muted, fontSize: 12 }}>
                  {unavailable ? overview.message : premarket
                    ? '可点击「① 监控池」查看盘前名单，暂未取得该账本的筛选结果。'
                    : '当前条件下无进入最终进度的标的（可点击上方漏斗卡片查看各层筛选与淘汰明细）。'}
                </div>
              ) : (
                <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12, fontVariantNumeric: 'tabular-nums' }}>
                  <thead>
                    <tr style={{ background: p.panel2, color: p.muted, borderBottom: `1px solid ${p.border}` }}>
                      <th style={{ padding: '7px 9px', textAlign: 'left' }}>标的</th>
                      <th style={{ padding: '7px 9px', textAlign: 'left' }}>主线题材</th>
                      <th style={{ padding: '7px 9px', textAlign: 'right' }}>09:25涨幅</th>
                      <th style={{ padding: '7px 9px', textAlign: 'right' }}>占昨额比</th>
                      <th style={{ padding: '7px 9px', textAlign: 'right' }}>抢筹斜率</th>
                      <th style={{ padding: '7px 9px', textAlign: 'right' }}>人气分</th>
                      <th style={{ padding: '7px 9px', textAlign: 'left' }}>当前状态</th>
                    </tr>
                  </thead>
                  <tbody>
                    {currentRows.map((row) => {
                      const sel = focusedItem?.symbol === row.symbol
                      return (
                        <tr
                          key={row.symbol}
                          onClick={() => setFocusedSymbol(row.symbol)}
                          style={{
                            cursor: 'pointer',
                            background: sel ? p.grid : 'transparent',
                            borderBottom: `1px solid ${p.border}`,
                          }}
                        >
                          <td style={{ padding: '7px 9px' }}>
                            <b style={{ color: p.head }}>{row.name}</b> <span style={{ color: p.muted, fontSize: 11 }}>{row.symbol}</span>
                          </td>
                          <td style={{ padding: '7px 9px' }}><Tag color="blue" style={{ margin: 0 }}>{row.theme_name || '—'}</Tag></td>
                          <td style={{ padding: '7px 9px', textAlign: 'right', color: row.open_pct >= 0 ? p.up : p.down, fontWeight: 600 }}>{fmtSigned(row.open_pct)}</td>
                          <td style={{ padding: '7px 9px', textAlign: 'right' }}>{row.bid_amt_ratio_pct.toFixed(1)}%</td>
                          <td style={{ padding: '7px 9px', textAlign: 'right', color: (row.rel_slope ?? 0) >= 0 ? p.up : p.down, fontWeight: 600 }}>
                            {row.rel_slope != null ? `${row.rel_slope >= 0 ? '+' : ''}${row.rel_slope.toFixed(3)}` : '—'}
                          </td>
                          <td style={{ padding: '7px 9px', textAlign: 'right' }}>{row.hot_num}</td>
                          <td style={{ padding: '7px 9px' }}>
                            <Tag color={row.status === 'buy' ? 'green' : 'gold'} style={{ margin: 0 }}>{row.reason}</Tag>
                          </td>
                        </tr>
                      )
                    })}
                  </tbody>
                </table>
              )}
            </Panel>

            <Panel
              region="ailu-tick-detail"
              title={focusedItem ? `${focusedItem.name} · ${focusedItem.symbol}` : '秒级竞价轨迹'}
              extra={focusedItem ? (
                <Tag color={focusedItem.status === 'buy' ? 'green' : focusedItem.status === 'wait' ? 'gold' : 'red'} style={{ margin: 0 }}>
                  {focusedItem.reason}
                </Tag>
              ) : null}
            >
              <TickChart
                points={trace?.points ?? []}
                slope={focusedItem?.rel_slope}
                isDrop={focusedItem?.status === 'drop'}
              />
              {focusedItem && !premarket && (
                <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 6, marginTop: 8 }}>
                  <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3, padding: '6px 8px', fontSize: 11.5 }}>
                    <div style={{ color: p.muted }}>① 静态量比排雷</div>
                    <div style={{ fontWeight: 600, color: p.head }}>{focusedItem.bid_amt_ratio_pct.toFixed(1)}%（开盘 {fmtSigned(focusedItem.open_pct)}）</div>
                  </div>
                  <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3, padding: '6px 8px', fontSize: 11.5 }}>
                    <div style={{ color: p.muted }}>② 09:20→25 微观</div>
                    <div style={{ fontWeight: 600, color: p.head }}>斜率 {focusedItem.rel_slope != null ? focusedItem.rel_slope.toFixed(3) : '—'}</div>
                  </div>
                  <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3, padding: '6px 8px', fontSize: 11.5 }}>
                    <div style={{ color: p.muted }}>③ T-1 主线共振</div>
                    <div style={{ fontWeight: 600, color: p.head }}>{focusedItem.theme_name || '—'}</div>
                  </div>
                  <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3, padding: '6px 8px', fontSize: 11.5 }}>
                    <div style={{ color: p.muted }}>④ T-1 人气核心</div>
                    <div style={{ fontWeight: 600, color: p.head }}>hot_num {focusedItem.hot_num}</div>
                  </div>
                </div>
              )}
              {trace && trace.brothers.length > 0 && (
                <div style={{ marginTop: 10, paddingTop: 8, borderTop: `1px solid ${p.border}` }}>
                  <div style={{ fontSize: 12, fontWeight: 600, color: p.head, marginBottom: 6 }}>同主线 09:25 助攻梯队</div>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                    {trace.brothers.map((b) => (
                      <span key={b} style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 3, padding: '3px 7px', fontSize: 11.5 }}>{b}</span>
                    ))}
                  </div>
                </div>
              )}
            </Panel>
          </div>
        </>
      )}

      {/* ============ 视图 2：策略收益曲线 ============ */}
      {view === 'perf' && overview && (
        <>
          <Panel title="Phase 2 准入硬门禁（双账本独立评估，谁达标谁转正）">
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))', gap: 8 }}>
              {[
                { label: '前向交易日', target: `≥ ${overview.gate.min_days} 天`, val: `${overview.gate.settled_days} 天` },
                { label: '闭环交易笔数', target: `≥ ${overview.gate.min_trades} 笔`, val: `${overview.gate.closed_trades} 笔` },
                { label: '累计费后净收益', target: '> 0%', val: fmtPct(overview.gate.cum_return) },
                { label: '超额同仓位大盘', target: '> +5%', val: fmtPct(overview.gate.excess_vs_regime) },
                { label: '最大回撤 / PF', target: '< 12% / > 1.25', val: `${(overview.gate.max_drawdown * 100).toFixed(2)}% / ${overview.gate.profit_factor.toFixed(2)}` },
              ].map((g) => (
                <div key={g.label} style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 4, padding: '8px 10px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11.5, color: p.muted }}>
                    <span>{g.label}</span><span>{g.target}</span>
                  </div>
                  <div style={{ fontSize: 16, fontWeight: 600, color: p.head, marginTop: 4 }}>{g.val}</div>
                </div>
              ))}
            </div>
          </Panel>
          <Panel
            title="双账本前向净值曲线对比（扣 0.40% 双边摩擦）"
            extra={(
              <span style={{ fontSize: 11.5, color: p.muted }}>
                <b style={{ color: p.up }}>—</b> 扩大池 &nbsp;
                <b style={{ color: p.info }}>—</b> 原池对照 &nbsp;
                <b style={{ color: p.accent }}>—</b> 同仓位大盘 &nbsp;
                <b style={{ color: p.muted }}>--</b> 全市场等权
              </span>
            )}
          >
            <EquityChart series={overview.equity_curve} />
          </Panel>
        </>
      )}

      {/* ============ 视图 3：历史交割单 ============ */}
      {view === 'ledger' && (
        <Panel
          region="ailu-ledger"
          title="历史交割单（09:32 买 → 严格 T+1 · E3 移动止盈 / 14:55 断板卖 · 点击任意行查看完整买卖行动路线）"
          flush
          extra={(
            <Segmented
              size="small"
              value={ledgerFilter}
              onChange={(v) => setLedgerFilter(v as 'all' | 'open' | 'win' | 'loss')}
              options={[
                { label: '全部', value: 'all' },
                { label: '持仓中', value: 'open' },
                { label: '盈利平仓', value: 'win' },
                { label: '亏损平仓', value: 'loss' },
              ]}
            />
          )}
        >
          {ledgerRows.length === 0 ? (
            <div style={{ padding: 28, textAlign: 'center', color: p.muted, fontSize: 12 }}>暂无历史交割记录</div>
          ) : (
            <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12, fontVariantNumeric: 'tabular-nums' }}>
              <thead>
                <tr style={{ background: p.panel2, color: p.muted, borderBottom: `1px solid ${p.border}` }}>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>状态</th>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>买入日</th>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>卖出日</th>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>标的</th>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>共振主线</th>
                  <th style={{ padding: '7px 9px', textAlign: 'right' }}>09:32买价</th>
                  <th style={{ padding: '7px 9px', textAlign: 'right' }}>退出/现价</th>
                  <th style={{ padding: '7px 9px', textAlign: 'right' }}>费后净收益</th>
                  <th style={{ padding: '7px 9px', textAlign: 'right' }}>盈亏(元)</th>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>退出原因</th>
                  <th style={{ padding: '7px 9px', textAlign: 'left' }}>操作</th>
                </tr>
              </thead>
              <tbody>
                {ledgerRows.map((tr) => (
                  <tr
                    key={tr.id}
                    data-testid={`trade-row-${tr.id}`}
                    onClick={() => setTradeDrawer(tr)}
                    style={{ cursor: 'pointer', borderBottom: `1px solid ${p.border}` }}
                  >
                    <td style={{ padding: '7px 9px' }}>
                      <Tag color={tr.state === 'win' ? 'green' : tr.state === 'open' ? 'orange' : 'red'} style={{ margin: 0 }}>{tr.state_label}</Tag>
                    </td>
                    <td style={{ padding: '7px 9px' }}>{tr.buy_date}</td>
                    <td style={{ padding: '7px 9px' }}>{tr.sell_date}</td>
                    <td style={{ padding: '7px 9px' }}><b style={{ color: p.head }}>{tr.name}</b> <span style={{ color: p.muted, fontSize: 11 }}>{tr.symbol}</span></td>
                    <td style={{ padding: '7px 9px' }}><Tag color="blue" style={{ margin: 0 }}>{tr.theme || '—'}</Tag></td>
                    <td style={{ padding: '7px 9px', textAlign: 'right' }}>{tr.buy_price.toFixed(2)}</td>
                    <td style={{ padding: '7px 9px', textAlign: 'right' }}>{tr.sell_price.toFixed(2)}</td>
                    <td style={{ padding: '7px 9px', textAlign: 'right', color: tr.net_ret >= 0 ? p.up : p.down, fontWeight: 600 }}>{fmtPct(tr.net_ret)}</td>
                    <td style={{ padding: '7px 9px', textAlign: 'right', color: tr.pnl_rmb >= 0 ? p.up : p.down, fontWeight: 600 }}>
                      {tr.pnl_rmb >= 0 ? '+' : ''}{tr.pnl_rmb.toLocaleString()}
                    </td>
                    <td style={{ padding: '7px 9px', color: p.muted }}>{tr.exit_reason}</td>
                    <td style={{ padding: '7px 9px', color: p.info }}>查看行动路线 ›</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Panel>
      )}

      {/* ============ 侧边抽屉 A：漏斗单层明细 ============ */}
      <Drawer
        open={funnelDrawerStep !== null}
        onClose={() => setFunnelDrawerStep(null)}
        size={680}
        title={funnelDrawerStep ? `${funnelDrawerStep.step}（共 ${funnelDrawerStep.count} 只）` : ''}
      >
        {funnelDrawerStep && (
          <div data-region="ailu-funnel-drawer">
            <div style={{ color: p.muted, fontSize: 12, marginBottom: 10 }}>筛选规则：{funnelDrawerStep.rule || funnelDrawerStep.desc}</div>
            {!premarket && <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 10 }}>
              <span style={{ fontSize: 12 }}>
                晋级下一层：<b style={{ color: p.up }}>{funnelDrawerStep.pass_count} 只</b> · 本层淘汰：<b style={{ color: p.muted }}>{funnelDrawerStep.drop_count} 只</b>
              </span>
              <Segmented
                size="small"
                value={funnelDrawerFilter}
                onChange={(v) => setFunnelDrawerFilter(v as 'all' | 'pass' | 'drop')}
                options={[
                  { label: '全部', value: 'all' },
                  { label: '晋级下一层', value: 'pass' },
                  { label: '本层淘汰', value: 'drop' },
                ]}
              />
            </div>}
            {funnelDrawerRows.length === 0 ? (
              <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="该筛选条件下无样本" />
            ) : (
              <table style={{ width: '100%', borderCollapse: 'collapse', fontSize: 12, fontVariantNumeric: 'tabular-nums' }}>
                <thead>
                  <tr style={{ background: p.panel2, color: p.muted, borderBottom: `1px solid ${p.border}` }}>
                    <th style={{ padding: '6px 8px', textAlign: 'left' }}>标的</th>
                    <th style={{ padding: '6px 8px', textAlign: 'left' }}>主线题材</th>
                    <th style={{ padding: '6px 8px', textAlign: 'right' }}>09:25涨幅</th>
                    <th style={{ padding: '6px 8px', textAlign: 'right' }}>斜率</th>
                    <th style={{ padding: '6px 8px', textAlign: 'left' }}>本层判定与原因</th>
                  </tr>
                </thead>
                <tbody>
                  {funnelDrawerRows.map((row) => {
                    const passed = funnelDrawerStep.id === 5 ? true : row.stage_reached > funnelDrawerStep.id
                    return (
                      <tr
                        key={row.symbol}
                        onClick={() => { setFocusedSymbol(row.symbol); setFunnelDrawerStep(null) }}
                        style={{ cursor: 'pointer', borderBottom: `1px solid ${p.border}` }}
                      >
                        <td style={{ padding: '6px 8px' }}><b style={{ color: p.head }}>{row.name}</b> <span style={{ color: p.muted, fontSize: 11 }}>{row.symbol}</span></td>
                        <td style={{ padding: '6px 8px' }}>{row.theme_name || '—'}</td>
                        <td style={{ padding: '6px 8px', textAlign: 'right', color: row.open_pct >= 0 ? p.up : p.down }}>{premarket ? '—' : fmtSigned(row.open_pct)}</td>
                        <td style={{ padding: '6px 8px', textAlign: 'right' }}>{row.rel_slope != null ? row.rel_slope.toFixed(3) : '—'}</td>
                        <td style={{ padding: '6px 8px' }}>
                          {!premarket && <Tag color={passed ? 'green' : 'red'} style={{ margin: 0 }}>{passed ? '✓ 晋级' : '✕ 本层淘汰'}</Tag>}
                          <div style={{ color: p.muted, fontSize: 11, marginTop: 2 }}>{row.drop_note || row.reason}</div>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}
          </div>
        )}
      </Drawer>

      {/* ============ 侧边抽屉 B：历史交割单买卖行动路线 ============ */}
      <Drawer
        open={tradeDrawer !== null}
        onClose={() => setTradeDrawer(null)}
        size={680}
        title={tradeDrawer ? `${tradeDrawer.name} (${tradeDrawer.symbol}) · 全周期买卖行动路线` : ''}
      >
        {tradeDrawer && (
          <div data-region="ailu-trade-drawer">
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 8, marginBottom: 14 }}>
              <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 4, padding: '7px 10px' }}>
                <div style={{ fontSize: 11, color: p.muted }}>买价 → 退出/现价</div>
                <div style={{ fontSize: 14, fontWeight: 600, color: p.head }}>{tradeDrawer.buy_price.toFixed(2)} → {tradeDrawer.sell_price.toFixed(2)}</div>
              </div>
              <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 4, padding: '7px 10px' }}>
                <div style={{ fontSize: 11, color: p.muted }}>费后净收益 / 盈亏</div>
                <div style={{ fontSize: 14, fontWeight: 600, color: tradeDrawer.net_ret >= 0 ? p.up : p.down }}>
                  {fmtPct(tradeDrawer.net_ret)} ({tradeDrawer.pnl_rmb >= 0 ? '+' : ''}{tradeDrawer.pnl_rmb.toLocaleString()})
                </div>
              </div>
              <div style={{ background: p.panel2, border: `1px solid ${p.border}`, borderRadius: 4, padding: '7px 10px' }}>
                <div style={{ fontSize: 11, color: p.muted }}>退出原因 / 快照哈希</div>
                <div style={{ fontSize: 12, fontWeight: 600, color: p.head }}>{tradeDrawer.exit_reason} · {tradeDrawer.snapshot_hash}</div>
              </div>
            </div>

            <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
              {tradeDrawer.timeline.map((step, idx) => (
                <div key={`${step.time}-${idx}`} style={{ background: p.panel2, border: `1px solid ${p.border}`, borderLeft: `3px solid ${step.type === 'sell-loss' ? p.down : step.type === 'buy' || step.type === 'sell-win' ? p.up : p.info}`, borderRadius: 4, padding: '10px 12px' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 4 }}>
                    <div>
                      <span style={{ fontSize: 11.5, color: p.accent, fontWeight: 600, marginRight: 8 }}>{step.time}</span>
                      <span style={{ fontSize: 13, fontWeight: 600, color: p.head }}>{step.title}</span>
                    </div>
                    {step.tag && <Tag style={{ margin: 0 }}>{step.tag}</Tag>}
                  </div>
                  <div style={{ fontSize: 12, color: p.text, lineHeight: 1.6 }}>{step.desc}</div>
                  {step.pills.length > 0 && (
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 6 }}>
                      {step.pills.map((pl) => (
                        <span key={pl} style={{ fontSize: 11, padding: '2px 7px', borderRadius: 3, background: p.panel, border: `1px solid ${p.border}` }}>{pl}</span>
                      ))}
                    </div>
                  )}
                </div>
              ))}
            </div>
          </div>
        )}
      </Drawer>
    </div>
  )
}
