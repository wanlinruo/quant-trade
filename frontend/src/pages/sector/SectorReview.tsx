import { memo, type Ref, useEffect, useMemo, useRef, useState } from 'react'
import { Button, Checkbox, Input, Table, type TableColumnsType, type TableProps, type TableRef } from 'antd'
import { ArrowDownOutlined, SearchOutlined, SwapOutlined } from '@ant-design/icons'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { int, pct, signedPct } from '../../page/format'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { ConceptDetails, ReviewDrawers } from './Details'
import { compare, completeLists, metrics, ranked, type Concept, type Review, type ReviewProps, type SortKey } from './review'
import './sector.css'

const narrow = '(max-width: 1150px)'
const rankHeight = () => matchMedia(narrow).matches ? Math.round(window.innerHeight * 0.6) : 0
const labels = ['有涨停的概念', '过半成员上涨', '有效股上涨占比', '涨停 / 炸板']

function Unavailable({ why }: { why: string }) {
  const block = <MissingBlock why={why} issue={881} />
  return <div className="sector">
    <Hero s="idle" title="板块复盘暂不可用" subtitle={why}
      kpis={labels.map(k => ({ k, v: <Missing why={why} /> }))} />
    <div className="sector-grid">
      <Panel title={metrics[0][2]} region="rank">{block}</Panel>
      <div><Panel title="概念概况" region="detail">{block}</Panel>
        <Panel title="个股明细" region="stocks">{block}</Panel></div>
    </div>
  </div>
}

// 先判断视图资格再挂载交互。撤证、回放或换批次时同步销毁旧表格和两个抽屉。
export function SectorReview({ day, phase, eligibility, review, focus }: ReviewProps & { focus?: string }) {
  if (phase !== 'close') return <Unavailable why="盘中回放不展示盘后结果" />
  if (!eligibility.available) return <Unavailable why={eligibility.reason} />
  if (!review || !day.trim() || review.day !== day || !eligibility.version.trim() || review.version !== eligibility.version)
    return <Unavailable why="缺少所选交易日及批次的盘后结果" />
  if (!completeLists(review)) return <Unavailable why="概念或个股名单缺失、重复或与明细不符" />
  const matches = review.concepts.filter(c => c.name === focus)
  const initial = matches.length === 1 ? matches[0].code : undefined
  return <Results initial={initial} key={JSON.stringify([day, review.version, initial])} review={review} />
}

function Summary({ review }: { review: Review }) {
  const p = usePalette()
  const { headline, summary: s, concepts } = review
  return <Hero s={review.researchNote && !review.official ? 'warn' : 'closed'}
    statusText={review.official ? '盘后正式榜' : review.researchNote ? '盘后研究 · 未定版' : undefined}
    title={headline} subtitle={review.researchNote ?? '沪深非 ST · 按当日成分统计，一只股票可属于多个概念'} kpis={[
    { k: labels[0], v: s.withUp === null ? <Missing why="部分概念缺涨停名单" /> : `${s.withUp} / ${concepts.length}`, sub: '至少 1 家涨停' },
    { k: labels[1], v: `${s.majority} / ${concepts.length}`, sub: '平盘计入有效成员' },
    { k: labels[2], v: pct(s.ratio, 2) ?? <Missing why="有效股上涨占比缺失" />, sub: `${int(s.advancing)} / ${int(s.valid)} 家上涨` },
    { k: labels[3], v: <><span style={{ color: p.up }}>{s.up}</span> / {s.broken} 家</>, sub: '沪深市场按股票去重' },
  ]} />
}

// 下钻时榜单由 CSS 隐藏，保留滚动容器，返回时再更新选中行。
const RankTable = memo(function RankTable({ covered, tableRef, ...props }: TableProps<Concept> & {
  covered: boolean; tableRef: Ref<TableRef>
}) {
  return <Table<Concept> ref={tableRef} {...props} />
}, (prev, next) => next.covered && prev.dataSource === next.dataSource)

function Results({ review, initial }: { review: Review; initial?: string }) {
  const p = usePalette()
  const { concepts } = review
  const [by, sort] = useState<SortKey>('up')
  const [query, search] = useState('')
  const [code, select] = useState(initial)
  const [picked, pick] = useState<string[]>([])
  const [mobile, showDetail] = useState(false)
  const [overlap, showOverlap] = useState(false)
  const [symbol, openStock] = useState<string>()
  const [height, setHeight] = useState(rankHeight)
  const [full, setFull] = useState(false)
  // 按全榜规模选择渲染方式，输入搜索词时不替换表格和焦点。
  const longList = height > 0 && concepts.length > 50
  const origin = useRef<HTMLElement | null>(null)
  const table = useRef<TableRef>(null)
  const grid = useRef<HTMLDivElement>(null)
  const scroll = useRef(0)
  const rows = useMemo(() => ranked(concepts, by, query), [concepts, by, query])
  // 窄屏跨概念跳转只切换明细，排行仍保留原搜索结果和滚动位置。
  const active = (mobile ? concepts : rows).find(c => c.code === code) ?? rows[0]
  const up = useMemo(() => compare(review, picked, 'U'), [review, picked])
  const max = Math.max(0, ...concepts.map(c => Math.abs(c.metrics[by].value ?? 0)))

  useEffect(() => {
    const layout = window.matchMedia(narrow)
    const resize = () => setHeight(rankHeight())
    const reset = () => { resize(); showDetail(false) }
    layout.addEventListener('change', reset)
    window.addEventListener('resize', resize)
    return () => {
      layout.removeEventListener('change', reset)
      window.removeEventListener('resize', resize)
    }
  }, [])

  useEffect(() => {
    if (!initial) return
    const frame = requestAnimationFrame(() => {
      table.current?.scrollTo({ key: initial })
      choose(initial)
    })
    return () => cancelAnimationFrame(frame)
  }, [initial])

  function choose(id: string) {
    select(id)
    if (matchMedia(narrow).matches) {
      if (!mobile) scroll.current = window.scrollY
      showDetail(true)
      requestAnimationFrame(() => grid.current?.scrollIntoView({ block: 'start' }))
    }
  }

  function jump(id: string) {
    openStock(undefined)
    showOverlap(false)
    choose(id)
    if (!matchMedia(narrow).matches) {
      if (!rows.some(c => c.code === id)) search('')
      requestAnimationFrame(() => table.current?.scrollTo({ key: id }))
    }
  }

  const columns: TableColumnsType<Concept> = [
    { title: '对比', key: 'check', width: 48, align: 'center', render: (_, c) =>
      <Checkbox aria-label={`对比${c.name}`} disabled={c.metrics.up.value === null && c.metrics.broken.value === null}
        checked={picked.includes(c.code)} onClick={e => e.stopPropagation()}
        onChange={e => pick(e.target.checked ? [...picked, c.code] : picked.filter(x => x !== c.code))} /> },
    { title: '排名', key: 'rank', width: 50, align: 'center', render: (_, c) => {
      const m = c.metrics[by]
      return m.rank === null ? <Missing why={m.missing} /> :
        <Num color={m.rank <= 3 ? p.accent : p.muted} weight={m.rank <= 3 ? 600 : 400}>{m.rank}</Num>
    } },
    { title: '概念', key: 'concept', ellipsis: true, render: (_, c) =>
      <button className="sector-link" style={{ color: active?.code === c.code ? p.accent : p.head }}>{c.name}</button> },
    ...metrics.map(([key, label, , width]): TableColumnsType<Concept>[number] => ({
      key, width, align: 'right',
      title: <button className="sector-link" aria-pressed={key === by} style={{ color: key === by ? p.accent : p.text }}
        onClick={() => { sort(key); table.current?.scrollTo({ top: 0 }) }}>
        {label}{key === by && <ArrowDownOutlined aria-hidden="true" style={{ fontSize: 11, marginLeft: 4 }} />}
      </button>,
      render: (_, c) => {
        const m = c.metrics[key]
        if (m.value === null) return <Missing why={m.missing} />
        const v = m.value
        const color = key === 'change' && v !== 0 ? (v > 0 ? p.up : p.down) : key === by ? p.head : p.text
        return <div style={{ position: 'relative', paddingRight: 3 }}>
          {by === key && max > 0 && <span style={{ position: 'absolute', inset: '0 0 0 auto', borderRadius: 2,
            width: Math.abs(v) / max * 100 + '%', background: p.accent + '20' }} />}
          <Num color={color} weight={key === by ? 600 : 400}>
            {key === 'change' ? signedPct(v) : key === 'advance' ? pct(v, 2) : key === 'highest' ? v + ' 板' : v}
          </Num>
        </div>
      },
    })),
  ]

  return <div className="sector">
    <Summary review={review} />
    <div className={mobile ? 'sector-grid showing' : 'sector-grid'} ref={grid}>
      <Panel region="rank" title={metrics.find(m => m[0] === by)?.[2]} flush
        info="五项指标分别排名，同值并列。按名称或代码筛选，全榜名次不变。"
        extra={<div className="sector-line">
          <span style={{ color: p.muted }}>{rows.length} 个概念</span>
          {longList && <Checkbox checked={full} onChange={e => setFull(e.target.checked)}>完整表格</Checkbox>}
          <Input size="small" allowClear prefix={<SearchOutlined />} style={{ width: 182 }} aria-label="搜索概念"
            placeholder="概念名称 / 代码" value={query}
            onChange={e => { search(e.target.value); table.current?.scrollTo({ top: 0 }) }} />
        </div>}>
        <RankTable tableRef={table} covered={mobile} rowKey="code" className="qs-click sector-rank" size="small" pagination={false}
          columns={columns} dataSource={rows} rowClassName={c => c.code === active?.code ? 'qs-row-sel' : ''}
          virtual={longList && !full} scroll={{ y: height || 612, x: 610 }}
          onRow={c => ({ onClick: e => {
            origin.current = e.currentTarget.querySelector('button')
            choose(c.code)
          } })} />
        <div className="sector-line sector-foot" style={{ background: p.panel2 }}>
          已选 {picked.length} 个概念
          <span style={{ color: p.muted }}>{up.missing !== null ? up.missing :
            <>{up.total} 次涨停归属，去重后 {up.rows.length} 只</>}</span>
          <Button size="small" type="text" style={{ marginLeft: 'auto' }} disabled={!picked.length} onClick={() => pick([])}>清空</Button>
          <Button size="small" type="primary" icon={<SwapOutlined />} disabled={picked.length < 2}
            onClick={e => { origin.current = e.currentTarget; showOverlap(true) }}>
            查看重叠{up.missing === null && ` · ${up.shared.length} 只`}
          </Button>
        </div>
      </Panel>
      <div className="sector-right">
        <Button size="small" className="sector-back" onClick={() => {
          showDetail(false)
          requestAnimationFrame(() => {
            window.scrollTo(0, scroll.current)
            if (origin.current?.isConnected) origin.current.focus({ preventScroll: true })
            else grid.current?.querySelector<HTMLButtonElement>('.sector-rank button[aria-pressed="true"]')?.focus()
            origin.current = null
          })
        }}>‹ 返回概念排行</Button>
        {height > 0 && !code ? null : active ? <ConceptDetails key={active.code} mobile={height > 0} concept={active} review={review} openStock={openStock} /> :
          <Panel title="个股明细"><p>没有匹配的概念，请更换关键词。</p></Panel>}
      </div>
    </div>
    <ReviewDrawers label={overlap ? "跨概念重叠" : active?.name} {...{ review, picked, overlap, symbol, openStock, jump }} closeOverlap={() => showOverlap(false)} />
  </div>
}
