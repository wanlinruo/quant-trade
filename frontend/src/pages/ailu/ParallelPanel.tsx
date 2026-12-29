import { useRef, useState } from 'react'
import { Button, Segmented } from 'antd'
import { Panel } from '../../page/Panel'
import { usePalette } from '../../theme/context'

type Book = {
  capital: number; variant: string; equity: number; market: number; daily: number; drawdown: number
  fees: number; buys: number; rejects: number; warning: number; unknown: number; possible: number; repair: number
}
type Series = { schema: string; ledger_sha256: string; days: { day: string; regime: string; books: Book[] }[] }
const names = ['A 一次', 'B 分批', 'C 分批＋警戒', 'D 分批＋修复', 'E 双向']
const variants = 'ABCDE'
const pct = (v: number) => (v * 100).toFixed(2) + '%'

function check(ok: boolean) {
  if (!ok) throw new Error('摘要格式、日期或账本核对失败')
}
function keys(row: object, fields: string) {
  check(Object.keys(row).sort().join(' ') === fields.split(' ').sort().join(' '))
}

export function parseSeries(text: string): Series {
  const data: Series = JSON.parse(text)
  keys(data, 'schema ledger_sha256 days')
  check(data.schema === 'kpl-observation-v1' && typeof data.ledger_sha256 === 'string' &&
    /^[a-f0-9]{64}$/.test(data.ledger_sha256) && Array.isArray(data.days) && data.days.length > 0)
  let previous = ''
  const last: number[] = [], peak: number[] = []
  for (const d of data.days) {
    keys(d, 'day regime books')
    check(typeof d.day === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(d.day) && d.day > previous &&
      new Date(d.day).toISOString().slice(0, 10) === d.day && ['strong', 'neutral', 'frozen'].includes(d.regime))
    previous = d.day
    check(Array.isArray(d.books) && d.books.length === 10)
    d.books.forEach((b, i) => {
      keys(b, 'capital variant equity market daily drawdown fees buys rejects warning unknown possible repair')
      check(b.capital === (i < 5 ? 100000 : 1000000) && b.variant === variants[i % 5])
      check([b.equity, b.market, b.fees, b.drawdown, b.daily].every(Number.isFinite) &&
        b.equity > 0 && b.equity < 1e12 && b.market >= 0 && b.market <= b.equity && b.fees >= 0 && b.fees < 1e12)
      check([b.buys, b.rejects].every(x => Number.isSafeInteger(x) && x >= 0 && x <= 1000) &&
        [b.warning, b.unknown, b.possible, b.repair].every(x => x === 0 || x === 1) &&
        b.possible <= b.warning && b.warning + b.unknown <= Number(d.regime === 'strong' && 'CE'.includes(b.variant)))
      check(b.repair === Number(d.regime === 'frozen' && b.buys > 0) && (!b.repair || 'DE'.includes(b.variant)))
      peak[i] = Math.max(peak[i] ?? b.capital, b.equity)
      check(Math.abs(b.daily - (b.equity / (last[i] ?? b.capital) - 1)) < 1e-9 &&
        Math.abs(b.drawdown - (1 - b.equity / peak[i])) < 1e-9)
      last[i] = b.equity
    })
  }
  return data
}

export function Comparison({ data, offset }: { data: Series; offset: number }) {
  const p = usePalette()
  const days = data.days
  const rows = names.map((name, i) => {
    const books = days.map(d => d.books[offset + i])
    const last = books[books.length - 1]
    const total = (key: 'fees' | 'buys' | 'rejects' | 'warning' | 'unknown' | 'possible' | 'repair') =>
      books.reduce((v, b) => v + b[key], 0)
    const daily = books.map(b => b.daily)
    const net = last.equity / last.capital - 1
    const curve = [0, ...books.map(b => b.equity / b.capital - 1)]
    return { name, net, curve, values: [pct(net), pct(Math.max(...books.map(b => b.drawdown))),
      pct(Math.min(...daily)), pct((1 + net) / (1 + Math.max(...daily)) - 1), pct(last.market / last.equity),
      total('fees').toFixed(2), total('buys'), total('rejects'), total('warning'), total('unknown'), total('possible'), total('repair')] }
  })
  const [a, b, c, d, e] = rows.map(r => r.net)
  const changes = [b - a, c - b, d - b, e - c, e - d, e - c - d + b]
  const all = rows.flatMap(r => r.curve)
  const top = Math.max(...all), span = top - Math.min(...all) || 1
  const y = (v: number) => 5 + 40 * (top - v) / span
  return <div data-region="kpl-comparison">
    <p>{days[0].day} 至 {days.at(-1)?.day} · {days.length} 日 · 强势 {days.filter(x => x.regime === 'strong').length} 日 · 冰点 {days.filter(x => x.regime === 'frozen').length} 日</p>
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 8 }}>
      {[
        ['双向组净收益', pct(e)], ['相对一次买入', ((e - a) * 100).toFixed(2) + ' 个百分点'],
        ['双向组最大回撤', rows[4].values[1]], ['可拦 / 修复买入', rows[4].values[10] + ' / ' + rows[4].values[11] + ' 日'],
      ].map(([label, value]) => <div key={label} style={{ flex: '1 0 120px', padding: 10, borderRadius: 4, background: p.panel2 }}>
        <span style={{ color: p.muted, fontSize: 12 }}>{label}</span>
        <div style={{ fontWeight: 600, fontSize: 17, marginTop: 4 }}>{value}</div>
      </div>)}
    </div>
    <div style={{ overflowX: 'auto' }}>
      <table style={{ width: '100%', whiteSpace: 'nowrap', fontSize: 12, textAlign: 'right', borderSpacing: '10px 6px' }}>
        <thead><tr>{['组别', '净值变化', '净收益', '最大回撤', '最差日', '去最佳日', '期末仓位', '费用元', '买入笔', '拒单笔', '首警日', '未知日', '可拦日', '修复买入日'].map(k => <th key={k}>{k}</th>)}</tr></thead>
        <tbody>{rows.map(r => <tr key={r.name}>
          <th scope="row" style={{ textAlign: 'left', position: 'sticky', left: 0, background: p.panel }}>{r.name}</th>
          <td><svg width="110" height="50" viewBox="0 0 110 50" aria-label={r.name + '累计收益'}>
            <path d={'M0 ' + y(0) + 'h110'} stroke={p.border}/>
            <polyline fill="none" stroke={p.accent} strokeWidth="2" points={r.curve.map((v,i) => [i * 110 / days.length, y(v)].join(',')).join(' ')}/>
          </svg></td>
          {r.values.map((v,i) => <td key={i}>{v}</td>)}
        </tr>)}</tbody>
      </table>
    </div>
    <p>累计净收益差（百分点）</p>
    <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap' }}>
      {['分批 B−A', '警戒 C−B', '修复 D−B', '警戒下修复 E−C', '修复下警戒 E−D', '交互 E−C−D+B'].map((k,i) =>
        <span key={k}>{k} <b>{(100 * changes[i]).toFixed(2)}</b></span>)}
    </div>
    <p>可拦日指首次明确警戒后，单独解除某一时点可买到的日期。未知停买单列。去最佳日按剔除一个最高日收益后复利计算。</p>
    <small style={{ overflowWrap: 'anywhere' }}>文件声明的账本 SHA-256　{data.ledger_sha256}（未核验原账本及交易日历）</small>
  </div>
}

export function ParallelPanel() {
  const [data, setData] = useState<Series>()
  const [offset, setOffset] = useState(0)
  const [error, setError] = useState(false)
  const picker = useRef<HTMLInputElement>(null)
  const revision = useRef(0)
  async function read(file?: File) {
    const id = ++revision.current
    setError(false)
    setData(undefined)
    if (!file) return
    try {
      check(file.size <= 4 * 1024 * 1024)
      const series = parseSeries(await file.text())
      if (id === revision.current) setData(series)
    } catch {
      if (id === revision.current) setError(true)
    }
  }
  return <Panel title="KPL 五组离线观察" extra={<Segmented value={offset} onChange={setOffset}
    options={[{ label: '10 万主组', value: 0 }, { label: '100 万容量对照', value: 5 }]} />}>
    <p>仅在本机读取 comparison.json（最多 4 MB）。结果为假设撮合，不能证明策略当时收到行情或实际成交，不计入前向 20 / 60 日验收。</p>
    <Button size="small" onClick={() => picker.current?.click()}>{data ? '更换摘要' : '导入摘要'}</Button>
    <span role="status" style={{ marginLeft: 8 }}>{data && '已载入 · 每日 10 份账本'}</span>
    <input ref={picker} hidden type="file" accept=".json" aria-label="导入五组摘要" onChange={e => { void read(e.target.files?.[0]); e.target.value = '' }}/>
    {error && <p role="alert">读取失败，请核对摘要格式、大小和十份账本。</p>}
    {data && <Comparison data={data} offset={offset}/>}
  </Panel>
}
