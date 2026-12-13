import type { BoardCard, BoardSentiment as Sentiment } from '../../api/board'
import type { BoardColumn } from '../../api/contracts.gen'
import type { Kpi } from '../../page/Hero'
import { pct } from '../../page/format'

const pair = (v: [number | null, number | null]) => (v[0] === null || v[1] === null ? '未知' : `${v[1]} / ${v[0]}`)

/** 原型：晋级率、封板率、最强题材放进 Hero KPI；其余计数并入副行。“今 / 昨”任一侧未知整格写未知。 */
export function sentimentKpis(s: Sentiment, columns: BoardColumn[], provisional: boolean, cards?: Record<string, BoardCard>): Kpi[] {
  const tag = provisional ? ' · 暂计' : ''
  const top = [...columns].filter((c) => c.sealed_count != null).sort((a, b) => (b.sealed_count ?? 0) - (a.sealed_count ?? 0))[0]
  const touchedCards = cards ? Object.values(cards).filter((c) => c.status === 'touched').length : null
  const sealRateText = s.touched <= 0 || s.seal_rate == null ? '不可算' : pct(s.seal_rate) ?? '不可算'
  const sealSub = [
    `曾封后开 ${s.broken}`,
    touchedCards != null ? `触板未封(卡) ${touchedCards}` : null,
    `触板 ${s.touched}`,
  ].filter(Boolean).join(' · ')
  return [
    { k: `晋级 1→2${tag}`, v: <span data-testid="promote-1_2">{pair(s.promote_1_2)}</span>, sub: '今日晋级 / 昨日首板' },
    { k: `晋级 2→3${tag}`, v: <span data-testid="promote-2_3">{pair(s.promote_2_3)}</span> },
    { k: `封板率${tag}`, v: sealRateText, sub: sealSub },
    { k: '最强题材', v: top ? top.name : '未知', sub: top ? `涨停 ${top.sealed_count} 家` : '题材维度不可用' },
  ]
}

export function sentimentLine(s: Sentiment, provisional: boolean): string {
  return [
    `晋级 3→4+ ${pair(s.promote_3_up)}`,
    `冲板中 ≥7% ${s.rushing}`,
    `缺涨停价 ${s.missing_limit}`,
    `封板未知 ${s.seal_unknown}（到价但买卖一档量为 0，不计入封板与晋级）`,
    '看板炸板 = 曾封后开（仅同时间、同范围、同定义可比）',
    provisional ? '盘中暂计' : null,
  ].filter(Boolean).join(' · ')
}
