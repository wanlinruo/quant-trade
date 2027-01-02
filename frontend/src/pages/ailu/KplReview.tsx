import { useState } from 'react'
import { Drawer } from 'antd'
import { fetchMinutes } from '../../api/ailu'
import type { KplMetric, KplReview, KplWorkbench } from '../../api/contracts.gen'
import { EChart } from '../../page/EChart'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { usePalette } from '../../theme/context'

const paints = ['#08765a', '#2e876b', '#acd9c6', '#e3ece7', '#f6e4e3', '#f6b5ab', '#cc504d', '#ad313b']
const percent = (x?: number | null) => x == null ? '—' : (x * 100).toFixed(2) + '%'
const ratio = (x: number | null) => x == null ? null : +(x * 100).toFixed(2)

export function MarketReview({ review, pick }: { review: KplReview; pick(symbol: string): void }) {
  const p = usePalette()
  const [index, choose] = useState(1)
  const [open, expand] = useState(false)
  const [focus, select] = useState('')
  const [query, search] = useState('')
  const [all, show] = useState(false)
  const points = review.points
  const point = points[index]
  const sectors = point.sectors
  const selected = sectors.find(s => s.code === focus)
  const leaders = point.leaders?.filter(x => !focus || x.code === focus)
  const term = query.trim().toUpperCase()
  const cells = term ? sectors.filter(x => (x.name + x.code).toUpperCase().includes(term))
    : all || sectors.length <= 20 ? sectors : [...sectors.slice(0, 10), ...sectors.slice(-10)]
  const switchTo = (i: number) => { choose(i); select('') }
  const clocks = points.map(x => x.clock)
  const ticks = [...clocks.slice(0, 5), '', ...clocks.slice(5)]
  return <>
    <div className="kp-grid">
      <Panel region="kpl-breadth" title="全市场情绪 · 涨跌广度"
        extra={<button className="kp-link" onClick={() => expand(true)}>采样明细 ↗</button>}>
        <div className="kp-bar"><b>{point.clock}</b>
          <span style={{ color: p.up }}>● 高于竞价 {percent(point.rise)}</span>
          <span style={{ color: p.down }}>● 低于竞价 {percent(point.fall)}</span>
          <small>可比 {point.seen ?? '—'} / {review.total} 家 · 占比下界</small>
        </div>
        <EChart label="九时点涨跌广度" height={182} onClick={event => {
          const i = (event as { dataIndex?: number }).dataIndex
          if (i != null && ticks[i]) { switchTo(clocks.indexOf(ticks[i])); expand(true) }
        }} option={{
          grid: { left: 42, right: 22, top: 12, bottom: 27 },
          xAxis: { type: 'category', data: ticks, axisLabel: { interval: 0, hideOverlap: true }, boundaryGap: false },
          yAxis: { type: 'value', min: 0, max: 100, interval: 25, axisLabel: { formatter: '{value}%' } },
          series: (['rise', 'fall'] as const).map((key, i) => ({
            name: i ? '低于竞价下界 %' : '高于竞价下界 %', type: 'line', color: i ? p.down : p.up,
            connectNulls: false, symbol: 'circle', showAllSymbol: true,
            data: ticks.map(clock => clock ? { value: ratio(points[clocks.indexOf(clock)][key]), symbolSize: point.clock === clock ? 11 : 6 } : null),
          })),
        }} />
        <small>{review.source} · T−1 沪深非 ST 正成交样本 · 缺报价保留在分母中</small>
        <Drawer title="采样明细" open={open} onClose={() => expand(false)}>
          <p>{review.source} · 高于 / 低于竞价占比下界 · 可比家数</p>
          {points.map((x, i) => <p key={x.clock}><button onClick={() => switchTo(i)} aria-pressed={index === i}>{x.clock}</button>
           　{percent(x.rise)}　{percent(x.fall)}　{x.seen ?? '—'} / {review.total}</p>)}
        </Drawer>
      </Panel>
      <Panel region="kpl-budget" title="动态仓位" extra={<small>早盘退潮锁 · {point.locked == null ? '缺证' : point.locked ? '已触发' : '未触发'}</small>}>
        <div className="kp-budget">
          {['早盘研究上限', '尾盘领涨股 · 已确认'].map((title, j) => <div key={title}><small>{title}</small>
            {points.slice(j ? 5 : 0, j ? 9 : 5).map((x, i) =>
              <button key={x.clock} aria-pressed={point === x} onClick={() => switchTo(j ? i + 5 : i)}>
                {x.clock}<b>{j ? x.leaders ? x.leaders.length + ' 只' : '—' : i === 4 ? '仅观察'
                  : x.cap ? [...new Set(x.cap)].join('–') + '%' : '—'}</b></button>)}
          </div>)}
        </div>
        <small>按原报价帧累计退潮锁 · 上限不代表可用资金</small>
      </Panel>
    </div>
    <div className="kp-grid">
      <Panel region="kpl-heat" title={point.clock + ' · 板块热力图'} extra={<div className="kp-tools">
        <input type="search" aria-label="搜索板块" value={query} placeholder={'搜索 ' + sectors.length + ' 个板块'}
          onChange={e => { search(e.target.value); select('') }} />
        {['强弱两端', '全部'].map((label, i) => <button key={label} aria-pressed={all === !!i}
          onClick={() => { show(!!i); search(''); select('') }}>{label}</button>)}
      </div>}>
        <div className="kp-scale">T−1 成分 · 高于竞价占比下界
          <span>0% {paints.map(c => <i key={c} style={{ background: c, display: 'inline-block', width: 12, height: 9 }} />)} 100%</span>
        </div>
        <div className="kp-heat">{cells.map(s => {
          const k = Math.min(7, Math.floor(s.rise * 8))
          return <button key={s.code} aria-pressed={focus === s.code} onClick={() => select(focus === s.code ? '' : s.code)}
            style={{ background: paints[k], color: k < 2 || k > 5 ? 'white' : '#222' }}>
            {s.name}<strong>{(s.rise * 100).toFixed(1)}%</strong></button>
        })}</div>
        <small>{selected ? selected.name + ' · 第 ' + (sectors.indexOf(selected) + 1) + ' 名 · 可比 ' + selected.seen + '/' + selected.size
          : cells.length ? '点击板块联查核心领涨 · 固定色阶' : term ? '没有匹配板块' : '板块广度缺证'}</small>
      </Panel>
      <Panel region="kpl-leaders" title="核心领涨" extra={<small>{selected?.name ?? '前五中的强板块'} · 已确认 {leaders?.length ?? '—'} 只</small>}>
        <div className="kp-scale">标的 / 板块<span>较竞价　同伴优势（百分点）</span></div>
        <div className="kp-leaders">{leaders?.map(x => <button className="kp-leader" key={x.symbol} onClick={() => pick(x.symbol)}>
          <span><b>{review.metrics[x.symbol]?.name} {x.symbol}</b><span className="kp-tag">{sectors.find(s => s.code === x.code)?.name}</span></span>
          <strong style={{ color: p.up }}>{percent(x.change)}</strong><strong>+{x.edge.toFixed(2)}</strong>
        </button>)}</div>
        {!leaders?.length && <p>{leaders ? '前五强板块领涨榜无匹配' : '领涨证据不足'}</p>}
      </Panel>
    </div>
  </>
}

export function MinuteChart({ data, symbol }: { data: KplWorkbench; symbol: string }) {
  const p = usePalette()
  const { data: trace, error } = useFetch(signal => fetchMinutes(data, symbol, signal), [data, symbol])
  const bars = trace?.minutes
  if (!trace || !bars?.length) return <p>{error || (trace ? '分时缺证' : '读取分时…')}</p>
  const band: import("echarts").LineSeriesOption["markArea"] = { silent: true, itemStyle: { color: p.accent, opacity: .12 }, data: [[{ xAxis: '14:30' }, { xAxis: '15:00' }]] }
  return <>
    <small>{trace.source} · 价格（元） / 成交额（万元）</small>
    <EChart height={210} label={symbol + ' 分时价格与成交额'} option={{
      grid: [{ left: 52, right: 20, top: 12, height: 106 }, { left: 52, right: 20, top: 132, height: 50 }],
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      xAxis: [0, 1].map(gridIndex => ({ gridIndex, type: 'category', data: bars.map(x => x.clock),
        axisLabel: { show: !!gridIndex, interval: 59 } })),
      yAxis: [0, 1].map(gridIndex => ({ gridIndex, type: 'value', scale: !gridIndex, splitNumber: gridIndex ? 1 : 3 })),
      series: [
        { name: '价格', type: 'line', showSymbol: false, connectNulls: false, data: bars.map(x => x.price), markArea: band },
        { name: '成交额（万）', type: 'bar', xAxisIndex: 1, yAxisIndex: 1, markArea: band,
          data: bars.map(x => x.amount == null ? null : +(x.amount / 10000).toFixed(4)) },
      ],
    }} />
  </>
}

const fields = ['day_change', 'recent', 'amount'] as const
type Field = typeof fields[number]
export function useMetrics(review: KplReview | null) {
  const [sort, order] = useState<{ key: Field; desc: boolean } | null>(null)
  const metric = (s: string): KplMetric | undefined => review?.metrics[s]
  return {
    metric,
    compare(a: string, b: string) {
      if (!sort) return 0
      const x = metric(a)?.[sort.key], y = metric(b)?.[sort.key]
      if (x == null || y == null) return Number(x == null) - Number(y == null)
      return sort.desc ? y - x : x - y
    },
    headers: review && fields.map((key, i) => <th key={key}><button className="kp-link"
      onClick={() => order({ key, desc: sort?.key !== key || !sort.desc })}>
      {['当日涨幅', '近 15 分', '成交额'][i]}{sort?.key === key ? sort.desc ? ' ↓' : ' ↑' : ' ↕'}</button></th>),
    cells(s: string) {
      const m = metric(s)
      return review && <><td>{percent(m?.day_change)}</td><td>{percent(m?.recent)}</td>
        <td>{m?.amount == null ? '—' : (m.amount / 1e8).toFixed(2) + ' 亿'}</td></>
    },
  }
}
