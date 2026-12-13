import { useMemo } from 'react'
import type { MonthReturn } from '../../api/research'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml, signedPct } from '../../page/format'
import { usePalette } from '../../theme/context'

/** 月度收益热力图（原型 ECharts heatmap）：行为年、列为 1–12 月；涨红跌绿；空月份不画，null 标“缺失”。 */
export function MonthlyHeatmap({ months }: { months: MonthReturn[] }) {
  const p = usePalette()
  const option = useMemo<EChartsOption>(() => {
    const years = [...new Set(months.map((m) => m.month.slice(0, 4)))].sort()
    const max = Math.max(0.0001, ...months.map((m) => Math.abs(m.value ?? 0)))
    const alpha = (v: number) => Math.round(Math.min(1, Math.abs(v) / max) * 160 + 60).toString(16).padStart(2, '0')
    const data = months.map((m) => {
      const x = Number(m.month.slice(5, 7)) - 1; const y = years.indexOf(m.month.slice(0, 4))
      return { value: [x, y, m.value ?? 0], month: m.month, raw: m.value,
        itemStyle: { color: m.value == null ? p.panel2 : `${m.value >= 0 ? p.up : p.down}${alpha(m.value)}`, borderColor: p.panel, borderWidth: 2, borderRadius: 2 },
        label: { show: true, formatter: m.value == null ? '缺失' : (signedPct(m.value) ?? '').replace('%', ''), color: m.value == null ? p.muted : p.head, fontSize: 10 } }
    })
    return {
      animation: false, grid: { left: 44, right: 6, top: 6, bottom: 20 },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => { const d = (raw as { data: typeof data[number] }).data; return `${escapeHtml(d.month)}：${escapeHtml(d.raw == null ? '缺失' : signedPct(d.raw))}` } },
      xAxis: { type: 'category', data: Array.from({ length: 12 }, (_, i) => `${i + 1}月`), splitArea: { show: false } },
      yAxis: { type: 'category', data: years, inverse: true },
      series: [{ type: 'heatmap', data }],
    }
  }, [months, p])
  return <div data-testid="monthly-heatmap" style={{ minWidth: 420 }}><EChart option={option} height={Math.max(110, 34 * new Set(months.map((m) => m.month.slice(0, 4))).size + 34)} /></div>
}
