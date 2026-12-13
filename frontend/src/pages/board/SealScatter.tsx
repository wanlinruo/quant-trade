import { useMemo } from 'react'
import type { Board } from '../../api/contracts.gen'
import { EChart, type EChartsOption } from '../../page/EChart'
import { escapeHtml } from '../../page/format'
import { hms, parseLocal } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing } from '../../ui/Missing'

/** 原型“什么时候封的板？”：每个点一只股票的首封时间（横轴）与今日高度（纵轴）；空心 = 已炸板。
 *  只画有首封时刻的卡片；高度未知的单列一行，不推算。选了题材时其他点变淡。 */
export function SealScatter({ data, highlight, onPick }: { data: Board; highlight: string | null; onPick(symbol: string): void }) {
  const p = usePalette()
  const option = useMemo<EChartsOption | null>(() => {
    const cards = Object.values(data.cards ?? {}).filter((c) => c.first_seal && parseLocal(c.first_seal))
    if (!cards.length) return null
    const heights = [...new Set(cards.map((c) => c.height ?? 0))].sort((a, b) => a - b)
    const label = (h: number) => h === 0 ? '高度未知' : h === 1 ? '首板' : `${h} 板`
    return {
      animation: false,
      grid: { left: 64, right: 12, top: 10, bottom: 24 },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => {
        const c = (raw as { data: { card: typeof cards[number] } }).data.card
        return `<b>${escapeHtml(c.name || c.symbol)}</b> ${escapeHtml(c.symbol)}<br/>首封 ${data.mode === 'live' ? '≈' : ''}${escapeHtml(hms(parseLocal(c.first_seal)!))} · 开板 ${escapeHtml(c.open_times)} 次${c.status === 'broken' ? ' · 已炸板' : ''}`
      } },
      xAxis: { type: 'time', axisLabel: { formatter: (v: number) => hms(new Date(v)).slice(0, 5) } },
      yAxis: { type: 'category', data: heights.map(label) },
      series: [{
        type: 'scatter', symbolSize: 9,
        data: cards.map((c) => {
          const dim = !!highlight && c.column !== highlight
          const broken = c.status === 'broken'
          return { value: [parseLocal(c.first_seal)!.getTime(), heights.indexOf(c.height ?? 0)], card: c,
            itemStyle: { color: broken ? 'transparent' : p.up, borderColor: broken ? p.muted : p.up, borderWidth: 1.5, opacity: dim ? 0.18 : 0.9 } }
        }),
      }],
    }
  }, [data, highlight, p])
  if (!option) return <div style={{ height: 220, display: 'flex', alignItems: 'center', justifyContent: 'center' }}><Missing why="当日没有带首封时刻的封板记录" /></div>
  return <EChart option={option} height={220} onClick={(raw) => { const c = (raw as { data?: { card?: { symbol: string } } }).data?.card; if (c) onPick(c.symbol) }} />
}
