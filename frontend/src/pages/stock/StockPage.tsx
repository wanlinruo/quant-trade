import { useEffect, useState } from 'react'
import { Button, DatePicker } from 'antd'
import dayjs from 'dayjs'
import { getJson } from '../../api/client'
import type { StockResearch, StockUnavailable } from '../../api/contracts.gen'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { verified } from '../news/verified'
import { fromSearch, parseStudy, returnToSource, switchStudy } from './journey'
import { Price } from './Price'
import './stock.css'

const fmt = (x?: number | null) => x == null ? '—' : x.toFixed(2)
const money = (x?: number | null) => x == null ? '—' : Math.abs(x) >= 1e8 ? fmt(x / 1e8) + ' 亿' : fmt(x / 1e4) + ' 万'
const percent = (x?: number | null) => x == null ? '—' : (x > 0 ? '+' : '') + fmt(x) + '%'
const tag = (r: StockResearch) => r.limit?.kind === 'Z' ? '炸板' : r.limit?.kind === 'U' ?
  r.limit.height === 1 ? '首板' : r.limit.height ? r.limit.height + ' 连板' : '涨停' : r.status

function Topics({ data }: { data: StockResearch }) {
  const [index, select] = useState(0)
  const [all, expand] = useState(false)
  const p = usePalette()
  const c = data.topics[index]
  const peers = c ? data.peers.filter(s => s.concepts.includes(c.code)) : []
  const change = data.daily?.pct_change
  return <Panel title="题材与同组表现" region="topics" extra="盘后研究 · 未定版">
    {!c ? <p>{data.missing.topics ?? data.status}</p> : <>
      <div className="stock-chips">
        {data.topics.slice(0, all ? undefined : 4).map((item, i) => <Button key={item.code} size="small"
          type={i === index ? 'primary' : 'default'} onClick={() => select(i)}>{item.name}</Button>)}
        {data.topics.length > 4 && <Button size="small" onClick={() => { expand(!all); select(0) }}>
          {all ? '收起' : '全部 ' + data.topics.length}</Button>}
      </div>
      <div className="stock-line"><b>{c.name}</b><span>涨停家数排名　{c.rank ?? '—'} / {data.total}</span></div>
      {c.valid > 0 && <div style={{ background: p.border, marginBottom: 6 }}>
        <div style={{ height: 4, background: p.up, width: 100 * c.advancing / c.valid + '%' }} /></div>}
      <small>上涨 {c.advancing} / {c.valid}　涨停 {c.up ?? '—'}　炸板 {c.broken ?? '—'}</small>
      <div className="stock-peers">
        {peers.map(s => <div className="stock-line" key={s.symbol}>
          <Button type="link" size="small" disabled={s.symbol === data.symbol}
            onClick={() => switchStudy(s.symbol, data.day, data.version)}>{s.name}</Button>
          <b style={{ color: s.change > 0 ? p.up : s.change < 0 ? p.down : p.text }}>{percent(s.change)}</b>
          <span>{s.symbol === data.symbol ? '本股' : change == null ? '—' : fmt(s.change - change) + ' 个百分点'}</span>
        </div>)}
      </div>
      <small>仅比较同榜涨炸股及代表股与本股的涨幅差。概念归属不代表涨跌原因。</small>
    </>}
  </Panel>
}

function Evidence({ data: r }: { data: StockResearch }) {
  const docs = verified.filter(doc => doc.symbol === r.symbol && doc.date <= r.day)
  const w = r.watch
  return <>
    <Panel title="公告与资讯" region="disclosures" extra="事后回顾">
      {docs.map(doc => <details key={doc.url}>
        <summary>{doc.date}　{doc.title}</summary><p>{doc.body}　{doc.note}</p>
        <a href={doc.url} target="_blank" rel="noopener noreferrer">巨潮原文 PDF ↗</a>
      </details>)}
      {r.disclosures.map(([date, kind, stage], i) => <p key={i}>{date}　{kind}　{stage}</p>)}
      {r.news.map(([title, url]) => <p key={url}><a href={url} target="_blank" rel="noopener noreferrer">{title}</a></p>)}
      {!docs.length && !r.news.length && !r.disclosures.length && <p>未匹配已核公告或当日关联资讯。</p>}
      <small>人工公告按披露日期回顾，结构化记录仅限快照覆盖的公告日。资讯按当日可用版本筛选，不代表收盘时已知。{r.missing.news} {r.missing.events}</small>
    </Panel>
    <Panel title="历史异动与风险" region="moves" extra={r.day}>
      {w ? <>
        {w.windows.map(v => <p key={v.span + '/' + v.threshold}>{v.start} 起 {v.span} 日内 · {v.points} 个百分点（门槛 {v.threshold}）</p>)}
        <p>公开线索　{w.clues.join('、') || '未匹配'}</p>
        <small>对照 {w.benchmark} · 仅为数值观察，不能据此认定监管结论。</small>
      </> : <p>{r.missing.watch}</p>}
    </Panel>
  </>
}

export function StockView({ data: r }: { data: StockResearch }) {
  const p = usePalette()
  const d = r.daily
  const tint = (n?: number | null) => !n ? p.head : n > 0 ? p.up : p.down
  const scale = Math.max(1, ...r.buckets.map(n => Math.abs(n ?? 0)))
  return <div className="stock-study" style={{ color: p.text, borderColor: p.border }}>
    <Hero title={[r.name, r.symbol].filter(Boolean).join('　')} s="idle" statusText={tag(r)}
      subtitle={r.day + '　盘后复盘 · 行情为原始价格' + (r.status.includes('曾停牌') ? ' · ' + r.status : '')} kpis={[
        { k: '收盘 / 元', v: fmt(d?.close), sub: d ? '前收 ' + fmt(d.pre_close) : r.status },
        { k: '涨跌幅', v: percent(d?.pct_change), color: tint(d?.pct_change), sub: d?.turnover_ratio != null ? '换手 ' + fmt(d.turnover_ratio) + '%' : '换手缺失' },
        { k: '成交额', v: money(d?.amount), sub: d ? '成交 ' + fmt(d.volume / 1e4) + ' 万手' : r.status },
        { k: '资金净流入', v: money(r.flow), color: tint(r.flow), sub: r.flow == null ? r.missing.flow ?? '无有效净额' : '日级 · 独立口径' },
      ]} />
    <div className="stock-grid">
      <Price data={r} />
      <div>
        <Panel title="涨停与开板" region="limit" extra={r.day}>
          {r.limit ? <div className="stock-line"><div>首封时间<b>{r.limit.first ?? '—'}</b></div>
            <div>开板次数<b>{r.limit.opens ?? '—'}</b></div><div>收盘状态<b>{tag(r)}</b></div></div>
            : <p>{r.missing.limit ?? r.status}</p>}
        </Panel>
        <Topics data={r} />
      </div>
      <Panel title="各档买卖差额" region="flow" extra="万元">
        {r.buckets.length ? r.buckets.map((v, i) => <div className="stock-flow" key={i}>
          <span>{['特大单', '大单', '中单', '小单'][i]}</span>
          <div style={{ background: p.panel2 }}>{v != null && <i style={{ background: tint(v), width: Math.abs(v) * 50 / scale + '%',
            [v > 0 ? 'left' : 'right']: '50%' }} />}</div>
          <b style={{ color: tint(v) }}>{v == null ? '—' : fmt(v / 1e4)}</b>
        </div>) : <p>{r.missing.flow ?? r.status}</p>}
        <small>按订单规模计算买入减卖出，顶部净流入取独立字段。</small>
      </Panel>
      <Panel title="估值与股本" region="value" extra="收盘口径">
        <div className="stock-line"><div>总市值<b>{money(d?.market_cap)}</b></div><div>市净率<b>{fmt(d?.pb)}</b></div>
          <div>市盈率 TTM<b>{fmt(d?.pe_ttm)}</b></div></div>
        <small>日线与估值来自 Tushare。缺少首次可用时间的财报不拼接。</small>
        <small>核验 {dateTime(r.checked)} {r.version && ' · 板块批次 ' + r.version.slice(0, 10)}</small>
      </Panel>
    </div>
    <Evidence data={r} />
  </div>
}

export default function StockPage({ from, label }: { from?: string; label?: string }) {
  const params = parseStudy()
  const [result, set] = useState<StockResearch | StockUnavailable>()
  const [attempt, retry] = useState(0)
  const p = usePalette()
  useEffect(() => {
    document.getElementById('stock-title')?.focus({ preventScroll: true })
    const request = parseStudy()
    if (!request) return
    const controller = new AbortController()
    const stop = (reason: string) => {
      controller.abort()
      set({ scope: 'unavailable', reason })
    }
    const hide = () => stop('页面已离开，请重新核验盘后数据')
    const visible = () => { if (document.hidden) hide() }
    const timeout = window.setTimeout(() => stop('读取超时，请稍后重试'), 25000)
    const requested = Date.now()
    let expiry: number | undefined
    const start = window.setTimeout(async () => {
      if (document.hidden || controller.signal.aborted) return hide()
      try {
        const r = await getJson<StockResearch | StockUnavailable>('/api/app/stock' + location.search, controller.signal)
        if (controller.signal.aborted) return
        if (r.scope === 'unavailable') return set(r)
        if (r.schema_version !== 1 || r.scope !== 'close' || r.symbol !== request.symbol || r.day !== request.day
            || request.version && r.version !== request.version || r.daily && r.daily.dt !== r.day
            || r.candles.some((c, i) => c.dt > r.day || i > 0 && r.candles[i - 1].dt >= c.dt)
            || r.daily && r.candles.at(-1)?.dt !== r.day) return stop('证券、日期或版本不一致，已停止展示')
        const now = Date.now()
        const checked = Date.parse(r.checked)
        const remaining = Math.min(requested, checked) + 300000 - now
        if (typeof r.checked !== 'string' || !Number.isFinite(checked) || checked > now + 30000
            || remaining <= 0 || now - requested >= 25000) return stop('核验时间无效或已过期')
        expiry = window.setTimeout(() => stop('核验结果已过期'), remaining)
        set(r)
      } catch {
        if (!controller.signal.aborted) stop('个股数据读取失败')
      } finally { clearTimeout(timeout) }
    }, 0)
    document.addEventListener('visibilitychange', visible)
    window.addEventListener('pagehide', hide)
    return () => {
      controller.abort()
      clearTimeout(start); clearTimeout(timeout); clearTimeout(expiry)
      document.removeEventListener('visibilitychange', visible)
      window.removeEventListener('pagehide', hide)
    }
  }, [attempt])
  return <>
    <div className="stock-path" style={{ color: p.muted }}>
      <Button size="small" onClick={returnToSource}>‹ {label ? '返回' + label : fromSearch() ? '返回上一页' : '板块复盘'}</Button>
      <span>行情 / {from && from + ' / '}</span><h1 tabIndex={-1} id="stock-title" style={{ color: p.head }}>个股研究</h1>
      {params && <DatePicker aria-label="研究交易日" allowClear={false} size="small" style={{ marginLeft: 'auto', width: 128 }}
        value={dayjs(params.day)} onChange={v => {
          if (v && v.format('YYYY-MM-DD') !== params.day) switchStudy(params.symbol, v.format('YYYY-MM-DD'), null)
        }} />}
    </div>
    {!params ? <Hero s="idle" title="证券或日期无效" subtitle="只支持按交易日查看盘后研究，不支持回放参数。" />
      : !result ? <Hero s="running" title="正在核验盘后数据" />
      : result.scope === 'unavailable' ? <><Hero s="idle" title="个股研究暂不可用" subtitle={result.reason + '。可在上方手动选择其他已收盘交易日。'} />
        <Button onClick={() => { set(undefined); retry(n => n + 1) }}>重新核验</Button></>
      : <StockView data={result} />}
  </>
}
