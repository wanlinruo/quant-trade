import { useEffect, useMemo, useState } from 'react'
import { Alert, Checkbox, Segmented, Spin, Table, Tabs } from 'antd'
import { researchArtifactUrl } from '../../api/research'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Panel } from '../../page/Panel'
import { signedPct } from '../../page/format'
import { usePalette } from '../../theme/context'
import { MONO, Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'

interface PerfMetrics {
  total_return: number
  cagr: number
  sharpe: number
  max_drawdown: number
  avg_utilization: number
  empty_days_pct: number
  trades: number
  win_rate: number | null
}

interface OverlayItem {
  strategy: string
  label?: string
  summary: PerfMetrics
  diagnostics: {
    mode?: string
    crowded_buy_days?: number
    v12_fill_ratio?: number
    priority_liquidations?: number
    repo_interest?: number
  }
}

interface CurveSeries {
  dates: string[]
  rets: number[]
  dds: number[]
  utils: number[]
}

export interface EtfOverlayReport {
  windows: { is: [string, string]; oos: [string, string]; exclude_924: [string, string] }
  standalone: Record<string, { is_full: PerfMetrics; is_ex924: PerfMetrics; oos_5bp: PerfMetrics; oos_10bp: PerfMetrics }>
  overlay_oos: OverlayItem[]
  curves_2026?: Record<string, CurveSeries>
  nov_2026_replay?: Record<string, Record<string, Record<string, number>>>
}

type Range = 'm1' | 'm3' | 'all'
type CurveKey = 'v12_3tier' | 'v12_dual' | 'v12_only' | 'v12_b2'

const CURVE_META: Record<CurveKey, { label: string; colorKey: 'up' | 'accent' | 'line' | 'muted'; dashed?: boolean }> = {
  v12_3tier: { label: '三层完全体 (V1.2+双宽基+逆回购)', colorKey: 'up' },
  v12_dual: { label: 'V1.2 + 双宽基 (500+300)', colorKey: 'accent' },
  v12_only: { label: 'V1.2 基线 (现役)', colorKey: 'line', dashed: true },
  v12_b2: { label: '路线B对照 (拖累)', colorKey: 'muted', dashed: true },
}

export function EtfOverlayReportView({ jobId, artifactPath }: { jobId: string; artifactPath: string }) {
  const p = usePalette()
  const [report, setReport] = useState<EtfOverlayReport | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [range, setRange] = useState<Range>('all')
  const [visible, setVisible] = useState<Record<CurveKey, boolean>>({
    v12_3tier: true, v12_dual: true, v12_only: true, v12_b2: true,
  })

  useEffect(() => {
    const ctl = new AbortController()
    setError(null)
    setReport(null)
    fetch(researchArtifactUrl(jobId, artifactPath), { signal: ctl.signal })
      .then(async (r) => {
        if (!r.ok) throw new Error(`加载研究产物失败（HTTP ${r.status}）`)
        return (await r.json()) as EtfOverlayReport
      })
      .then(setReport)
      .catch((e: Error) => { if (e.name !== 'AbortError') setError(e.message) })
    return () => ctl.abort()
  }, [jobId, artifactPath])

  const best = useMemo(() => {
    if (!report) return null
    return report.overlay_oos.find((x) => x.strategy === '3TIER_V12_DUAL_REPO') ?? report.overlay_oos[0] ?? null
  }, [report])

  const chartOption = useMemo<EChartsOption | null>(() => {
    const curves = report?.curves_2026
    const base = curves?.v12_only
    if (!curves || !base || base.dates.length === 0) return null

    const dates = base.dates
    const lastDate = dates.at(-1)
    const sliceLen = range === 'm1' ? 22 : range === 'm3' ? 66 : dates.length
    const startIdx = Math.max(0, dates.length - sliceLen)
    const startVal = dates[startIdx]
    const pctAxis = (v: number) => `${(v * 100).toFixed(0)}%`

    const activeKeys = (Object.keys(CURVE_META) as CurveKey[]).filter((k) => visible[k] && curves[k]?.dates?.length)
    const series: NonNullable<EChartsOption['series']> = []

    for (const k of activeKeys) {
      const c = curves[k]
      const meta = CURVE_META[k]
      const color = p[meta.colorKey]
      const lineStyle = { color, width: k === 'v12_3tier' ? 2.2 : 1.5, ...(meta.dashed ? { type: 'dashed' as const } : {}) }
      series.push(
        { name: meta.label, type: 'line', xAxisIndex: 0, yAxisIndex: 0, showSymbol: false, connectNulls: false, lineStyle, itemStyle: { color }, data: c.dates.map((d, i) => [d, c.rets[i]]) },
        {
          name: `${meta.label} 回撤`, type: 'line', xAxisIndex: 1, yAxisIndex: 1, showSymbol: false, connectNulls: false,
          lineStyle: { color, width: k === 'v12_3tier' ? 1.5 : 1.1, ...(meta.dashed ? { type: 'dashed' as const } : {}) },
          itemStyle: { color },
          ...(k === 'v12_3tier' ? { areaStyle: { color: `${p.down}30` } } : {}),
          data: c.dates.map((d, i) => [d, c.dds[i]]),
        },
        {
          name: `${meta.label} 利用率`, type: 'line', xAxisIndex: 2, yAxisIndex: 2, showSymbol: false, connectNulls: false,
          lineStyle: { color, width: k === 'v12_3tier' ? 1.6 : 1.1, ...(meta.dashed ? { type: 'dashed' as const } : {}) },
          itemStyle: { color },
          data: c.dates.map((d, i) => [d, c.utils[i]]),
        },
      )
    }

    return {
      animation: false,
      tooltip: { trigger: 'axis', axisPointer: { type: 'cross', link: [{ xAxisIndex: 'all' }] }, valueFormatter: (v) => typeof v === 'number' ? signedPct(v) ?? '—' : '—' },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [
        { left: 56, right: 16, top: 18, height: '42%' },
        { left: 56, right: 16, top: '64%', height: '14%' },
        { left: 56, right: 16, top: '81%', height: '12%' },
      ],
      xAxis: [
        { type: 'category', data: dates, gridIndex: 0, axisLabel: { show: false }, axisLine: { lineStyle: { color: p.border } } },
        { type: 'category', data: dates, gridIndex: 1, axisLabel: { show: false }, axisLine: { lineStyle: { color: p.border } } },
        { type: 'category', data: dates, gridIndex: 2, axisLabel: { color: p.muted }, axisLine: { lineStyle: { color: p.border } } },
      ],
      yAxis: [
        { type: 'value', gridIndex: 0, axisLabel: { color: p.muted, formatter: pctAxis }, splitLine: { lineStyle: { color: p.grid } } },
        { type: 'value', gridIndex: 1, max: 0, axisLabel: { color: p.muted, formatter: pctAxis }, splitLine: { lineStyle: { color: p.grid } } },
        { type: 'value', gridIndex: 2, min: 0, max: 1, axisLabel: { color: p.muted, formatter: pctAxis }, splitLine: { lineStyle: { color: p.grid } } },
      ],
      dataZoom: [
        { type: 'inside', xAxisIndex: [0, 1, 2], startValue: startVal, endValue: lastDate },
        { type: 'slider', xAxisIndex: [0, 1, 2], startValue: startVal, endValue: lastDate, height: 14, bottom: 2, borderColor: p.border, textStyle: { color: p.muted } },
      ],
      series,
    }
  }, [report, p, range, visible])

  if (error) return <Alert type="error" showIcon message="无法加载研究报告" description={error} />
  if (!report) return <div style={{ padding: 24, textAlign: 'center' }}><Spin size="small" /> <span style={{ marginLeft: 8, color: p.muted }}>加载研究报告…</span></div>

  const s = best?.summary
  const dg = best?.diagnostics
  const standaloneRows = Object.entries(report.standalone).map(([name, v]) => ({ key: name, name, ...v }))
  const replayRows = Object.entries(report.nov_2026_replay ?? {}).map(([name, days]) => ({ key: name, name, ...days }))

  return (
    <div data-testid="etf-overlay-report">
      {/* QuantConnect 风格统计横幅（对齐 BacktestReport.tsx） */}
      {s && (
        <section data-region="etf-study-banner" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(120px, 1fr))', background: p.panel, border: `1px solid ${p.border}`, borderRadius: 4, marginBottom: 8 }}>
          {[
            { k: '三层完全体年化', v: signedPct(s.cagr) ?? '—', c: p.up },
            { k: '累计收益', v: signedPct(s.total_return) ?? '—', c: p.up },
            { k: '最大回撤', v: signedPct(s.max_drawdown) ?? '—', c: p.down },
            { k: 'Sharpe', v: s.sharpe.toFixed(3), c: p.head },
            { k: '综合资金利用率', v: `${(s.avg_utilization * 100).toFixed(1)}%`, c: p.head },
            { k: 'V1.2 成交保障', v: `${((dg?.v12_fill_ratio ?? 1) * 100).toFixed(1)}%`, c: p.ok },
            { k: '逆回购净息', v: dg?.repo_interest != null ? `+${dg.repo_interest.toFixed(0)}` : '—', c: p.up },
          ].map((b, i) => (
            <div key={b.k} style={{ padding: '10px 14px', borderLeft: i ? `1px solid ${p.border}` : undefined, minWidth: 0 }}>
              <div style={{ color: p.muted, fontSize: 12 }}>{b.k}</div>
              <Num size={20} weight={600} color={b.c}>{b.v}</Num>
            </div>
          ))}
        </section>
      )}

      {chartOption && (
        <Panel
          title="三层组合跑赢纯 V1.2 基线了吗？"
          info="上：累计收益率对比；中：动态回撤；下：综合资金利用率（含 14:55 国债逆回购泊车）。三图共用横轴，支持滚轮与滑条缩放。"
          extra={(
            <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
              {(Object.keys(CURVE_META) as CurveKey[]).map((k) => (
                <Checkbox key={k} checked={visible[k]} onChange={(e) => setVisible((prev) => ({ ...prev, [k]: e.target.checked }))}>
                  <span style={{ fontSize: 12, color: p[CURVE_META[k].colorKey] }}>{CURVE_META[k].label.split(' ')[0]}</span>
                </Checkbox>
              ))}
              <Segmented size="small" value={range} onChange={(v) => setRange(v as Range)}
                options={[{ label: '1月', value: 'm1' }, { label: '3月', value: 'm3' }, { label: '全部', value: 'all' }]} />
            </div>
          )}
        >
          <EChart option={chartOption} height={420} />
        </Panel>
      )}

      <Panel title="详细归因与门禁证据是什么？" info="对比 2026 组合资金协同矩阵、2020-2026 单策略跨周期稳健性（含剔除 924 行情）与 11/27-11/30 专项回放。">
        <Tabs size="small" items={[
          {
            key: 'overlay', label: '① 组合资金池协同矩阵',
            children: (
              <Table<OverlayItem> size="small" rowKey={(r) => r.label ?? r.strategy} dataSource={report.overlay_oos}
                scroll={{ x: 'max-content' }} pagination={{ pageSize: 12, hideOnSinglePage: true }}
                columns={[
                  { title: '组合方案', key: 'lbl', render: (_, r) => <span style={{ fontFamily: MONO }}>{r.label ?? r.strategy}</span> },
                  { title: '累计收益', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO, color: r.summary.total_return >= 0 ? p.up : p.down }}>{signedPct(r.summary.total_return)}</span> },
                  { title: '年化', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{signedPct(r.summary.cagr)}</span> },
                  { title: 'Sharpe', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{r.summary.sharpe.toFixed(3)}</span> },
                  { title: '最大回撤', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO, color: p.down }}>{signedPct(r.summary.max_drawdown)}</span> },
                  { title: '利用率', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{(r.summary.avg_utilization * 100).toFixed(1)}%</span> },
                  { title: 'V1.2成交比', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{((r.diagnostics.v12_fill_ratio ?? 1) * 100).toFixed(1)}%</span> },
                  { title: '09:30腾挪', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{r.diagnostics.priority_liquidations ?? 0}</span> },
                  { title: '逆回购息', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{r.diagnostics.repo_interest ? `+${r.diagnostics.repo_interest.toFixed(0)}` : '—'}</span> },
                ]} />
            ),
          },
          {
            key: 'standalone', label: '② 单策略跨周期检验 (IS / 剔924 / OOS)',
            children: (
              <Table size="small" rowKey="key" dataSource={standaloneRows} scroll={{ x: 'max-content' }} pagination={{ pageSize: 15, hideOnSinglePage: true }}
                columns={[
                  { title: '子策略', dataIndex: 'name', render: (v: string) => <span style={{ fontFamily: MONO }}>{v}</span> },
                  { title: 'IS 2020-2024', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{signedPct(r.is_full.total_return)} / Sh {r.is_full.sharpe.toFixed(2)}</span> },
                  { title: 'IS 剔924', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{signedPct(r.is_ex924.total_return)} / DD {signedPct(r.is_ex924.max_drawdown)}</span> },
                  { title: 'OOS 5bp', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO, color: r.oos_5bp.total_return >= 0 ? p.up : p.down }}>{signedPct(r.oos_5bp.total_return)}</span> },
                  { title: 'OOS 10bp', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{signedPct(r.oos_10bp.total_return)}</span> },
                  { title: 'OOS 胜率/笔数', align: 'right', render: (_, r) => <span style={{ fontFamily: MONO }}>{r.oos_5bp.win_rate != null ? `${(r.oos_5bp.win_rate * 100).toFixed(0)}%` : '—'} / {r.oos_5bp.trades}</span> },
                  { title: '状态', render: (_, r) => r.is_ex924.total_return > 0 && r.oos_5bp.total_return > 0 ? <StatusTag s="ok" text="跨周期通过" /> : <StatusTag s="bad" text="淘汰" /> },
                ]} />
            ),
          },
          {
            key: 'replay', label: '③ 11/27 ~ 11/30 专项回放',
            children: (
              <Table size="small" rowKey="key" dataSource={replayRows} scroll={{ x: 'max-content' }} pagination={false}
                columns={[
                  { title: '策略', dataIndex: 'name', render: (v: string) => <span style={{ fontFamily: MONO }}>{v}</span> },
                  ...['2026-11-26', '2026-11-27', '2026-11-30'].map((dt) => ({
                    title: dt,
                    render: (_: unknown, r: Record<string, unknown>) => {
                      const m = r[dt] as Record<string, number> | undefined
                      if (!m || Object.keys(m).length === 0) return <span style={{ color: p.muted }}>空仓</span>
                      return <StatusTag s="ok" text={Object.entries(m).map(([k, w]) => `${k} ${(w * 100).toFixed(0)}%`).join(' + ')} />
                    },
                  })),
                ]} />
            ),
          },
        ]} />
      </Panel>
    </div>
  )
}
