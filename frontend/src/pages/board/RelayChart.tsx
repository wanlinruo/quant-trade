import { useCallback, useMemo } from 'react'
import { fetchBoardRelay, type BoardRelay } from '../../api/board'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml, pct } from '../../page/format'
import { useFetch } from '../../page/useFetch'
import { usePalette } from '../../theme/context'
import { MissingBlock } from '../../ui/Missing'

/** 近 20 个交易日逐日 k→k+1 晋级率；分母为 0 或当日缺 limit_list_d 时断开，不补值。 */
export function RelayChartView({ relay }: { relay: BoardRelay }) {
  const p = usePalette()
  const option = useMemo<EChartsOption>(() => {
    const days = relay.days.map((d) => d.day.slice(5))
    const line = (level: number, name: string, color: string) => ({
      name, type: 'line' as const, connectNulls: false, showSymbol: true, symbolSize: 4,
      lineStyle: { color, width: 1.5 }, itemStyle: { color },
      data: relay.days.map((d) => d.rates.find((r) => r.level === level)?.rate ?? null),
    })
    return {
      grid: { left: 40, right: 12, top: 28, bottom: 24 },
      legend: { top: 0, right: 0, textStyle: { color: p.muted, fontSize: 11 }, itemWidth: 14, itemHeight: 8 },
      tooltip: { trigger: 'axis', formatter: (raw: unknown) => {
        const items = raw as { dataIndex: number; seriesName: string; marker: string }[]
        const d = relay.days[items[0].dataIndex]
        return [`${escapeHtml(d.day)}（前一交易日 ${escapeHtml(d.prev_day)}）`, ...items.map((it) => {
          const r = d.rates.find((x) => x.level === (it.seriesName === '1→2' ? 1 : 2))!
          return r.base == null ? `${it.marker}${escapeHtml(it.seriesName)} 未知（缺 limit_list_d）`
            : `${it.marker}${escapeHtml(it.seriesName)} ${escapeHtml(pct(r.rate) ?? '—')}（${escapeHtml(r.promoted)} / ${escapeHtml(r.base)}）`
        }), d.max_height == null ? '' : `最高 ${escapeHtml(d.max_height)} 板`].filter(Boolean).join('<br/>')
      } },
      xAxis: { type: 'category', data: days },
      yAxis: { type: 'value', min: 0, max: 1, axisLabel: { formatter: (v: number) => `${Math.round(v * 100)}%` } },
      series: [line(1, '1→2', p.up), line(2, '2→3', p.warn)],
    }
  }, [relay, p])
  return <EChart option={option} height={220} />
}

export function RelayChart() {
  const fetcher = useCallback((signal: AbortSignal) => fetchBoardRelay(signal), [])
  const r = useFetch(fetcher, [])
  if (!r.data) return <MissingBlock why={r.error ?? '加载中'} height={220} />
  if (!r.data.available) return <MissingBlock why={r.data.message} height={220} />
  return <RelayChartView relay={r.data} />
}
