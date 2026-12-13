import { useMemo } from 'react'
import type { Dim, Health, OverviewTable } from '../../api/data'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml } from '../../page/format'
import { goTo } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { useMode, usePalette } from '../../theme/context'
import type { Palette } from '../../theme/palette'
import { HEALTH_LABEL, HEALTH_ORDER } from './healthStatus'
import { DIMENSION_LABEL, IMPACT_TIER_LABEL, IMPACT_TIER_ORDER, type ImpactTier, domainLabel } from './labels'

export const DIMS: Dim[] = ['freshness', 'completeness', 'structure', 'validity', 'lineage']
const SYMBOL: Record<Health, string> = { red: '✕', yellow: '▲', gray: '○', green: '●' }
const ROW = 24
const colorOf = (p: Palette, h: Health) => ({ red: p.bad, yellow: p.warn, green: p.ok, gray: p.idle }[h])
const tierIndex = (t: ImpactTier | undefined) => {
  const idx = IMPACT_TIER_ORDER.indexOf(t ?? 'other')
  return idx === -1 ? IMPACT_TIER_ORDER.length : idx
}

/** 核心表 × 五维健康矩阵（原型热力格）：按 红 → 黄 → 灰 → 绿 及影响层级（实盘 → 模拟 → 研究）稳定排序；点格子看表详情。 */
export function HealthMatrix({ tables }: { tables: OverviewTable[] }) {
  const p = usePalette()
  const mode = useMode()
  const sorted = useMemo(
    () => tables.toSorted((a, b) =>
      HEALTH_ORDER.indexOf(a.status) - HEALTH_ORDER.indexOf(b.status)
      || tierIndex(a.impact_tier) - tierIndex(b.impact_tier)
      || a.name.localeCompare(b.name, 'zh')),
    [tables],
  )
  const option = useMemo<EChartsOption>(() => {
    const cols = ['总体', ...DIMS.map((d) => DIMENSION_LABEL[d] ?? d)]
    const cellText = (h: Health) => {
      if (h === 'gray') return p.text
      if (mode === 'dark' && (h === 'yellow' || h === 'green')) return '#111217'
      return '#fff'
    }
    const data = sorted.flatMap((t, y) => {
      const tierLabel = t.impact_tier == null ? '旧接口未提供' : (IMPACT_TIER_LABEL[t.impact_tier] ?? '未分类')
      const missingDims = Array.isArray(t.missing_dimensions)
        ? t.missing_dimensions.map((d) => DIMENSION_LABEL[d] ?? d)
        : t.missing_dimensions === undefined ? 'omitted' : null
      const downstream = Array.isArray(t.downstream_direct)
        ? t.downstream_direct.slice(0, 4)
        : t.downstream_direct === undefined ? 'omitted' : null
      const evAt = t.latest_evidence_at === undefined
        ? '旧接口未提供'
        : t.latest_evidence_at ? dateTime(t.latest_evidence_at).slice(0, 16) : '无持久化证据'
      return [t.status, ...DIMS.map((d) => t.dimensions[d] ?? 'gray')].map((h, x) => ({
        value: [x, y, HEALTH_ORDER.indexOf(h)], h, id: t.id, name: t.name, dim: cols[x],
        domain: domainLabel(t.domain), tierLabel, missingDims, downstream, evAt,
        itemStyle: { color: colorOf(p, h), borderColor: p.panel, borderWidth: x === 0 ? 3 : 2, borderRadius: 2, opacity: x === 0 ? 1 : 0.92 },
        label: { show: true, formatter: SYMBOL[h], color: cellText(h), fontSize: 10 },
      }))
    })
    return {
      animation: false,
      grid: { left: 190, right: 8, top: 24, bottom: 4 },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => {
        const x = (raw as { data: typeof data[number] }).data
        const lines = [
          `<b>${escapeHtml(x.name)}</b> <span style="opacity:.6">${escapeHtml(x.id)} · ${escapeHtml(x.domain)} · 影响：${escapeHtml(x.tierLabel)}</span>`,
          `${escapeHtml(x.dim)}：${escapeHtml(SYMBOL[x.h])} ${escapeHtml(HEALTH_LABEL[x.h])}`,
        ]
        if (x.missingDims === 'omitted') lines.push('缺证维度：旧接口未提供')
        else if (Array.isArray(x.missingDims) && x.missingDims.length > 0) lines.push(`缺证维度：${escapeHtml(x.missingDims.join('、'))}`)
        lines.push(`最近证据：${escapeHtml(x.evAt)}（逐维日期见详情）`)
        if (x.downstream === 'omitted') lines.push('直接下游：旧接口未提供')
        else if (Array.isArray(x.downstream) && x.downstream.length > 0) lines.push(`直接下游：${escapeHtml(x.downstream.join('、'))}`)
        lines.push('<span style="opacity:.6">点击打开表详情查看完整证据与血缘</span>')
        return lines.join('<br/>')
      } },
      xAxis: { type: 'category', position: 'top', data: cols, axisLabel: { color: p.text, fontSize: 12 }, axisTick: { show: false }, axisLine: { show: false } },
      yAxis: { type: 'category', inverse: true, data: sorted.map((t) => t.name), axisLabel: { color: p.text, fontSize: 12, width: 180, overflow: 'truncate' }, axisTick: { show: false }, axisLine: { show: false } },
      series: [{ type: 'heatmap', data, emphasis: { itemStyle: { borderColor: p.head, borderWidth: 1 } } }],
    }
  }, [sorted, p, mode])
  return (
    <div data-testid="health-matrix" tabIndex={0} role="region" aria-label="核心表健康度矩阵" style={{ maxHeight: 640, overflowY: 'auto', overflowX: 'auto' }}>
      <div style={{ minWidth: 520 }}>
        <EChart option={option} height={sorted.length * ROW + 32}
          onClick={(raw) => { const x = (raw as { data?: { id?: string } }).data; if (x?.id) goTo('tables', { id: x.id }) }} />
      </div>
    </div>
  )
}
