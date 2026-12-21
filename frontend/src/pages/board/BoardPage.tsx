import { useContext } from 'react'
import { Reading } from '../stock/journey'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Button, Segmented, Select, Switch, Table } from 'antd'
import { fetchBoard, type BoardData } from '../../api/board'
import { Freshness } from '../../page/Freshness'
import { Hero } from '../../page/Hero'
import { PageHead } from '../../page/PageHead'
import { usePalette } from '../../theme/context'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { pct } from '../../page/format'
import { hms, parseLocal } from '../../shell/time'
import { setSearch, useSearch } from '../../shell/router'
import type { Status } from '../../theme/status'
import { CompareView, EFFECT_INFO } from './CompareView'
import { DayControls } from './DayControls'
import { HeightLadder } from './HeightLadder'
import { sentimentKpis, sentimentLine } from './SentimentBar'
import { RelayChart } from './RelayChart'
import { SealScatter } from './SealScatter'
import { StockDrawer } from './StockDrawer'
import { formatDiffField, formatDiffValue, groupMismatchesBySymbol } from './mismatch'

export const STALE_SECONDS = 45
const DAY = /^\d{4}-\d{2}-\d{2}$/
const TIME = /^\d{2}:\d{2}:\d{2}$/

export function heroOf(d: BoardData, now: Date): { s: Status; statusText?: string; title: string; subtitle: string } {
  if (!d.available) return { s: 'idle', title: d.message, subtitle: d.day ? `交易日 ${d.day}` : '' }
  const s = d.sentiment
  const sealRateText = s && s.touched > 0 && s.seal_rate != null ? pct(s.seal_rate) ?? '不可算' : '不可算'
  const title = s
    ? `涨停 ${s.sealed} · 跌停 ${s.limit_down} · 最高 ${s.max_height ?? '未知'} 板 · 封板率 ${sealRateText}`
    : d.message
  const at = parseLocal(d.at ?? null)
  const atText = at ? `${d.mode === 'live' ? '≈' : ''}${hms(at)}` : '时刻未知'
  const isReplay = Boolean(d.is_replay)
  const reconciled = Boolean(d.reconciled ?? (d.meta.reconciled_at && !d.meta.reconcile_error))
  const reasons: string[] = []
  const meta = d.meta
  if (meta.concept_error) reasons.push(`题材维度不可用：${meta.concept_error}`)
  if (meta.heights_error) reasons.push(`昨日连板高度不可用：${meta.heights_error}`)
  const subtitle = [`交易日 ${d.day}`, `快照 ${atText}`, d.message, ...reasons].filter(Boolean).join(' · ')
  let st: Status, text: string
  if (isReplay) {
    ;[st, text] = ['closed', `回放 · ${atText}`]
  } else if (d.mode === 'live') {
    const stale = !!d.schedule?.is_open && !!at && (now.getTime() - at.getTime()) / 1000 > STALE_SECONDS
    ;[st, text] = stale ? ['warn', `快照已过期 · ${atText}`] : ['ok', `盘中 · 暂计 · ${atText}`]
  } else if (d.mode === 'final') {
    ;[st, text] = d.mismatch_count
      ? ['warn', `盘后定版 · ${atText} · ≠ 直取 ${d.mismatch_count} 处`]
      : ['ok', `盘后定版 · ${atText}`]
  } else if (reconciled) {
    ;[st, text] = d.mismatch_count
      ? ['closed', `历史 · 盘后定版 · ${atText} · ≠ 直取 ${d.mismatch_count} 处`]
      : ['closed', `历史 · 盘后定版 · ${atText}`]
  } else {
    ;[st, text] = ['closed', `历史 · 只读 · ${atText}`]
  }
  if (reasons.length && st !== 'closed') st = 'warn'
  return { s: st, statusText: text, title, subtitle }
}

export function BoardPage() {
  const p = usePalette()
  const reading = useContext(Reading)
  const q = useSearch()
  const rawDay = q.get('day'), rawAt = q.get('at')
  const day = rawDay && DAY.test(rawDay) ? rawDay : null
  const at = day && rawAt && TIME.test(rawAt) ? rawAt : null
  // 原型三个切换项：实时 / 盘后定版 / 昨日涨停今日表现。接口一次只返回一种模式，与数据模式一致的一项画梯队
  const rawView = q.get('view')
  const view: 'live' | 'final' | 'compare' | null = rawView === 'compare' ? 'compare' : rawView === 'final' ? 'final' : rawView === 'live' ? 'live' : null
  const [highlight, setHighlight] = useState<string | null>(null)
  const [hideBroken, setHideBroken] = useState(false)
  const [onlyMismatches, setOnlyMismatches] = useState(false)
  const [showDiffTable, setShowDiffTable] = useState(false)

  const fetcher = useCallback((signal: AbortSignal) => fetchBoard(day, at, signal), [day, at])
  // 刷新节奏取决于最近一次数据：只有盘中实时视图续取；休市时 60 秒（§10）
  const [cadence, setCadence] = useState({ liveData: true, closed: false })
  const live = !day && !at && cadence.liveData
  const poll = usePolling(fetcher, { intervalMs: cadence.closed ? 60_000 : 15_000, minIntervalMs: 15_000, enabled: live, suspended: reading })
  useEffect(() => {
    const x = poll.data
    if (x) setCadence({ liveData: x.available && x.mode === 'live', closed: x.available && x.schedule ? !x.schedule.is_open : false })
  }, [poll.data])

  // 日期或回放时刻变化：重新取数（保留旧数据直到新数据到达）
  const first = useRef(true)
  const { refresh } = poll
  useEffect(() => {
    if (first.current) { first.current = false; return }
    refresh()
  }, [day, at, refresh])

  const [picked, setPicked] = useState<string | null>(null)
  // 切换交易日、回放时刻或视角时重置差异筛选与抽屉，避免跨上下文残留脏状态（#850）。
  useEffect(() => {
    setOnlyMismatches(false)
    setShowDiffTable(false)
    setPicked(null)
  }, [day, at, view])
  useEffect(() => {
    setHideBroken(false)
    setHighlight(null)
  }, [day, at])
  const fresh = <Freshness at={poll.fetchedAt} paused={poll.paused} onTogglePause={() => poll.setPaused(!poll.paused)} onRefresh={poll.refresh} error={poll.error} />
  const d = poll.data
  const mismatches = d?.available ? (d.mismatches ?? []) : []
  const mismatchBySymbol = useMemo(() => groupMismatchesBySymbol(mismatches), [mismatches])
  const isReplay = Boolean(d?.available && d.is_replay)
  const reconciled = Boolean(d?.available && (d.reconciled ?? (d.meta.reconciled_at && !d.meta.reconcile_error)))
  const canFinal = reconciled && !isReplay
  const dataMode: 'live' | 'final' = canFinal ? 'final' : 'live'
  const shown = view ?? dataMode
  const finalActive = shown === 'final' && canFinal
  const drawerSymbols = useMemo(() => {
    if (!d?.available) return []
    const set = new Set(Object.keys(d.cards ?? {}))
    if (finalActive) {
      for (const m of mismatches) set.add(m.symbol)
    }
    return [...set].sort()
  }, [d, finalActive, mismatches])
  if (!d) {
    return <><PageHead>{fresh}</PageHead>
      {poll.error ? <Hero s="bad" title="打板看板接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />}</>
  }
  const h = heroOf(d, new Date())
  const liveLabel = d.available && (d.mode !== 'live' || (d.schedule && !d.schedule.is_open)) ? '收盘实时' : '盘中实时'
  const concepts = d.available ? d.columns.filter((c) => c.sealed_count) : []
  const parsedAt = d.available ? parseLocal(d.at ?? null) : null
  const atBadge = d.available && parsedAt ? `${d.mode === 'live' ? '≈' : ''}${hms(parsedAt)}` : '时刻未知'
  const frameTag = isReplay
    ? '回放（不含收盘差异）'
    : finalActive
      ? '盘后定版'
      : d.available && d.mode === 'live'
        ? '盘中暂计'
        : reconciled ? '收盘快照' : '历史只读'
  const diffTableVisible = finalActive && mismatches.length > 0 && (onlyMismatches || showDiffTable)

  return (
    <>
      <PageHead>{fresh}</PageHead>
      {d.available && <DayControls data={d} urlDay={day} urlAt={at} />}
      <Hero {...h} subtitle={d.available && d.sentiment ? <>{h.subtitle}<br />{sentimentLine(d.sentiment, !!d.provisional)}</> : h.subtitle}
        kpis={d.available && d.sentiment ? sentimentKpis(d.sentiment, d.columns, !!d.provisional, d.cards) : undefined} />
      {d.available && <>
        <Panel title={shown === 'compare' ? '昨天的涨停，今天接上了吗？' : '今天的连板梯队'}
          info={shown === 'compare' ? EFFECT_INFO : '按连板高度分列，最高板在左、首板在右；非封板入选卡片拆分为“曾封后开（炸板）”、“触板未封”、“冲板（卡片）”三列。仅同时间、同范围、同定义可比；盘中回放帧不含收盘对账差异。ST 只认 stock_st 直取；北交所仅用于情绪。≈ 为 15 秒快照观测值（快照间极短暂封/开板可能未被观测）；集合竞价（09:15–09:25、14:57–15:00）期间盘口为虚拟参考量，不计封/开板，以 09:25 / 15:00 撮合结果为准；盘后与直取 limit_list_d 独立对账，差异仅标注不改写。'}
          extra={<div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
            <span data-testid="board-frame-badge" style={{ fontSize: 11, fontWeight: 500, color: p.muted, padding: '1px 6px', border: `1px solid ${p.border}`, borderRadius: 3 }}>
              {d.day} {atBadge} · {frameTag}
            </span>
            <Segmented size="small" value={shown} onChange={(v) => setSearch({ view: v === dataMode ? null : String(v) })}
              options={[{ value: 'live', label: liveLabel }, { value: 'final', label: '盘后定版' }, { value: 'compare', label: '昨日涨停今日表现' }]} />
            {shown !== 'compare' && <Select size="small" allowClear aria-label="按题材高亮" placeholder="按题材高亮" style={{ width: 140 }} value={highlight ?? undefined} onChange={(v) => setHighlight(v ?? null)}
              options={concepts.map((c) => ({ value: c.code, label: `${c.name}（${c.sealed_count}）` }))} />}
            {shown !== 'compare' && <label style={{ color: p.muted, fontSize: 12, display: 'inline-flex', alignItems: 'center', gap: 4 }}>隐藏非封板 <Switch size="small" checked={hideBroken} onChange={setHideBroken} /></label>}
            {finalActive && <label style={{ color: p.muted, fontSize: 12, display: 'inline-flex', alignItems: 'center', gap: 4 }}>只看差异 <Switch size="small" aria-label="只看差异" checked={onlyMismatches} onChange={setOnlyMismatches} /></label>}
          </div>}>
          {shown === 'compare' ? <CompareView data={d} onPick={setPicked} />
            : shown === 'final' && isReplay ? <div style={{ padding: '28px 0', textAlign: 'center', color: p.muted }}>
              <div style={{ color: p.head, fontSize: 15, marginBottom: 6 }}>当前为盘中回放帧（{d.day} {atBadge}）</div>
              <div style={{ fontSize: 12 }}>收盘对账差异对应当日收盘终态，不叠加到盘中回放帧；请切回最后一帧查看盘后定版，或留在回放观测视图。</div>
              <div style={{ marginTop: 12, display: 'inline-flex', gap: 12 }}>
                <button type="button" onClick={() => setSearch({ at: null, view: 'final' })} style={{ background: 'transparent', border: 'none', color: p.accent, cursor: 'pointer', padding: 0, textDecoration: 'underline' }}>切到最后一帧盘后定版</button>
                <button type="button" onClick={() => setSearch({ view: 'live' })} style={{ background: 'transparent', border: 'none', color: p.muted, cursor: 'pointer', padding: 0, textDecoration: 'underline' }}>查看当前回放观测</button>
              </div>
            </div>
            : shown === 'final' && !reconciled ? <div style={{ padding: '36px 0', textAlign: 'center', color: p.muted }}>
              <div style={{ color: p.head, fontSize: 15, marginBottom: 6 }}>这一天还没有盘后定版</div>
              <div style={{ fontSize: 12 }}>{d.meta.reconcile_error
                ? <>与直取 limit_list_d 对账失败：{d.meta.reconcile_error}</>
                : <>收盘后 limit_list_d 入库、与直取对账完成才有定版；定版前不拿盘中值冒充。</>}</div>
              <div style={{ marginTop: 12 }}><button type="button" onClick={() => setSearch({ view: null })} style={{ background: 'transparent', border: 'none', color: p.accent, cursor: 'pointer', padding: 0, textDecoration: 'underline' }}>回到{liveLabel}</button></div>
            </div>
            : <>
              {finalActive && (
                <div style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', justifyContent: 'space-between', gap: 8, fontSize: 12, color: p.muted, marginBottom: 6 }}>
                  <span>已与直取 limit_list_d 对账{d.mismatch_count ? `，${d.mismatch_count} 处不一致在卡片上以“≠ 直取”标出` : '，没有不一致'}。</span>
                  {mismatches.length > 0 && (
                    <Button size="small" type="link" style={{ padding: 0, height: 'auto', fontSize: 12 }} onClick={() => setShowDiffTable((v) => !v)}>
                      {diffTableVisible ? '收起字段对照' : `查看字段对照（${mismatches.length}）`}
                    </Button>
                  )}
                </div>
              )}
              {diffTableVisible && (
                <div data-testid="mismatch-table" style={{ marginBottom: 10 }}>
                  <Table size="small" pagination={false} rowKey={(r) => `${r.symbol}:${r.field}`} dataSource={mismatches} scroll={{ x: 'max-content' }} columns={[
                    { title: '股票', key: 'stock', render: (_, r) => (
                      <button type="button" onClick={() => setPicked(r.symbol)} style={{ background: 'transparent', border: 'none', color: p.accent, cursor: 'pointer', padding: 0, textAlign: 'left' }}>
                        {r.name || r.symbol} <span style={{ color: p.muted, fontSize: 11 }}>{r.symbol}</span>
                      </button>
                    ) },
                    { title: '差异字段', dataIndex: 'field', render: (f: string) => formatDiffField(f) },
                    { title: '快照观测值', dataIndex: 'observed', render: (v, r) => formatDiffValue(r.field, v) },
                    { title: '直取 limit_list_d', dataIndex: 'direct', render: (v, r) => <span style={{ color: p.bad }}>{formatDiffValue(r.field, v)}</span> },
                    { title: '梯队归属', dataIndex: 'in_cards', render: (ok: boolean) => <span style={{ color: ok ? p.muted : p.warn }}>{ok ? '在梯队中' : '未在当前梯队'}</span> },
                  ]} />
                </div>
              )}
              <HeightLadder data={d} onPick={setPicked} highlight={highlight} hideBroken={hideBroken} onlyMismatches={finalActive && onlyMismatches} basis={finalActive ? 'final' : 'live'} />
            </>}
        </Panel>
        <div className="qs-grid-32">
          <Panel title="什么时候封的板？" info="每个点一只股票的首封时间；空心 = 已炸板。选了题材时其他点变淡。">
            <SealScatter data={d} highlight={highlight} onPick={setPicked} />
          </Panel>
          <Panel title="近 20 日接力成功率" info="前一交易日连板数为 N 的股票中，当日连板数为 N+1 的比例；两端都取 warehouse limit_list_d 的直取连板数（不含 ST），按代码求交集。分母为 0 或当日缺 limit_list_d 时断开。收盘同步后才包含当天。">
            <RelayChart />
          </Panel>
        </div>
      </>}
      {d.available && d.day && <StockDrawer
        liveSnapshot={shown === 'live' && d.mode === 'live' && d.is_replay === false && !poll.error && !poll.loading
          && !q.has('day') && !q.has('at') && (q.size === 0 || q.size === 1 && rawView === 'live')
          && picked && d.cards?.[picked]?.symbol === picked ? d : undefined}
        canStudy={finalActive && !poll.loading && !poll.error
        && !q.has('at') && (!q.has('day') || rawDay === d.day)
        && [...q.keys()].every(k => q.getAll(k).length === 1 && (k === 'day' || k === 'view' && rawView === 'final'))}
        day={d.day} symbol={picked} symbols={drawerSymbols}
        card={picked ? d.cards?.[picked] : undefined}
        mismatches={finalActive && picked ? (mismatchBySymbol.get(picked) ?? []) : []}
        onPick={setPicked} onClose={() => setPicked(null)} />}
    </>
  )
}
