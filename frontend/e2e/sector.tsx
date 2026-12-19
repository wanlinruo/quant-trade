// 仅由独立的 Playwright 页面挂载。所有概念和证券均为合成样本。
import { useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Button } from 'antd'
import { ThemeProvider, useTheme } from '../src/shell/ThemeProvider'
import '../src/shell/shell.css'
import { usePalette } from '../src/theme/context'
import { SectorReview } from '../src/pages/sector/SectorReview'
import type { Concept, Metric, Review, ReviewProps } from '../src/pages/sector/review'

const day = '2026-01-07'
const metric = (value: number, rank: number): Metric => ({ value, rank })
const missing = (reason: string): Metric => ({ value: null, rank: null, missing: reason })
const none = { symbols: [], missing: '无涨停' }
const a = 'TEST01', b = 'TEST02', c = 'TEST03'
const u = '990001.SH', v = '990002.SZ', w = '990003.SH', other = '990006.SZ'
const common = {
  excluded: 0, missing: 0, largest: { symbols: [other] },
  history: [
    { day: '2026-01-05', available: true, ratio: 0.4 },
    { day: '2026-01-06', available: false, ratio: 0.9 },
    { day, available: true, ratio: 0.5 },
    { day: '2026-01-08', available: true, ratio: 1 },
  ],
}
const tied = { symbols: [u, v] }
const concepts: Concept[] = [
  { ...common, code: a, name: '精密制造', members: 4, valid: 4, advancing: 2, comparable: 4,
    metrics: { up: metric(2, 1), broken: metric(1, 2), highest: metric(2, 1), advance: metric(0.5, 2), change: metric(0, 2) },
    earliest: tied, highest: tied },
  { ...common, code: b, name: '智能设备', members: 5, valid: 5, advancing: 3, comparable: 5, history: [],
    metrics: { up: metric(2, 1), broken: metric(2, 1), highest: metric(2, 1), advance: metric(0.6, 1), change: metric(-0.1, 3) },
    earliest: { symbols: [u] }, highest: { symbols: [u] } },
  { ...common, code: c, name: '低碳材料', members: 2, valid: 2, advancing: 1, comparable: 2,
    metrics: { up: metric(1, 3), broken: metric(0, 3), highest: metric(2, 1), advance: metric(0.5, 2), change: metric(0.12, 1) },
    earliest: { symbols: [v] }, highest: { symbols: [v] } },
  ...Array.from({ length: 32 }, (_, i) => ({
    ...common, code: 'TEST' + (10 + i), name: '测试概念 ' + (10 + i), members: 1, valid: 1, advancing: 0, comparable: null, history: [],
    metrics: { up: metric(0, 4), broken: metric(0, 3), highest: missing('无涨停'), advance: metric(0, 4), change: missing('缺相邻交易日同概念样本') },
    earliest: none, highest: none,
  })),
]
const review: Review = {
  day, version: 'batch-1', headline: '精密制造、智能设备各 2 家涨停，并列第一',
  summary: { withUp: 3, majority: 1, advancing: 4, valid: 6, ratio: 4 / 6, up: 3, broken: 2 },
  concepts,
  stocks: [
    { symbol: u, name: '示例机电', kind: 'U', firstSeal: '09:31:22', height: 2, opens: 0, amount: 381000000, concepts: [a, b] },
    { symbol: v, name: '示例精工', kind: 'U', firstSeal: '09:31:22', height: 2, opens: 1, amount: 325000000, concepts: [a, c] },
    { symbol: w, name: '示例智控', kind: 'U', firstSeal: '10:02:10', height: 1, opens: 0, amount: 260000000, concepts: [b] },
    { symbol: '990004.SZ', name: '示例动力', kind: 'Z', firstSeal: null, height: null, opens: 2, amount: 108000000, concepts: [a, b] },
    { symbol: '990005.SH', name: '示例电气', kind: 'Z', firstSeal: null, height: null, opens: null, amount: 96000000, concepts: [b] },
    { symbol: other, name: null, kind: null, firstSeal: null, height: null, opens: null, amount: 980000000, concepts: concepts.map(x => x.code) },
  ],
}

const ready: ReviewProps = { day, phase: 'close', eligibility: { available: true, version: review.version }, review }
function partial(field: 'up' | 'broken', reason: string): ReviewProps {
  return {
    ...ready, eligibility: { available: true, version: field },
    review: {
      ...review, version: field, headline: '精密制造' + reason + '，其余指标单独展示',
      summary: field === 'up' ? { ...review.summary, withUp: null } : review.summary,
      concepts: concepts.map(row => row.code === a ?
        { ...row, metrics: { ...row.metrics, [field]: missing(reason) } } : row),
    },
  }
}

const cases: Record<string, ReviewProps> = {
  盘后: ready,
  盘中回放: { ...ready, phase: 'intraday' },
  撤销资格: { ...ready, eligibility: { available: false, reason: '盘前成分指纹缺失' } },
  切日: { ...ready, day: '2026-01-08', review: null },
  旧日迟到: { ...ready, day: '2026-01-08' },
  旧批次: { ...ready, eligibility: { available: true, version: 'batch-2' } },
  换批次: { ...ready, eligibility: { available: true, version: 'batch-2' }, review: { ...review, version: 'batch-2' } },
  缺少明细: { ...ready, review: { ...review, stocks: review.stocks.slice(1) } },
  缺涨停: partial('up', '缺涨停名单'),
  缺炸板: partial('broken', '缺炸板名单'),
  重复证券: { ...ready, review: { ...review, stocks: [...review.stocks, review.stocks[0]] } },
}

function Preview() {
  const [scene, change] = useState('盘后')
  const theme = useTheme()
  const p = usePalette()
  return <main style={{ padding: 14, margin: 'auto', maxWidth: 1400, color: p.text }}>
    <header className="sector-line" style={{ marginBottom: 14 }}>
      <strong style={{ fontSize: 17 }}>板块复盘</strong>
      <span style={{ color: p.warn }}>合成数据 · 仅用于交互测试</span>
      <span>{cases[scene].day}</span>
      {Object.keys(cases).map(label =>
        <Button size="small" key={label} type={scene === label ? 'primary' : 'default'} onClick={() => change(label)}>{label}</Button>)}
      <Button size="small" onClick={theme.toggle}>切换主题</Button>
    </header>
    <SectorReview {...cases[scene]} />
  </main>
}

createRoot(document.getElementById('root')!).render(<ThemeProvider><Preview /></ThemeProvider>)
