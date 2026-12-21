import { Dragon } from './Dragon'
import { ResearchLink } from '../stock/journey'
import { useEffect, useState, type ReactNode } from 'react'
import { Button, Input } from 'antd'
import { getJson } from '../../api/client'
import type { CompanyEvents, EventBatch, EventGroup, EventWatch, NewsUnavailable, NewsView } from '../../api/contracts.gen'
import { Panel } from '../../page/Panel'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { useHoldings } from './useHoldings'
import { revised, verified } from './verified'
import './events.css'

const tabs = ['综合资讯', '公司公告', '财经日历', '持仓风险', '龙虎榜']
const boards: Record<string, string> = {
  '000002.SH': '上证 A 股', '399107.SZ': '深证 A 股', '000688.SH': '科创 50',
  '399102.SZ': '创业板综合', '899050.BJ': '北证 50',
}
const coverage = '全量公告未授权 · 重大合同、重组、监管函、立案、停复牌、退市等仅限已核原文，未收录不代表无风险。'
type Row = { group: EventGroup; batch: EventBatch }
type Props = { news?: NewsView; children: (merged: boolean) => ReactNode; historyMode: boolean; version: number }

function useEvents(disabled: boolean, version: number) {
  const [result, set] = useState<CompanyEvents | NewsUnavailable>()
  useEffect(() => {
    if (disabled) return
    const c = new AbortController()
    const fail = () => {
      if (!c.signal.aborted) set({ schema_version: 1, reason: '公司事件读取失败或超时' })
      c.abort()
    }
    const timer = setTimeout(fail, 10000)
    getJson<CompanyEvents | NewsUnavailable>('/api/app/company-events', c.signal).then(value => {
      if (c.signal.aborted || document.hidden || location.search) return
      if (value.schema_version !== 1 || !('reason' in value || Array.isArray(value.batches))) fail()
      else set(value)
    }).catch(fail).finally(() => clearTimeout(timer))
    return () => { c.abort(); clearTimeout(timer) }
  }, [disabled, version])
  return disabled ? undefined : result
}

export function EventHub({ news, children, historyMode, version }: Props) {
  const p = usePalette()
  const [tab, select] = useState(0)
  const [target, setTarget] = useState('')
  const result = useEvents(historyMode, version)
  const data = result && 'batches' in result ? result : undefined
  const reason = !result ? '正在读取公司事件' : 'reason' in result ? result.reason : ''
  function go(next: number, search = '') {
    setTarget(search)
    select(next)
  }
  if (historyMode) return <><p>历史回看只提供当时可见的资讯，公司事件与持仓已禁用。</p>{children(false)}</>
  const rows = data?.batches.flatMap(batch => batch.items.map(group => ({ group, batch }))) ?? []
  const incomplete = data?.batches.filter(b => b.error).length
  const signal = data?.scan?.watches.find(w => w.clues.length)
  return <div className="event-hub" style={{ color: p.text, borderColor: p.border }}>
    <nav className="event-tabs" aria-label="资讯栏目" style={{ borderColor: p.border }}>
      {tabs.map((name, i) => <button key={name} aria-pressed={tab === i} onClick={() => go(i)}
        style={tab === i ? { color: p.accent, borderBottomColor: p.accent } : {}}>
        {i === 2 && !data ? '财经日历 · 合并' : name}</button>)}
    </nav>
    {tab === 4 ? <Dragon version={version} /> : tab === 0 ? <>
      {data && <div className="event-brief" style={{ background: p.panel, borderColor: p.border }}>
        <b>公告速览</b>
        <button onClick={() => go(1)}>近七日 {rows.length} 组结构化记录 →</button>
        {signal && <button onClick={() => go(1, signal.symbol)}>{data.scan?.session}　{signal.symbol} 交易公开线索 →</button>}
        <small style={{ color: p.warn }}>部分覆盖{incomplete ? ' · 含不完整批次' : ''}</small>
      </div>}
      {children(!!data)}
    </> : <>
      <div className="event-status" style={{ color: p.muted }}>
        {reason ? reason + ' · #880' : 'Tushare · 快照 ' + dateTime(data?.created)}
        {incomplete ? ' · ' + incomplete + ' 个批次不完整' : ''}
        {data?.scan_error && ' · 异动观察缺失 ' + data.scan_error}
        <div style={{ color: p.warn }}>{coverage}</div>
      </div>
      {tab === 1 && <Disclosures data={data} rows={rows} target={target} />}
      {tab === 2 && <Calendar rows={rows} news={news} open={s => go(1, s)} />}
      {tab === 3 && <Risk key={version} rows={rows} data={data} />}
    </>}
  </div>
}

function SourceHealth({ data }: { data: CompanyEvents }) {
  return <details className="event-sources">
    <summary>来源与批次 · 七个自然日 · {data.batches.length} 次查询</summary>
    <p>公告仅有日期。收到时间为本站采集时刻，版本按来源和公告日更新，不能据缺行推断撤稿。</p>
    {data.batches.map(b => <div key={b.source + b.announced}>
      {b.announced}　{b.label} · {b.source}　{b.error ?? (b.items.length ? '已返回' : '当日返回零行')}
      {b.rejected > 0 && ' · 隔离 ' + b.rejected + ' 行'}　{b.items.length} 组
      {b.received && <>　v{b.revision} · 收到 {dateTime(b.received)} · 本版首见 {dateTime(b.changed)}</>}
    </div>)}
  </details>
}

function Originals({ match, privateMode = false }: { match: (s: string) => boolean; privateMode?: boolean }) {
  const docs = verified.filter(v => match(v.symbol))
  return <Panel title="已核原文" extra="历史索引 · 人工核验">
    <small>仅收录 2026 年 12 月核验的十份公告。首发时分与首次可用时间未知。与结构化记录可能重合。</small>
    {docs.map(doc => <details className="event-line" key={doc.url}>
      <summary>{doc.date}　<b>{doc.name} · {doc.symbol}</b>　{doc.title}</summary>
      <p>{doc.type} · 涉及{doc.subject}　{doc.body}</p>
      <p>{doc.note}</p>
      {!privateMode && <ResearchLink compact symbol={doc.symbol} day={doc.date} label="公司公告" />}
      {!privateMode && <><a href={doc.url} rel="noopener noreferrer" target="_blank">巨潮原文 PDF ↗</a>
        {doc.type === '更正' && <a href={revised} rel="noopener noreferrer" target="_blank">　更正后文件 ↗</a>}</>}
    </details>)}
    {!docs.length && <p>没有匹配的已核原文</p>}
  </Panel>
}

function Groups({ rows, privateMode = false }: { rows: Row[]; privateMode?: boolean }) {
  const [limit, show] = useState(30)
  return <Panel title="结构化记录" extra={rows.length + ' 组'}>
    <small>按证券、公告日、方向、阶段及期间归组。明细不累加，预案与实施分列。</small>
    {rows.slice(0, limit).map(({ batch: b, group: g }) =>
      <details key={b.source + b.announced + g.fingerprint} className="event-line">
        <summary>{b.announced}　<b>{g.symbol} · {g.kind}</b>　{g.stage}
          {g.action && ' · ' + g.action}　{g.count} 行 {b.error && ' · 批次不完整'}</summary>
        <p>{g.period && '期间 ' + g.period + ' · '}{b.source} · v{b.revision} · 本版批次首见 {dateTime(b.changed)}</p>
        {!privateMode && !b.error && <ResearchLink compact symbol={g.symbol} day={b.announced} label="公司公告" />}
        <small>本批收到 {dateTime(b.received)} · 组指纹 {g.fingerprint.slice(0, 12)}{b.error && ' · ' + b.error}</small>
      </details>)}
    {!rows.length && <p>当前范围无匹配记录</p>}
    {limit < rows.length && <Button onClick={() => show(limit + 30)}>再显示 30 组</Button>}
  </Panel>
}

function Watch({ data, match }: { data: CompanyEvents; match: (s: string) => boolean }) {
  const scan = data.scan
  const watches = scan?.watches.filter(w => match(w.symbol)) ?? []
  return <Panel title="异动观察" extra={scan ? scan.session + ' 收盘' : '测算缺失'}>
    {scan ? <>
      <p>扫描 {scan.covered} 只，{scan.incomplete} 只不足 30 日。观察清单含临界、达到数值条件或有披露线索的证券。</p>
      <details className="event-sources">
        <summary>查看计算规则 · 2026-07-06 起</summary>
        <p>个股区间涨跌幅减同期基准涨跌幅。以起始日前收盘为基准，展示各方向最接近或超过门槛的区间。距门槛不超过 2 个百分点标为临界。</p>
        <p>沪深主板三日内 ±20%，科创板和创业板 ±30%。两类十日内 +100% / −50%，三十日内 +200% / −70%。北交所分别为 ±40%、+150% / −60%、+300% / −75%。</p>
        <p>十日内同向条件为主板 4 次、其他 3 次。这里统计龙虎榜连续价格偏离线索，按交易日去重，方向不明不计。普通线索切分三日观察，严重线索切分所有窗口。停牌缺数、除权及无限价中断测算。</p>
      </details>
      <small>仅供盘后研究。公开线索无法确认正式次数与重算起点，不推断重点监控、停牌或处罚。</small>
      {watches.map(w => <WatchItem key={w.symbol} w={w} />)}
      {!watches.length && <p>本期观察清单未匹配</p>}
    </> : <p>{data.scan_error} · #880</p>}
  </Panel>
}

function WatchItem({ w }: { w: EventWatch }) {
  const p = usePalette()
  return <div className="event-line">
    <b>{w.symbol}</b>　{boards[w.benchmark]} · 可用 {w.usable} 日
    {w.windows.map(v => <div key={v.span + '/' + v.threshold}>
      <b style={{ color: v.hit ? p.accent : p.warn }}>{v.hit ? '达到数值条件' : '临界'}</b>
     　{v.span} 日内 · {v.start} 起　{v.points > 0 && '+'}{v.points} 个百分点（门槛 {v.threshold}）
    </div>)}
    <small>当日公开线索 · {w.clues.join('、') || '未匹配'}　近十日内向上 {w.up} / 向下 {w.down} · 同向门槛 {w.required} 次</small>
  </div>
}

function Disclosures({ data, rows, target }: { data?: CompanyEvents; rows: Row[]; target: string }) {
  const [term, set] = useState(target)
  const [kind, filter] = useState('')
  const match = (s: string) => s.includes(term.toUpperCase().trim())
  const p = usePalette()
  return <>
    <div className="news-tools">
      <Input allowClear aria-label="公告证券代码" value={term} placeholder="按证券代码查找" onChange={e => set(e.target.value)} />
      <select aria-label="结构化记录类型" value={kind} style={{ background: p.panel }} onChange={e => filter(e.target.value)}>
        <option value="">全部结构化记录</option>
        {['增持', '减持', '解禁', '回购', '业绩预告', '业绩快报'].map(k => <option key={k}>{k}</option>)}
      </select>
      <Button onClick={() => { set(''); filter('') }}>清除筛选</Button>
      {data && <Button onClick={() => document.getElementById('event-watch')?.scrollIntoView()}>查看异动观察 ↓</Button>}
    </div>
    {data && <SourceHealth data={data} />}
    <div className="news-grid">
      <div><Originals match={match} />
        {data && <Groups rows={rows.filter(({ group: g }) => match(g.symbol) && (!kind || kind === g.kind))} />}</div>
      <div id="event-watch">{data && <Watch data={data} match={match} />}</div>
    </div>
  </>
}

function Calendar({ rows, news, open }: { rows: Row[]; news?: NewsView; open: (symbol: string) => void }) {
  const [type, change] = useState('全部')
  const today = dateTime(new Date().toISOString()).slice(0, 10)
  const events = [
    ...verified.flatMap(doc => doc.actions.map(a => ({
      day: '2026-12-' + a.slice(0, 2), label: doc.name + ' · ' + a.slice(3), symbol: doc.symbol,
      source: '人工核验 · ' + doc.date + ' 公告',
    }))),
    ...rows.flatMap(({ group: g, batch: b }) => g.action ? [{
      day: g.action, label: g.kind + ' · ' + g.stage, symbol: g.symbol,
      source: b.announced + ' 公告 · ' + b.source + (b.error ? ' · 批次不完整' : ''),
    }] : []),
    ...news?.calendar.flatMap(({ article: a, source }) => a?.scheduled ? [{
      day: a.scheduled.length === 10 ? a.scheduled : dateTime(a.scheduled).slice(0, 10), label: a.title, symbol: '', source,
    }] : []) ?? [],
  ].filter(e => type === '全部' || (type === '公司' ? e.symbol : !e.symbol))
  const [limit, more] = useState(30)
  return <Panel title="财经日历" extra={<div>{['全部', '公司', '宏观'].map(k =>
    <Button key={k} type={k === type ? 'primary' : 'text'} onClick={() => change(k)}>{k}</Button>)}</div>}>
    <p>按实施日和计划日排列。公司日程来自近七日结构化记录及已核原文，同一事项可有多份依据。日期可能调整。</p>
    {!news && <p>宏观日程未取得 · #879</p>}
    {[true, false].map(future => {
      const list = events.filter(e => (e.day >= today) === future)
        .sort((a, b) => a.day.localeCompare(b.day) * (future ? 1 : -1))
      return <div key={String(future)}><b>{future ? '今日及以后' : '历史日程'} · {list.length} 条依据</b>
        {list.slice(0, limit).map((e, i) => <div className="event-line" key={i}>
          {e.day}　<b>{e.symbol || '宏观'}　{e.label}</b>　<small>{e.source}</small>
          {e.symbol && <Button size="small" type="link" onClick={() => open(e.symbol)}>关联公告 →</Button>}
        </div>)}
        {list.length > limit && <Button onClick={() => more(limit + 30)}>查看更多日程</Button>}
      </div>
    })}
  </Panel>
}

function Risk({ data, rows }: { data?: CompanyEvents; rows: Row[] }) {
  const [active, set] = useState(false)
  const holdings = useHoldings(active)
  const match = (s: string) => !!holdings?.symbols.includes(s)
  return <>
    <Panel title="持仓风险" extra={<Button type={active ? 'default' : 'primary'} onClick={() => set(!active)}>
      {active ? '清除持仓' : '本页加载持仓'}</Button>}>
      {active ? holdings ? '持仓时点 ' + dateTime(holdings.at) : holdings === null
        ? '持仓未启用、过期或不可用 · 结果已清空' : '正在核验持仓' : '仅在本页匹配。切换栏目、离开页面或过期即清空，不提供外链。'}
    </Panel>
    {holdings && <div className="news-grid">
      <div><Originals match={match} privateMode />
        {data && <Groups privateMode rows={rows.filter(r => match(r.group.symbol))} />}</div>
      <div>{data && <Watch data={data} match={match} />}</div>
    </div>}
  </>
}
