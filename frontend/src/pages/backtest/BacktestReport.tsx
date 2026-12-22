import { useMemo, useState } from 'react'
import { Alert, Checkbox, Collapse, Dropdown, Segmented, Table, Tag } from 'antd'
import { backtestFileUrl, type BacktestDetail } from '../../api/research'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Panel } from '../../page/Panel'
import { Value } from '../../page/Value'
import { signedDrawdown, signedPct } from '../../page/format'
import { usePalette } from '../../theme/context'
import { MONO, Num } from '../../ui/Num'
import { entryLabel, researchWarning, selectionLabel } from './entry'
import { MonthlyHeatmap } from './MonthlyHeatmap'

type Report = Extract<BacktestDetail, { report: true }>
type Range = 'm1' | 'm3' | 'y1' | 'all'
const BENCHMARK_NAMES: Record<string, string> = {
  '000300.SH': '沪深300 (000300.SH)',
  '000905.SH': '中证500 (000905.SH)',
  '000852.SH': '中证1000 (000852.SH)',
  '000001.SH': '上证指数 (000001.SH)',
  '399006.SZ': '创业板指 (399006.SZ)',
}
const benchmarkLabel = (code: string | null | undefined) => (code ? BENCHMARK_NAMES[code] ?? code : '基准对象未记录')
const num = (v: unknown, digits: number) => (typeof v === 'number' && Number.isFinite(v) ? v.toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits }) : String(v ?? ''))
const known = (v: number | null) => (v === null ? '未知' : v)

export function BacktestReport({ d }: { d: Report }) {
  const p = usePalette()
  const s = d.summary
  const m = d.metrics as Record<string, number | undefined>
  const last = d.series.at(-1)
  const entry = s.entry_fill_mode ?? d.job?.config?.entry_fill
  const research = entry === 'continuous_0932'
  const selection = selectionLabel(s.params ?? {})
  const [range, setRange] = useState<Range>('all')
  const [showBench, setShowBench] = useState(true)
  /** 原型：收益与回撤上下两个子图共用横轴与缩放；基准缺某日时断开，不连线。 */
  const chart = useMemo<EChartsOption>(() => {
    const dates = d.series.map((x) => x.date)
    const lastDate = dates.at(-1)
    const back = { m1: 1, m3: 3, y1: 12 }[range as Exclude<Range, 'all'>]
    let start = dates[0]
    if (back && lastDate) {
      const t = new Date(`${lastDate}T00:00:00Z`); t.setUTCMonth(t.getUTCMonth() - back)
      const cut = t.toISOString().slice(0, 10)
      start = dates.find((x) => x >= cut) ?? dates[0]
    }
    const pctAxis = (v: number) => `${(v * 100).toFixed(0)}%`
    return {
      animation: false,
      legend: { top: 0, textStyle: { color: p.muted }, data: showBench ? ['策略', '基准', '超额', '回撤'] : ['策略', '回撤'] },
      tooltip: { trigger: 'axis', axisPointer: { type: 'cross', link: [{ xAxisIndex: 'all' }] }, valueFormatter: (v) => typeof v === 'number' ? signedPct(v) ?? '—' : '—' },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [{ left: 56, right: 16, top: 28, height: '52%' }, { left: 56, right: 16, top: '68%', height: '18%' }],
      xAxis: [
        { type: 'category', data: dates, gridIndex: 0, axisLabel: { show: false }, axisLine: { lineStyle: { color: p.border } } },
        { type: 'category', data: dates, gridIndex: 1, axisLabel: { color: p.muted }, axisLine: { lineStyle: { color: p.border } } },
      ],
      yAxis: [
        { type: 'value', gridIndex: 0, axisLabel: { color: p.muted, formatter: pctAxis }, splitLine: { lineStyle: { color: p.grid } } },
        { type: 'value', gridIndex: 1, max: 0, axisLabel: { color: p.muted, formatter: pctAxis }, splitLine: { lineStyle: { color: p.grid } } },
      ],
      dataZoom: [
        { type: 'inside', xAxisIndex: [0, 1], startValue: start, endValue: lastDate },
        { type: 'slider', xAxisIndex: [0, 1], startValue: start, endValue: lastDate, height: 16, bottom: 4, borderColor: p.border, textStyle: { color: p.muted } },
      ],
      series: [
        { name: '策略', type: 'line', showSymbol: false, connectNulls: false, data: d.series.map((x) => [x.date, x.strategy]), lineStyle: { color: p.line }, itemStyle: { color: p.line } },
        ...(showBench ? [
          { name: '基准', type: 'line' as const, showSymbol: false, connectNulls: false, data: d.series.map((x) => [x.date, x.benchmark]), lineStyle: { color: p.muted, type: 'dashed' as const }, itemStyle: { color: p.muted } },
          { name: '超额', type: 'line' as const, showSymbol: false, connectNulls: false, data: d.series.map((x) => [x.date, x.excess]), lineStyle: { color: p.accent }, itemStyle: { color: p.accent } },
        ] : []),
        {
          name: '回撤', type: 'line', xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, connectNulls: false, areaStyle: { color: `${p.down}33` }, lineStyle: { color: p.down }, itemStyle: { color: p.down },
          data: d.series.map((x) => [x.date, x.drawdown]),
          markArea: { silent: true, itemStyle: { color: `${p.warn}22` },
            data: d.episodes.map((e) => [{ xAxis: e.peak_date }, { xAxis: e.recovery_date ?? d.series.at(-1)?.date }]) },
        },
      ],
    }
  }, [d.series, d.episodes, p, range, showBench])

  const fillsTable = (
    <Table size="small" rowKey={(r, i) => `${String(r.filled_at)}-${i}`} dataSource={d.fills} scroll={{ x: 'max-content' }} pagination={{ pageSize: 20, hideOnSinglePage: true }}
      columns={[
        // 回测成交时刻是无时区的市场本地时间：只格式化到秒，不按浏览器时区重新解释
        { title: '时间', dataIndex: 'filled_at', render: (v) => String(v).replace('T', ' ').slice(0, 19) },
        { title: '代码', dataIndex: 'symbol' },
        { title: '方向', dataIndex: 'side', render: (v) => <span style={{ color: v === 'buy' ? p.up : p.down }}>{v === 'buy' ? '买' : v === 'sell' ? '卖' : String(v)}</span> },
        { title: '数量', dataIndex: 'qty', align: 'right', render: (v) => num(v, 0) },
        { title: '价格', dataIndex: 'price', align: 'right', render: (v) => num(v, 3) },
        { title: '费用', dataIndex: 'fee', align: 'right', render: (v) => num(v, 2) },
        { title: '金额', dataIndex: 'notional', align: 'right', render: (v) => num(v, 2) },
      ]} />
  )

  return (
    <>
      {research && <Alert showIcon type="warning" style={{ marginBottom: 12 }}
        title="研究完成 · 09:32 近似研究" description={researchWarning} />}
      {d.warnings.length > 0 && (
        <Alert type="warning" showIcon style={{ marginBottom: 12 }} title="这次回测有需要注意的地方"
          description={<ul style={{ margin: 0, paddingLeft: 18 }}>{d.warnings.map((w) => <li key={w}>{w}</li>)}</ul>} />
      )}
      {/* 原型：统计横幅（QuantConnect 做法），回测页不放结论条 */}
      <section data-region="bt-banner" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(120px, 1fr))', background: p.panel, border: `1px solid ${p.border}`, borderRadius: 4, marginBottom: 6 }}>
        {[
          { k: '年化收益', v: m.annualized_return, f: signedPct, c: (v: number) => v >= 0 ? p.up : p.down },
          { k: '累计收益', v: m.total_return ?? s.cumulative_return, f: signedPct, c: (v: number) => v >= 0 ? p.up : p.down },
          { k: '最大回撤', v: m.max_drawdown, f: (v: number) => signedDrawdown(v) ?? '—', c: () => p.down },
          { k: 'Sharpe', v: m.sharpe, f: (v: number) => v.toFixed(2), c: () => p.head },
          { k: '胜率', v: m.win_rate, f: (v: number) => `${(v * 100).toFixed(0)}%`, c: () => p.head },
          { k: '交易笔数', v: m.n_trades, f: (v: number) => String(Math.round(v)), c: () => p.head },
          { k: '手续费', v: m.fees, f: (v: number) => v.toLocaleString('zh-CN', { maximumFractionDigits: 0 }), c: () => p.head },
        ].map((b, i) => (
          <div key={b.k} data-testid="bt-banner-cell" style={{ padding: '10px 14px', borderLeft: i ? `1px solid ${p.border}` : undefined, minWidth: 0 }}>
            <div style={{ color: p.muted, fontSize: 12 }}>{b.k}</div>
            {b.v == null ? <Value v={null} why="报告没有该指标" /> : <Num size={20} weight={600} color={b.c(b.v)}>{b.f(b.v)}</Num>}
          </div>))}
      </section>
      <div data-testid="bt-meta-bar" style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 14px', alignItems: 'center', fontSize: 12, color: p.muted, marginBottom: 10 }}>
        <span>
          {s.strategy}
          {' · 版本 '}
          <span style={{ fontFamily: MONO }}>{s.strategy_version ? s.strategy_version.slice(0, 8) : '未记录'}</span>
          {` · ${s.start} ~ ${s.end} · 回测 `}
          <span style={{ fontFamily: MONO }}>{d.job?.id ?? d.name}</span>
          {s.run_id && s.run_id !== (d.job?.id ?? d.name) && <>（运行 <span style={{ fontFamily: MONO }}>{s.run_id}</span>）</>}
        </span>
        <span>入场口径 {entry ? entryLabel(entry, s.execution_model) : s.entry_fill || '未记录'}</span>
        {s.execution_model && <span>模型 {s.execution_model}</span>}
        {selection && <span>{selection}</span>}
        <span>费用模型 {s.cost_model || '未知'}</span>
        <span>样本 有效 {d.series.filter((x) => x.strategy != null).length} 交易日{s.universe_size != null ? ` · 股票池 ${s.universe_size} 只` : ''}</span>
        <span>买 / 卖 {known(s.buys)} / {known(s.sells)} · 被拒 {known(s.rejects)}</span>
        <span>基准 {signedPct(d.metrics.benchmark_return) ?? '—'}（{benchmarkLabel(s.benchmark)}） · 超额（期末）{signedPct(last?.excess ?? null) ?? '—'}</span>
        {s.out_of_sample && <Tag color="blue" style={{ marginInlineEnd: 0 }}>样本外 · {s.out_of_sample}</Tag>}
        {d.files.length > 0 && <Dropdown menu={{ items: d.files.map((f) => ({ key: f.name, label: <a href={backtestFileUrl(d.name, f.name)}>{f.name}</a> })) }}>
          <button type="button" style={{ background: 'transparent', border: 'none', color: p.accent, cursor: 'pointer', padding: 0, font: 'inherit' }}>{research && '仅供研究 · '}报告文件（{d.files.length}）▾</button></Dropdown>}
      </div>
      <Panel title="策略跑赢基准了吗？" info="上：累计收益相对首日（基准缺某日时该日断开，不连线）；下：回撤 = 净值 ÷ 此前最高 − 1，阴影为最深 5 段。两图共用横轴，可拖动下方滑条或滚轮缩放。"
        extra={<div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <Checkbox checked={showBench} onChange={(e) => setShowBench(e.target.checked)}>显示基准</Checkbox>
          <Segmented size="small" value={range} onChange={(v) => setRange(v as Range)} options={[{ label: '1月', value: 'm1' }, { label: '3月', value: 'm3' }, { label: '1年', value: 'y1' }, { label: '全部', value: 'all' }]} />
        </div>}>
        <EChart option={chart} height={420} />
        {d.episodes.length > 0 && <Collapse size="small" ghost defaultActiveKey={['dd']} items={[{ key: 'dd', label: `最深 ${d.episodes.length} 段回撤`, children: (
          <Table size="small" pagination={false} rowKey="peak_date" dataSource={d.episodes} scroll={{ x: 'max-content' }}
            columns={[
              { title: '前高', dataIndex: 'peak_date' }, { title: '谷底', dataIndex: 'trough_date' },
              { title: '收复', dataIndex: 'recovery_date', render: (v: string | null) => v ?? <span style={{ color: p.warn }}>未收复</span> },
              { title: '深度', dataIndex: 'depth', render: (v: number) => <span style={{ color: p.down }}>{signedPct(v)}</span> },
            ]} />
        ) }]} />}
      </Panel>
      <div className="qs-grid-1-14">
      <Panel title="哪些月份赚、哪些月份亏？" info="月度收益率，红为正、绿为负；来自 monthly_returns.csv。">
        {d.monthly.length === 0 ? <div style={{ color: p.muted }}>没有月度数据</div> : <MonthlyHeatmap months={d.monthly} />}
      </Panel>
      <Panel title="交易明细" info="买入→卖出配对（引擎按 FIFO 配对的 closed_lots.csv，直取）；逐笔成交流水在下方折叠区。"
        extra={<span style={{ fontSize: 12, color: p.muted }}>{d.lots ? `共 ${d.lots_total} 笔往返，显示最后 ${d.lots.length} 笔` : `共 ${d.fills_total} 笔成交，显示最后 ${d.fills.length} 笔`}</span>}>
        {d.lots ? <>
          <Table size="small" rowKey={(r, i) => `${String(r.lot_id)}-${i}`} dataSource={d.lots} scroll={{ x: 'max-content' }} pagination={{ pageSize: 20, hideOnSinglePage: true }}
            columns={[
              { title: '入场', dataIndex: 'entry_time', render: (v) => String(v).replace('T', ' ').slice(0, 16) },
              { title: '代码', dataIndex: 'symbol' },
              { title: '入场价', dataIndex: 'entry_price', align: 'right', render: (v) => num(v, 3) },
              { title: '出场价', dataIndex: 'exit_price', align: 'right', render: (v) => num(v, 3) },
              { title: '数量', dataIndex: 'qty', align: 'right', render: (v) => num(v, 0) },
              { title: '持有', dataIndex: 'holding_trade_days', align: 'right', render: (v) => v == null ? '—' : `${v} 天` },
              // closed_lots.csv 的 return_pct 已是百分数（10 表示 +10%）。
              { title: '价差毛收益率', dataIndex: 'return_pct', align: 'right', render: (v) => typeof v === 'number' && Number.isFinite(v)
                ? <span style={{ color: v > 0 ? p.up : v < 0 ? p.down : undefined }}>{v > 0 ? '+' : ''}{v.toFixed(2)}%</span> : '—' },
            ]} />
          <Collapse size="small" style={{ marginTop: 8 }} items={[{ key: 'f', label: `成交流水（共 ${d.fills_total} 笔，显示最后 ${d.fills.length} 笔）`, children: fillsTable }]} />
        </> : <>
          <div style={{ fontSize: 12, color: p.muted, marginBottom: 6 }}>该回测报告没有 closed_lots.csv，只显示逐笔成交流水。</div>
          {fillsTable}
        </>}
        {d.rejects.length > 0 && (
          <Collapse size="small" style={{ marginTop: 8 }} items={[{ key: 'r', label: `被拒的单（${d.rejects.length}）`, children: (
            <Table size="small" pagination={false} rowKey={(_, i) => String(i)} dataSource={d.rejects} scroll={{ x: 'max-content' }}
              columns={Object.keys(d.rejects[0]).map((k) => ({ title: k, dataIndex: k, render: (v: unknown) => String(v ?? '') }))} />
          ) }]} />
        )}
      </Panel>
      </div>
    </>
  )
}
