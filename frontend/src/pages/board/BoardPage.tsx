import { useCallback, useEffect, useRef, useState } from 'react'
import { Segmented, Select, Switch } from 'antd'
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
import './board.css'
import { StockDrawer } from './StockDrawer'

export const STALE_SECONDS = 45
const DAY = /^\d{4}-\d{2}-\d{2}$/
const TIME = /^\d{2}:\d{2}:\d{2}$/

export function heroOf(d: BoardData, now: Date): { s: Status; statusText?: string; title: string; subtitle: string } {
  if (!d.available) return { s: 'idle', title: d.message, subtitle: d.day ? `交易日 ${d.day}` : '' }
  const s = d.sentiment
  const title = s
    ? `涨停 ${s.sealed} · 跌停 ${s.limit_down} · 最高 ${s.max_height ?? '未知'} 板 · 封板率 ${pct(s.seal_rate) ?? '未知'}`
    : d.message
  const at = parseLocal(d.at ?? null)
  const reasons: string[] = []
  const meta = d.meta
  if (meta.concept_error) reasons.push(`题材维度不可用：${meta.concept_error}`)
  if (meta.heights_error) reasons.push(`昨日连板高度不可用：${meta.heights_error}`)
  const subtitle = [`交易日 ${d.day}`, at ? `快照 ${d.mode === 'live' ? '≈' : ''}${hms(at)}` : null, d.message, ...reasons].filter(Boolean).join(' · ')
  let st: Status, text: string
  if (d.mode === 'live') {
    const stale = !!d.schedule?.is_open && !!at && (now.getTime() - at.getTime()) / 1000 > STALE_SECONDS
    ;[st, text] = stale ? ['warn', '快照已过期'] : ['ok', '盘中 · 暂计']
  } else if (d.mode === 'final') {
    ;[st, text] = d.mismatch_count ? ['warn', `盘后定版 · ≠ 直取 ${d.mismatch_count} 处`] : ['ok', '盘后定版']
  } else {
    ;[st, text] = ['closed', '历史 · 只读']
  }
  if (reasons.length && st !== 'closed') st = 'warn'
  return { s: st, statusText: text, title, subtitle }
}

export function BoardPage() {
  const p = usePalette()
  const q = useSearch()
  const rawDay = q.get('day'), rawAt = q.get('at')
  const day = rawDay && DAY.test(rawDay) ? rawDay : null
  const at = day && rawAt && TIME.test(rawAt) ? rawAt : null
  // 原型三个切换项：实时 / 盘后定版 / 昨日涨停今日表现。接口一次只返回一种模式，与数据模式一致的一项画梯队
  const rawView = q.get('view')
  const view: 'live' | 'final' | 'compare' | null = rawView === 'compare' ? 'compare' : rawView === 'final' ? 'final' : rawView === 'live' ? 'live' : null
  const [highlight, setHighlight] = useState<string | null>(null)
  const [hideBroken, setHideBroken] = useState(false)

  const fetcher = useCallback((signal: AbortSignal) => fetchBoard(day, at, signal), [day, at])
  // 刷新节奏取决于最近一次数据：只有盘中实时视图续取；休市时 60 秒（§10）
  const [cadence, setCadence] = useState({ liveData: true, closed: false })
  const live = !day && !at && cadence.liveData
  const poll = usePolling(fetcher, { intervalMs: cadence.closed ? 60_000 : 15_000, minIntervalMs: 15_000, enabled: live })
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
  const fresh = <Freshness at={poll.fetchedAt} paused={poll.paused} onTogglePause={() => poll.setPaused(!poll.paused)} onRefresh={poll.refresh} error={poll.error} />
  const d = poll.data
  if (!d) {
    return <><PageHead>{fresh}</PageHead>
      {poll.error ? <Hero s="bad" title="打板看板接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />}</>
  }
  const h = heroOf(d, new Date())
  // 已与直取 limit_list_d 对账的日子可以在“收盘实时（快照观测）”与“盘后定版（叠加直取差异）”间切换；
  // 两种口径在同一份响应里：定版只是给观测卡片标出与直取不一致的字段，不改观测值。
  const reconciled = d.available && !!d.meta.reconciled_at && !d.meta.reconcile_error
  const dataMode: 'live' | 'final' = reconciled ? 'final' : 'live'
  const shown = view ?? dataMode
  const liveLabel = d.available && (d.mode !== 'live' || (d.schedule && !d.schedule.is_open)) ? '收盘实时' : '盘中实时'
  const concepts = d.available ? d.columns.filter((c) => c.sealed_count) : []
  return (
    <>
      <PageHead>{fresh}</PageHead>
      {d.available && <DayControls data={d} urlDay={day} urlAt={at} />}
      <Hero {...h} subtitle={d.available && d.sentiment ? <>{h.subtitle}<br />{sentimentLine(d.sentiment, !!d.provisional)}</> : h.subtitle}
        kpis={d.available && d.sentiment ? sentimentKpis(d.sentiment, d.columns, !!d.provisional) : undefined} />
      {d.available && <>
        <Panel title={shown === 'compare' ? '昨天的涨停，今天接上了吗？' : '今天的连板梯队'}
          info={shown === 'compare' ? EFFECT_INFO : '按连板高度分列，最高板在左、首板在右；炸板、触板、冲板单列在最后。每张卡片：首封时间、开板次数、当前涨幅；点击看分时与封板过程。ST 只认 stock_st 直取；北交所仅用于情绪。≈ 为 15 秒快照观测值。'}
          extra={<div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
            <Segmented size="small" value={shown} onChange={(v) => setSearch({ view: v === dataMode ? null : String(v) })}
              options={[{ value: 'live', label: liveLabel }, { value: 'final', label: '盘后定版' }, { value: 'compare', label: '昨日涨停今日表现' }]} />
            {shown !== 'compare' && <Select size="small" allowClear aria-label="按题材高亮" placeholder="按题材高亮" style={{ width: 140 }} value={highlight ?? undefined} onChange={(v) => setHighlight(v ?? null)}
              options={concepts.map((c) => ({ value: c.code, label: `${c.name}（${c.sealed_count}）` }))} />}
            {shown !== 'compare' && <label style={{ color: p.muted, fontSize: 12, display: 'inline-flex', alignItems: 'center', gap: 4 }}>隐藏炸板 <Switch size="small" checked={hideBroken} onChange={setHideBroken} /></label>}
          </div>}>
          {shown === 'compare' ? <CompareView data={d} onPick={setPicked} />
            : shown === 'final' && !reconciled ? <div style={{ padding: '36px 0', textAlign: 'center', color: p.muted }}>
              <div style={{ color: p.head, fontSize: 15, marginBottom: 6 }}>这一天还没有盘后定版</div>
              <div style={{ fontSize: 12 }}>{d.meta.reconcile_error
                ? <>与直取 limit_list_d 对账失败：{d.meta.reconcile_error}</>
                : <>收盘后 limit_list_d 入库、与直取对账完成才有定版；定版前不拿盘中值冒充。</>}</div>
              <div style={{ marginTop: 12 }}><button type="button" onClick={() => setSearch({ view: null })} style={{ background: 'transparent', border: 'none', color: p.accent, cursor: 'pointer', padding: 0, textDecoration: 'underline' }}>回到{liveLabel}</button></div>
            </div>
            : <>
              {shown === 'final' && <div style={{ fontSize: 12, color: p.muted, marginBottom: 6 }}>已与直取 limit_list_d 对账{d.mismatch_count ? `，${d.mismatch_count} 处不一致在卡片上以“≠ 直取”标出` : '，没有不一致'}。</div>}
              <HeightLadder data={d} onPick={setPicked} highlight={highlight} hideBroken={hideBroken} basis={shown === 'live' ? 'live' : 'final'} />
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
      {d.available && d.day && <StockDrawer day={d.day} symbol={picked} symbols={Object.keys(d.cards ?? {}).sort()}
        card={picked ? d.cards?.[picked] : undefined} onPick={setPicked} onClose={() => setPicked(null)} />}
    </>
  )
}
