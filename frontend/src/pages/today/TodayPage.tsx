import { Result, Table } from 'antd'
import type { CustomSeriesRenderItem } from 'echarts'
import { useCallback, useMemo } from 'react'
import { fetchToday } from '../../api/today'
import type { TodayEvent, TodayPhase } from '../../api/contracts.gen'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { PageHead } from '../../page/PageHead'
import { Freshness } from '../../page/Freshness'
import { escapeHtml, pct } from '../../page/format'
import { usePolling } from '../../page/usePolling'
import { axisHm, dateTime } from '../../shell/time'
import { Link, navigate } from '../../shell/router'
import { usePalette } from '../../theme/context'
import type { Palette } from '../../theme/palette'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { Spark } from '../../ui/Spark'
import { StatusTag } from '../../ui/StatusTag'
import { IndexIntradayChart } from '../../page/IndexIntradayChart'
import { label, useTradingDay, yuan } from '../trading/common'

type PhaseState = TodayPhase['state']
const PHASE_STATUS: Record<PhaseState, 'ok' | 'warn' | 'bad' | 'running' | 'idle'> = {
  ok: 'ok', warning: 'warn', failed: 'bad', running: 'running', not_started: 'idle', not_due: 'idle', unknown: 'idle',
}
const PHASE_TEXT: Record<PhaseState, string> = { ok: '完成', warning: '警告', failed: '失败', running: '进行中', not_started: '未到', not_due: '无需执行', unknown: '未知' }
const phaseColor = (p: Palette, s: PhaseState) => s === 'ok' ? p.ok : s === 'warning' ? p.warn : s === 'failed' ? p.bad : s === 'running' ? p.info : p.idle
const hhmm = (iso: string | null) => iso ? dateTime(iso).slice(11, 16) : '—'
const md = (day: string) => day.slice(5)
const LINK_LABEL: Record<string, string> = {
  agent: '执行器网关', executor: 'QMT 客户端', market: '行情网关', redis_rtt: 'Redis 隧道',
  'live-core': 'live-core', watchdog: 'watchdog',
}

/** 阶段条：各段连成一条；进度 = 已完成 / 已记录（实际计数，不按时间推算）。 */
function PhaseStrip({ phases }: { phases: TodayPhase[] }) {
  const p = usePalette()
  return <div data-region="phases" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', marginBottom: 10 }}>
    {phases.map((x, i) => {
      const ratio = x.recorded ? x.completed / x.recorded : 0
      return <section key={x.id} data-testid="phase" style={{ background: p.panel, border: `1px solid ${p.border}`, borderLeftWidth: i ? 0 : 1, padding: '7px 12px',
        boxShadow: x.state === 'running' ? `inset 0 -2px 0 ${p.info}` : undefined }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
          <span style={{ color: p.head, fontWeight: 600 }}>{x.label}</span>
          <StatusTag s={PHASE_STATUS[x.state]} text={PHASE_TEXT[x.state]} />
        </div>
        <Num color={p.muted} size={11}>{x.time_label} · {x.recorded ? `${x.completed}/${x.recorded} 记录完成` : x.state === 'not_due' ? '休市' : '无运行记录'}</Num>
        {x.state !== 'not_due' && <div role="progressbar" aria-label={x.recorded ? `${x.label} 完成 ${x.completed}/${x.recorded}` : `${x.label} 无运行记录`} aria-valuenow={Math.round(ratio * 100)} aria-valuemin={0} aria-valuemax={100}
          style={{ height: 3, background: p.idle, borderRadius: 2, marginTop: 5 }}>
          <div style={{ height: 3, borderRadius: 2, background: phaseColor(p, x.state), width: `${Math.round(ratio * 100)}%` }} />
        </div>}
      </section>
    })}
  </div>
}

function EventList({ events, day, error }: { events: TodayEvent[]; day: string; error?: string }) {
  const p = usePalette()
  return <Table size="small" pagination={false} rowKey="event_key" showHeader={false} dataSource={events} locale={{ emptyText: error ?? '当日没有策略事件记录' }}
    onRow={() => clickableRowProps(() => navigate(`runs?day=${day}`))} columns={[
      { dataIndex: 'scheduled_at', width: 56, render: (v, x) => <Num color={p.muted}>{hhmm(v ?? x.started_at)}</Num> },
      { dataIndex: 'phase', render: (v, x) => <div><div style={{ color: p.head }}>{label(v)}</div>
        {(x.detail || x.summary) && <div style={{ color: p.muted, fontSize: 11 }}>{x.detail || x.summary}</div>}</div> },
      { dataIndex: 'state', width: 72, align: 'right', render: (v) => <StatusTag s={v === 'completed' ? 'ok' : 'bad'} text={v === 'completed' ? '完成' : '失败'} /> },
    ]} />
}

export function TodayPage() {
  const day = useTradingDay()
  return <TodaySession key={day} day={day} />
}

function TodaySession({ day }: { day: string | null }) {
  const p = usePalette()
  const fetcher = useCallback((s: AbortSignal) => fetchToday(day, s), [day])
  const poll = usePolling(fetcher, { intervalMs: 15_000, minIntervalMs: 15_000, enabled: !day })
  const { data, error } = poll
  const fresh = <Freshness timeLabel="页面刷新" at={poll.fetchedAt} paused={poll.paused} onTogglePause={() => poll.setPaused(!poll.paused)} onRefresh={poll.refresh} error={data ? poll.error : null} />

  /** 链路状态时间轴：保留真实首尾、状态变化与至多每两分钟一个实际样本；没有采样就留空。 */
  const linkTimeline = useMemo<EChartsOption | null>(() => {
    if (!data?.enabled) return null
    const links = data.links.filter((x) => x.points.length)
    if (!links.length) return null
    const points = links.flatMap((link, row) => link.points.map((pt) => ({
      value: [row, Date.parse(pt.sampled_at)], pt, link: link.source,
      itemStyle: { color: pt.fresh == null ? p.muted : pt.fresh ? p.ok : p.bad },
    })))
    const renderItem: CustomSeriesRenderItem = (_params, api) => {
      const c = api.coord([api.value(1), api.value(0)])
      const h = (api.size!([0, 1]) as number[])[1] * 0.6
      return { type: 'rect', shape: { x: c[0] - 1, y: c[1] - h / 2, width: 2, height: h }, style: api.style() }
    }
    return {
      animation: false,
      grid: { left: 150, right: 12, top: 6, bottom: 24 },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => {
        const x = (raw as { data: typeof points[number] }).data
        return `<b>${escapeHtml(LINK_LABEL[x.link] ?? x.link)}</b><br/>${escapeHtml(dateTime(x.pt.sampled_at))} · ${x.pt.fresh == null ? '未知' : x.pt.fresh ? '新鲜' : '异常'}${x.pt.age_seconds == null ? '' : `<br/>年龄 ${x.pt.age_seconds.toFixed(1)}s / 阈值 ${x.pt.threshold_seconds?.toFixed(1) ?? '—'}s`}`
      } },
      xAxis: { type: 'time', axisLabel: { color: p.muted, formatter: axisHm }, axisLine: { lineStyle: { color: p.border } }, splitLine: { show: false } },
      yAxis: { type: 'category', inverse: true, data: links.map((l) => {
        const last = l.points.at(-1)!
        return `${LINK_LABEL[l.source] ?? l.source} · ${last.fresh == null ? '未知' : last.fresh ? '新鲜' : '异常'}`
      }), axisLabel: { color: p.text, width: 140, overflow: 'truncate' }, axisTick: { show: false }, axisLine: { show: false } },
      series: [{ type: 'custom', renderItem, encode: { x: 1, y: 0 }, data: points }],
    }
  }, [data, p])

  if (!data) return <><PageHead>{fresh}</PageHead><Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} /></>
  if (!data.enabled) return <><PageHead>{fresh}</PageHead><Result status="info" title="今日运行数据源未配置" /></>
  if (day && data.day !== day) return <><PageHead>{fresh}</PageHead><Hero s="warn" title="响应日期与查看日不符" /></>
  const d = data
  // 旧版接口没有快照日期，不能把查看日或刷新时间当作行情事实日。
  const accountAt = dateTime(d.kpis.account_at)
  const sameAccountDay = accountAt.slice(0, 10) === d.day
  const sameSession = d.market_session === d.day
  const calendar = d.is_trading_day == null ? '交易日历未知' : d.is_trading_day ? '交易日' : '休市'
  const marketGap = d.missing.market ?? (sameSession ? '快照未记录该指标' : '未取得查看日的行情快照')
  const intraday = d.index_intraday?.session === d.day ? d.index_intraday : null
  const concernState = d.concerns.some((x) => x.severity === 'critical') ? 'bad'
    : d.concerns.some((x) => x.severity === 'warning' || x.severity === 'unknown') ? 'warn' : null
  const hero = d.state === 'reduce_only' ? 'bad' : concernState ?? (d.state === 'running' ? 'running' : d.state === 'unknown' ? 'warn' : 'idle')
  const s = d.sentiment.filter((row) => row.day <= d.day)
  const prev = s.length > 1 ? s[s.length - 2] : null
  const last = s.at(-1) ?? null
  const lastIndex = intraday?.points.at(-1) ?? null
  const ageSeries = d.links.flatMap((l) => l.points).sort((a, b) => a.sampled_at.localeCompare(b.sampled_at)).map((x) => x.age_seconds)
  const target = (page: string) => day && ['alerts', 'orders', 'runs', 'live', 'board'].includes(page)
    ? `${page}?day=${day}` : page
  const concerns = d.concerns.length ? <span data-testid="hero-concerns" style={{ display: 'inline-flex', flexWrap: 'wrap', gap: '2px 14px', marginTop: 2 }}>
    {d.concerns.map((x) => {
      const meta = [x.source ? `来源 ${x.source}` : null, x.at ? hhmm(x.at) : null].filter(Boolean).join(' ')
      const snap = x.snapshot_note ? `${x.snapshot_note}${x.snapshot_at ? ` @ ${hhmm(x.snapshot_at)}` : ''}` : null
      return <Link key={x.id} to={target(x.page)} style={{ color: x.severity === 'critical' ? p.bad : x.severity === 'warning' ? p.warn : p.muted }}>
        {x.severity === 'critical' ? '✕' : x.severity === 'warning' ? '▲' : '○'} {x.label}{x.detail ? ` · ${x.detail}` : ''}{meta ? `（${meta}）` : ''}{snap ? ` · ${snap}` : ''}</Link>
    })}
  </span> : null
  const sentimentRows = [
    { k: '涨停家数', v: last?.limit_up, prev: prev?.limit_up, series: s.map((x) => x.limit_up), color: p.up, fmt: (v: number) => String(v) },
    { k: '跌停家数', v: last?.limit_down, prev: prev?.limit_down, series: s.map((x) => x.limit_down), color: p.down, fmt: (v: number) => String(v) },
    { k: '炸板率', v: last?.broken_board_ratio, prev: prev?.broken_board_ratio, series: s.map((x) => x.broken_board_ratio), color: p.warn, fmt: (v: number) => pct(v) ?? '—' },
    { k: '昨涨停今日', v: last?.prior_limitup_return_ratio, prev: prev?.prior_limitup_return_ratio, series: s.map((x) => x.prior_limitup_return_ratio), color: p.info, fmt: (v: number) => pct(v) ?? '—' },
  ]

  const touched = d.kpis.touched_limit_up
  const broken = d.kpis.broken_board
  const unknown = d.kpis.limit_up_unknown
  const sealSub = !sameSession
    ? undefined
    : touched === 0
      ? `封板率 不可算（零触板） · 封板未知 ${unknown == null ? '未知' : unknown}`
      : touched != null && d.kpis.seal_ratio == null
        ? `封板率 不可算（计数异常） · 触板未封 ${broken ?? '未知'} / 触板 ${touched}`
        : d.kpis.seal_ratio != null
          ? [
            `封板率 ${pct(d.kpis.seal_ratio)}`,
            touched != null && broken != null ? `触板未封 ${broken} / 触板 ${touched}` : null,
            touched != null ? `封板未知 ${unknown == null ? '未知' : unknown}` : null,
          ].filter(Boolean).join(' · ')
          : undefined

  const hasOrderConcern = d.concerns.some((x) => x.id.startsWith('orders:'))
  return <>
    <PageHead>{fresh}</PageHead>
    <Hero s={hero} title={`${d.title}${d.concerns.length ? ` · ${d.concerns.length} 项需要留意` : ''}`}
      subtitle={<>查看日 {d.day} · {calendar}{d.missing.calendar && `（${d.missing.calendar}）`}<br />
        {d.market_session ? `行情快照日 ${d.market_session} · 发布 ${dateTime(d.market_published_at)} · 指数源行情事实日未知` : '快照日及行情事实日未知'}
        {!sameSession && ` · ${marketGap}`}{d.missing.orders && !hasOrderConcern && ` · ${d.missing.orders}（未核查未知委托）`}{day && ' · 顶栏风险为当前状态'}{concerns && <br />}{concerns}</>}
      kpis={[{ k: '账户总资产', v: !sameAccountDay || d.kpis.account_total == null ? <Missing why={d.missing.live ?? '缺少查看日的账户观测'} /> : yuan(d.kpis.account_total), sub: `观测 ${accountAt}`, onClick: () => navigate(target('live')) },
        { k: (sameSession && d.kpis.index_name) || '上证指数', v: sameSession && d.kpis.index_price != null ? d.kpis.index_price : <Missing why={marketGap} />, sub: !sameSession || d.kpis.index_change_ratio == null ? undefined : pct(d.kpis.index_change_ratio), onClick: () => navigate('market') },
        { k: '涨停 / 跌停', v: !sameSession || d.kpis.limit_up == null || d.kpis.limit_down == null ? <Missing why={marketGap} /> : `${d.kpis.limit_up} / ${d.kpis.limit_down}`, sub: sealSub, onClick: () => navigate(target('board')),
          spark: sameSession && s.length > 1 ? s.map((x) => x.limit_up) : undefined, sparkColor: p.up },
        { k: '链路心跳', v: d.kpis.link_max_age_seconds == null ? <Missing why={d.missing.links ?? '未采样'} /> : `${d.kpis.link_max_age_seconds.toFixed(1)}s`, sub: d.kpis.link_total == null ? undefined : `${d.kpis.link_fresh}/${d.kpis.link_total} 新鲜`, onClick: () => navigate('nodes'),
          spark: ageSeries.length > 1 ? ageSeries : undefined, sparkColor: p.ok }]} />
    <PhaseStrip phases={d.phases} />
    <div className="qs-grid-21">
      <Panel title={day ? `${d.day} 大盘分时` : '大盘今天怎么走的？'} info="上证指数分时：按行情快照约每 60 秒采样，交易时间轴折叠午休，真实缺采样处断开；虚线为昨收，竖线为真实策略事件时刻。缺失时不从当前价生成曲线。"
        extra={lastIndex ? <span style={{ color: p.muted, fontSize: 12 }}>{hhmm(lastIndex.at)} · <Num size={12} weight={600} color={p.head}>{lastIndex.price.toFixed(3)}</Num> · <span style={{ color: lastIndex.change_pct >= 0 ? p.up : p.down }}>{pct(lastIndex.change_pct)}</span></span> : undefined}>
        {intraday
          ? <IndexIntradayChart data={intraday} height={290} events={d.events.flatMap((event) => {
            const at = event.started_at ?? event.scheduled_at
            return at ? [{ at, label: `${hhmm(at)} ${label(event.phase)}` }] : []
          })} />
          : d.index_not_due ? <div style={{ height: 290, display: 'grid', placeItems: 'center', color: p.muted }}>休市，无需采样</div>
          : <MissingBlock why={d.missing.index_intraday ?? '上证分时尚未采集'} issue={675} height={290} />}
      </Panel>
      <Panel title="策略事件按时完成了吗？" flush info="当日策略事件；点击进入运行记录查看同日证据。"
        extra={<span style={{ color: p.muted, fontSize: 12 }}>{d.missing.runs ?? `${d.events.filter((x) => x.state === 'completed').length} / ${d.events.length} 完成`}</span>}>
        <EventList events={d.events} day={d.day} error={d.missing.runs} />
      </Panel>
    </div>
    <div className="qs-grid-21">
      <Panel title="交易链路一直在线吗？" info="保留首尾、状态变化和至多每 2 分钟一个真实采样：绿 = 新鲜，红 = 异常，灰 = 未知；没有采样的时段留空，不推断在线。来源：health-observer。">
        {linkTimeline ? <div data-testid="link-timeline" style={{ minWidth: 520 }}><EChart option={linkTimeline} height={Math.max(140, d.links.length * 32 + 40)} /></div>
          : <MissingBlock why={d.missing.links ?? '当日没有链路采样'} height={196} />}
      </Panel>
      <Panel title="短线情绪热不热？" info="近 20 个交易日的直取 / 既有纯派生定版字段；不合成未定义的“情绪温度”，也不拿上一交易日定版冒充今日盘中值。" extra={<span style={{ color: p.muted, fontSize: 12 }}>{last ? `截至 ${md(last.day)} 定版 · ` : ''}近 {s.length} 日</span>}>
        {s.length ? <div style={{ display: 'grid', gap: 10 }}>
          {sentimentRows.map((r) => <div key={r.k} data-testid="sentiment-row" style={{ display: 'grid', gridTemplateColumns: '78px 72px minmax(0, 1fr)', alignItems: 'center', gap: 8 }}>
            <span style={{ color: p.muted, fontSize: 12 }}>{r.k}</span>
            <div><Num size={15} weight={600} color={p.head}>{r.v == null ? '—' : r.fmt(r.v)}</Num>
              <div style={{ color: p.muted, fontSize: 11 }}>{prev == null ? '前值 —' : `${md(prev.day)} ${r.prev == null ? '—' : r.fmt(r.prev)}`}</div></div>
            <Spark data={r.series} color={r.color} height={30} label={`${r.k}近 ${s.length} 日`} />
          </div>)}
        </div> : <Missing why={d.missing.sentiment ?? '没有查看日或此前的情绪记录'} />}
      </Panel>
    </div>
  </>
}
