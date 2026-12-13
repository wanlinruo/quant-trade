import { useEffect, useRef } from 'react'
import * as echarts from 'echarts/core'
import { BarChart, CustomChart, GraphChart, HeatmapChart, LineChart, ScatterChart } from 'echarts/charts'
import { DataZoomComponent, GridComponent, LegendComponent, MarkAreaComponent, MarkLineComponent, MarkPointComponent, TooltipComponent, VisualMapComponent } from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'
import type { EChartsOption } from 'echarts'
import { usePalette } from '../theme/context'

echarts.use([LineChart, BarChart, CustomChart, GraphChart, HeatmapChart, ScatterChart, GridComponent, TooltipComponent, LegendComponent, MarkLineComponent, MarkAreaComponent, MarkPointComponent, DataZoomComponent, VisualMapComponent, CanvasRenderer])

export type { EChartsOption }

/** 图表容器：按需注册组件，跟随容器尺寸与主题。缺口靠调用方保留 null 并设 connectNulls:false。 */
export function EChart({ option, height = 240, onClick, animateOnce = false, label }: {
  option: EChartsOption
  height?: number
  onClick?: (params: unknown) => void
  /** 首次挂载播放动画，后续轮询或主题更新不再重播。 */
  animateOnce?: boolean
  /** 供辅助技术读取的图表说明。 */
  label?: string
}) {
  const p = usePalette()
  const el = useRef<HTMLDivElement>(null)
  const chart = useRef<echarts.ECharts | null>(null)
  const rendered = useRef(false)

  useEffect(() => {
    if (!el.current) return
    const c = echarts.init(el.current)
    chart.current = c
    const ro = new ResizeObserver(() => c.resize())
    ro.observe(el.current)
    return () => { ro.disconnect(); c.dispose(); chart.current = null }
  }, [])

  useEffect(() => {
    // 原型 axisStyle / tooltipStyle：只补调用方没有显式设置的项，不覆盖页面自己的配置
    const axis = (a: unknown) => {
      const fill = (x: Record<string, unknown>) => ({
        ...x,
        axisLine: { lineStyle: { color: p.border } , ...(x.axisLine as object) },
        axisTick: { show: false, ...(x.axisTick as object) },
        axisLabel: { color: p.muted, fontSize: 11, ...(x.axisLabel as object) },
        splitLine: { lineStyle: { color: p.grid }, ...(x.splitLine as object) },
      })
      return Array.isArray(a) ? a.map((x) => fill(x as Record<string, unknown>)) : a && typeof a === 'object' ? fill(a as Record<string, unknown>) : a
    }
    const o = option as Record<string, unknown>
    const tip = o.tooltip === undefined ? { trigger: 'axis' } : o.tooltip
    const reducedMotion = typeof window !== 'undefined' && !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    chart.current?.setOption({
      backgroundColor: 'transparent',
      textStyle: { color: p.text, fontSize: 11 },
      color: [p.line, p.line2, p.up, p.down, p.accent],
      ...option,
      ...(reducedMotion ? { animation: false } : animateOnce ? { animation: !rendered.current, animationDurationUpdate: 0 } : {}),
      ...(o.xAxis ? { xAxis: axis(o.xAxis) } : {}),
      ...(o.yAxis ? { yAxis: axis(o.yAxis) } : {}),
      ...(tip && !Array.isArray(tip) ? { tooltip: { confine: true, transitionDuration: 0, backgroundColor: p.panel2, borderColor: p.border,
        textStyle: { color: p.text, fontSize: 12 }, extraCssText: 'box-shadow:0 6px 18px rgba(0,0,0,.35);border-radius:4px', ...(tip as object) } } : {}),
    }, { notMerge: true })
    rendered.current = true
  }, [animateOnce, option, p])

  useEffect(() => {
    const c = chart.current
    if (!c || !onClick) return
    c.on('click', onClick)
    return () => { c.off('click', onClick) }
  }, [onClick])

  return <div ref={el} role="img" aria-label={label ?? '数据图表'} style={{ width: '100%', height, cursor: onClick ? 'pointer' : undefined }} />
}
