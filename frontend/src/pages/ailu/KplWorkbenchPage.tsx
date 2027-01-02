import { useEffect, useState, type CSSProperties } from 'react'
import { Button, Drawer, Spin } from 'antd'
import { fetchKplWorkbench, type AiluBook } from '../../api/ailu'
import type { KplCandidate, KplWorkbench } from '../../api/contracts.gen'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { goTo, setSearch } from '../../shell/router'
import { usePalette } from '../../theme/context'
import { KplEntry, isFinalist } from './KplEntry'
import './kpl.css'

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
  const view = query.get('view')
  const book = query.get('book') ?? 'expanded'
  const day = query.get('session')
  const cutoff = query.get('cutoff')
  const stock = query.get('stock')
  const fields = ['view', 'session', 'cutoff', 'book', 'stock']
  if ((view !== 'kpl-overview' && view !== 'kpl-selection' && view !== 'kpl-entry')
    || (book !== 'expanded' && book !== 'zt_only')
    || [...query.keys()].some(k => !fields.includes(k) || query.getAll(k).length > 1)
    || (cutoff !== null && !day)) {
    return <Panel title="工作台查询参数冲突"><Button onClick={latest}>回到最新记录</Button></Panel>
  }
  return <Archive key={JSON.stringify([day, cutoff, book])} {...{ day, cutoff, book, stock, view, group, choose }} />
}

function Archive({ day, cutoff, book, stock, view, group, choose }: {
  day: string | null; cutoff: string | null; book: AiluBook; stock: string | null
  group: string; choose(id: string): void
  view: 'kpl-overview' | 'kpl-selection' | 'kpl-entry'
}) {
  const { data, error, refresh } = useFetch(signal => fetchKplWorkbench(day, cutoff, book, signal), [day, cutoff, book])
  const p = usePalette()
  const [showTail, setTail] = useState(false)
  const tail = view === 'kpl-selection' && showTail
  useEffect(() => {
    if (view !== 'kpl-selection') setTail(false)
  }, [view])
  const [help, setHelp] = useState(false)
  const [draft, setDraft] = useState<string | null>(null)
  const entry = view === 'kpl-entry'
  const eligible = !entry || data?.candidates?.some(r => r.symbol === stock && isFinalist(r))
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
  const change = (updates: Record<string, string | null>) => {
    setDraft(null)
    setSearch({ session: data.session, cutoff: clock, book, stock: selected, ...updates })
  }
  const pick = (symbol: string) => change({ view: 'kpl-selection', stock: symbol })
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
    <div className="kp-bar">
      <h1>KPL 策略工作台</h1>
      <span className="kp-note">只读归档 · 上海时间 · 入选不代表成交</span>
      <button className="kp-link" onClick={() => setHelp(true)}>查看口径</button>
      <button className="kp-link" onClick={() => goTo('ailu', { book, ...(day ? { day } : {}) })}>返回 AI 涨停</button>
    </div>
    <div className="kp-bar kp-controls">
      <nav aria-label="工作台页面">
        <button aria-pressed={view === 'kpl-overview'} onClick={() => change({ view: 'kpl-overview' })}>策略总览</button>
        <button aria-pressed={view === 'kpl-selection'} onClick={() => change({ view: 'kpl-selection' })}>选股中心</button>
        <button aria-pressed={entry} onClick={() => change({ view: 'kpl-entry' })}>入场研究</button>
        {['退出研究', '策略验收'].map(x => <button key={x} disabled title="尚未接入正式账本">{x}</button>)}
      </nav>
      <select aria-label="影子账本" value={book} onChange={e => change({ book: e.target.value })}>
        {Object.entries(books).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
      </select>
      <label title="换日会清除旧截止和选股，历史日默认查看日终归档">换日看最新 <input type="date" aria-label="交易日" value={data.session} onChange={e => {
        if (e.target.value) change({ session: e.target.value, cutoff: null, stock: null })
      }} /></label>
      <form onSubmit={e => {
        e.preventDefault()
        if (draft) change({ cutoff: draft.length === 5 ? draft + ':00' : draft, stock: null })
      }}>
        <label>截止前 <input type="time" step="1" required aria-label="上海截止时间" value={draft ?? clock}
          onChange={e => setDraft(e.target.value)} /></label>
        {draft !== null && <button className="kp-link" type="submit">应用时间</button>}
      </form>
      <select aria-label="快捷时点" value="" onChange={e => change({ cutoff: e.target.value, stock: null })}>
        <option value="" disabled>快捷时点</option>
        {['09:20:00', '09:25:15', '09:25:17', '09:35:00', '14:45:00', '14:57:00', '15:00:00', '23:59:59']
          .map(t => <option key={t}>{t}</option>)}
      </select>
      <button className="kp-link" onClick={() => {
        setDraft(null)
        setSearch({ session: null, cutoff: null, stock: null })
        if (!day) refresh()
      }}>最新记录</button>
    </div>
    {entry ? <KplEntry data={data} source={stages[data.stage]} stock={selected} group={group} choose={choose}
      select={symbol => change({ stock: symbol })} review={() => change({ view: 'kpl-selection' })} />
      : <>
        {!tail && <Hero s={n == null ? 'warn' : 'idle'} statusText={stages[data.stage]} title={conclusion}
          subtitle={data.message} kpis={[
            { k: 'T−1 情绪', v: s ? regimes[s.regime] : '缺证', sub: data.prev_day ?? '无前序日期' },
            { k: '回看截止', v: clock, sub: data.session + ' · 不含同秒' },
            { k: '原策略仓位上限', v: cap, sub: '实际可用金额未知', color: p.accent },
            { k: books[book] + '入选', v: `${n ?? '缺证'} / ${data.pool?.length ?? '缺证'}`, sub: '查看选股中心 ↗',
              onClick: () => change({ view: 'kpl-selection' }) },
          ]} />}
        {view === 'kpl-selection' ? <Selection tail={tail} setTail={setTail} data={data} stock={selected} pick={pick} />
          : <Overview data={data} stock={selected} pick={pick} />}
      </>}
    {tail ? <footer>{data.session} · 上海时间 {clock} 前 · 仅盘后研究，无实收或执行记录</footer> : <footer>影子账 · {books[book]}　盘前冻结 {at(data.frozen_at)}　筛选记录 {at(data.recorded_at)}　{data.session} · 归档口径 v{data.schema_version}</footer>}
    <Drawer title="数据来源与使用边界" open={help} onClose={() => setHelp(false)}>
      <p>交易日与截止时间均用上海时间，只展示严格早于截止秒的记录。切换账本会重新核验当日成员。</p>
      <p>盘前名单按当日冻结链核对。盘中记录只保留一份，没有冻结链标识，不能恢复覆盖前版本或证明策略实收。盘后雷达单独重算，不用于回填盘中。</p>
      <p>缺证表示缺少可核验的输入，0 只表示有完整的筛选记录且无人入选。档案没有当日名称时只显示证券代码。</p>
      <p>工作台不连接交易。入场、退出和验收尚未接入正式账本。旧数据见 AI 涨停，筛选记录不等于模拟委托、成交或账户结算。</p>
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
  const s = data.sentiment
  const themes = data.themes?.filter(t => !focus || t.code === focus)
  const counts = s && [['涨停', s.n_zt], ['炸板', s.n_zb], ['跌停', s.n_dt]] as const
  const peak = s ? Math.max(s.n_zt, s.n_zb, s.n_dt, 1) : 1
  return <>
    <div className="kp-grid">
      <Panel title="全市场情绪 · 涨跌广度" region="kpl-breadth" extra={<span className="kp-note">{data.prev_day} · T−1 分档依据</span>}>
        {counts?.map(([name, value]) => <div className="kp-meter" key={name}>
          <span>{name}</span><div><i style={{ width: value / peak * 100 + '%' }} /></div><b>{value} 家</b>
        </div>)}
        <div className="kp-gap">当日分时广度缺证 · 未接入截止前的全市场序列，不能判定盘中七态。</div>
      </Panel>
      <Panel title="动态仓位" region="kpl-budget">
        <div className="kp-pair">原策略上限 <strong>{s ? Math.round(s.max_exposure * 100) + '%' : '缺证'}</strong></div>
        {s && <div className="kp-track"><i style={{ width: s.max_exposure * 100 + '%' }} /></div>}
        <div className="kp-pair">最多名额<b>{s?.max_slots ?? '—'}</b></div>
        <div className="kp-pair">每个名额预算占比<b>{s ? Math.round(s.per_slot_budget * 100) + '%' : '—'}</b></div>
        <div className="kp-gap">实际可新增金额缺证 · 缺当时的委托和可用资金记录。</div>
      </Panel>
    </div>
    <div className="kp-grid">
      <Panel title="板块热力图 · 竞价主线" region="kpl-heat" extra={<span className="kp-note">{stages[data.stage]} · {at(data.recorded_at)}</span>}>
        {data.themes?.length ? <div className="kp-heat">{data.themes.map(t =>
          <button key={t.code} aria-pressed={t.code === focus} onClick={() => setFocus(t.code === focus ? null : t.code)}
            style={{ background: `color-mix(in srgb, var(--kp-accent) ${Math.round(10 + t.score * 22 / Math.max(1, data.themes?.[0]?.score ?? 1))}%, var(--kp-bg))` }}>
            {t.name}<strong>{t.score} 分</strong><small>一字 {t.yiziban_count} · 强势 {t.strong_count}</small>
          </button>)}</div> : <p>{data.themes ? '归档主题榜为空' : '缺少可核验的竞价主题榜'}</p>}
        <p className="kp-note">颜色按竞价主线分值显示。点击板块联查领涨记录，盘中板块涨幅占比缺证。</p>
      </Panel>
      <Panel title="核心领涨" region="kpl-leaders">
        {themes?.length ? themes.map(t => <div className="kp-pair" key={t.code}><b>{t.name}</b>{t.leader_text || '缺证'}</div>)
          : <p>暂无领涨记录</p>}
      </Panel>
    </div>
    <ShadowBalance data={data} pick={pick} />
    <div className="kp-bar"><b>当前股票</b>{stock ? <button className="kp-link" onClick={() => pick(stock)}>{stock} · 查看依据 ↗</button>
      : <span className="kp-note">在选股中心选择股票</span>}
      {data.candidates?.filter(r => r.status === 'buy' && r.symbol !== stock).map(r =>
        <button key={r.symbol} className="kp-link" onClick={() => pick(r.symbol)}>入选 · {r.symbol} ↗</button>)}</div>
  </>
}

function Selection({ data, stock, pick, tail, setTail }: Pane & { tail: boolean; setTail(value: boolean): void }) {
  const [filter, setFilter] = useState('all')
  const [text, setText] = useState('')
  const [step, setStep] = useState<number | null>(null)
  const lookup = new Map(data.candidates?.map(row => [row.symbol, row]))
  const symbols = data.candidates?.map(row => row.symbol) ?? data.pool ?? []
  const visible = symbols.filter(symbol => {
    const r = lookup.get(symbol)
    return (filter === 'all' || r?.status === filter) &&
      [symbol, r?.theme_name].some(x => x?.toUpperCase().includes(text.trim().toUpperCase()))
  })
  const counts = data.funnel ?? [data.pool?.length, null, null, null, null]
  const detail = stock ? lookup.get(stock) : undefined
  const stageRows = step === null ? [] : symbols.filter(code => step === 0 || (lookup.get(code)?.stage_reached ?? 0) > step)
  return <>
    <div className="kp-bar">
      <button aria-pressed={!tail} onClick={() => setTail(false)}>早盘竞价</button>
      <button aria-pressed={tail} onClick={() => setTail(true)}>尾盘终筛</button>
      <span className="kp-note">{tail ? '独立尾盘名单' : stages[data.stage] + ' · ' + at(data.recorded_at)}</span>
    </div>
    {tail ? <TailResults data={data} /> : <>
      <div className="kp-steps" data-region="kpl-funnel">
        {steps.map((label, i) => <button key={label} disabled={counts[i] == null} onClick={() => setStep(i)}>
          <span>0{i + 1}　{label}</span><strong>{counts[i] == null ? '缺证' : counts[i] + ' 只'}</strong>
          <small>{counts[i] == null ? '无筛选记录' : '查看明细 ↗'}</small>
        </button>)}
      </div>
      <div className="kp-grid kp-selection">
        <Panel title="监控标的" region="kpl-list" extra={<span className="kp-note">{data.pool ? visible.length + ' / ' + data.pool.length : '缺证'}</span>}>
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
            <table><thead><tr>{['证券代码', '状态', '主题', '开盘涨幅', '竞价额占昨额', '依据'].map(h => <th key={h}>{h}</th>)}</tr></thead>
              <tbody>{visible.map(symbol => {
                const r = lookup.get(symbol)
                return <tr key={symbol} data-current={stock === symbol}>
                  <td><button className="kp-link" aria-pressed={stock === symbol} onClick={() => pick(symbol)}>{symbol}</button></td>
                  <td data-result={r?.status}>{r ? status[r.status] : '缺证'}</td>
                  <td>{r?.theme_name || '—'}</td><td>{pct(r?.open_pct)}</td><td>{pct(r?.bid_amt_ratio_pct)}</td><td>{r?.reason ?? '—'}</td>
                </tr>
              })}</tbody>
            </table>
            {!visible.length && <p className="kp-gap">{data.pool === null ? data.message : '当前筛选无匹配标的'}</p>}
          </div>
        </Panel>
        <Panel title="个股竞价轨迹" region="kpl-detail">
          {stock ? <><h2>{stock}</h2>
            {!visible.includes(stock) && <p className="kp-note">当前选股不在筛选列表内</p>}
            {detail ? <Details row={detail} /> : <p>仅有盘前成员资格，筛选结果缺证。</p>}
            <div className="kp-gap">逐时轨迹缺证 · 暂无可按截止核验的逐笔采样。</div>
          </> : <p>选择证券代码，联查竞价指标和筛选依据。</p>}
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
    </>}
  </>
}

function Details({ row }: { row: KplCandidate }) {
  return <>
    <div className="kp-pair">筛选结果<b>{status[row.status]} · {steps[row.stage_reached - 1]}</b></div>
    <div className="kp-pair">竞价主题<b>{row.theme_name || '—'}</b></div>
    <div className="kp-pair">开盘涨幅<b>{pct(row.open_pct)}</b></div>
    <div className="kp-pair">竞价额占昨额<b>{pct(row.bid_amt_ratio_pct)}</b></div>
    <div className="kp-pair">归一化斜率<b>{row.rel_slope?.toFixed(4) ?? '—'}</b></div>
    <div className="kp-pair">归一化尾段变化<b>{row.rel_tail?.toFixed(4) ?? '—'}</b></div>
    <p>{row.reason}</p>
  </>
}

const pools = ['涨停核心', '主线趋势', '潜在启动']
const fadeTimes = ['09:32', '09:35', '09:40', '09:45', '10:00']

function TailResults({ data }: { data: KplWorkbench }) {
  const t = data.tail
  const [filter, setFilter] = useState(t?.selected?.length ? '入选' : '全部')
  const [q, setQuery] = useState('')
  if (!t) return <Panel title="尾盘终筛 · 缺证">
    {at(data.cutoff) <= '14:45:00' ? '截止前尚未到达尾盘终筛时点。' :
      '截止前没有可核验的盘后重建结果。计划在交易日 18:30 计算，可换到日终查看。'}
  </Panel>
  const rows = t.rows.filter(r => (filter === '全部' || filter === r.status || r.tags[pools.indexOf(filter)])
    && [r.symbol, r.main, r.sector].some(v => v?.includes(q.trim().toUpperCase())))
  const title = t.selected == null ? '名单未确定' : (t.state === '部分缺证' ? '已确认入选 ' : '入选 ') + t.selected.length + ' 只'
  return <Panel title={'尾盘终筛 · ' + title} region="kpl-tail" extra={<span className="kp-note">{t.state}</span>}>
    <p>盘后重建 · {at(t.generated_at)} 生成 · 全市场独立筛选，两个早盘账本共用。没有盘中实收或成交凭据。</p>
    {t.state === '冻结缺证' ? <p>14:30 冻结证据不足，无法确认三池和入选数量。</p> :
      <p>14:30 冻结 {t.rows.length} 只，另有 {t.freeze_gaps} 只无法确认入池。14:45 终筛，14:55 不重选。</p>}
    <p>早盘退潮　{t.fade.map((x, i) => fadeTimes[i] + ' ' + (x === 'Y' ? '退潮' : x === '?' ? '不确定' : '否')).join('　')}</p>
    {t.state === '门禁拦截' && <p>{t.fade.includes('Y') ? '早盘退潮锁定，停止新增。' : '14:30 高于竞价的比例下界不足 50%。'}</p>}
    {t.state !== '冻结缺证' && <div className="kp-bar">
      {['全部', '入选', ...pools].map((label, i) => <button key={label} aria-pressed={filter === label}
        disabled={i === 1 && t.selected == null} onClick={() => setFilter(label)}>
        {label} {i === 0 ? t.rows.length : i === 1 ? t.selected?.length ?? '未决' : t.rows.filter(r => r.tags[i - 2]).length}
      </button>)}
      <input aria-label="搜索尾盘代码或题材" placeholder="代码或题材" value={q} onChange={e => setQuery(e.target.value)} />
    </div>}
    {rows.length ? <div className="kp-scroll"><table>
      <thead><tr>{['证券代码', '终筛结果', '所属池（可重叠）', '冻结题材', '终筛主线'].map(h => <th key={h}>{h}</th>)}</tr></thead>
      <tbody>{rows.map(r => <tr key={r.symbol}>
        <td>{r.symbol}</td><td data-result={r.status === '入选' && t.selected ? 'buy' : undefined}>
          {r.status === '入选' && !t.selected ? '单股通过 · 名单未决' : r.status}{r.gap && ' · ' + r.gap}</td>
        <td>{pools.filter((_, i) => r.tags[i]).join(' / ')}</td><td>{r.sector}</td><td>{r.main ?? '—'}</td>
      </tr>)}</tbody>
    </table></div> : <p>{t.rows.length ? '当前条件没有匹配的证券。' : '没有可展示的冻结明细。'}</p>}
  </Panel>
}
