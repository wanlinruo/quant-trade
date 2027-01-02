import { useEffect, useState, type CSSProperties } from 'react'
import { Button, Drawer, Spin } from 'antd'
import { fetchKplWorkbench, type AiluBook } from '../../api/ailu'
import type { KplCandidate, KplWorkbench } from '../../api/contracts.gen'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { goTo, setSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { KplEntry, EntryRules, isFinalist } from './KplEntry'
import { KplAcceptance, KplExit, ExitRules } from './KplResearch'
import { MarketReview, MinuteChart, useMetrics } from './KplReview'
import './kpl.css'

const tabs = {
  'kpl-overview': '策略总览', 'kpl-selection': '选股中心', 'kpl-entry': '入场研究',
  'kpl-exit': '退出研究', 'kpl-acceptance': '策略验收',
}
type View = keyof typeof tabs
const isView = (view: string | null): view is View => view !== null && Object.hasOwn(tabs, view)
const times = ['09:32', '09:35', '09:40', '09:45', '10:00', '14:30', '14:55', '14:57', '15:00']
const clocks = ['09:25', ...times.slice(0, 6), '14:45', ...times.slice(6)]
const books = { expanded: '扩大池', zt_only: '原涨停池' }
const stages = { missing: '缺证', premarket: '盘前名单', intraday: '盘中留存', radar: '盘后雷达重算' }
const regimes = { strong: '强势', neutral: '中性', frozen: '冰点', unknown: '缺证' }
const status = { buy: '入选', wait: '候补', drop: '剔除' }
const steps = ['监控池', '静态量比', '竞价微观', '主线与人气', '最终入选']
const pct = (n: number | null | undefined) => n == null ? '—' : n.toFixed(2) + '%'
const at = (stamp: string | null) => stamp?.slice(11, 19) ?? '—'
const latest = () => goTo('ailu', { view: 'kpl-overview' })

export function KplWorkbenchPage({ query }: { query: URLSearchParams }) {
  const [group, choose] = useState('A')
  const [method, setMethod] = useState('X0')
  // 最新归档补齐 URL 日期会重新挂载 Archive，早尾选择绑定已核验的实际日期和截止。
  const [earlyKey, setEarlyKey] = useState<string | null>(null)
  const view = query.get('view')
  const book = query.get('book') ?? 'expanded'
  const day = query.get('session')
  const cutoff = query.get('cutoff')
  const stock = query.get('stock')
  const fields = ['view', 'session', 'cutoff', 'book', 'stock']
  if (!isView(view)
    || (book !== 'expanded' && book !== 'zt_only')
    || [...query.keys()].some(k => !fields.includes(k) || query.getAll(k).length > 1)
    || (cutoff !== null && !day)) {
    return <Panel title="工作台查询参数冲突"><Button onClick={latest}>回到最新记录</Button></Panel>
  }
  return <Archive key={JSON.stringify([day, cutoff, book])} {...{ day, cutoff, book, stock, view, group, choose, method, setMethod, earlyKey, setEarlyKey }} />
}

function Archive({ day, cutoff, book, stock, view, group, choose, method, setMethod, earlyKey, setEarlyKey }: {
  day: string | null; cutoff: string | null; book: AiluBook; stock: string | null
  group: string; choose(id: string): void
  method: string; setMethod(id: string): void
  earlyKey: string | null; setEarlyKey(key: string | null): void
  view: View
}) {
  const { data, error, refresh } = useFetch(signal => fetchKplWorkbench(day, cutoff, book, signal), [day, cutoff, book])
  const p = usePalette()
  const [now, setNow] = useState(() => dateTime(new Date().toISOString()))
  const syncClock = () => setNow(dateTime(new Date().toISOString()))
  const [help, setHelp] = useState<string | null>(null)
  const [lateSymbol, chooseLate] = useState<string | null>(null)
  const [period, setPeriod] = useState('成立以来')
  const entry = view === 'kpl-entry'
  const eligible = view === 'kpl-overview' || view === 'kpl-selection'
    || data?.candidates?.some(r => r.symbol === stock && isFinalist(r))
  const selected = stock && data?.pool?.includes(stock) && eligible ? stock : null
  const address = location.pathname + location.search
  const current = new URLSearchParams(location.search)
  const matches = current.get('view') === view && current.get('session') === day && current.get('cutoff') === cutoff
    && (current.get('book') ?? 'expanded') === book && current.get('stock') === stock
  useEffect(() => {
    // 只清当前工作台地址中的无效选择，保留后台挂载来源页时不得改写其他页面。
    if (data && stock !== null && !selected && matches && location.pathname === '/app/ailu'
      && location.pathname + location.search === address) {
      setSearch({ stock: null }, { replace: true })
    }
  }, [data, stock, selected, address, matches])

  if (!data) return error
    ? <Panel title="工作台归档暂不可用"><p role="alert">{error}</p>
        <form className="kp-bar" onSubmit={e => {
          e.preventDefault()
          const form = new FormData(e.currentTarget)
          const session = String(form.get('session'))
          const time = String(form.get('cutoff'))
          const next = !time ? null : time.length === 5 ? time + ':00' : time
          if (session === day && next === cutoff) refresh()
          else setSearch({ session, cutoff: next, stock: null })
        }}>
          <label>交易日 <input type="date" required name="session" defaultValue={day ?? ''} /></label>
          <label>上海截止时间 <input type="time" step="1" name="cutoff" defaultValue={cutoff ?? ''} /></label>
          <Button htmlType="submit">重新查询</Button>
        </form>
        <Button onClick={refresh}>重试</Button> <Button onClick={latest}>回到最新记录</Button></Panel>
    : <Spin aria-label="读取工作台归档" />
  const clock = at(data.cutoff)
  // 历史日默认读取完整日终归档。显式 15:00:00 仍严格排除同秒和盘后重建。
  const daily = cutoff === null && clock === '23:59:59'
  const archiveKey = data.cutoff + '/' + data.book
  const early = earlyKey === archiveKey
  const tail = view === 'kpl-selection' && clock >= '14:30:00' && !(data.review && (early || selected))
  // 仅用于禁用尚未到达的选项，最终截止校验由归档接口执行。
  const future = (time: string) => data.session + ' ' + time > now
  const change = (updates: Record<string, string | null>) => {
    setSearch({ session: data.session, cutoff: daily ? null : clock, book, stock: selected, ...updates })
  }
  const morning = (symbol: string | null) => {
    setEarlyKey(data.review ? archiveKey : null)
    change({ view: 'kpl-selection', stock: symbol,
      ...(!data.review && clock >= '14:30:00' ? { cutoff: '09:35:00' } : {}) })
  }
  const rules = entry ? ['入场规则'] : view === 'kpl-exit' ? ['退出规则']
    : view === 'kpl-acceptance' ? ['验收口径'] : ['判定依据', '进出规则']
  const s = data.sentiment
  const n = data.candidates?.filter(r => r.status === 'buy').length
  const wait = data.candidates?.filter(r => r.status === 'wait').length
  const cap = s ? Math.round(s.max_exposure * 100) + '%' : '缺证'
  const conclusion = n == null ? data.pool ? '仅有盘前名单' : '当日名单缺证'
    : s?.regime === 'frozen' ? '冰点拦截 · 无入选' : `入选 ${n} 只 · 候补 ${wait} 只`
  return <div className="kpl-desk" data-region="kpl-workbench" style={{
    '--kp-line': p.border, '--kp-soft': p.panel2, '--kp-bg': p.panel, '--kp-fg': p.text, '--kp-head': p.head,
    '--kp-muted': p.muted, '--kp-action': p.line, '--kp-accent': p.accent, '--kp-warn': p.warn,
  } as CSSProperties}>
    <div className="kp-bar kp-controls">
      <nav aria-label="工作台页面">
        {Object.entries(tabs).map(([key, label]) =>
          <button key={key} aria-pressed={view === key} onClick={() => change({ view: key })}>{label}</button>)}
      </nav>
      <label title="换日会清除旧截止和选股，历史日默认查看日终归档">手动回看 <input type="date" aria-label="交易日" value={data.session} onChange={e => {
        if (e.target.value) change({ session: e.target.value, cutoff: null, stock: null })
      }} /></label>
      <select aria-label="观察时点" onFocus={syncClock} onPointerDown={syncClock} value={daily ? 'daily' : clock}
        onChange={e => change({ cutoff: e.target.value === 'daily' ? null : e.target.value, stock: null })}>
        {!daily && !clocks.some(t => t + ':00' === clock) && <option disabled value={clock}>{clock}</option>}
        {clocks.map(t => <option key={t} disabled={future(t + ':00')} value={t + ':00'}>{t}{t === '15:00' && ' 收盘复核'}</option>)}
        {!future('23:59:59') && <option value="daily">15:00 收盘复核 · 日终归档</option>}
      </select>
      {view === 'kpl-acceptance' && <label>统计区间 <select aria-label="统计区间" value={period} onChange={e => setPeriod(e.target.value)}>
        <option>成立以来</option>{[5, 20, 60, 120, 250].map(n => <option key={n}>近 {n} 日</option>)}
      </select></label>}
      {rules.map(rule => <button key={rule} onClick={() => setHelp(rule)}>{rule}</button>)}
    </div>
    {view === 'kpl-exit' ? <KplExit {...{ data, group, choose, method, setMethod }} stock={selected}
      review={() => change({ view: 'kpl-entry' })} />
      : view === 'kpl-acceptance' ? <KplAcceptance {...{ data, group, choose, method, setMethod, period }} navigate={view => change({ view })} />
      : entry ? <KplEntry {...{ lateSymbol, chooseLate }} data={data} source={stages[data.stage]} stock={selected} group={group} choose={choose}
      select={symbol => change({ stock: symbol })} review={late => {
        if (!late) return morning(selected)
        setEarlyKey(null)
        setSearch({ view: 'kpl-selection', stock: null })
      }} />
      : <>
        {data.review && view === 'kpl-selection' && <div className="kp-bar kp-quick">
          <button aria-pressed={!tail} onClick={() => morning(null)}>早盘竞价</button>
          <button aria-pressed={tail} onClick={() => { setEarlyKey(null); change({ stock: null }) }}>尾盘终筛</button>
          <small>{data.review.source} · 当日涨幅、近 15 分与成交额均截至 15:00</small>
        </div>}
        {!tail && <Hero s={n == null ? 'warn' : 'idle'} statusText={stages[data.stage]} title={conclusion}
          subtitle={data.message} kpis={[
            { k: 'T−1 情绪', v: s ? regimes[s.regime] : '缺证', sub: s ? `跌停 ${s.n_dt} 家 · 涨停 ${s.n_zt} 家` : data.prev_day ?? '无前序日期' },
            { k: '回看截止', v: clock, sub: data.session + ' · 不含同秒' },
            { k: '原策略仓位上限', v: cap, sub: '实际可用金额未知', color: p.accent },
            { k: books[book] + '入选', v: `${n ?? '缺证'} / ${data.pool?.length ?? '缺证'}`, sub: '查看选股中心 ↗',
              onClick: () => morning(null) },
          ]} />}
        {tail ? <TailResults data={data} back={morning} initial={lateSymbol} />
          : view === 'kpl-selection' ? <Selection data={data} stock={selected} rejected={stock !== null && !selected} pick={morning} />
          : <Overview data={data} stock={selected} pick={morning} />}
      </>}
    <footer className="kp-caption">
      <span>只读归档 · 上海时间 {clock} 前 · 入选不代表成交</span>
      <select aria-label="影子账本" value={book} onChange={e => change({ book: e.target.value })}>
        {Object.entries(books).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
      </select>
      <button className="kp-link" onClick={() => goTo('ailu', { book, ...(day ? { day } : {}) })}>返回 AI 涨停</button>
    </footer>
    <Drawer title={help} open={help !== null} onClose={() => setHelp(null)}>
      {help === '入场规则' ? <EntryRules /> : help === '退出规则' ? <ExitRules /> : help === '验收口径' ?
        <p>五组入场与五种退出法交叉比较，以 A–X0 为参照。统计区间用于净值曲线与区间收益，累计排名不随区间变化。缺少独立结算账本时不计算收益或排名。#971</p> :
      help === '进出规则' ? <>
        <p>早盘依次核对监控池、静态量比、竞价微观、主线与人气和最终入选。候补不计入入选。</p>
        <p>尾盘单独核对 14:30 冻结与 14:45 终筛。入场研究按组展示规则，缺少执行账本时无法推定买入、退出或收益。#971</p>
      </> : <>
      <p>原策略仓位上限来自前一交易日情绪分档。竞价主题评分不能用于判断盘中涨幅占比。</p>
      <p>交易日与截止时间均用上海时间，只展示严格早于截止秒的记录。切换账本会重新核验当日成员。</p>
      <p>盘前名单按当日冻结链核对。盘中记录只保留一份，没有冻结链标识，不能恢复覆盖前版本或证明策略实收。盘后雷达单独重算，不用于回填盘中。</p>
      <p>缺证表示缺少可核验的输入，0 只表示有完整的筛选记录且无人入选。档案没有当日名称时只显示证券代码。</p>
      <p>工作台不连接交易。入场、退出和验收尚未接入正式账本。旧数据见 AI 涨停，筛选记录不等于模拟委托、成交或账户结算。</p>
      </>}
    </Drawer>
  </div>
}

type Pane = { data: KplWorkbench; stock: string | null; pick(symbol: string): void }

const money = (amount: number) => amount.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })

function ShadowBalance({ data, pick }: Pick<Pane, 'data' | 'pick'>) {
  const balance = data.stage === 'radar' ? data.shadow_balance : null
  return <details key={data.session + data.cutoff + data.book} className="kp-balance">
    <summary>原策略影子日结 · {books[data.book]}　{balance
      ? `账面相符 · 总权益 ¥${money(balance.total_equity)}`
      : '缺证 · 截止前未取得相符的雷达与日结状态（#971）'}</summary>
    <p className="kp-note">{data.session} · 上海时间 {at(data.cutoff)} 前。仅核对同日账面数据，无法证明两份归档来自同一次执行或发生了实际成交。新版五组验收仍缺执行回执（#971）。</p>
    {balance && <>
      <div className="kp-pair">
        <span>现金 <b>¥{money(balance.cash)}</b></span>
        <span>持仓估值 <b>¥{money(balance.market_value)}</b></span>
        <span>总权益 <strong>¥{money(balance.total_equity)}</strong></span>
      </div>
      <div className="kp-pair">
        <span>期初 100 万元 · 累计收益率 <b>{(balance.cum_return * 100).toFixed(4)}%</b></span>
        <span>已结算 {balance.settled_days} 日 · 累计平仓 {balance.closed_trades} 笔</span>
      </div>
      {balance.positions.length === 0 ? <p>日结空仓</p> : balance.positions.map(row =>
        <div className="kp-pair" key={row.symbol}>
          <b>{row.symbol}</b>
          <span>{row.buy_date} 买入 · {row.qty.toLocaleString('zh-CN')} 股</span>
          <span>均价 {row.avg_cost.toFixed(4)} · 账面估值单价 {row.last_price.toFixed(4)}</span>
          <b>¥{money(row.market_value)}</b>
          {data.candidates?.some(r => r.symbol === row.symbol)
            ? <button className="kp-link" onClick={() => pick(row.symbol)}>查 {data.session} 筛选 ↗</button>
            : <span className="kp-note">当日池外</span>}
        </div>)}
      <p className="kp-note">估值按影子账留存单价复算，可能沿用成本。累计平仓笔数仅比对两份记录，未逐笔核对历史成交。</p>
    </>}
  </details>
}

function Overview({ data, stock, pick }: Pane) {
  const [focus, setFocus] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  const [all, setAll] = useState(false)
  const [budget, setBudget] = useState(false)
  const s = data.sentiment
  if (data.review) return <>
    <MarketReview review={data.review} pick={pick} />
    <ShadowBalance data={data} pick={pick} />
  </>
  const ranked = [...(data.themes ?? [])].sort((a, b) => b.score - a.score)
  const high = ranked.at(0)?.score
  const low = ranked.at(-1)?.score
  const query = search.trim().toUpperCase()
  const matches = ranked.filter(t => [t.name, t.code].some(value => value.toUpperCase().includes(query)))
  const tiles = all || query || matches.length <= 20 ? matches : [...matches.slice(0, 10), ...matches.slice(-10)]
  const leaders = focus ? matches.filter(t => t.code === focus) : matches.slice(0, 5)
  return <>
    <div className="kp-grid">
      <Panel title="全市场情绪 · 涨跌广度" region="kpl-breadth" extra={<span className="kp-note">截至 {at(data.cutoff)} 前</span>}>
        <div className="kp-legend"><span>高于竞价 —</span><span>低于竞价 —</span></div>
        <div className="kp-axis" role="img" aria-label="九时点涨跌广度，缺少分时序列">
          <div className="kp-period"><span>早盘</span><span>尾盘</span></div>
          {[100, 75, 50, 25, 0].map(n => <div key={n} className="kp-guide" style={{ top: 100 - n + '%' }}><span>{n}%</span></div>)}
          <div className="kp-times">{times.map(t => <span key={t} data-active={at(data.cutoff) === t + ':00'}>{t}</span>)}</div>
        </div>
        <div className="kp-note">当日分时广度缺证 · 未接入截止前的全市场序列，不能判定盘中七态。#971</div>
      </Panel>
      <Panel title="动态仓位" region="kpl-budget" extra={<button className="kp-link" onClick={() => setBudget(true)}>额度明细</button>}>
        <div className="kp-limit">原策略上限 <strong>{s ? Math.round(s.max_exposure * 100) + '%' : '缺证'}</strong></div>
        <div className="kp-track">{s && <i style={{ width: s.max_exposure * 100 + '%' }} />}</div>
        <div className="kp-scale">{[0, 25, 50, 75, 100].map(n => <span key={n}>{n}%</span>)}</div>
        <div className="kp-amounts">{['持仓占用', '待成交买单', '实际可新增'].map(label =>
          <span key={label}>{label}<b>—</b></span>)}</div>
        <p className="kp-note">实际可新增金额缺证 · 缺当时的委托和可用资金记录。#971</p>
        <div className="kp-pair">最多名额<b>{s?.max_slots ?? '—'}</b></div>
        <div className="kp-pair">每个名额预算占比<b>{s ? Math.round(s.per_slot_budget * 100) + '%' : '—'}</b></div>
        <Drawer title="额度明细" open={budget} onClose={() => setBudget(false)}>
          <p>{data.prev_day ?? '前序日期缺证'} · 原策略情绪分档 {s ? regimes[s.regime] : '缺证'}</p>
          <p>原策略上限 {s ? pct(s.max_exposure * 100) : '缺证'}，缺少账户实收、持仓占用及待成交委托，无法核算可新增额度。#971</p>
        </Drawer>
      </Panel>
    </div>
    <div className="kp-grid">
      <Panel title="板块热力图 · 竞价主线" region="kpl-heat" extra={<div className="kp-tools">
        <input type="search" aria-label="搜索板块" placeholder={data.themes ? `搜索 ${ranked.length} 个板块` : '板块缺证'} value={search}
          onChange={e => { setSearch(e.target.value); setFocus(null) }} />
        {['强弱两端', '全部'].map((label, i) => <button key={label} aria-pressed={all === Boolean(i)}
          onClick={() => { setAll(Boolean(i)); setFocus(null); setSearch('') }}>{label}</button>)}
      </div>}>
        <div className="kp-scale"><span>竞价评分 · {stages[data.stage]} · {at(data.recorded_at)}</span><span>低 <i /> 高</span></div>
        {tiles.length ? <div className="kp-heat">{tiles.map(t => {
          const position = low == null || high == null || high === low ? 0.5 : (t.score - low) / (high - low)
          return <button key={t.code} aria-pressed={t.code === focus} onClick={() => setFocus(t.code === focus ? null : t.code)}
            style={{ background: position === 0.5 ? '#586676' :
              `color-mix(in srgb, ${position > 0.5 ? '#ac2937' : '#006c55'} ${70 + Math.abs(position - 0.5) * 60}%, #586676)` }}>
            {t.name}<strong>{t.score} 分</strong>
          </button>
        })}</div> : <p>{ranked.length ? '无匹配板块' : data.themes ? '归档主题榜为空' : '缺少可核验的竞价主题榜'}</p>}
        <p className="kp-note">仅展示归档榜单（最多 5 个）。红绿表示榜内竞价评分相对高低，盘中板块涨幅占比缺证。#971</p>
        <div className="kp-caption"><b>当前股票</b>{stock ? <button className="kp-link" onClick={() => pick(stock)}>{stock} · 查看依据 ↗</button>
          : <span className="kp-note">在选股中心选择股票</span>}
          {data.candidates?.filter(r => r.status === 'buy' && r.symbol !== stock).map(r =>
            <button key={r.symbol} className="kp-link" onClick={() => pick(r.symbol)}>入选 · {r.symbol} ↗</button>)}</div>
      </Panel>
      <Panel title="核心领涨" region="kpl-leaders" extra={<span className="kp-note">{focus ? '所选板块' : '竞价评分前五板块'}</span>}>
        {leaders.length ? leaders.map(t => <div className="kp-leader" key={t.code}>
          <div><b>{t.name}</b><small>一字 {t.yiziban_count} · 强势 {t.strong_count}</small></div>
          <span>{t.leader_text || '缺证'}</span>
        </div>) : <p>暂无领涨记录</p>}
      </Panel>
    </div>
    <ShadowBalance data={data} pick={pick} />
  </>
}

function auctionResult(row: KplCandidate) {
  if (row.status !== 'drop') return status[row.status]
  if (row.reason === '情绪冰点熔断') return '情绪拦截'
  if (/缺失|缺少|缺证/.test(row.reason)) return '数据缺证'
  return ['静态淘汰', '微观淘汰', '主线淘汰'][row.stage_reached - 1] ?? '剔除'
}

function Selection({ data, stock: requested, rejected, pick }: Pane & { rejected: boolean }) {
  // 清理 URL 后仍保留回查失败提示，避免把另一只股票当成回查结果。
  const [unavailable, setUnavailable] = useState(rejected)
  useEffect(() => {
    if (rejected || requested) setUnavailable(rejected)
  }, [rejected, requested])
  const [filter, setFilter] = useState('all')
  const [text, setText] = useState('')
  const [step, setStep] = useState<number | null>(null)
  const metrics = useMetrics(data.review)
  const lookup = new Map(data.candidates?.map(row => [row.symbol, row]))
  const symbols = data.candidates?.map(row => row.symbol) ?? data.pool ?? []
  const visible = symbols.filter(symbol => {
    const r = lookup.get(symbol)
    return (filter === 'all' || r?.status === filter) &&
      [symbol, metrics.metric(symbol)?.name, r?.theme_name].some(x => x?.toUpperCase().includes(text.trim().toUpperCase()))
  }).sort(metrics.compare)
  const counts = data.funnel ?? [data.pool?.length, null, null, null, null]
  const missed = rejected || (unavailable && !requested)
  const stock = missed ? null : requested ?? visible[0]
  const detail = stock ? lookup.get(stock) : undefined
  useEffect(() => {
    if (requested && data.review) {
      document.querySelector<HTMLElement>('.kpl-desk [data-region="kpl-list"] tr[data-current="true"]')
        ?.scrollIntoView({ block: 'nearest' })
    }
  }, [requested, data.review])
  const stageRows = step === null ? [] : symbols.filter(code => step === 0 || (lookup.get(code)?.stage_reached ?? 0) > step)
  return <>
    <div className="kp-caption"><b>早盘竞价 · 筛选漏斗</b>{stages[data.stage]} · 记录 {at(data.recorded_at)} · 截至 {at(data.cutoff)} 前</div>
      <div className="kp-steps" data-region="kpl-funnel">
        {steps.map((label, i) => <button key={label} disabled={counts[i] == null} onClick={() => setStep(i)}>
          <span>0{i + 1}　{label}</span><strong>{counts[i] == null ? '缺证' : counts[i] + ' 只'}</strong>
          <small>{counts[i] == null ? '无筛选记录' : '查看明细 ↗'}</small>
        </button>)}
      </div>
      <div className="kp-grid kp-selection">
        <Panel title="监控标的" region="kpl-list" extra={<span className="kp-note">{data.pool ? visible.length + ' / ' + data.pool.length : '缺证'}</span>}>
          {data.review && <div className="kp-bar kp-quick">{Object.entries({ all: '全部', ...status }).map(([key, label]) =>
            <button key={key} aria-pressed={filter === key} disabled={key !== 'all' && !data.candidates}
              onClick={() => setFilter(key)}>{label} {key === 'all' ? symbols.length : data.candidates?.filter(r => r.status === key).length ?? '—'}</button>)}</div>}
          <div className="kp-bar">
            <select aria-label="筛选状态" value={filter} onChange={e => setFilter(e.target.value)}>
              <option value="all">全部状态</option>
              {Object.entries(status).map(([key, name]) => <option key={key} value={key} disabled={!data.candidates}>
                {name} · {data.candidates?.filter(x => x.status === key).length ?? '缺证'}
              </option>)}
            </select>
            <input aria-label="搜索股票或主题" type="search" placeholder="证券代码 / 主题" value={text} onChange={e => setText(e.target.value)} />
          </div>
          <div className="kp-scroll">
            <table><thead><tr><th>证券代码</th>{metrics.headers}{['状态', '主题', '开盘涨幅', '竞价额占昨额', '依据'].map(h => <th key={h}>{h}</th>)}</tr></thead>
              <tbody>{visible.map(symbol => {
                const r = lookup.get(symbol)
                return <tr key={symbol} data-current={stock === symbol}>
                  <td><button className="kp-link" aria-pressed={stock === symbol} onClick={() => pick(symbol)}>{metrics.metric(symbol)?.name} {symbol}</button>
                    {data.review && data.tail?.rows.some(x => x.symbol === symbol) && <span className="kp-tag">尾盘交集</span>}</td>
                  {metrics.cells(symbol)}
                  <td data-result={r?.status}>{r ? auctionResult(r) : '缺证'}</td>
                  <td>{r?.theme_name || '—'}</td><td>{pct(r?.open_pct)}</td><td>{pct(r?.bid_amt_ratio_pct)}</td><td>{r?.reason ?? '—'}</td>
                </tr>
              })}</tbody>
            </table>
            {!visible.length && <p className="kp-gap">{data.pool === null ? data.message : '当前筛选无匹配标的'}</p>}
          </div>
        </Panel>
        <Panel title="个股竞价轨迹" region="kpl-detail">
          {stock ? <><h2>{metrics.metric(stock)?.name} {stock}</h2>
            {data.review && <><MinuteChart key={stock} data={data} symbol={stock} /><h3>入池依据</h3>
              <div className="kp-pair">09:35 主题广度排名<b>{(data.review.points[1].sectors.findIndex(x => x.code === detail?.theme_code) + 1) || '—'}</b></div></>}
            {!visible.includes(stock) && <p className="kp-note">当前选股不在筛选列表内</p>}
            {detail ? <Details row={detail} /> : <p>仅有盘前成员资格，筛选结果缺证。</p>}
            {!data.review && <div className="kp-trace">逐时轨迹缺证 · 暂无可按截止核验的逐笔采样。#971</div>}
          </> : <div className="kp-trace">{missed
            ? '回查标的不在当前早盘池或名单缺证，请重新选择证券代码。'
            : '选择证券代码，联查竞价指标和筛选依据。'}</div>}
        </Panel>
      </div>
      <Drawer size={440} title={step === null ? '筛选明细' : steps[step] + ' · ' + stageRows.length + ' 只'}
        open={step !== null} onClose={() => setStep(null)}>
        <p>各层为达到该阶段的股票数，第四层包含候补。记录时间 {at(data.recorded_at)}。</p>
        {stageRows.map(code => <div key={code}>
          <Button type="link" onClick={() => { setFilter('all'); setText(''); pick(code); setStep(null) }}>{code}</Button>
          {lookup.get(code)?.reason ?? '仅盘前名单'}
        </div>)}
        {!stageRows.length && <p>本层无人通过</p>}
      </Drawer>
  </>
}

function Details({ row }: { row: KplCandidate }) {
  return <>
    <div className="kp-pair">筛选结果<b>{auctionResult(row)} · {steps[row.stage_reached - 1]}</b></div>
    <div className="kp-pair">竞价主题<b>{row.theme_name || '—'}</b></div>
    <div className="kp-metrics">
      <div className="kp-pair">开盘涨幅<b>{pct(row.open_pct)}</b></div>
      <div className="kp-pair">竞价额占昨额<b>{pct(row.bid_amt_ratio_pct)}</b></div>
      <div className="kp-pair">归一化斜率<b>{row.rel_slope?.toFixed(4) ?? '—'}</b></div>
      <div className="kp-pair">归一化尾段变化<b>{row.rel_tail?.toFixed(4) ?? '—'}</b></div>
    </div>
    <p>{row.reason}</p>
  </>
}

const pools = ['涨停核心', '主线趋势', '潜在启动']
const fadeTimes = times.slice(0, 5)

function TailResults({ data, back, initial }: { data: KplWorkbench; back(symbol: string | null): void; initial: string | null }) {
  const t = data.tail
  const metrics = useMetrics(data.review)
  const [filter, setFilter] = useState(t?.selected?.length ? '入选' : '全部')
  const [q, setQuery] = useState('')
  const [choice, setChoice] = useState(initial && t?.selected?.includes(initial) ? initial : null)
  const frozen = t && t.state !== '冻结缺证' ? t.rows : null
  const blocked = t?.state === '门禁拦截'
  // 只有进入主线阶段才证明微观通过，只有终筛阶段及入选行才有 main。
  const confirmed = frozen && !blocked ? frozen : null
  const tags = pools.map((_, i) => frozen?.filter(r => r.tags[i]).length)
  const overlap = frozen?.filter(r => r.tags.filter(Boolean).length > 1).length
  const count = (n?: number) => n == null ? '缺证' : n + ' 只'
  const title = !t ? '缺证' : t.selected == null ? '名单未确定'
    : (t.state === '部分缺证' ? '已确认入选 ' : '入选 ') + count(t.selected.length)
  const reason = at(data.cutoff) <= '14:45:00' ? '截止前尚未到达尾盘终筛时点。'
    : '截止前没有可核验的盘后重建结果。计划在交易日 18:30 计算，可换到日终查看。'
  const stages = [
    ['监控池', count(frozen?.length), frozen ? '三池 ' + tags.join(' / ') + ' · 重合 ' + overlap : '三池与重合缺证'],
    ['情绪门禁', blocked ? '拦截' : confirmed ? '通过' : '缺证', '早盘退潮 · 14:30 广度'],
    ['尾盘微观', count(confirmed?.filter(r => r.main || r.status.startsWith('主线')).length), '14:30 至 14:45 · 确认通过'],
    ['主线与人气', count(confirmed?.filter(r => r.main).length), '终筛主线 · 确认通过'],
    ['最终入选', t && !t.selected ? '未确定' : count(t?.selected?.length), t?.state ?? '无终筛记录'],
  ]
  const rows = frozen?.filter(r => (filter === '全部' || filter === r.status || (filter === '早盘交集' && data.pool?.includes(r.symbol)) || r.tags[pools.indexOf(filter)])
    && [r.symbol, metrics.metric(r.symbol)?.name, r.main, r.sector].some(v => v?.includes(q.trim().toUpperCase()))).sort((a, b) => metrics.compare(a.symbol, b.symbol)) ?? []
  const current = rows.find(r => r.symbol === choice) ?? rows[0]
  const result = (status: string) => status === '入选' && !t?.selected ? '单股通过 · 名单未决' : status
  return <>
    <Hero s="idle" title={'尾盘终筛 · ' + title} subtitle={data.review?.source ?? (t ? '盘后重建 · ' + at(t.generated_at) + ' 生成 · 无盘中实收或成交凭据' : reason)}
      kpis={[
        { k: '冻结监控池', v: count(frozen?.length), sub: '14:30 · 三池去重' },
        { k: '待核入池', v: count(frozen ? t?.freeze_gaps : undefined), sub: '冻结证据不足' },
        { k: '回看截止', v: at(data.cutoff), sub: data.session + ' · 不含同秒' },
        { k: '尾盘入选', v: stages[4][1], sub: t?.state ?? '独立名单缺证' },
      ]} />
    <div className="kp-caption"><b>尾盘选股 · 筛选漏斗</b>14:30 冻结 · 14:45 终筛 · 14:55 不重选 · 两个早盘账本共用</div>
    <div className="kp-steps" data-region="kpl-funnel">
      {stages.map(([label, value, note], i) => <div key={label}>
        <span>0{i + 1}　{label}</span><strong>{value}</strong><small>{note}</small>
      </div>)}
    </div>
    <div className="kp-grid kp-selection" data-region="kpl-tail">
      <Panel title={'尾盘终筛 · ' + title} region="kpl-list" extra={<span className="kp-note">{t?.state}</span>}>
        {t && <p className="kp-note">早盘退潮　{t.fade.map((x, i) => fadeTimes[i] + ' ' + (x === 'Y' ? '退潮' : x === '?' ? '不确定' : '否')).join('　')}</p>}
        {blocked && <p>{t.fade.includes('Y') ? '早盘退潮锁定，停止新增。' : '14:30 高于竞价的比例下界不足 50%。'}</p>}
        {frozen && <div className={data.review ? "kp-bar kp-quick" : "kp-bar"}>
          {['全部', '入选', ...pools, ...(data.review ? ['早盘交集'] : [])].map((label, i) => <button key={label} aria-pressed={filter === label}
            disabled={i === 1 && t?.selected == null} onClick={() => { setFilter(label); setChoice(null) }}>
            {label} {i === 0 ? frozen.length : i === 1 ? t?.selected?.length ?? '未决' : i === 5 ? frozen.filter(x => data.pool?.includes(x.symbol)).length : tags[i - 2]}
          </button>)}
          <input aria-label="搜索尾盘代码或题材" placeholder="代码或题材" value={q} onChange={e => { setQuery(e.target.value); setChoice(null) }} />
        </div>}
        <div className="kp-scroll"><table>
          <thead><tr><th>证券代码</th><th>所属池（可重叠）</th>{metrics.headers}{['终筛结果', '冻结题材', '终筛主线'].map(h => <th key={h}>{h}</th>)}</tr></thead>
          <tbody>{rows.map(r => <tr key={r.symbol} data-current={current === r}>
            <td><button className="kp-link" aria-pressed={current === r} onClick={() => setChoice(r.symbol)}>{metrics.metric(r.symbol)?.name} {r.symbol}</button>
              {data.review && data.pool?.includes(r.symbol) && <span className="kp-tag">早盘</span>}</td>
            <td>{pools.map((label, i) => r.tags[i] && <span key={label} className={'kp-tag kp-tag-' + i}>{label}</span>)}</td>
            {metrics.cells(r.symbol)}
            <td data-result={r.status === '入选' && t?.selected ? 'buy' : undefined}>{result(r.status)}{r.gap && ' · ' + r.gap}</td>
            <td>{r.sector}</td><td>{r.main ?? '—'}</td>
          </tr>)}</tbody>
        </table></div>
        {!rows.length && <p>{!t ? reason : !frozen ? '14:30 冻结证据不足，无法确认三池和入选数量。'
          : frozen.length ? '当前条件没有匹配的证券。' : '没有可展示的冻结明细。'}</p>}
      </Panel>
      <Panel title="个股尾盘轨迹" region="kpl-detail" extra={<button className="kp-link" onClick={() => back(current?.symbol ?? null)}>回查早盘竞价 ↗</button>}>
        {current ? <>
          <h2>{metrics.metric(current.symbol)?.name} {current.symbol}</h2>
          {data.review && <><MinuteChart key={current.symbol} data={data} symbol={current.symbol} />
            <h3>入池依据</h3>
            <div className="kp-pair">14:30 板块广度排名<b>{metrics.metric(current.symbol)?.rank ?? '—'}</b></div>
            <p>{current.status === '微观淘汰' ? '14:45 价格未高于 14:30 冻结价' : current.status === '入选'
              ? '14:45 高于冻结价，主线位列前五且确认强势，终筛价低于涨停价。' : current.status}</p></>}
          <div className="kp-pair">14:30 冻结题材<b>{current.sector}</b></div>
          <div className="kp-pair">14:45 终筛主线<b>{current.main ?? '—'}</b></div>
          <div className="kp-pair">筛选结果<b>{result(current.status)} {current.gap}</b></div>
        </> : <p>暂无可联查的尾盘标的。</p>}
        {!data.review && <div className="kp-trace">分钟价量轨迹缺证 · #971</div>}
      </Panel>
    </div>
  </>
}
