import { useMemo, useState } from 'react'
import { Segmented } from 'antd'
import { use } from 'echarts/core'
import { CandlestickChart } from 'echarts/charts'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Panel } from '../../page/Panel'
import { usePalette } from '../../theme/context'
import { MissingBlock } from '../../ui/Missing'
import type { StockResearch } from '../../api/contracts.gen'

use([CandlestickChart])

export function candles(data: StockResearch, adjusted: boolean) {
  const base = data.daily?.factor
  if (adjusted && (!base || base <= 0 || !data.candles.every(r => r.factor && r.factor > 0))) return null
  return data.candles.map(r => {
    const ratio = adjusted && base && r.factor ? r.factor / base : 1
    return [r.open, r.close, r.low, r.high].map(x => x * ratio)
  })
}

export function Price({ data }: { data: StockResearch }) {
  const p = usePalette()
  const [mode, show] = useState('分时')
  const intraday = mode === '分时'
  const option = useMemo<EChartsOption | null>(() => {
    const d = data.daily
    const k = candles(data, mode === '前复权')
    if (!d || (intraday ? data.minutes.length !== 241 : !k?.length)) return null
    const times = intraday ? data.minutes.map(r => r[0]) : data.candles.map(r => r.dt)
    const amount = intraday ? data.minutes.map(r => r[2]) : data.candles.map(r => r.amount)
    const axis = { type: 'category' as const, data: times, boundaryGap: !intraday }
    return {
      tooltip: { trigger: 'axis', confine: true, renderMode: 'richText' },
      axisPointer: { link: [{ xAxisIndex: 'all' }] },
      grid: [{ left: 54, right: 20, top: 18, height: '60%' }, { left: 54, right: 20, top: '74%', bottom: 25 }],
      xAxis: [{ ...axis, axisLabel: { show: false } }, { ...axis, gridIndex: 1, axisLabel: { hideOverlap: true } }],
      yAxis: [{ type: 'value', scale: true }, { type: 'value', gridIndex: 1, splitNumber: 2 }],
      series: [
        intraday ? {
          type: 'line', name: '原价 / 元', data: data.minutes.map(r => r[1]), showSymbol: false,
          lineStyle: { color: p.line }, areaStyle: { color: p.line, opacity: 0.12 },
          markLine: d.pre_close ? { symbol: 'none', silent: true, label: { show: false },
            lineStyle: { color: p.muted, type: 'dashed' }, data: [{ yAxis: d.pre_close }] } : undefined,
        } : {
          type: 'candlestick', name: mode === '前复权' ? '前复权' : '不复权', data: k ?? [],
          itemStyle: { color: p.up, color0: p.down, borderColor: p.up, borderColor0: p.down },
        },
        { type: 'bar', xAxisIndex: 1, yAxisIndex: 1, name: '成交额 / 万元',
          data: amount.map(v => v / 10000), itemStyle: { color: p.line, opacity: 0.6 } },
      ],
    }
  }, [data, intraday, mode, p])
  return <Panel region="price" title="价格与成交额" extra={<Segmented size="small" value={mode} onChange={show}
    options={['分时', '日 K', { label: '前复权', value: '前复权', disabled: !candles(data, true) }]} />}>
    {option ? <EChart label={mode + '走势及成交额'} option={option} height={320} /> :
      <MissingBlock why={data.missing.minutes ?? data.status} issue={882} height={260} />}
    <small>{intraday ? 'QMT 分时原价 · 前收可用时显示虚线' :
      data.candles.length + ' 根日线 · ' + (mode === '前复权' ? '按所选日因子归一' : '不复权')}
     　下方为原始成交额（万元）{data.daily && !candles(data, true) && ' · 因子缺失，前复权不可用'}</small>
    {intraday && data.amount_diff != null && data.volume_diff != null &&
      <small>分钟合计减日线　{data.amount_diff.toFixed(2)} 元 / {data.volume_diff.toFixed(2)} 手</small>}
  </Panel>
}
