import type { Board } from '../../api/contracts.gen'
import { usePalette } from '../../theme/context'
import { Num } from '../../ui/Num'
import { BoardCard } from './BoardCard'

const NON_SEALED_KEYS = new Set(['broken', 'touched', 'rush'])

/** 高度梯队（原型“今天的连板梯队”）：按今日连板高度分列，最高板在左、首板在右；
 *  非封板入选卡片按当前状态拆分为“曾封后开（炸板）”、“触板未封”、“冲板（卡片）”三列；
 *  高度未知的封板卡单独成列，不推算高度。列内按首封时间排序。 */
/** basis：live = 只看快照观测值（≈，不叠加对账差异）；final = 已对账的非回放帧叠加与直取 limit_list_d 的差异。 */
export function HeightLadder({ data, onPick, highlight = null, hideBroken = false, onlyMismatches = false, basis }: {
  data: Board; onPick(symbol: string): void; highlight?: string | null; hideBroken?: boolean; onlyMismatches?: boolean; basis?: 'live' | 'final'
}) {
  const p = usePalette()
  const allCards = Object.values(data.cards ?? {})
  const cards = onlyMismatches ? allCards.filter((c) => Object.keys(c.diffs ?? {}).length > 0) : allCards
  const sealed = cards.filter((c) => c.status === 'sealed' || c.status === 'unknown')
  const heights = [...new Set(sealed.map((c) => c.height).filter((h): h is number => h != null))].sort((a, b) => b - a)
  const byFirstSeal = (a: typeof cards[number], b: typeof cards[number]) => (a.first_seal ?? '~').localeCompare(b.first_seal ?? '~') || a.symbol.localeCompare(b.symbol)
  const cols: { key: string; title: string; items: typeof cards }[] = [
    ...heights.map((h) => ({ key: `h${h}`, title: h === 1 ? '首板' : `${h} 板`, items: sealed.filter((c) => c.height === h).sort(byFirstSeal) })),
    ...(sealed.some((c) => c.height == null) ? [{ key: 'hnull', title: '高度未知', items: sealed.filter((c) => c.height == null).sort(byFirstSeal) }] : []),
    ...(hideBroken ? [] : [
      { key: 'broken', title: '曾封后开（炸板）', items: cards.filter((c) => c.status === 'broken').sort(byFirstSeal) },
      { key: 'touched', title: '触板未封', items: cards.filter((c) => c.status === 'touched').sort(byFirstSeal) },
      { key: 'rush', title: '冲板（卡片）', items: cards.filter((c) => c.status === 'rush').sort(byFirstSeal) },
    ]),
  ].filter((c) => c.items.length)
  if (!cols.length) return <div style={{ color: p.muted }}>{onlyMismatches ? '当前没有直取对账差异卡片' : '当日没有涨停或触板记录'}</div>
  return (
    // 原型：各高度窄列、首板宽列（列内三栏）、曾封后开 / 触板未封 / 冲板独立分列
    <div data-testid="height-ladder" style={{ display: 'grid', gap: 8, overflowX: 'auto', paddingBottom: 4,
      gridTemplateColumns: cols.map((c) => c.key === 'h1' ? 'minmax(420px, 3.6fr)' : NON_SEALED_KEYS.has(c.key) ? 'minmax(160px, 1.2fr)' : 'minmax(150px, 1fr)').join(' ') }}>
      {cols.map((c) => {
        const nonSealed = NON_SEALED_KEYS.has(c.key)
        return (
          <section key={c.key} data-col={c.key} style={{ minWidth: 0 }}>
            <header style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', padding: '2px 2px 6px', borderBottom: `2px solid ${nonSealed ? p.border : p.up}`, marginBottom: 6 }}>
              <b style={{ color: nonSealed ? p.muted : p.up }}>{c.title}</b>
              <span style={{ fontSize: 11, color: p.muted }}>{nonSealed ? '卡 ' : '封 '}<Num size={11} color={p.muted}>{c.items.length}</Num></span>
            </header>
            <div style={{ display: 'grid', gap: 4, maxHeight: 360, overflowY: 'auto', gridTemplateColumns: c.key === 'h1' ? 'repeat(3, minmax(0, 1fr))' : '1fr' }}>
              {c.items.map((card) => <BoardCard key={card.symbol} card={card} mode={basis === 'live' ? 'live' : data.mode} onPick={onPick} dim={!!highlight && card.column !== highlight} />)}
            </div>
          </section>
        )
      })}
    </div>
  )
}
