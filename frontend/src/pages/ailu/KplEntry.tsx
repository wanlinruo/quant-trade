import { useState } from 'react'
import { Drawer } from 'antd'
import type { KplCandidate, KplWorkbench } from '../../api/contracts.gen'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { MissingBlock } from '../../ui/Missing'

// 新五组只定义研究规则。旧实验的同名组和原策略账户均不能提供执行数据。
export const groups = [
  { id: 'A', name: '早盘一次', share: '100%', morning: '一次', late: '不参与', purpose: '作为早盘一次入场的基准' },
  { id: 'B', name: '早盘分批', share: '100%', morning: '分三批', late: '不参与', purpose: '与 A 比较早盘分批的影响' },
  { id: 'C', name: '双窗各一次', share: '⅔', morning: '一次', late: '一次', purpose: '与 A 比较预留尾盘资金的影响' },
  { id: 'D', name: '双窗分批', share: '⅔', morning: '分三批', late: '首批一半，末批用余量', purpose: '与 C 比较两个窗口分批的影响' },
  { id: 'E', name: '动态分批', share: '动态', morning: '逐批确认', late: '逐批确认', purpose: '研究动态分配和逐批确认的共同影响' },
]

export const isFinalist = (row: KplCandidate) => row.status === 'buy' || row.status === 'wait'

export function KplEntry({ data, stock, source, select, review, group, choose }: {
  data: KplWorkbench; stock: string | null; source: string
  select(symbol: string): void; review(): void; group: string; choose(id: string): void
}) {
  const [drawer, setDrawer] = useState<'rules' | 'trades' | null>(null)
  const active = groups.find(g => g.id === group) ?? groups[0]
  const rows = data.candidates?.filter(isFinalist)
  const selected = rows?.find(r => r.symbol === stock)
  const count = rows?.filter(r => r.status === 'buy').length
  const wait = rows?.filter(r => r.status === 'wait').length
  const time = data.recorded_at?.slice(11, 19)
  const early = data.cutoff.slice(11, 19) <= '14:45:00'
  const title = active.id + ' 组 · ' + active.name
  return <div className="kp-study">
    <Hero s="warn" statusText={source} title="原策略竞价筛选"
      subtitle={<>{data.session} · 当前截止 {data.cutoff.slice(11, 19)} · 不含同秒<br />{data.message}</>} kpis={[
      { k: '竞价入选', v: count == null ? '缺证' : count + ' 只', sub: wait == null ? '候补缺证' : '候补 ' + wait + ' 只' },
      { k: '尾盘入选', v: data.tail ? (data.tail.selected == null ? '未确定' : data.tail.selected.length + ' 只')
        : early ? '未到时点' : '缺证',
        sub: data.tail ? '盘后重建 · ' + data.tail.state : early ? '14:45 终筛' : '缺少独立尾盘名单' },
      { k: '五组共同仓位上限', v: '缺证', sub: '无共同预算记录' },
      { k: title, v: '执行缺证', sub: '未接入新版账本' },
    ]} />
    <DayPlot group={group} choose={choose} data={data} rules={() => setDrawer('rules')} />
    <Panel flush title="五组执行对照" region="kpl-entry-groups" extra={<span className="kp-note">金额单位为元 · 截至 {data.cutoff.slice(11, 19)} 前</span>}>
      <div className="kp-scroll">
        <table><thead><tr>{['组别', '早盘预算占比', '早盘方式', '尾盘方式', '早盘买入', '尾盘买入', '执行记录', '仓位', '单位净值', '收益率', '当前回撤', '交割单'].map(h => <th key={h}>{h}</th>)}</tr></thead>
          <tbody>{groups.map(g => <tr key={g.id} onClick={() => choose(g.id)} data-current={active.id === g.id}>
            <td><button className="kp-link" aria-pressed={active.id === g.id} onClick={() => choose(g.id)}>{g.id}　{g.name}</button></td>
            <td>{g.share}</td><td>{g.morning}</td><td>{g.late}</td>
            {['早盘', '尾盘', '执行', '仓位', '净值', '收益', '回撤'].map(k => <td key={k}>缺证</td>)}
            <td><button className="kp-link" aria-label={g.id + ' 组交割单'} onClick={() => {
              choose(g.id)
              setDrawer('trades')
            }}>明细 ↗</button></td>
          </tr>)}</tbody>
        </table>
      </div>
      <div className="kp-gap"><b>{title}</b>　{active.purpose}。早盘占比以共同预算为基数，不代表实际仓位。</div>
    </Panel>
    <div className="kp-grid kp-selection">
      <Panel title="竞价入选与候补" region="kpl-entry-list"
        extra={<span className="kp-note">{source} · {time ?? '无筛选时标'}</span>}>
        <div className="kp-scroll">
          <table><thead><tr>{['证券代码', '筛选状态', '竞价主题', '开盘涨幅', '竞价额占昨额', group + ' 组判定'].map(h => <th key={h}>{h}</th>)}</tr></thead>
            <tbody>{rows?.map(r => <tr key={r.symbol} data-current={stock === r.symbol}>
              <td><button className="kp-link" aria-pressed={stock === r.symbol} onClick={() => select(r.symbol)}>{r.symbol}</button></td>
              <td data-result={r.status}>{r.status === 'buy' ? '入选' : '候补'}</td>
              <td>{r.theme_name || '—'}</td>
              {[r.open_pct, r.bid_amt_ratio_pct].map((n, i) => <td key={i}>{n == null ? '—' : n.toFixed(2) + '%'}</td>)}
              <td>缺证</td>
            </tr>)}</tbody>
          </table>
        </div>
        {!rows?.length && <p>{rows ? '本次筛选无入选或候补，不能据此判断是否空仓。' : data.message}</p>}
        <button className="kp-link" onClick={review}>回查选股中心 ↗</button>
      </Panel>
      <Panel title="执行明细" region="kpl-entry-detail" extra={<span className="kp-note">{title}</span>}>
        {selected ? <>
          <div className="kp-pair"><b>{selected.symbol}</b><button className="kp-link" onClick={review}>核对筛选依据 ↗</button></div>
          <div className="kp-pair">{source} · {time}<b>{selected.status === 'buy' ? '入选' : '候补'}</b></div>
          <div className="kp-pair">竞价主题<b>{selected.theme_name || '—'}</b></div>
          <p>{selected.reason}</p>
        </> : <p>{rows?.length ? '选择证券代码核对原策略筛选依据。' : '暂无可联查的筛选标的。'}</p>}
        <div className="kp-pair">计划 / 委托量<b>缺证</b></div>
        <div className="kp-pair">成交股数 / 金额<b>缺证</b></div>
        <div className="kp-gap">缺少本组的批次记录，无法核对计划、委托、受阻或成交。原策略筛选不能证明本组收到信号。#971</div>
      </Panel>
    </div>
    <Drawer title={drawer === 'rules' ? '入场规则' : title + ' · 交割单'} open={drawer !== null} onClose={() => setDrawer(null)}>
      {drawer === 'rules' ? <>
        <p>新版五组共用选股名单和仓位上限，分别记账。表中比例仅用于比较研究规则。</p>
        <h3>早盘</h3>
        <p>按竞价名单在 09:32、09:35、09:45 检查。A、C 一次，B、D 分三批，E 动态分配并逐批确认。</p>
        <h3>尾盘</h3>
        <p>14:30 冻结监控池。未锁定停买且高于竞价的股票占比下界达到 50% 才继续筛选。14:45 终筛，14:55 只复核执行，14:57 起停止新增。</p>
        <p>E 组还要求原入选主线仍在前五且保持强势，个股最近一分钟上涨。退潮锁定后停止新增。</p>
        <h3>预算与撮合</h3>
        <p>按当时权益和共同上限扣除持仓市值、未完成买单占用，再以现金为限。尾盘按入选标的等分，跳过的份额当批不挪用。</p>
        <p>研究规则按检查时的分钟收价计算整手计划。下一分钟价额有效、低于涨停且未超预算才模拟撮合。本站未计算成交、费用或滑点。</p>
      </> : <>
        <p>{data.session} · 上海时间 {data.cutoff.slice(11, 19)} 前</p>
        <p>交割单缺证。新版五组未接入独立委托和成交账本，无法核对成交笔数、金额或费用。</p>
        <p>旧版同名实验、原策略筛选和单日仿真均不计入本组。</p>
      </>}
    </Drawer>
  </div>
}

const moments = [
  ['09:25', '竞价'], ['09:32', '首批'], ['09:35', '二批'], ['09:40', '观察'], ['09:45', '末批'],
  ['10:00', '闭窗'], ['14:30', '冻结'], ['14:45', '终筛'], ['14:46', '首批撮合'], ['14:55', '复核'],
  ['14:56', '末批撮合'], ['14:57', '竞价边界'], ['15:00', '收盘'],
]
const scales = {
  仓位: ['100%', '75%', '50%', '25%', '0%'],
  收益率: ['10%', '5%', '0%', '−5%', '−10%'],
  单位净值: ['1.10', '1.05', '1.00', '0.95', '0.90'],
  回撤: ['0%', '−5%', '−10%', '−15%', '−20%'],
}

// 刻度仅作坐标参照。没有可核验的序列时不绘制基准线、数据点或连线。
export function EmptyPlot({ scale, labels, why }: { scale: string[]; labels: string[]; why: string }) {
  return <div className="kp-plot">
    {scale.map((tick, i) => <div className="kp-guide" key={tick} style={{ top: i * 100 / (scale.length - 1) + '%' }}>
      <span>{tick}</span></div>)}
    <MissingBlock why={why} issue={971} height={104} />
    <div className="kp-ticks">{labels.map(t => <span key={t}>{t}</span>)}</div>
  </div>
}

export function DayPlot({ group, choose, data, rules }: {
  group: string; choose(id: string): void; data: KplWorkbench; rules?: () => void
}) {
  const [metric, setMetric] = useState<keyof typeof scales>('仓位')
  return <Panel title="日内仓位与执行" region={rules ? 'kpl-entry-curve' : 'kpl-exit-curve'}
    extra={<>{rules && <button className="kp-link" onClick={rules}>入场规则</button>}
      <div className="kp-modes">{(Object.keys(scales) as (keyof typeof scales)[]).map(k =>
        <button key={k} aria-pressed={metric === k} onClick={() => setMetric(k)}>{k}</button>)}</div></>}>
    <div className="kp-series">{groups.map(g =>
      <button key={g.id} aria-pressed={g.id === group} onClick={() => choose(g.id)}>
        <i className="kp-key" data-id={g.id} />{g.id} {g.name}　缺证</button>)}</div>
    <div className="kp-sessions"><span>早盘竞价与入场</span><span>盘中观察</span><span>尾盘筛选与执行</span></div>
    <EmptyPlot scale={scales[metric]} labels={moments.map(([t, name]) => t + '\n' + name)}
      why={group + ' 组缺少逐时持仓和权益记录，无法绘制' + metric + '。'} />
    <div className="kp-caption">共同上限 · 买入 · 拦截 · 跳过　均缺证<span>截至 {data.cutoff.slice(11, 19)} 前</span></div>
  </Panel>
}
