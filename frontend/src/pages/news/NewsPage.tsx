import { useContext } from 'react'
import { Reading, ResearchLink } from '../stock/journey'
import { useEffect, useState } from 'react'
import { Button, Drawer, Input } from 'antd'
import { getJson } from '../../api/client'
import type { NewsEdition, NewsUnavailable, NewsView } from '../../api/contracts.gen'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { registerPageRefresh } from '../../shell/refresh'
import { hrefFor, useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { MissingBlock } from '../../ui/Missing'
import { EventHub } from './EventHub'
import { useHoldings } from './useHoldings'
import './news.css'

const when = (s?: string | null) => s?.length === 10 ? s : dateTime(s)
const published = (e: NewsEdition) => when(e.article?.published ?? e.available)
const channels = { manual: '人工核验', release: '统计局发布', analysis: '统计局解读', fed: '美联储货币政策', gov: '中国政府网最新政策',
  bcreg: '美联储银行监管', enforcement: '美联储执法公告' }
const health = { ok: '正常', error: '采集失败', stale: '已过期' }
const categories = ['政策', '监管', '产业', '公司', '机构', '宏观', '海外', '公共事件']
const narrow = '(max-width: 960px)'
const missing = (why: string, privateMode = false) =>
  <MissingBlock why={privateMode ? why + ' · #879' : why} issue={privateMode ? undefined : 879} height={106} />

export function NewsPage() {
  const params = useSearch()
  const query = params.toString()
  return <Session key={query} query={query} day={params.get('day')} />
}

function Session({ query, day }: { query: string; day: string | null }) {
  const [result, set] = useState<NewsView | NewsUnavailable>()
  const [version, reload] = useState(0)
  const [hidden, hide] = useState(document.hidden)
  useEffect(() => {
    const clear = () => { hide(true); set(undefined) }
    const refresh = () => { hide(document.hidden); set(undefined); reload(n => n + 1) }
    const visible = () => document.hidden ? clear() : refresh()
    const restore = (e: PageTransitionEvent) => { if (e.persisted) refresh() }
    const unregister = registerPageRefresh(refresh)
    document.addEventListener('visibilitychange', visible)
    window.addEventListener('pagehide', clear)
    window.addEventListener('pageshow', restore)
    return () => {
      unregister()
      document.removeEventListener('visibilitychange', visible)
      window.removeEventListener('pagehide', clear)
      window.removeEventListener('pageshow', restore)
    }
  }, [])
  useEffect(() => {
    if (hidden) return
    const controller = new AbortController()
    const fail = () => {
      if (!controller.signal.aborted) set({ schema_version: 1, reason: '资讯读取失败或超时' })
      controller.abort()
    }
    const timeout = setTimeout(fail, 10000)
    getJson<NewsView | NewsUnavailable>('/api/app/news' + (query ? '?' + query : ''), controller.signal)
      .then(r => {
        if (controller.signal.aborted || document.hidden) return
        if (r.schema_version !== 1 || (!('reason' in r) && (r.day !== day ||
          query !== (day ? 'day=' + day : '') || ![r.items, r.health, r.calendar].every(Array.isArray)))) fail()
        else set(r)
      }).catch(fail).finally(() => clearTimeout(timeout))
    const timer = setTimeout(() => reload(n => n + 1), 60000)
    return () => { controller.abort(); clearTimeout(timeout); clearTimeout(timer) }
  }, [query, day, version, hidden])
  const reason = !result ? '正在读取资讯' : 'reason' in result ? result.reason : ''
  const data = result && 'items' in result ? result : undefined
  return hidden ? null : <EventHub news={data} historyMode={!!query} version={version}>
    {merged => <Center data={data} version={version} key={reason || 'ready'} reason={reason} historyMode={!!query} merged={merged} />}
  </EventHub>
}

type CenterProps = { version: number; data?: NewsView; reason: string; historyMode: boolean; merged: boolean }

function Center(props: CenterProps) {
  const { version, data, historyMode } = props
  const [choice, change] = useState({ mode: '全部', version })
  const mode = choice.mode === '我的持仓' && choice.version !== version ? '全部' : choice.mode
  const filter = (mode: string) => change({ mode, version })
  const mine = mode === '我的持仓'
  const holdings = useHoldings(mine && !historyMode && !!data)
  // 切换范围、超时或刷新时销毁私有的搜索、选择、抽屉状态。
  return <Feed key={mine ? holdings ? 'private' : 'locked' : 'public'} {...props}
    mode={mode} filter={filter} holdings={holdings} />
}

function Feed({ data, reason, historyMode, mode, filter, holdings, merged }: CenterProps & {
  mode: string; filter: (mode: string) => void; holdings: ReturnType<typeof useHoldings>
}) {
  const p = usePalette()
  const [category, categorize] = useState('')
  const [date, chooseDate] = useState('')
  const [term, search] = useState('')
  const [selected, pick] = useState<string>()
  const reading = useContext(Reading)
  const [drawer, open] = useState('')
  const mine = mode === '我的持仓'
  const items = data?.items ?? []
  const calendar = data?.calendar ?? []
  const important = items.filter(e => e.article?.important_reason)
  const related = items.filter(e => e.article?.symbols.some(s => holdings?.symbols.includes(s)))
  const pool = mine ? related : mode === '重要' ? important : items
  const rows = pool.filter(e => {
    const a = e.article
    return (!category || a?.category === category) && (!date || published(e).startsWith(date)) &&
      [a?.title, e.source, a?.stage, ...a?.topics ?? [], ...a?.symbols ?? []].join(' ').toLowerCase().includes(term.trim().toLowerCase())
  })
  const current = rows.find(e => selected && e.article?.link === selected) ?? rows.find(e => e.article) ?? rows[0]
  const next = calendar.find(e => {
    const at = e.article?.scheduled
    if (!at || !data) return false
    return at.length === 10 ? at >= when(data.as_of).slice(0, 10) : Date.parse(at) >= Date.parse(data.as_of)
  })
  const warning = !historyMode && (!data?.health.length || data.health.some(h => h.state !== 'ok'))
  const why = reason || (mine && !holdings ? holdings === null ? '持仓未启用、过期或不可用' : '正在核验持仓' : '')
  const detail = <Details event={current} privateMode={mine} why={why} historyMode={historyMode} />
  return <div className="news-center" style={{ color: p.head, borderColor: p.border }}>
    <Hero s={reason || warning ? 'warn' : historyMode ? 'idle' : 'ok'} title={reason || (historyMode ? '历史资讯 · 只读' : '官方资讯')}
      subtitle={reason ? '不影响行情与交易 · #879' : (warning ? '采集异常或已过期 · ' : '') + '截至 ' + when(data?.as_of) + (data?.truncated ? ' · 列表已截断' : '')}
      kpis={[
        { k: '资讯流', v: data ? items.length : '—', sub: '按发布日期整理', onClick: () => filter('全部') },
        { k: '重要资讯', v: data ? important.length : '—', sub: '查看判断依据', onClick: () => filter('重要') },
        { k: '关联持仓', v: holdings ? related.length : '—', sub: historyMode ? '回看禁用' : holdings ? when(holdings.at) : '按需读取', onClick: historyMode || !data ? undefined : () => filter('我的持仓') },
        { k: '下一项日程', v: next ? when(next.article?.scheduled).slice(5, 16) : '—', sub: next?.article?.title ?? '暂无已知日程', onClick: () => open('财经日历') },
      ]} />
    <div className="news-tools">
      {['全部', '重要', '我的持仓'].map(m => <Button key={m} type={mode === m ? 'primary' : 'default'}
        disabled={m === '我的持仓' && (historyMode || !data)} onClick={() => filter(m)}>{m}</Button>)}
      <select aria-label="资讯分类" value={category} onChange={e => categorize(e.target.value)} style={{ background: p.panel }}>
        <option value="">所有分类</option>{categories.map(c => <option key={c}>{c}</option>)}
      </select>
      <select aria-label="发布日期" value={date} onChange={e => chooseDate(e.target.value)} style={{ background: p.panel }}>
        <option value="">全部日期</option>{[...new Set(items.map(e => published(e).slice(0, 10)))].map(d => <option key={d}>{d}</option>)}
      </select>
      <Input aria-label="搜索资讯" placeholder="搜索资讯、来源、股票代码" value={term} onChange={e => search(e.target.value)} allowClear />
      <Button onClick={() => { filter('全部'); categorize(''); chooseDate(''); search(''); pick(undefined) }}>重置</Button>
      <Button style={{ marginLeft: 'auto' }} onClick={() => open('财经日历')}>{merged ? '日程速览' : '财经日历'}</Button>
      <Button disabled={historyMode} onClick={() => open('采集健康')}>采集健康</Button>
    </div>
    <div className="news-grid">
      <Panel title="资讯流" flush extra={why || rows.length + ' 条 · 北京时间'}>
        <div data-region="feed" className="news-feed" style={{ borderColor: p.border }}>
          {why ? missing(why, mine) : !rows.length ? '暂无匹配资讯' : rows.map((e, i) => {
            const a = e.article
            const stamp = published(e)
            const d = stamp.slice(0, 10)
            return <div key={a?.link ?? i}>
              {(!i || d !== published(rows[i-1]).slice(0, 10)) && <div className="news-day" style={{ background: p.border + '55', color: p.muted }}>{d}</div>}
              <button className="news-row" aria-pressed={current === e} disabled={!a}
                style={current === e ? { background: p.accent + '12', borderLeftColor: p.accent } : {}}
                onClick={() => { pick(a?.link); if (matchMedia(narrow).matches) open('资讯详情') }}>
                <span style={{ color: p.muted }}>{stamp.slice(11, 16) || '日级'}</span>
                <span><b>{a?.important_reason && <span style={{ color: p.accent }}>★ </span>}{a?.title ?? '已撤稿'}</b>
                  <small style={{ color: p.muted }}>{e.source}　{a?.stage}　{a?.topics.map(t => '#' + t).join(' ')} {e.revision > 1 && ' · v' + e.revision}</small></span>
                <span>›</span>
              </button>
            </div>
          })}
        </div>
      </Panel>
      <div className="news-side">{detail}</div>
    </div>
    <Drawer open={!!drawer && !reading} title={drawer} size="min(540px, 100vw)" onClose={() => open('')} destroyOnHidden={!reading}>
      {drawer === '资讯详情' ? detail : drawer === '财经日历' ? calendar.map(e =>
        <p key={e.article?.link}>{when(e.article?.scheduled)} · {e.source}<br />{e.article?.title} {!mine && <Original event={e} />}</p>
      ) : data?.health.map(h => <p key={h.channel}><b>{channels[h.channel]} · {health[h.state]}</b>
        <br />上次尝试 {when(h.attempted)} · 成功 {when(h.success)}
        {h.seven_days && <><br />近 7 天 · 成功 {h.seven_days.succeeded} / {h.seven_days.completed} 个已结束批次
          <br />新增 {h.seven_days.added} · 重复 {h.seven_days.duplicates} · 重试 {h.seven_days.retries}
          <br />成功批次耗时中位数 {h.seven_days.median_cycle_ms === null ? '暂无' : h.seven_days.median_cycle_ms + ' ms'}</>}
      </p>)}
      {drawer === '采集健康' && <p>距上次成功超过两小时标为过期。耗时含下载、解析与重试，不能代表原文发布至到达的延迟。</p>}
      {drawer !== '资讯详情' && !(drawer === '财经日历' ? calendar.length : data?.health.length) && (reason || '暂无记录')}
    </Drawer>
  </div>
}

function Original({ event }: { event: NewsEdition }) {
  const url = event.article?.link
  return url?.startsWith('https://') ? <a target="_blank" rel="noopener noreferrer" href={url}>查看原文 ↗</a> : null
}

function Details({ event, why, historyMode, privateMode }: { privateMode: boolean; event?: NewsEdition; why: string; historyMode: boolean }) {
  const a = event?.article
  const reason = why || (event && !a ? '已撤稿' : '暂无匹配资讯')
  return <>
    <Panel title="资讯详情" extra={event?.source}>
      <div data-region="evidence">{a && event ? <>
        <b>{a.title}</b>
        <p>{a.category} · {a.stage} · {channels[event.channel]} · v{event.revision}　{!privateMode && <Original event={event} />}</p>
        <p>重要性依据　{a.important_reason ?? '未标记'}</p>
        <details><summary>发布 {when(a.published)} · 可用 {when(event.available)}</summary>
          原始时间 {event.raw_time} · 首收 {when(event.first_received)} · 本版收到 {when(event.received)} · 修订 {when(a.revised)}
        </details>
      </> : missing(reason, privateMode)}</div>
    </Panel>
    <Panel title="关联题材">
      {a?.topics.map(t => <Button key={t} disabled={historyMode || privateMode} onClick={() => {
        history.pushState({ newsTopic: t }, '', hrefFor('sector'))
        window.dispatchEvent(new PopStateEvent('popstate'))
      }}>{t} · 查板块全榜 →</Button>)}
      {a?.upstream && <p>上游假说　{a.upstream}</p>}
      {a?.downstream && <p>下游假说　{a.downstream}</p>}
      {missing(!a ? reason : a.topics.length ? '缺少经核验的板块区间行情序列' : '原文暂无已核验的题材映射', privateMode)}
    </Panel>
    <Panel title="关联个股"><div data-region="symbols">{a?.symbols.length ? privateMode || historyMode || !event ? a.symbols.join('、')
      : a.symbols.map(symbol => <ResearchLink key={symbol} symbol={symbol} compact day={published(event).slice(0, 10)} label="资讯详情" />) : missing(a ? '暂无已核验的股票代码' : reason, privateMode)}</div></Panel>
  </>
}
