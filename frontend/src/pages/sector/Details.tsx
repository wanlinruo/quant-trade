import { useContext } from 'react'
import { Reading, ResearchLink } from '../stock/journey'
import { memo, useDeferredValue, useState } from 'react'
import { Button, Drawer, Segmented, Switch, Table, type TableColumnsType } from 'antd'
import { RightOutlined } from '@ant-design/icons'
import { Panel } from '../../page/Panel'
import { Value } from '../../page/Value'
import { int, pct, signedPct } from '../../page/format'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { compare, sealSequence, type Concept, type Kind, type Review, type Stock } from './review'

function amount(stock: Stock) {
  return stock.amount === null ? null : (stock.amount / 1e8).toFixed(2)
}

function StockName({ stock }: { stock: Stock }) {
  const p = usePalette()
  return <button className="sector-link" style={{ color: p.head }}>
    {stock.name || stock.symbol} {stock.name && <Num size={11} color={p.muted}>{stock.symbol.slice(0, 6)}</Num>}
  </button>
}

type PickStock = (symbol: string) => void

function ReviewStatus({ review }: { review: Review }) {
  return review.official ? <StatusTag s="closed" text="盘后正式榜" /> : <StatusTag s="warn" text="盘后研究 · 未定版" />
}

function ResearchNote({ review }: { review: Review }) {
  const p = usePalette()
  return review.researchNote ? <div className="sector-research" style={{ color: p.muted, fontSize: 12, marginBottom: 8 }}>
    <ReviewStatus review={review} /> {review.researchNote}
  </div> : null
}

function Rotation({ review, concept: c }: { review: Review; concept: Concept }) {
  const p = usePalette()
  const move = c.rotation
  const seals = sealSequence(review, c)
  const ratio = c.metrics.advance.value
  const market = review.summary.ratio
  const spread = ratio === null || market === null ? null : (ratio - market) * 100
  return <details style={{ marginTop: 10, color: p.muted, fontSize: 12, lineHeight: 1.9 }}>
    <summary style={{ cursor: 'pointer', color: p.head }}>强弱与扩散 · {spread === null ? '缺少可比样本' :
      '上涨占比较市场 ' + (spread > 0 ? '+' : '') + spread.toFixed(2) + ' 个百分点'}</summary>
    <div>市场基准为沪深非 ST 有效样本，共 {int(review.summary.valid)} 家。</div>
    {move ? <div>相邻交易日共同有效 {int(move.common)} 家，两日均涨 {int(move.risingBoth)} 家，
      转涨 {int(move.turnedUp)} 家，由涨转平或跌 {int(move.lostAdvance)} 家。</div>
      : <div>缺少相邻交易日共同有效样本，无法比较扩散。</div>}
    {seals ? <>
      <div>盘后涨停 {seals.total} 家，其中开板后收盘封住
        {seals.reopened === null ? '的家数缺失' :
          ' ' + seals.reopened + ' 家（' + pct(seals.reopened / seals.total, 1) + '）'}。</div>
      {seals.sequence ? <div>最早首封 {seals.sequence.leaders} 家，随后 30 自然分钟内首封 {seals.sequence.within} 家，
        更晚 {seals.sequence.later} 家。含午休，仅表示先后顺序。</div>
        : <div>首封时间不完整，不比较先后。</div>}
    </> : <div>无完整涨停样本，无法比较首封与回封。</div>}
  </details>
}

function Overview({ concept: c, review, openStock }: { concept: Concept; review: Review; openStock: PickStock }) {
  const p = usePalette()
  const { advance, change } = c.metrics
  const history = c.history.filter(h => h.day <= review.day && h.available)
  const leaders = [['最早首封', 'earliest'], ['最高板', 'highest'], ['成交额第一', 'largest']] as const
  return <Panel region="detail" title={<>{c.name} <Num color={p.muted} size={12}>{c.code}</Num></>}
    info="首封和高度仅比较涨停股，成交额第一覆盖全部有效成员。"
    extra={<span style={{ color: p.muted }}>有效 {int(c.valid)} / {int(c.members)} 家</span>}>
    <ResearchNote review={review} />
    <div className="sector-stats" style={{ color: p.muted }}>
      <div>上涨占比<div>{advance.value === null ? <Missing why={advance.missing} /> :
        <Num size={18} color={p.head}>{pct(advance.value, 2)}</Num>}</div>{int(c.advancing)} / {int(c.valid)} 家上涨</div>
      <div>成交额变化<div>{change.value === null ? <Missing why={change.missing} /> :
        <Num size={18} color={change.value > 0 ? p.up : change.value < 0 ? p.down : p.head}>{signedPct(change.value)}</Num>}</div>
        {c.comparable === null ? '缺少可比样本' : `${int(c.comparable)} 家可比`}</div>
      <div data-region="history">近期上涨占比
        {!history.length && <div><Missing why="无可展示的历史记录" /></div>}
        {history.map(h => <div key={h.day} className="sector-history">
          <Num size={11}>{h.day.slice(5).replace('-', '/')}</Num>
          {h.ratio !== null ? <div style={{ background: p.grid }}>
            <div style={{ height: 6, background: h.day === review.day ? p.accent : p.line, width: 100 * h.ratio + '%' }} />
          </div> : <span />}
          <Value size={12} color={p.head} v={pct(h.ratio, 2)} why="当日上涨占比缺失" />
        </div>)}
      </div>
    </div>
    <div className="sector-leaders" data-region="leaders" style={{ background: p.panel2, color: p.muted }}>
      {leaders.map(([label, key]) => {
        const group = c[key]
        const first = review.stocks.find(s => s.symbol === group.symbols[0])
        const note = !first ? null : key === 'earliest' ? first.firstSeal :
          key === 'highest' ? (first.height === null ? null : first.height + ' 板') :
          first.amount === null ? null : amount(first) + ' 亿元'
        return <div key={label}>
          <div>{label}</div>
          {group.symbols.length === 0 ? <span>{group.missing || '缺失'}</span> : <>
            <div style={{ color: p.head, fontWeight: 550, fontSize: 14 }}>
              {group.symbols.map((s, i) => <button key={s} className="sector-link" onClick={() => openStock(s)}>
                {i > 0 && '、'}{review.stocks.find(x => x.symbol === s)?.name || s}
              </button>)}
            </div>
            <div>{note ?? <Missing why={label + '数值缺失'} />}{group.symbols.length > 1 && ` · ${group.symbols.length} 只并列`}</div>
          </>}
        </div>
      })}
    </div>
    <Rotation review={review} concept={c} />
  </Panel>
}

export const ConceptDetails = memo(function ConceptDetails({ concept, review, openStock, mobile }: {
  concept: Concept; review: Review; openStock: PickStock; mobile: boolean
}) {
  // 窄屏先展示概况。只延后新表格的挂载，不延后日期、概念或名单的切换。
  const renderTable = useDeferredValue(true, !mobile)
  const p = usePalette()
  const { up, broken } = concept.metrics
  const [tab, setTab] = useState<Kind>(up.value === 0 && broken.value ? 'Z' : 'U')
  const rows = review.stocks.filter(s => s.kind === tab && s.concepts.includes(concept.code))
  const columns: TableColumnsType<Stock> = [
    { title: '股票', key: 'name', render: (_, s) => <StockName stock={s} /> },
    { title: '首封时间', key: 'first', width: '19%', align: 'right', render: (_, s) =>
      <Value v={s.firstSeal} why="首封时间缺失" color={concept.earliest.symbols.includes(s.symbol) ? p.accent : p.text} /> },
    { title: '开板次数', key: 'opens', width: '15%', align: 'right', render: (_, s) => <Value v={s.opens} why="开板次数缺失" /> },
    { title: '高度', key: 'height', width: '13%', align: 'right', render: (_, s) =>
      <Value v={s.height === null ? null : s.height + ' 板'} why="涨停高度缺失" color={concept.highest.symbols.includes(s.symbol) ? p.accent : p.text} /> },
    { title: '成交额 / 亿', key: 'amount', width: '18%', align: 'right', render: (_, s) => <Value v={amount(s)} why="成交额缺失" /> },
    { key: 'more', width: 28, render: () => <RightOutlined style={{ fontSize: 10, color: p.muted }} /> },
  ]
  const count = tab === 'U' ? up : broken
  return <>
    <Overview {...{ concept, review, openStock }} />
    <Panel region="stocks" title={concept.name + ' · 个股明细'} flush info="按盘后名单展示，成交额单位为亿元。"
      extra={<Segmented<Kind> size="small" value={tab} onChange={setTab} options={[
        { value: 'U', label: '涨停 ' + (up.value ?? '缺失') }, { value: 'Z', label: '炸板 ' + (broken.value ?? '缺失') },
      ]} />}>
      <ResearchNote review={review} />
      {count.value === null ? <p>{count.missing}</p> : !renderTable ? <p>正在加载个股明细…</p> :
        <Table<Stock> key={tab} size="small" className="qs-click sector-stocks" pagination={false} rowKey="symbol"
          onRow={s => ({ onClick: () => openStock(s.symbol) })} scroll={{ y: 408, x: 505 }}
          columns={tab === 'U' ? columns : columns.filter(x => x.key !== 'first' && x.key !== 'height')} dataSource={rows} />}
      <div className="sector-foot" style={{ color: p.muted }}>
        原始成员 {int(concept.members)} 家　·　排除 {int(concept.excluded)} 家　·　缺失 {int(concept.missing)} 家　·　有效 {int(concept.valid)} 家
      </div>
    </Panel>
  </>
})

interface DrawerProps {
  label?: string
  review: Review
  picked: string[]
  overlap: boolean
  symbol?: string
  openStock: (symbol?: string) => void
  closeOverlap: () => void
  jump: (code: string) => void
}

function Overlap({ review, picked, openStock }: Pick<DrawerProps, 'review' | 'picked' | 'openStock'>) {
  const [kind, setKind] = useState<Kind>('U')
  const [shared, filter] = useState(true)
  return <>
    <div className="sector-line" style={{ marginBottom: 10 }}>
      <Segmented<Kind> size="small" value={kind} onChange={setKind} options={[{ value: 'U', label: '涨停' }, { value: 'Z', label: '炸板' }]} />
      <span style={{ marginLeft: 'auto' }}>仅看重叠</span><Switch aria-label="仅看重叠" size="small" checked={shared} onChange={filter} />
    </div>
    <Comparison {...{ review, picked, openStock, kind, shared }} />
  </>
}

function Comparison({ review, picked, openStock, kind, shared }:
  Pick<DrawerProps, 'review' | 'picked' | 'openStock'> & { kind: Kind; shared: boolean }) {
  const p = usePalette()
  const result = compare(review, picked, kind)
  if (result.missing !== null) return <MissingBlock why={result.missing} issue={881} />
  const names = new Map(review.concepts.map(c => [c.code, c.name]))
  const totals = [[kind === 'U' ? '涨停归属次数' : '炸板归属次数', result.total],
    ['去重后股票数', result.rows.length], ['同时属于多个概念', result.shared.length]] as const
  return <>
    <div className="sector-line">
      {picked.map(code => <span key={code}>{names.get(code)} <Num color={p.accent}>{result.rows.filter(r => r.hits.includes(code)).length}</Num></span>)}
    </div>
    <div className="sector-totals" style={{ background: p.panel }}>
      {totals.map(([label, value]) => <div key={label}><div style={{ color: p.muted }}>{label}</div>
        <Num size={21} color={p.head}>{value}</Num></div>)}
    </div>
    <Table size="small" pagination={false} className="qs-click" dataSource={shared ? result.shared : result.rows}
      rowKey={r => r.stock.symbol} onRow={r => ({ onClick: () => openStock(r.stock.symbol) })} columns={[
        { title: '股票', render: (_, r) => <StockName stock={r.stock} /> },
        { title: '命中', align: 'center', render: (_, r) => <Num>{r.hits.length}</Num> },
        { title: '所属概念（限已选）', render: (_, r) => r.hits.map(code => names.get(code)).join(' · ') },
      ]} />
    <p style={{ color: p.muted }}>按证券代码去重，归属关系不代表涨停原因。</p>
  </>
}

export function ReviewDrawers(props: DrawerProps) {
  const { review, picked, symbol, overlap, openStock, closeOverlap, jump } = props
  const reading = useContext(Reading)
  const notice = review.researchNote && <p><ReviewStatus review={review} /> {review.researchNote}</p>
  const stock = review.stocks.find(s => s.symbol === symbol)
  const p = usePalette()
  return <>
    <Drawer open={overlap && !reading} destroyOnHidden={!reading} size="min(620px, 100vw)" onClose={closeOverlap} title="跨概念重叠" extra={review.day}>
      {notice}
      <Overlap {...props} />
    </Drawer>
    <Drawer open={!!stock && !reading} destroyOnHidden={!reading} size="min(500px, 100vw)" onClose={() => openStock()} title="个股详情" extra={review.day}>
      {notice}
      {stock && <>
        <div className="sector-line" style={{ marginBottom: 14 }}>
          <b style={{ fontSize: 20 }}>{stock.name || stock.symbol}</b>{stock.name && stock.symbol}
          <StatusTag s="closed" text={stock.kind === 'U' ? '涨停' : stock.kind === 'Z' ? '炸板' : '其他有效成员'} />
        </div>
        <div style={{ marginBottom: 14 }}>
          <ResearchLink symbol={stock.symbol} day={review.day} version={review.version} label={props.label ?? '板块复盘'} />
        </div>
        <Panel title="当日表现" info="首封与连板高度仅展示涨停股的盘后直取值。">
          <div className="sector-facts">
            <div>首次封板<div><Value v={stock.firstSeal} why="缺少首封记录" /></div></div>
            <div>连板高度<div><Value v={stock.height === null ? null : stock.height + ' 板'} why="缺少连板记录" /></div></div>
            <div>开板次数<div><Value v={stock.opens} why="开板次数缺失" /></div></div>
            <div>成交额（亿元）<div><Value v={amount(stock)} why="成交额缺失" /></div></div>
          </div>
        </Panel>
        <Panel title="当日概念归属">
          <div className="sector-line">{review.concepts.filter(c => stock.concepts.includes(c.code)).map(c =>
            <Button key={c.code} size="small" style={picked.includes(c.code) ? { color: p.accent, borderColor: p.accent } : undefined}
              onClick={() => jump(c.code)}>{c.name}</Button>)}</div>
        </Panel>
        <p style={{ color: p.muted }}>仅展示本批次包含的归属，不能据此判断涨停原因。</p>
      </>}
    </Drawer>
  </>
}
