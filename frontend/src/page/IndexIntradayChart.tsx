import type { IndexIntraday } from '../api/contracts.gen'
import { usePalette } from '../theme/context'
import { EChart, type EChartsOption } from './EChart'

/** 两个采样点相隔超过该倍数的名义间隔即视为异常缺口：断开，不连线、不插值（#675）。 */
const GAP_FACTOR = 3

/** 午休不进入交易时间轴；边缘外的缺采样仍保留空类别。 */
function isLunch(at: number, day: string) {
  const lunchStart = new Date(`${day}T11:30:00+08:00`).getTime()
  const lunchEnd = new Date(`${day}T13:00:00+08:00`).getTime()
  return at >= lunchStart && at <= lunchEnd
}

function clockKey(at: number) {
  return new Date(at).toLocaleTimeString('zh-CN', {
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false, timeZone: 'Asia/Shanghai',
  })
}

/**
 * 指数分时：观察器按市场概览快照采样（约每 60 秒一点）。虚线为昨收（最新一点 price/(1+涨跌幅) 纯派生），
 * 昨收之上红、之下绿；交易时间轴折叠午休，真实缺采样处断开。
 */
export function IndexIntradayChart({ data, height = 260, events = [] }: {
  data: IndexIntraday
  height?: number
  events?: { at: string; label: string }[]
}) {
  const p = usePalette()
  const gap = data.interval_seconds * GAP_FACTOR * 1000
  const interval = data.interval_seconds * 1000
  const day = data.session
  const categories = new Set<string>()
  const series: [string, number | null][] = []
  let last: number | null = null
  for (const pt of data.points) {
    const t = new Date(pt.at).getTime()
    if (last !== null && t - last > gap) {
      for (let missing = last + interval; missing < t; missing += interval) {
        if (isLunch(missing, day)) continue
        const key = clockKey(missing)
        categories.add(key)
        series.push([key, null])
      }
    }
    const key = clockKey(t)
    categories.add(key)
    series.push([key, pt.price])
    last = t
  }
  for (const event of events) categories.add(clockKey(new Date(event.at).getTime()))
  const categoryAxis = [...categories].sort()
  const base = data.prev_close
  const line = (name: string, values: [string, number | null][], color: string) => ({
    type: 'line' as const, name, showSymbol: false, connectNulls: false, data: values,
    lineStyle: { width: 1.5, color }, itemStyle: { color }, areaStyle: { color, opacity: 0.08 },
  })
  const splitLines = base == null
    ? [line(data.name, series, p.line)]
    : [
        line(`${data.name} · 昨收以上`, series.map(([at, price]) => [at, price != null && price >= base ? price : null]), p.up),
        line(`${data.name} · 昨收以下`, series.map(([at, price]) => [at, price != null && price <= base ? price : null]), p.down),
      ].filter((item) => item.data.some(([, price]) => price != null))
  const marks = [
    ...(base == null ? [] : [{ yAxis: base, name: `昨收 ${base.toFixed(2)}`, label: { formatter: `昨收 ${base.toFixed(2)}` } }]),
    ...events.map((event) => ({ xAxis: clockKey(new Date(event.at).getTime()), name: event.label,
      label: { formatter: event.label, position: 'insideEndTop' as const }, lineStyle: { type: 'solid' as const, color: p.info, opacity: 0.55 } })),
  ]
  const lines = splitLines.map((item, index) => index || !marks.length ? item : ({
    ...item,
    markLine: { symbol: 'none', silent: false, label: { color: p.muted, fontSize: 10 },
      lineStyle: { type: 'dashed' as const, color: p.muted }, data: marks },
  }))
  const option: EChartsOption = {
    grid: { left: 56, right: 56, top: 16, bottom: 24 },
    tooltip: { trigger: 'axis', valueFormatter: (v) => (typeof v === 'number' ? v.toFixed(2) : '—') },
    xAxis: { type: 'category', boundaryGap: false, data: categoryAxis,
      axisLabel: { formatter: (v: string) => v.slice(0, 5) } },
    yAxis: { type: 'value', scale: true, axisLabel: { formatter: (v: number) => v.toFixed(0) } },
    // ECharts 6.1.0 在 line + piecewise visualMap 的真实分时数据上会触发
    // `Cannot read properties of undefined (reading 'coord')` (#728)。按昨收拆成两条断线，
    // 不插值、不填充跨越昨收的采样间隔，同时保留原始红/绿语义和缺口。
    series: lines,
  }
  return <EChart option={option} height={height} animateOnce />
}
