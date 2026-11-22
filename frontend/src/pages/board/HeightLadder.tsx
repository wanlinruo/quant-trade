import type { Board } from '../../api/contracts.gen'
import { usePalette } from '../../theme/context'
import { Num } from '../../ui/Num'
import { BoardCard } from './BoardCard'

const OTHER = '炸板 · 触板 · 冲板'

/** 高度梯队（原型“今天的连板梯队”）：按今日连板高度分列，最高板在左、首板在右；
 *  炸板 / 触板 / 冲板单列在最后；高度未知的封板卡单独成列，不推算高度。列内按首封时间排序。 */
/** basis：live = 只看快照观测值（≈，不叠加对账差异）；final = 已对账的日子叠加与直取 limit_list_d 的差异。 */
export function HeightLadder({ data, onPick, highlight = null, hideBroken = false, basis }: { data: Board; onPick(symbol: string): void; highlight?: string | null; hideBroken?: boolean; basis?: 'live' | 'final' }) {
  const p = usePalette()
  const cards = Object.values(data.cards ?? {})
  const sealed = cards.filter((c) => c.status === 'sealed' || c.status === 'unknown')
  const heights = [...new Set(sealed.map((c) => c.height).filter((h): h is number => h != null))].sort((a, b) => b - a)
  const byFirstSeal = (a: typeof cards[number], b: typeof cards[number]) => (a.first_seal ?? '~').localeCompare(b.first_seal ?? '~') || a.symbol.localeCompare(b.symbol)
  const cols: { key: string; title: string; items: typeof cards }[] = [
    ...heights.map((h) => ({ key: `h${h}`, title: h === 1 ? '首板' : `${h} 板`, items: sealed.filter((c) => c.height === h).sort(byFirstSeal) })),
    ...(sealed.some((c) => c.height == null) ? [{ key: 'hnull', title: '高度未知', items: sealed.filter((c) => c.height == null).sort(byFirstSeal) }] : []),
    ...(hideBroken ? [] : [{ key: 'other', title: OTHER, items: cards.filter((c) => c.status !== 'sealed' && c.status !== 'unknown').sort(byFirstSeal) }]),
  ].filter((c) => c.items.length)
  if (!cols.length) return <div style={{ color: p.muted }}>当日没有涨停或触板记录</div>
  return (
    // 原型：各高度窄列、首板宽列（列内三栏）、炸板 / 触板 / 冲板一列
    <div data-testid="height-ladder" style={{ display: 'grid', gap: 8, overflowX: 'auto', paddingBottom: 4,
      gridTemplateColumns: cols.map((c) => c.key === 'h1' ? 'minmax(420px, 3.6fr)' : c.key === 'other' ? 'minmax(160px, 1.2fr)' : 'minmax(150px, 1fr)').join(' ') }}>
      {cols.map((c) => (
        <section key={c.key} data-col={c.key} style={{ minWidth: 0 }}>
          <header style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', padding: '2px 2px 6px', borderBottom: `2px solid ${c.key === 'other' ? p.border : p.up}`, marginBottom: 6 }}>
            <b style={{ color: c.key === 'other' ? p.muted : p.up }}>{c.title}</b>
            <span style={{ fontSize: 11, color: p.muted }}>{c.key === 'other' ? '' : '封 '}<Num size={11} color={p.muted}>{c.items.length}</Num></span>
          </header>
          <div style={{ display: 'grid', gap: 4, maxHeight: 360, overflowY: 'auto', gridTemplateColumns: c.key === 'h1' ? 'repeat(3, minmax(0, 1fr))' : '1fr' }}>
            {c.items.map((card) => <BoardCard key={card.symbol} card={card} mode={basis === 'live' ? 'live' : data.mode} onPick={onPick} dim={!!highlight && card.column !== highlight} />)}
          </div>
        </section>
      ))}
    </div>
  )
}
