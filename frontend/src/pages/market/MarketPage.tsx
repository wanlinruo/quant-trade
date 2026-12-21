import { Reading } from '../stock/journey'
import { useContext, useCallback, useMemo } from 'react'
import { Button, Result } from 'antd'
import { fetchBoardSentiment, type BoardSentimentLatest } from '../../api/board'
import { fetchMarket, type MarketOverview, type MarketSnapshot } from '../../api/market'
import { Freshness } from '../../page/Freshness'
import { Hero, type Kpi } from '../../page/Hero'
import { PageHead } from '../../page/PageHead'
import { EChart, type EChartsOption } from '../../page/EChart'
import { navigate } from '../../shell/router'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { Value } from '../../page/Value'
import { int, pct, signedPct, yi } from '../../page/format'
import { hms, parseLocal } from '../../shell/time'
import type { Palette } from '../../theme/palette'
import { usePalette } from '../../theme/context'
import type { Status } from '../../theme/status'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { CoverageTable } from './CoverageTable'
import { LimitCheck } from './LimitCheck'
import { TrendChart } from './TrendChart'
import { IndexIntradayChart } from '../../page/IndexIntradayChart'

const upDown = (p: Palette, v: number) => (v > 0 ? p.up : v < 0 ? p.down : p.muted)

function heroOf(d: MarketOverview, p: Palette, sent: BoardSentimentLatest | null) {
  const live = d.live
  const snap = live?.snapshot ?? null
  if (!snap) {
    const failed = !!d.errors.live
    return { s: (failed ? 'warn' : 'idle') as Status, statusText: undefined, title: failed ? '实时快照读取失败' : '无实时快照',
      subtitle: '行情网关未发布当日快照或未运行；近 60 日趋势仍按收盘后数据显示。', kpis: [] as Kpi[] }
  }
  const closed = d.schedule ? !d.schedule.is_open : false
  const s: Status = closed ? 'closed' : live!.stale ? 'warn' : 'ok'
  const statusText = closed ? '休市 · 最近快照' : live!.stale ? '已过期' : undefined
  const at = parseLocal(snap.published_at)
  const expected = snap.coverage?.expected ?? null
  return {
    s, statusText,
    title: <>涨停 <span style={{ color: p.up }}>{snap.limit_up_count}</span> · 跌停 <span style={{ color: p.down }}>{snap.limit_down_count}</span> · 上涨 {pct(snap.market_advance_ratio)}</>,
    subtitle: <>全市场快照 {snap.session} {at ? hms(at) : '时间未知'} · 有效 {int(snap.valid_stock_count)} / {expected === null ? '应有未知' : int(expected)} 只 ·
      中位涨幅 <span style={{ color: upDown(p, snap.market_median_return_1d) }}>{signedPct(snap.market_median_return_1d)}</span> · 缺涨跌停价 {snap.limit_price_missing_count}（不计入涨跌停）
      · 封板未知 涨 <Value v={snap.limit_up_unknown_count} why="旧生产者没有该口径（#647）" /> / 跌 <Value v={snap.limit_down_unknown_count} why="旧生产者没有该口径（#647）" /></>,
    kpis: kpisOf(snap, d, p, sent),
  }
}

/** 连板高度取打板看板最新快照（含 ST，≈ 观测值）；只在与市场快照同一交易日时显示，日期对不上不混用。 */
function heightKpi(s: MarketSnapshot, sent: BoardSentimentLatest | null): Kpi {
  const go = () => navigate('board')
  if (!sent) return { k: '连板高度', v: <Missing why="打板看板摘要加载中或不可读" />, onClick: go }
  if (!sent.available || !sent.sentiment) return { k: '连板高度', v: <Missing why={sent.message || '打板看板没有快照'} />, onClick: go }
  if (sent.day !== s.session) return { k: '连板高度', v: <Missing why={`打板看板最新快照是 ${sent.day ?? '未知日'}，与市场快照 ${s.session} 不是同一交易日`} />, onClick: go }
  const h = sent.sentiment.max_height
  const at = parseLocal(sent.sentiment.published_at)
  return { k: '连板高度', v: h == null ? <Missing why="打板看板快照未给出最高连板（昨日高度缺失）" /> : `${sent.mode === 'live' ? '≈' : ''}${h} 板`,
    sub: `打板看板 ${at ? hms(at) : ''}`.trim(), onClick: go }
}

const isValidRate = (v: number | null | undefined): v is number =>
  typeof v === 'number' && Number.isFinite(v) && v >= 0 && v <= 1

/** 前端 fail-closed 计数守卫（与后端 compute_limit_up_rates 共用同一不变量，兼容 N-1 旧后端缺 seal_rate）。 */
function resolveLimitUpRates(s: MarketSnapshot): { brokenRate: number | null; sealRate: number | null; uncomputableWhy: string } {
  const touched = s.touched_limit_up_count
  const limitUp = s.limit_up_count
  const broken = s.broken_board_count
  const countsOk = Number.isInteger(touched) && Number.isInteger(limitUp) && Number.isInteger(broken)
    && touched >= 0 && limitUp >= 0 && broken >= 0
  if (!countsOk || touched === 0 || limitUp > touched || broken > touched || limitUp + broken > touched) {
    return {
      brokenRate: null,
      sealRate: null,
      uncomputableWhy: countsOk && touched === 0 ? '零触板，分母为 0 不可算' : '快照计数异常，不可算',
    }
  }
  const brokenRate = isValidRate(s.broken_board_rate) ? s.broken_board_rate : null
  const sealRate = s.seal_rate === undefined
    ? limitUp / touched
    : isValidRate(s.seal_rate) ? s.seal_rate : null
  return { brokenRate, sealRate, uncomputableWhy: '快照计数异常，不可算' }
}

function kpisOf(s: MarketSnapshot, d: MarketOverview, p: Palette, sent: BoardSentimentLatest | null): Kpi[] {
  const sh = s.indices.find((x) => x.name.includes('上证')) ?? s.indices[0]
  // 较昨：取近 60 日情绪序列中快照日之前最近一个交易日的成交额（纯派生）
  const prev = (d.regime ?? []).findLast((x) => x.dt < s.session && x.market_total_money != null)
  const touched = s.touched_limit_up_count
  const { brokenRate, sealRate, uncomputableWhy } = resolveLimitUpRates(s)
  const unknownText = s.limit_up_unknown_count == null ? '未知' : String(s.limit_up_unknown_count)
  const rateSub = [
    `触板未封 ${s.broken_board_count} / 触板 ${touched}`,
    `封板未知 ${unknownText}`,
    sealRate != null ? `封板率 ${pct(sealRate)}` : '封板率 不可算',
  ].join(' · ')
  return [
    { k: sh?.name ?? '上证指数', v: sh ? sh.price.toFixed(2) : <Missing why="行情网关未发布指数快照" />, sub: sh ? <span style={{ color: upDown(p, sh.change_pct) }}>{signedPct(sh.change_pct)}</span> : undefined },
    { k: '两市成交', v: yi(s.market_total_money), sub: prev?.market_total_money ? `较昨 ${signedPct(s.market_total_money / prev.market_total_money - 1)}` : undefined },
    { k: '触板未封率', v: brokenRate != null ? pct(brokenRate) : <span data-testid="rate-uncomputable" title={uncomputableWhy} style={{ color: p.muted }}>不可算</span>, sub: rateSub },
    heightKpi(s, sent),
  ]
}

/** 原型“今天多数股票在涨还是跌？”：用快照直取的五个计数画柱（上涨含涨停、下跌含跌停，不相减）。 */
function Distribution({ snap, why }: { snap: MarketSnapshot; why?: string }) {
  const p = usePalette()
  const dist = snap.return_distribution
  const onChartClick = useCallback((raw: unknown) => {
    if ((raw as { name?: string }).name === '涨停') navigate('board')
  }, [])
  const option = useMemo<EChartsOption>(() => {
    if (dist) {
      // 网关同一次聚合的 11 档（#675）：合计 = 有效家数；涨停 / 跌停只计封板证据成立的
      const color = (k: string) => (k === 'limit_down' ? p.down : k === 'limit_up' ? p.up : k === 'flat' ? p.idle : undefined)
      return {
        grid: { left: 44, right: 8, top: 18, bottom: 28 }, tooltip: { trigger: 'axis' },
        xAxis: { type: 'category', data: dist.bins.map((b) => b.label), axisLabel: { interval: 0, fontSize: 10, hideOverlap: false } },
        yAxis: { type: 'value' },
        series: [{ type: 'bar', barWidth: '70%', label: { show: true, position: 'top', color: p.muted, fontSize: 10 },
          data: dist.bins.map((b) => ({ value: b.count, itemStyle: { color: color(b.kind) ?? ((b.upper ?? 1) <= 0 ? p.down : p.up), opacity: b.kind === 'range' ? 0.75 : 1, borderRadius: [2, 2, 0, 0] } })) }],
      }
    }
    const bars = [
      { k: '跌停', v: snap.limit_down_count, c: p.down }, { k: '下跌', v: snap.decline_count, c: p.down },
      { k: '平盘', v: snap.flat_count, c: p.idle }, { k: '上涨', v: snap.advance_count, c: p.up }, { k: '涨停', v: snap.limit_up_count, c: p.up },
    ]
    return {
      grid: { left: 44, right: 8, top: 18, bottom: 24 }, tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', data: bars.map((x) => x.k) }, yAxis: { type: 'value' },
      series: [{ type: 'bar', barWidth: '55%', label: { show: true, position: 'top', color: p.muted, fontSize: 11 },
        data: bars.map((x) => ({ value: x.v, itemStyle: { color: x.c, opacity: x.k === '涨停' || x.k === '跌停' ? 1 : 0.7 } })) }],
    }
  }, [dist, snap.limit_down_count, snap.decline_count, snap.flat_count, snap.advance_count, snap.limit_up_count, p])
  if (dist) {
    return <><EChart option={option} height={260} onClick={onChartClick} />
      <div data-testid="dist-total" style={{ fontSize: 11, color: p.muted }}>合计 {int(dist.sample_count)} 只 = 有效家数；按 现价 ÷ 昨收 − 1 分档，缺直取涨跌停价或封板未知的按涨跌幅归档。</div></>
  }
  return <><EChart option={option} height={260} onClick={onChartClick} />
    <div style={{ fontSize: 11, color: p.muted }}>上涨含涨停、下跌含跌停。涨跌幅分档：<Missing why={why ?? '行情快照没有涨跌幅分布（#675）'} /></div></>
}

export function MarketPage() {
  const p = usePalette()
  const reading = useContext(Reading)
  const poll = usePolling(fetchMarket, { suspended: reading, intervalMs: 5000, minIntervalMs: 15000 })
  // 打板看板摘要：后端复用看板 15 秒缓存，不另读库
  const sentPoll = usePolling(fetchBoardSentiment, { suspended: reading, intervalMs: 15000, minIntervalMs: 15000 })
  const fresh = <Freshness at={poll.fetchedAt} paused={poll.paused} onTogglePause={() => poll.setPaused(!poll.paused)} onRefresh={poll.refresh} error={poll.error} />
  const d = poll.data
  if (!d) {
    return <><PageHead>{fresh}</PageHead>{poll.error ? <Hero s="bad" title="市场接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />}</>
  }
  if (!d.enabled) {
    return <Result status="info" title="行情控制台未启用" subTitle="当前部署没有接入行情服务。" extra={<Button href="/market">打开现有页面 →</Button>} />
  }
  const h = heroOf(d, p, sentPoll.data ?? (sentPoll.error ? { schema_version: 1, available: false, message: `读取失败：${sentPoll.error}`, day: null, mode: null, sentiment: null } : null))
  const snap = d.live?.snapshot ?? null
  const others = (snap?.indices ?? []).filter((x) => !x.name.includes('上证'))
  return (
    <>
      <PageHead>{fresh}</PageHead>
      <Hero {...h} />
      <div className="qs-grid-32">
        <Panel title="大盘今天怎么走的？" info="上证指数分时：观察器按行情网关快照采样，约每 60 秒一点，缺采样处断开；虚线为昨收，上方红、下方绿。成交量需逐分钟成交，快照的累计成交额不对齐分钟边界，暂不画（#675 偏离）。不从当前价生成曲线。"
          extra={others.length ? <span style={{ display: 'inline-flex', gap: 10, fontSize: 12 }}>{others.map((x) => <span key={x.name}><span style={{ color: p.muted }}>{x.name}</span> <Num size={12}>{x.price.toFixed(2)}</Num> <Num size={12} color={upDown(p, x.change_pct)}>{signedPct(x.change_pct)}</Num></span>)}</span> : undefined}>
          {d.index_intraday
            ? <IndexIntradayChart data={d.index_intraday} height={260} />
            : <MissingBlock why={d.missing.index_intraday ?? '上证分时尚未采集'} issue={675} height={260} />}
        </Panel>
        <Panel title="今天多数股票在涨还是跌？" info="全市场有效股票的涨跌计数；涨停 / 跌停按 stk_limit 直取价判定，缺直取价的不计入并单列。">
          {snap ? <Distribution snap={snap} why={d.missing.return_distribution} /> : <MissingBlock why="没有实时快照" height={260} />}
        </Panel>
      </div>
      <Panel title="近 60 个交易日，短线情绪在升温还是降温？" info="数据来自 market_regime_daily：收盘后由直取日线纯派生；缺值的日子图上断开，不连线。">
        {d.regime === null
          ? <MissingBlock why="历史数据读取失败" height={360} />
          : d.regime.length === 0 ? <MissingBlock why="暂无历史数据" height={360} /> : <TrendChart rows={d.regime} />}
      </Panel>
      <div className="qs-grid-32">
        <Panel title="这份快照覆盖全了吗？" flush info="按市场列出应有 / 有效 / 缺失 / 无效与源时间范围。没有绑定股票池时“应有”记未知，不从返回结果反推。">
          <CoverageTable coverage={snap?.coverage ?? null} hasSnapshot={!!snap} />
        </Panel>
        <Panel title="涨停价核对通过了吗？" info="盘前 Tushare stk_limit 直取涨停价与 QMT 合约详情逐只核对，由行情网关发布（D-19）。">
          <LimitCheck check={d.limit_check} busy={poll.loading || !!poll.error} />
        </Panel>
      </div>
    </>
  )
}
