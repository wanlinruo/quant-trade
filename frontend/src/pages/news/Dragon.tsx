import { useEffect, useState } from 'react'
import { Button, Input } from 'antd'
import { getJson } from '../../api/client'
import type { DragonReport, NewsUnavailable } from '../../api/contracts.gen'
import { Panel } from '../../page/Panel'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import './dragon.css'

const percent = (n: number | null) => n === null ? '—' : (100 * n).toFixed(2) + '%'
const amount = (s: string | null) => s === null ? '未披露' : s.replace(/\B(?=(\d{3})+(?!\d))/g, ',')

export function Dragon({ version }: { version: number }) {
  const [result, set] = useState<DragonReport | NewsUnavailable>()
  useEffect(() => {
    const controller = new AbortController()
    const fail = (reason: string) => {
      if (!controller.signal.aborted) set({ schema_version: 1, reason })
      controller.abort()
    }
    const timeout = setTimeout(() => fail('龙虎榜读取超时'), 10000)
    getJson<DragonReport | NewsUnavailable>('/api/app/dragon', controller.signal).then(r => {
      if (controller.signal.aborted || document.hidden || location.search) return
      if ('reason' in r) return fail(r.reason)
      const age = Date.now() - Date.parse(r.created)
      const limit = 25 * 3600000
      if (r.schema_version !== 1 || !r.entries?.length || !r.directory?.length || r.windows?.length !== 3 ||
        !Number.isFinite(age) || age < 0 || age >= limit) return fail('龙虎榜快照异常或过期')
      set(r)
    }).catch(() => fail('龙虎榜读取失败')).finally(() => clearTimeout(timeout))
    return () => { controller.abort(); clearTimeout(timeout) }
  }, [version])
  useEffect(() => {
    if (!result || 'reason' in result) return
    const expiry = setTimeout(() => set({ schema_version: 1, reason: '龙虎榜快照已过期' }),
      Math.max(0, Date.parse(result.created) + 25 * 3600000 - Date.now()))
    return () => clearTimeout(expiry)
  }, [result])
  if (!result) return <p>正在读取盘后披露…</p>
  if ('reason' in result) return <p role="status">缺失 · {result.reason} · #884</p>
  return <DragonReview key={result.fingerprint} data={result} />
}

export function DragonReview({ data }: { data: DragonReport }) {
  const p = usePalette()
  const [filter, change] = useState('全部')
  const [search, find] = useState('')
  const [lookup, query] = useState('')
  const [selected, pick] = useState(0)
  const rows = data.entries.filter(r => (filter === '全部' || r.period === filter) &&
    [r.name, r.symbol, r.reason, ...r.seats.map(s => s.exalter)].some(s => s.includes(search.trim())))
  const current = rows[selected]
  const directory = data.directory.filter(d => [d.name, ...d.orgs].some(s => s.includes(lookup.trim())))
  const counts = new Map<string, number>()
  for (const r of data.entries) counts.set(r.symbol, (counts.get(r.symbol) ?? 0) + 1)
  return <div className="dragon">
    <div className="event-brief" style={{ background: p.panel, borderColor: p.border }}>
      <b>{data.session}　盘后龙虎榜</b>
      <span>{counts.size} 只证券　{data.entries.length} 项披露　{[...counts.values()].filter(n => n > 1).length} 只多次上榜</span>
      <small>Tushare · 采集完成 {dateTime(data.created)}</small>
    </div>
    <div className="dragon-grid">
      <Panel title="上榜原因" extra={rows.length + ' 项'}>
        <Input allowClear placeholder="代码、简称、原因或席位" value={search}
          onChange={e => { find(e.target.value); pick(0) }} />
        <div className="dragon-options">{['全部', '单日', '多日', '分类披露', '待核'].map(t =>
          <Button aria-label={t} aria-pressed={filter === t} size="small" key={t} type={filter === t ? 'primary' : 'default'}
            onClick={() => { change(t); pick(0) }}>{t}</Button>)}</div>
        <div className="dragon-list" key={filter + search}>
          {rows.map((r, i) => <button key={i} aria-pressed={current === r} onClick={() => pick(i)}
            style={{ borderLeftColor: current === r ? p.accent : 'transparent', color: current === r ? p.accent : p.text }}>
            <b>{r.name}</b>　{r.symbol}　{r.period} {(counts.get(r.symbol) ?? 0) > 1 && '· 多次'}
            <br /><small>{r.reason}</small>
          </button>)}
          {!rows.length && '没有匹配的上榜事项'}
        </div>
      </Panel>
      <Panel title={current ? current.name + '　' + current.symbol : '披露明细'} extra="单位 · 元">
        {current && <>
          <p>{current.period} · {current.reason}</p>
          <p>榜单买入 <b>{current.buy === null ? "买入总额缺失" : amount(current.buy)}</b>　卖出 <b>{current.sell === null ? "卖出总额缺失" : amount(current.sell)}</b></p>
          {current.period === '分类披露' && <p style={{ color: p.warn }}>投资者分类可能包含上下级，禁止相加或当作营业部。</p>}
          {(['0', '1'] as const).map(side => <table key={side}>
            <thead><tr><th>{side === '0' ? '买入榜' : '卖出榜'} · {current.period === '分类披露' ? '分类' : '席位原名'}</th><th>买入额</th><th>卖出额</th></tr></thead>
            <tbody>{!current.seats.some(s => s.side === side) && <tr><td colSpan={3}>该方向未披露</td></tr>}
              {current.seats.filter(s => s.side === side).map((s, i) =>
              <tr key={i}><td style={{ color: s.exalter === '机构专用' ? p.accent : p.text }}>{s.exalter}</td>
                <td>{amount(s.buy)}</td><td>{amount(s.sell)}</td></tr>)}</tbody>
          </table>)}
          <small>top_list / top_inst · 按披露原因分列。同名席位保留原序，不合计多次上榜金额。多日为规则窗口，实际起止日待核。榜单仅覆盖部分成交。</small>
        </>}
      </Panel>
    </div>
    <Panel title="单日榜后续表现" extra={data.start + ' 至 ' + data.session}>
      <table><thead><tr>{['窗口', '最晚上榜日', '有效 / 到期', '证券数', '均值', '中位数', '沪深300', '跑赢次数'].map(t =>
        <th key={t}>{t}</th>)}</tr></thead><tbody>
        {data.windows.map(w => <tr key={w.length}><td>{w.length} 日</td><td>{w.cutoff}</td>
          <td>{w.valid} / {w.eligible}</td><td>{w.symbols}</td><td>{percent(w.average)}</td>
          <td>{percent(w.middle)}</td><td>{percent(w.index_mean)}</td><td>{w.wins ?? '样本不足'}</td></tr>)}
      </tbody></table>
      <small>仅沪深 A 股单日榜，按证券日去重。首次披露时刻未知，从下一交易日收盘起按收盘价与昨收比值连乘，与同窗沪深 300 等权对照。
        缺行情剔除，少于 5 个有效起始日或 30 个证券日不展示收益。上榜选择偏差、窗口重叠及数据修订限制外推，仅作历史描述。</small>
    </Panel>
    <Panel title="游资公开名录" extra="Tushare · hm_list">
      <p>供应商列出的关联机构仅供查阅，无法据此识别交易者或确认当日参与。</p>
      <Input allowClear placeholder="查询名录或关联机构" value={lookup} onChange={e => query(e.target.value)} />
      <div className="event-sources">{directory.map((d, i) => <div className="event-line" key={i}>
        <b>{d.name}</b>　{d.orgs.join('、') || '关联机构未知'}</div>)}
        {!directory.length && '名录无匹配'}</div>
    </Panel>
  </div>
}
