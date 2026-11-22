import { useEffect, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

export const PAGE_HEAD_SLOT = 'qs-page-head-slot'

/** 页头右侧插槽（原型 §5.4）：页面把自己的“数据截至 · 暂停 / 刷新”放进页头，而不是在结论条上方另起一行。 */
export function PageHead({ children }: { children: ReactNode }) {
  const [target, setTarget] = useState<HTMLElement | null>(null)
  useEffect(() => { setTarget(document.getElementById(PAGE_HEAD_SLOT)) }, [])
  return target ? createPortal(children, target) : null
}
