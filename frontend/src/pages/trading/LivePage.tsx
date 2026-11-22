import { Button, Descriptions, Drawer, Result, Table } from 'antd'
import { useMemo, useState } from 'react'
import { fetchLive, fetchOrders, type RiskLimit, type TradingPosition } from '../../api/trading'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { pct, signedPct } from '../../page/format'
import { axisHm, dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { ackMedian, dayNote, useTradingDay, yuan } from './common'
import { DrawerNav } from '../../page/DrawerNav'
import { navigate } from '../../shell/router'

const NODE_NAME: Record<string, string> = { core: 'live-core', agent: '执行网关 / QMT 执行器', market: '行情网关' }
const signed = (v: number) => `${v >= 0 ? '+' : ''}${v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`

/** 子弹图（原型）：灰竖线 = 70% 提醒线，红线 = 硬上限；拿不到当前值显示缺失。 */
function Bullet({ r }: { r: RiskLimit }) {
  const p = usePalette()
  const fmt = (v: number) => r.unit === 'ratio' ? pct(v) : yuan(v)
  const used = r.ratio == null ? null : Math.min(1.2, r.ratio)
  const c = r.state === 'blocked' ? p.bad : r.state === 'warning' ? p.warn : p.info
  return <div style={{ marginBottom: 12 }}>
    <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 12 }}>
      <span style={{ color: p.text }}>{r.label}</span>
      <span>{r.value == null ? <Missing why="当前事实不足，不能计算" /> : <Num size={12} color={c}>{fmt(r.value)}</Num>}<span style={{ color: p.muted }}> / {fmt(r.limit)}</span></span>
    </div>
    <div style={{ position: 'relative', height: 8, background: p.idle, borderRadius: 2, marginTop: 4 }}>
      {used != null && <div style={{ width: `${(used / 1.2) * 100}%`, height: '100%', background: c, borderRadius: 2 }} />}
      <div title="70% 提醒线" style={{ position: 'absolute', left: `${(0.7 / 1.2) * 100}%`, top: -2, bottom: -2, width: 1, background: p.muted }} />
      <div title="硬上限" style={{ position: 'absolute', left: `${(1 / 1.2) * 100}%`, top: -3, bottom: -3, width: 2, background: p.bad }} />
    </div>
  </div>
}

export function LivePage() {
  const p = usePalette(); const day = useTradingDay()
  const [position, setPosition] = useState<TradingPosition | null>(null)
  const { data, error } = useFetch((s) => fetchLive(day, s), [day])
  // 下单往返：取所选交易日委托，复用委托页的“意图 → 券商受理”中位（纯派生）
  const orders = useFetch((s) => fetchOrders(day, s), [day])
  // 当日分时（health-observer 每 60 秒留存，#709 B2）优先；没有样本时退回近 30 日收盘观测并标注
  const intraday = data?.enabled ? (data.intraday ?? []) : []
  const intradayOption = useMemo<EChartsOption | null>(() => intraday.length >= 2 ? ({
    grid: { left: 64, right: 12, top: 12, bottom: 24 }, tooltip: { trigger: 'axis' },
    xAxis: { type: 'time', axisLabel: { formatter: (v: number) => axisHm(v) } },
    yAxis: { type: 'value', scale: true },
    series: [{ name: '总资产（券商快照）', type: 'line', data: intraday.map((x) => [Date.parse(x.at), x.total_value]), connectNulls: false, showSymbol: false, lineStyle: { color: p.line }, areaStyle: { color: p.line, opacity: 0.08 } }],
  }) : null, [intraday, p])
  const option = useMemo<EChartsOption | null>(() => data?.enabled && data.equity.length ? ({
    grid: { left: 64, right: 12, top: 12, bottom: 24 }, tooltip: { trigger: 'axis' },
    xAxis: { type: 'category', data: data.equity.map((x) => x.day), boundaryGap: false },
    yAxis: { type: 'value', scale: true },
    series: [{ name: '总资产（原始观测）', type: 'line', data: data.equity.map((x) => x.total_value), connectNulls: false, showSymbol: false, lineStyle: { color: p.line }, areaStyle: { color: p.line, opacity: 0.08 } }],
  }) : null, [data, p])
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="实盘查询未启用" />
  const d = data
  const posture = d.posture === 'trading' ? 'ok' : d.posture === 'reduce_only' ? 'bad' : 'idle'
  const total = d.observation.total_value
  const mv = d.observation.market_value
  const ack = orders.data?.enabled ? ackMedian(orders.data.orders) : null
  // 现价 = 直取市值 ÷ 持仓（纯派生）；浮动盈亏 = 市值 − 成本 × 持仓；占总资产 = 市值 ÷ 总资产
  const lastOf = (r: TradingPosition) => r.last_price ?? (r.market_value != null && r.total_qty ? r.market_value / r.total_qty : null)
  // 今日涨跌 = 现价 ÷ 昨收 − 1（昨收为 stk_limit 直取 pre_close，纯派生）
  const chgOf = (r: TradingPosition) => { const last = lastOf(r); return last == null || !r.pre_close ? null : last / r.pre_close - 1 }
  const pnlOf = (r: TradingPosition) => r.market_value != null && r.avg_cost != null ? r.market_value - r.avg_cost * r.total_qty : null
  const weightOf = (r: TradingPosition) => r.market_value != null && total ? r.market_value / total : null
  const pnlSum = d.positions.reduce<number | null>((a, r) => { const v = pnlOf(r); return v == null || a == null ? null : a + v }, 0)
  const exposure = d.risks.find((r) => r.id === 'total_exposure')
  return <>
    <Hero s={posture} statusText={d.posture_label} title={d.posture_label}
      subtitle={<>{dayNote(d.day)} · 总资产为券商原始观测；缺完整资金流水时不计算收益。 <a onClick={() => navigate('recon')}>去对账与风控 →</a></>}
      kpis={[
        { k: '总资产（原始观测）', v: total == null ? <Missing why={d.missing.account ?? '缺失'} /> : yuan(total), sub: <>收益率 <Missing why={d.missing.return_ratio ?? '缺资金变动流水，不能把总资产变化当投资收益'} /></> },
        { k: '持仓市值 / 敞口', v: mv == null ? <Missing why="券商未上报" /> : yuan(mv), sub: mv != null && total ? `${pct(mv / total)}${exposure ? ` · 上限 ${pct(exposure.limit)}` : ''}` : undefined },
        { k: '今日委托', v: d.order_count ?? <Missing why="券商未上报" />, onClick: () => navigate('orders') },
        { k: '停机闸', v: d.kill.label, color: d.kill.state === 'stopped' ? p.bad : d.kill.state === 'clear' ? p.ok : p.muted, onClick: () => navigate('recon') },
      ]} />
    <div className="qs-grid-21">
      <Panel title="链路每一段现在通吗？" info="从决策到下单的各环节，按数据流从左到右；框内是最近一次直取心跳的年龄 / 阈值。读不到为未知。">
        <div data-region="topology" style={{ display: 'flex', alignItems: 'center', gap: 6, overflowX: 'auto', padding: '6px 0 12px' }}>
          {d.heartbeats.map((x, i) => <div key={x.source} style={{ display: 'contents' }}>
            {i > 0 && <span aria-hidden style={{ color: p.muted, whiteSpace: 'nowrap', fontSize: 11 }}>──→</span>}
            <div title={x.at ? `最后心跳 ${dateTime(x.at)}` : '没有心跳记录'} style={{ minWidth: 150, padding: '8px 10px', border: `1px solid ${x.fresh === true ? p.ok : x.fresh === false ? p.bad : p.border}`, background: p.panel2, borderRadius: 4 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}><b style={{ color: p.head }}>{NODE_NAME[x.source] ?? x.source}</b>
                <StatusTag s={x.fresh == null ? 'idle' : x.fresh ? 'ok' : 'bad'} text={x.fresh == null ? '未知' : x.fresh ? '正常' : '过期'} /></div>
              <Num size={11} color={p.muted}>{x.age_seconds == null ? '年龄未知' : `心跳 ${x.age_seconds.toFixed(1)}s · 阈值 ${x.threshold_seconds?.toFixed(0) ?? '—'}s`}</Num>
            </div>
          </div>)}
          {!d.heartbeats.length && <Missing why="没有链路心跳记录" />}
        </div>
        <div data-region="link-stats" style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', borderTop: `1px solid ${p.border}` }}>
          {[{ k: '今日断线', v: d.link_faults == null ? <Missing why={d.missing.link_faults ?? '告警存储不可读'} /> : `${d.link_faults} 次`,
              sub: '心跳超时 / 实盘链路失败告警', c: d.link_faults ? p.warn : p.ok },
            { k: '下单往返 中位', v: ack == null ? <Missing why={orders.error ?? '委托数据加载中'} />
              : ack.median == null ? <Missing why="当日没有同时记录意图与券商受理时刻的委托" /> : `${ack.median.toFixed(2)}s`,
              sub: ack?.median == null ? '意图 → 券商受理' : `意图 → 券商受理 · ${ack.samples} 笔`, c: p.head },
            { k: '执行器版本', v: <Missing why="Windows 执行器心跳不带版本号，需改执行器后才有（#709 B 组）" />, sub: '与 live-core 是否一致', c: p.head }].map((x, i) => (
            <div key={x.k} style={{ padding: '8px 10px', borderLeft: i ? `1px solid ${p.border}` : 'none' }}>
              <div style={{ color: p.muted, fontSize: 11 }}>{x.k}</div><Num color={x.c} weight={600}>{x.v}</Num><div style={{ color: p.muted, fontSize: 11 }}>{x.sub}</div>
            </div>))}
        </div>
      </Panel>
      <Panel title="风险额度用了多少？" info="子弹图：灰竖线 = 70% 提醒线，红线 = 硬上限。数值来自 live-core 风控快照，页面只读。">
        <div data-region="bullets">{d.risks.length ? d.risks.map((r) => <Bullet key={r.id} r={r} />) : <Missing why="没有风控配置" />}</div>
      </Panel>
    </div>
    <Panel title="今天账户怎么走的？" info="总资产原始观测（含入出金，不是收益）。当日分时为健康观察每 60 秒留存的券商快照（09:15–15:05，快照未更新不重复记）；所选交易日没有分时样本时显示近 30 个交易日收盘观测。">
      {intradayOption ? <><div style={{ fontSize: 11, color: p.muted }}>{d.day.selected} 当日分时 · {intraday.length} 个券商快照</div><EChart option={intradayOption} height={220} /></>
        : option ? <><div style={{ fontSize: 11, color: p.muted }}>该日没有分时样本（{d.missing.intraday ?? '观察器未留存'}）· 近 {d.equity.length} 个交易日收盘观测</div><EChart option={option} height={220} /></>
        : <MissingBlock why={d.missing.equity ?? '没有账户观测'} height={220} />}
    </Panel>
    <Panel title="持仓" flush info="点击行查看该持仓。T+1：今日买入可用为 0。本系统预留 = 已发出、尚未终态的卖单占用，以券商快照为准对账。"
      extra={<span style={{ color: p.muted, fontSize: 12 }}>{d.observation.at ? `券商快照 ${dateTime(d.observation.at).slice(11)} · ` : ''}{d.positions.length} 只</span>}>
      <Table size="small" pagination={false} rowKey="symbol" dataSource={d.positions} scroll={{ x: 'max-content' }} locale={{ emptyText: '当前没有持仓' }}
        rowClassName={(r) => (r.symbol === position?.symbol ? 'qs-row-sel' : '')}
        onRow={(r) => ({ onClick: () => setPosition(r), style: { cursor: 'pointer' } })}
        summary={() => d.positions.length ? <Table.Summary.Row style={{ background: p.panel2 }}>
          <Table.Summary.Cell index={0} colSpan={8}><span style={{ color: p.muted }}>合计 · 市值 <Num color={p.text}>{mv == null ? '—' : yuan(mv)}</Num></span></Table.Summary.Cell>
          <Table.Summary.Cell index={8} align="right">{pnlSum == null ? '—' : <Num color={pnlSum >= 0 ? p.up : p.down}>{signed(pnlSum)}</Num>}</Table.Summary.Cell>
          <Table.Summary.Cell index={9}>{mv != null && total ? <><Num size={12}>{pct(mv / total)}</Num><span style={{ color: p.muted, fontSize: 11 }}> 总敞口</span></> : '—'}</Table.Summary.Cell>
        </Table.Summary.Row> : null}
        columns={[
          { title: '代码', dataIndex: 'symbol', render: (v) => <Num color={p.head}>{v}</Num> },
          { title: '名称', dataIndex: 'name', render: (v: string | null) => v ?? <Missing why="warehouse 名称历史中没有该代码" /> },
          { title: '持仓', dataIndex: 'total_qty', align: 'right', render: (v) => <Num>{v}</Num> },
          { title: '可用', dataIndex: 'available_qty', align: 'right', render: (v) => <Num color={v ? p.text : p.muted}>{v}</Num> },
          { title: '本系统预留', dataIndex: 'reserved_qty', align: 'right', render: (v) => v == null ? <Missing why="状态库不可读" /> : v ? <Num color={p.warn}>▲ {v}</Num> : <Num color={p.muted}>0</Num> },
          { title: '成本', dataIndex: 'avg_cost', align: 'right', render: (v) => v == null ? '—' : <Num>{v.toFixed(2)}</Num> },
          { title: '现价', key: 'last', align: 'right', render: (_, r) => { const v = lastOf(r); return v == null ? <Missing why="券商未上报价格与市值" /> : <span title={r.last_price == null ? '直取市值 ÷ 持仓' : '券商直取'}><Num>{v.toFixed(2)}</Num></span> } },
          { title: '今日涨跌', key: 'chg', align: 'right', render: (_, r) => { const v = chgOf(r)
            return v == null ? <Missing why={r.pre_close == null ? (d.missing.pre_close ?? '没有昨收') : '券商未上报价格与市值'} />
              : <span title={`现价 ÷ 昨收 ${r.pre_close}（${r.pre_close_day} stk_limit 直取）− 1`}><Num color={v > 0 ? p.up : v < 0 ? p.down : undefined}>{signedPct(v)}</Num></span> } },
          { title: '浮动盈亏', key: 'pnl', align: 'right', render: (_, r) => { const v = pnlOf(r); return v == null ? '—' : <Num color={v >= 0 ? p.up : p.down}>{signed(v)}</Num> } },
          { title: '占总资产（单票上限 5%）', key: 'w', width: 190, render: (_, r) => { const w = weightOf(r); if (w == null) return '—'
            return <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}><div style={{ flex: 1, height: 6, background: p.idle, borderRadius: 2 }}>
              <div style={{ width: `${Math.min(100, (w / 0.05) * 100)}%`, height: '100%', background: w > 0.045 ? p.warn : p.info, borderRadius: 2 }} /></div><Num size={12}>{pct(w)}</Num></div> } },
        ]} />
    </Panel>
    {position && <Drawer open size="large" title={position.name ? `${position.symbol} ${position.name}` : position.symbol} onClose={() => setPosition(null)} extra={<DrawerNav rows={d.positions} current={position} identify={(x) => x.symbol} onPick={(x) => setPosition(x)} copyText={position.symbol} />}>
      <Descriptions column={2} size="small" bordered items={[
        { key: 'total', label: '持仓', children: <Num>{position.total_qty}</Num> }, { key: 'available', label: '可用', children: <Num>{position.available_qty}</Num> },
        { key: 'cost', label: '成本', children: position.avg_cost?.toFixed(2) ?? '—' }, { key: 'last', label: '现价', children: lastOf(position)?.toFixed(2) ?? '—' },
        { key: 'pnl', label: '浮动盈亏', children: pnlOf(position) == null ? '—' : <Num color={pnlOf(position)! >= 0 ? p.up : p.down}>{signed(pnlOf(position)!)}</Num> },
        { key: 'reserved', label: '本系统预留', children: position.reserved_qty ?? <Missing why="状态库不可读" /> },
        { key: 'value', label: '直取市值', children: yuan(position.market_value) ?? '—' },
      ]} />
      <Button style={{ marginTop: 12 }} onClick={() => navigate('orders')}>在委托与成交中查看 →</Button>
    </Drawer>}
  </>
}
