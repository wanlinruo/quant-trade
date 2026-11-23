import type { IndexIntraday } from '../api/contracts.gen'
import { usePalette } from '../theme/context'
import { EChart, type EChartsOption } from './EChart'

/** 两个采样点相隔超过该倍数的名义间隔即视为缺口：断开，不连线、不插值（#675）。 */
const GAP_FACTOR = 3

/**
 * 指数分时：观察器按市场概览快照采样（约每 60 秒一点）。虚线为昨收（最新一点 price/(1+涨跌幅) 纯派生），
 * 昨收之上红、之下绿；缺采样处断开。
 */
export function IndexIntradayChart({ data, height = 260 }: { data: IndexIntraday; height?: number }) {
  const p = usePalette()
  const gap = data.interval_seconds * GAP_FACTOR * 1000
  const series: [number, number | null][] = []
  let last: number | null = null
  for (const pt of data.points) {
    const t = new Date(pt.at).getTime()
    if (last !== null && t - last > gap) series.push([last + 1, null])
    series.push([t, pt.price])
    last = t
  }
  const base = data.prev_close
  const day = data.session
  const option: EChartsOption = {
    grid: { left: 56, right: 56, top: 16, bottom: 24 },
    tooltip: { trigger: 'axis', valueFormatter: (v) => (typeof v === 'number' ? v.toFixed(2) : '—') },
    xAxis: { type: 'time', min: `${day}T09:15:00+08:00`, max: `${day}T15:05:00+08:00`,
      axisLabel: { formatter: (v: number) => new Date(v).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'Asia/Shanghai' }) } },
    yAxis: { type: 'value', scale: true, axisLabel: { formatter: (v: number) => v.toFixed(0) } },
    ...(base == null ? {} : { visualMap: { show: false, dimension: 1, pieces: [{ lt: base, color: p.down }, { gte: base, color: p.up }] } }),
    series: [{
      type: 'line', name: data.name, showSymbol: false, connectNulls: false, data: series, lineStyle: { width: 1.5 },
      ...(base == null ? {} : { markLine: { symbol: 'none', silent: true, label: { formatter: `昨收 ${base.toFixed(2)}`, color: p.muted, fontSize: 10 },
        lineStyle: { type: 'dashed', color: p.muted }, data: [{ yAxis: base }] } }),
    }],
  }
  return <EChart option={option} height={height} />
}
