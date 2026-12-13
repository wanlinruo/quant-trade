import { Button, Descriptions, Drawer, Result, Table } from 'antd'
import { useMemo, useState } from 'react'
import { fetchLive, fetchOrders, type RiskLimit, type TradingPosition } from '../../api/trading'
import { clickableRowProps } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { useFetch } from '../../page/useFetch'
import { pct, signedPct } from '../../page/format'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing, MissingBlock } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { ackMedian, dayNote, useTradingDay, yuan } from './common'
import { DrawerNav } from '../../page/DrawerNav'
import { Link, navigate } from '../../shell/router'

const NODE_NAME: Record<string, string> = { core: 'live-core', redis_rtt: 'Redis 隧道', agent: '执行网关', executor: 'QMT 执行器' }
const CHAIN_SOURCES = ['core', 'redis_rtt', 'agent', 'executor'] as const
const signed = (v: number) => `${v >= 0 ? '+' : ''}${v.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const hm = (at: number) => new Date(at).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Shanghai' })
const inAccountSession = (at: number, day: string) => {
  const morning = [Date.parse(`${day}T09:15:00+08:00`), Date.parse(`${day}T11:30:59+08:00`)]
  const afternoon = [Date.parse(`${day}T13:00:00+08:00`), Date.parse(`${day}T15:05:59+08:00`)]
  return (at >= morning[0] && at <= morning[1]) || (at >= afternoon[0] && at <= afternoon[1])
}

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
  const day = useTradingDay()
  return <LiveSession key={day} day={day} />
}

function LiveSession({ day }: { day: string | null }) {
  const p = usePalette()
  const [selectedPosition, setPosition] = useState<TradingPosition | null>(null)
  const { data, error } = useFetch((s) => fetchLive(day, s), [day])
  // 下单往返：取所选交易日委托，复用委托页的“意图 → 券商受理”中位（纯派生）
  const orders = useFetch((s) => fetchOrders(day, s), [day])
  const sessionOrders = data?.enabled && data.day.selected && orders.data?.enabled &&
    orders.data.day.selected === data.day.selected ? orders.data : null
  // 当日分时（health-observer 每 60 秒留存，#709 B2）优先；没有样本时退回近 30 日收盘观测并标注
  const intraday = data?.enabled ? (data.intraday ?? []) : []
  const intradayOption = useMemo<EChartsOption | null>(() => {
    if (intraday.length < 2 || !data?.enabled || !data.day.selected) return null
    const session = data.day.selected
    const points = intraday.filter((x) => inAccountSession(Date.parse(x.at), session))
    if (points.length < 2) return null
    const values = new Map(points.map((x) => [hm(Date.parse(x.at)), x.total_value]))
    const firstAt = Date.parse(points[0].at); const lastAt = Date.parse(points[points.length - 1].at)
    const categories: string[] = []
    for (let at = Math.floor(firstAt / 60_000) * 60_000; at <= lastAt; at += 60_000) {
      if (inAccountSession(at, session)) categories.push(hm(at))
    }
    const eventMarks: { xAxis: string; name: string; label: { formatter: string; position: 'insideEndTop' }; lineStyle: { color: string; type: 'solid'; opacity: number } }[] = []
    const seen = new Set<string>()
    for (const order of sessionOrders?.orders ?? []) {
      const add = (at: string | null, label: string) => {
        if (!at || !inAccountSession(Date.parse(at), session)) return
        const key = `${hm(Date.parse(at))}:${label}`; if (seen.has(key)) return; seen.add(key)
        eventMarks.push({ xAxis: hm(Date.parse(at)), name: label, label: { formatter: label, position: 'insideEndTop' }, lineStyle: { color: p.warn, type: 'solid', opacity: .6 } })
      }
      add(order.created_at, `${order.side === 'buy' ? '买入' : '卖出'}意图`)
      for (const stage of order.stages) {
        if (stage.state === 'filled') add(stage.at, '成交')
        if (stage.state === 'rejected') add(stage.at, '拒单')
      }
    }
    const first = points.find((x) => x.total_value != null)?.total_value ?? null
    const last = points.findLast((x) => x.total_value != null && x.total_value !== undefined)
    const markLines = [...(first == null ? [] : [{ yAxis: first, name: `开盘 ${first.toFixed(2)}`, label: { formatter: `开盘 ${first.toFixed(2)}` } }]), ...eventMarks]
    return {
      grid: { left: 64, right: 68, top: 28, bottom: 24 }, tooltip: { trigger: 'axis' },
      xAxis: { type: 'category', boundaryGap: false, data: categories }, yAxis: { type: 'value', scale: true },
      series: [{ name: '总资产（券商快照）', type: 'line', data: categories.map((x) => values.get(x) ?? null), connectNulls: true, showSymbol: false,
        lineStyle: { color: p.line }, areaStyle: { color: p.line, opacity: 0.08 },
        markLine: { symbol: 'none', data: markLines, label: { color: p.muted, fontSize: 10 }, lineStyle: { color: p.muted, type: 'dashed' } },
        markPoint: last && last.total_value != null ? { symbol: 'circle', symbolSize: 7, data: [{ name: '最新', coord: [hm(Date.parse(last.at)), last.total_value], value: last.total_value,
          label: { formatter: last.total_value == null ? '—' : last.total_value.toFixed(2), position: 'right', color: p.line } }] } : undefined }],
    }
  }, [intraday, sessionOrders, data, p])
  const option = useMemo<EChartsOption | null>(() => data?.enabled && data.equity.length ? ({
    grid: { left: 64, right: 12, top: 12, bottom: 24 }, tooltip: { trigger: 'axis' },
    xAxis: { type: 'category', data: data.equity.map((x) => x.day), boundaryGap: false },
    yAxis: { type: 'value', scale: true },
    series: [{ name: '总资产（原始观测）', type: 'line', data: data.equity.map((x) => x.total_value), connectNulls: false, showSymbol: false, lineStyle: { color: p.line }, areaStyle: { color: p.line, opacity: 0.08 } }],
  }) : null, [data, p])
  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="实盘查询未启用" />
  const d = data
  // 无 day 参数时刷新也可能跨日，详情只认本次响应里的持仓。
  const position = selectedPosition && d.positions.includes(selectedPosition) ? selectedPosition : null
  // 兼容尚未刷新到新契约的测试节点：行情心跳不是委托链路，不能展示在下单拓扑中。
  const observedHeartbeats = new Map(d.heartbeats.filter((x) => x.source !== 'market').map((x) => [x.source, x]))
  // 拓扑是固定的四段架构；旧版生产 API 未提供的心跳显示为未知，不删除节点也不补造健康状态。
  const chainHeartbeats = CHAIN_SOURCES.map((source) => observedHeartbeats.get(source) ?? {
    source, at: null, age_seconds: null, threshold_seconds: null, fresh: null,
    detail: `生产 API 尚未提供${NODE_NAME[source]}心跳`, version: null,
  })
  const posture = d.posture === 'trading' ? 'ok' : d.posture === 'reduce_only' ? 'bad' : 'idle'
  const total = d.observation.total_value
  const mv = d.observation.market_value
  const targetDay = day ?? (d.historical ? d.day.selected : null)
  const target = (page: 'orders' | 'recon') => targetDay ? `${page}?day=${encodeURIComponent(targetDay)}` : page
  const unavailable = orders.error ?? (!orders.data ? '委托数据加载中' : !orders.data.enabled ? '委托查询未启用'
    : !sessionOrders ? '委托与账户日期不一致' : sessionOrders.missing.orders ?? sessionOrders.missing.live_store)
  const ack = sessionOrders ? ackMedian(sessionOrders.orders) : null
  // 现价 = 直取市值 ÷ 持仓（纯派生）；浮动盈亏 = 市值 − 成本 × 持仓；占总资产 = 市值 ÷ 总资产
  const lastOf = (r: TradingPosition) => r.last_price ?? (r.market_value != null && r.total_qty ? r.market_value / r.total_qty : null)
  // 今日涨跌 = 现价 ÷ 昨收 − 1（昨收为 stk_limit 直取 pre_close，纯派生）
  const chgOf = (r: TradingPosition) => { const last = lastOf(r); return last == null || !r.pre_close ? null : last / r.pre_close - 1 }
  const pnlOf = (r: TradingPosition) => r.market_value != null && r.avg_cost != null ? r.market_value - r.avg_cost * r.total_qty : null
  const weightOf = (r: TradingPosition) => r.market_value != null && total ? r.market_value / total : null
  const pnlSum = d.positions.reduce<number | null>((a, r) => { const v = pnlOf(r); return v == null || a == null ? null : a + v }, 0)
  const exposure = d.risks.find((r) => r.id === 'total_exposure')
  return <>
    <Hero s={posture} statusText={d.posture_label} title={d.historical ? <><span>{d.posture_label}</span> · {d.day.selected}</> : d.posture_label}
      subtitle={<>{dayNote(d.day)} · {d.historical ? '本页展示所选日记录，顶栏为当前状态。' : '总资产为券商原始观测；缺完整资金流水时不计算收益。'} <Link to={target('recon')} style={{ textDecoration: 'underline' }}>去对账与风控 →</Link></>}
      kpis={[
        { k: '总资产（原始观测）', v: total == null ? <Missing why={d.missing.account ?? '缺失'} /> : yuan(total), sub: <>收益率 <Missing why={d.missing.return_ratio ?? '缺资金变动流水，不能把总资产变化当投资收益'} /></> },
        { k: '持仓市值 / 敞口', v: mv == null ? <Missing why="券商未上报" /> : yuan(mv), sub: mv != null && total ? `${pct(mv / total)}${exposure ? ` · 上限 ${pct(exposure.limit)}` : ''}` : undefined },
        { k: '系统当日累计委托', v: unavailable ? <Missing why={unavailable} /> : sessionOrders?.orders.length,
          sub: d.historical ? '仅所选日记录' : <>券商活动委托 {d.order_count ?? <Missing why="券商未上报" />}</>,
          onClick: () => navigate(target('orders')) },
        { k: '停机闸', v: d.historical ? <Missing why={d.missing.kill ?? '历史状态未留存'} /> : d.kill.label, color: d.kill.state === 'stopped' ? p.bad : d.kill.state === 'clear' ? p.ok : p.muted, onClick: () => navigate(target('recon')) },
      ]} />
    {!d.historical && (d.kill.state === 'stopped' || d.posture === 'reduce_only') && (
      <div role="alert" style={{ border: `1px solid ${p.bad}`, background: `${p.bad}14`, color: p.bad, padding: '8px 12px', borderRadius: 4, marginBottom: 10, fontSize: 12 }}>
        <b>交易受限（{d.posture_label}）：</b>{d.kill.state === 'stopped' ? `停机闸已触发（${d.kill.label}），禁止自动开仓；解除必须走受管入口。` : '当前处于只减仓姿态，请先核查对账与风控状态。'}
      </div>
    )}
    <div className="qs-grid-21">
      <Panel title={d.historical ? `${d.day.selected} 链路观测` : '链路每一段现在通吗？'} info="从决策到下单的各环节，按数据流从左到右；框内是最近一次直取心跳的年龄 / 阈值。读不到为未知。">
        <div data-region="topology" role="region" tabIndex={0} aria-label="下单链路拓扑" style={{ display: 'flex', alignItems: 'center', gap: 6, overflowX: 'auto', padding: '6px 0 12px' }}>
          {chainHeartbeats.map((x, i) => <div key={x.source} style={{ display: 'contents' }}>
            {i > 0 && <span aria-hidden style={{ color: p.muted, whiteSpace: 'nowrap', fontSize: 11 }}>──→</span>}
            <div data-chain-node={x.source} title={x.at ? `最后心跳 ${dateTime(x.at)}` : '没有心跳记录'} style={{ minWidth: 150, padding: '8px 10px', border: `1px solid ${x.fresh === true ? p.ok : x.fresh === false ? p.bad : p.border}`, background: p.panel2, borderRadius: 4 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}><b style={{ color: p.head }}>{NODE_NAME[x.source] ?? x.source}</b>
                <StatusTag s={x.fresh == null ? 'idle' : x.fresh ? 'ok' : 'bad'} text={x.fresh == null ? '未知' : x.fresh ? '正常' : '过期'} /></div>
              <Num size={11} color={p.muted}>{x.age_seconds == null ? '年龄未知' : `心跳 ${x.age_seconds.toFixed(1)}s · 阈值 ${x.threshold_seconds?.toFixed(0) ?? '—'}s`}</Num>
            </div>
          </div>)}
        </div>
        <div data-region="link-stats" style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', borderTop: `1px solid ${p.border}` }}>
          {[{ k: d.historical ? '当日断线' : '今日断线', v: d.link_faults == null ? <Missing why={d.missing.link_faults ?? '告警存储不可读'} /> : `${d.link_faults} 次`,
              sub: '心跳超时 / 实盘链路失败告警', c: d.link_faults ? p.warn : p.ok },
            { k: '下单往返 中位', v: ack == null ? <Missing why={unavailable ?? '委托数据缺失'} />
              : ack.median == null ? <Missing why={unavailable ?? sessionOrders?.missing.transitions ?? '没有有效的意图与券商受理时间对'} /> : `${ack.median.toFixed(2)}s`,
              sub: ack ? `意图 → 券商受理 · ${ack.samples} 笔${unavailable || sessionOrders?.missing.transitions ? '（仅已读）' : ''}` : '意图 → 券商受理', c: p.head },
            { k: '执行器版本', v: chainHeartbeats.find((x) => x.source === 'executor')?.version?.slice(0, 7) ?? <Missing why="所选日期没有执行器版本留存（#736）" />, sub: 'QMT 执行器 epoch', c: p.head }].map((x, i) => (
            <div key={x.k} style={{ padding: '8px 10px', borderLeft: i ? `1px solid ${p.border}` : 'none' }}>
              <div style={{ color: p.muted, fontSize: 11 }}>{x.k}</div><Num color={x.c} weight={600}>{x.v}</Num><div style={{ color: p.muted, fontSize: 11 }}>{x.sub}</div>
            </div>))}
        </div>
      </Panel>
      <Panel title="风险额度用了多少？" info="子弹图：灰竖线 = 70% 提醒线，红线 = 硬上限。数值来自 live-core 风控快照，页面只读。">
        <div data-region="bullets">{d.risks.length ? d.risks.map((r) => <Bullet key={r.id} r={r} />) : <Missing why="没有风控配置" />}</div>
      </Panel>
    </div>
    <Panel title={d.historical ? `${d.day.selected} 账户走势` : '今天账户怎么走的？'} info="总资产原始观测（含入出金，不是收益）。当日分时为健康观察每 60 秒留存的券商快照（09:15–15:05，快照未更新不重复记）；所选交易日没有分时样本时显示近 30 个交易日收盘观测。">
      {intradayOption ? <><div style={{ fontSize: 11, color: p.muted }}>{d.day.selected} 当日分时 · {intraday.length} 个券商快照</div><EChart option={intradayOption} height={220} /></>
        : option ? <><div style={{ fontSize: 11, color: p.muted }}>该日没有分时样本（{d.missing.intraday ?? '观察器未留存'}）· 近 {d.equity.length} 个交易日收盘观测</div><EChart option={option} height={220} /></>
        : <MissingBlock why={d.missing.equity ?? '没有账户观测'} height={220} />}
    </Panel>
    <Panel title="持仓" flush info="点击行查看该持仓。T+1：今日买入可用为 0。本系统预留 = 已发出、尚未终态的卖单占用，以券商快照为准对账。"
      extra={<span style={{ color: p.muted, fontSize: 12 }}>{d.observation.at ? `券商快照 ${dateTime(d.observation.at).slice(11)} · ` : ''}{d.positions.length} 只</span>}>
      {d.historical && d.missing.positions ? <MissingBlock why={d.missing.positions} height={120} /> : <Table size="small" pagination={false} rowKey="symbol" dataSource={d.positions} scroll={{ x: 'max-content' }} locale={{ emptyText: '当前没有持仓' }}
        rowClassName={(r) => (r.symbol === position?.symbol ? 'qs-row-sel' : '')}
        onRow={(r) => clickableRowProps(() => setPosition(r))}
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
          { title: '本系统预留', dataIndex: 'reserved_qty', align: 'right', render: (v) => v == null ? <Missing why={d.missing.orders ?? '状态库不可读'} /> : v ? <Num color={p.warn}>▲ {v}</Num> : <Num color={p.muted}>0</Num> },
          { title: '成本', dataIndex: 'avg_cost', align: 'right', render: (v) => v == null ? '—' : <Num>{v.toFixed(2)}</Num> },
          { title: '现价', key: 'last', align: 'right', render: (_, r) => { const v = lastOf(r); return v == null ? <Missing why="券商未上报价格与市值" /> : <span title={r.last_price == null ? '直取市值 ÷ 持仓' : '券商直取'}><Num>{v.toFixed(2)}</Num></span> } },
          { title: '今日涨跌', key: 'chg', align: 'right', render: (_, r) => { const v = chgOf(r)
            return v == null ? <Missing why={r.pre_close == null ? (d.missing.pre_close ?? '没有昨收') : '券商未上报价格与市值'} />
              : <span title={`现价 ÷ 昨收 ${r.pre_close}（${r.pre_close_day} stk_limit 直取）− 1`}><Num color={v > 0 ? p.up : v < 0 ? p.down : undefined}>{signedPct(v)}</Num></span> } },
          { title: '浮动盈亏', key: 'pnl', align: 'right', render: (_, r) => { const v = pnlOf(r); return v == null ? '—' : <Num color={v >= 0 ? p.up : p.down}>{signed(v)}</Num> } },
          { title: '占总资产（单票上限 5%）', key: 'w', width: 190, render: (_, r) => { const w = weightOf(r); if (w == null) return '—'
            return <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}><div style={{ flex: 1, height: 6, background: p.idle, borderRadius: 2 }}>
              <div style={{ width: `${Math.min(100, (w / 0.05) * 100)}%`, height: '100%', background: w > 0.045 ? p.warn : p.info, borderRadius: 2 }} /></div><Num size={12}>{pct(w)}</Num></div> } },
        ]} />}
    </Panel>
    {position && <Drawer open size="large" title={position.name ? `${position.symbol} ${position.name}` : position.symbol} onClose={() => setPosition(null)} extra={<DrawerNav rows={d.positions} current={position} identify={(x) => x.symbol} onPick={(x) => setPosition(x)} copyText={position.symbol} />}>
      <Descriptions column={2} size="small" bordered items={[
        { key: 'total', label: '持仓', children: <Num>{position.total_qty}</Num> }, { key: 'available', label: '可用', children: <Num>{position.available_qty}</Num> },
        { key: 'cost', label: '成本', children: position.avg_cost?.toFixed(2) ?? '—' }, { key: 'last', label: '现价', children: lastOf(position)?.toFixed(2) ?? '—' },
        { key: 'pnl', label: '浮动盈亏', children: pnlOf(position) == null ? '—' : <Num color={pnlOf(position)! >= 0 ? p.up : p.down}>{signed(pnlOf(position)!)}</Num> },
        { key: 'reserved', label: '本系统预留', children: position.reserved_qty ?? <Missing why={d.missing.orders ?? '状态库不可读'} /> },
        { key: 'value', label: '直取市值', children: yuan(position.market_value) ?? '—' },
      ]} />
      <Button style={{ marginTop: 12 }} onClick={() => navigate(target('orders'))}>在委托与成交中查看 →</Button>
    </Drawer>}
  </>
}
