import { useState } from 'react'
import { Drawer } from 'antd'
import type { KplWorkbench } from '../../api/contracts.gen'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { DayPlot, EmptyPlot, groups } from './KplEntry'

const methods = [
  { id: 'X0', name: '基准退出', rule: '移动止盈 · 末时点未封板退出' },
  { id: 'X1', name: '红灯止损', rule: '基准 + 红灯止损' },
  { id: 'X2', name: '市况退出', rule: '红灯保护 · 市场动态退出' },
  { id: 'X3', name: '三级联动', rule: '市场、板块、个股三级联动' },
  { id: 'X4', name: '动态分批', rule: '三级联动 · 按风险分批' },
]
type Selection = {
  data: KplWorkbench; group: string; choose(id: string): void
  method: string; setMethod(id: string): void
}

function Summary({ data, group, method, acceptance = false }: Pick<Selection, 'data' | 'group' | 'method'> & { acceptance?: boolean }) {
  const entry = groups.find(g => g.id === group)
  const exit = methods.find(m => m.id === method)
  const items = acceptance
    ? [['累计收益率', '累计盈亏'], ['当日收益率', '当日盈亏'], ['账户权益（元）', '单位净值'], ['最大回撤', '仓位'], ['入场组排名', '未排名']]
    : [['持仓市值（元）', '持仓数量'], ['隔夜可卖', '可卖股数'], ['今日锁定', '当日买入'], ['浮动盈亏（元）', '持仓成本']]
  return <Hero s="idle" title={<>{acceptance ? '策略验收' : '退出研究'} · {group}–{method}　{entry?.name} / {exit?.name}</>}
    subtitle={<>{data.session} · 截至 {data.cutoff.slice(11, 19)} 前<br />正式{acceptance ? '组合' : '持仓'}账本未接入 · #971</>}
    kpis={items.map(([k, sub]) => ({ k, v: '缺证', sub }))} />
}

const intraday = ['09:30', '10:30', '11:30', '14:00', '15:00']

export function ExitRules() {
  return <>
    {methods.map(m => <p key={m.id}>{m.id} {m.name} · {m.rule}</p>)}
    <p>仅按可卖批次核对退出。缺少持仓和成交账本，无法判断锁定、卖出或盈亏。#971</p>
  </>
}

export function KplExit({ data, group, choose, method, setMethod, stock, review }: Selection & {
  stock: string | null; review(): void
}) {
  const [filter, setFilter] = useState('全部')
  const [lots, setLots] = useState(false)
  const context = stock ? '筛选联查 · ' + stock : '未选筛选标的'
  const path = group + '–' + method
  return <div className="kp-study">
    <Summary {...{ data, group, method }} />
    <DayPlot {...{ data, group, choose }} />
    <div className="kp-grid kp-holdings">
      <Panel title={'持仓监控 · ' + group + ' 组'} flush region="kpl-holdings"
        extra={<><div className="kp-modes">{['全部', '可卖', '锁定', '已退出'].map(label =>
          <button key={label} aria-pressed={filter === label} onClick={() => setFilter(label)}>{label}</button>)}</div>
          <button className="kp-link" onClick={review}>入场研究 ↗</button></>}>
        <div className="kp-scroll"><table>
          <thead><tr>{['标的', '持股 / 可卖', '成本 / 现价', '浮动盈亏', '最大回撤', '退出状态', '交割单'].map(h => <th key={h}>{h}</th>)}</tr></thead>
          <tbody><tr><td colSpan={7} className="kp-empty">{filter} · 持仓缺证 · 未接入买入成交和可卖批次，无法确认是否空仓。#971</td></tr></tbody>
        </table></div>
        <p className="kp-caption">{context} · 筛选记录不能证明持仓</p>
      </Panel>
      <Panel title={'同笔入场退出路径 · ' + path} region="kpl-path" extra={<button className="kp-link" onClick={() => setLots(true)}>成交批次 ↗</button>}>
        <div className="kp-caption">{context}<span>相对入场涨幅</span></div>
        <EmptyPlot scale={['10%', '5%', '0%', '−5%', '−10%']} labels={intraday}
          why="缺少入场批次、持仓期间行情及退出成交，无法配对。" />
        <div className="kp-caption">持有期最高浮盈　缺证<span>价格最大回撤　缺证</span></div>
        <div className="kp-batch">{['市场', '板块', '个股'].map(k =>
          <div className="kp-pair" key={k}><b>{k}</b>联动依据缺证</div>)}</div>
        <Drawer title={path + ' · 成交批次'} open={lots} onClose={() => setLots(false)}>
          <p>{context} · {data.session} · 截至 {data.cutoff.slice(11, 19)} 前</p>
          <p>成交批次缺证，无法核对持仓来源、可卖数量及已退出股数。#971</p>
        </Drawer>
      </Panel>
    </div>
    <Panel title="退出对照与卖后跟踪" region="kpl-exit-plan" flush extra={<span>{group} 组 · {context}</span>}>
      <div className="kp-scroll"><table>
        <thead><tr>{['退出策略', '可卖后的执行依据', '当前状态', '卖出时间', '已卖 / 剩余股数', '已实现盈亏', '综合收益率'].map(h => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>{methods.map(m => <tr key={m.id} data-current={m.id === method} onClick={() => setMethod(m.id)}>
          <td><button className="kp-link" aria-pressed={m.id === method} onClick={() => setMethod(m.id)}>
            <i className="kp-key" data-id={m.id} />{m.id} {m.name}</button></td>
          <td>{m.rule}</td><td>缺证</td><td>缺证</td><td>缺证</td><td>缺证</td><td>缺证</td>
        </tr>)}</tbody>
      </table></div>
      <div className="kp-caption kp-observe"><b>卖后观察 · {path}</b>{context} · 缺少实际卖出与后续行情 #971
        {['当日收盘', '第 1 日', '第 3 日', '第 5 日'].map(t => <span key={t}>{t}　缺证</span>)}</div>
    </Panel>
  </div>
}

export function KplAcceptance({ data, group, choose, method, setMethod, period, navigate }: Selection & {
  period: string; navigate(view: 'kpl-entry' | 'kpl-exit'): void
}) {
  const [intra, setIntra] = useState(false)
  const pair = group + '–' + method
  return <div className="kp-study">
    <Summary {...{ data, group, method }} acceptance />
    <div className="kp-grid kp-proof">
      <Panel title="策略组合矩阵 · 累计收益率" region="kpl-matrix" extra={data.session}
        info="横向比较退出法，纵向比较入场组。点击组合联动收益曲线和绩效表。">
        <div className="kp-matrix">
          <span>入场 ＼ 退出</span>{methods.map(m => <span key={m.id} data-active={method === m.id}>{m.id} {m.name}</span>)}
          {groups.map(g => <div className="kp-matrix-row" key={g.id}>
            <b data-active={group === g.id}><i className="kp-key" data-id={g.id} />{g.id} {g.name}</b>
            {methods.map(m => <button key={m.id} aria-pressed={group === g.id && method === m.id}
              onClick={() => { choose(g.id); setMethod(m.id) }}>
              {g.id}–{m.id}{g.id === 'A' && m.id === 'X0' && ' · 参照'}<strong>缺证</strong>
            </button>)}
          </div>)}
        </div>
        <p className="kp-note">25 个组合均缺少独立执行账本，无法比较累计收益。#971</p>
      </Panel>
      <Panel title={pair + ' · 收益曲线'} region="kpl-returns" extra={<div className="kp-modes">
        <button aria-pressed={!intra} onClick={() => setIntra(false)}>累计净值</button>
        <button aria-pressed={intra} onClick={() => setIntra(true)}>当日分时</button></div>}>
        <div className="kp-caption"><b>{pair}　·　A–X0（参照）</b><span>{intra ? data.session : period} · 区间收益缺证</span></div>
        <EmptyPlot scale={intra ? ['5%', '2.5%', '0%', '−2.5%', '−5%'] : ['1.10', '1.05', '1.00', '0.95', '0.90']}
          labels={intra ? intraday : ['期初', '交易日', data.session.slice(5)]}
          why={intra ? '缺少昨收权益和盘中估值，无法绘制当日分时。' : '缺少连续结算记录，无法绘制累计净值。'} />
        <div className="kp-caption kp-observe">截至 {data.cutoff.slice(11, 19)} 前<span>买入 / 卖出　缺证</span></div>
        <div className="kp-jumps">
          <button className="kp-link" onClick={() => navigate('kpl-entry')}>入场研究 ↗</button>
          <button className="kp-link" onClick={() => navigate('kpl-exit')}>退出研究 ↗</button>
        </div>
      </Panel>
    </div>
    <Panel title="入场组绩效排名" region="kpl-rank" flush extra={method + ' · 按组别展示，缺证不排名 · #971'}>
      <div className="kp-scroll"><table>
        <thead><tr>{['排名', '较上日', '入场组', '入场方式', '退出方式', '累计收益', '当日收益', '区间收益', '单位净值', '最大回撤', '仓位', '买 / 卖', '状态'].map(h => <th key={h}>{h}</th>)}</tr></thead>
        <tbody>{groups.map(g => <tr key={g.id} data-current={group === g.id} onClick={() => choose(g.id)}>
          <td>缺证</td><td>缺证</td><td><button className="kp-link" aria-pressed={group === g.id} onClick={() => choose(g.id)}>{g.id} 组</button></td>
          <td>{g.name}</td><td>{method}</td>
          {['累计', '当日', '区间', '净值', '回撤', '仓位', '交易', '状态'].map(k => <td key={k}>缺证</td>)}
        </tr>)}</tbody>
      </table></div>
    </Panel>
  </div>
}
