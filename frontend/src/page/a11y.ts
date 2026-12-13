import type { HTMLAttributes, KeyboardEvent, MouseEvent } from 'react'

const INTERACTIVE = 'a, button, input, select, textarea, [role="button"]'

/** 站内链接普通左键走 SPA 导航；带修饰键或中键交由浏览器原生打开新标签。 */
export function shouldHandleSpaClick(e: MouseEvent<HTMLElement>): boolean {
  return !e.defaultPrevented && e.button === 0 && !e.metaKey && !e.ctrlKey && !e.shiftKey && !e.altKey
}

/** 表格可点击行统一键盘属性：Enter / Space 激活，且不截断行内按钮/链接的原生点击与按键。 */
export function clickableRowProps(
  onActivate: () => void,
  extra?: HTMLAttributes<HTMLElement>,
): HTMLAttributes<HTMLElement> {
  return {
    tabIndex: 0,
    ...extra,
    style: { cursor: 'pointer', ...extra?.style },
    onClick: (e) => {
      extra?.onClick?.(e)
      if (e.defaultPrevented) return
      const target = e.target
      if (target instanceof Element && target !== e.currentTarget && target.closest(INTERACTIVE)) return
      onActivate()
    },
    onKeyDown: (e: KeyboardEvent<HTMLElement>) => {
      extra?.onKeyDown?.(e)
      if (e.defaultPrevented || e.target !== e.currentTarget) return
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault()
        onActivate()
      }
    },
  }
}

/** 尊重系统减少动态效果偏好（prefers-reduced-motion）。 */
export function scrollBehavior(): ScrollBehavior {
  return typeof window !== 'undefined' && window.matchMedia?.('(prefers-reduced-motion: reduce)').matches
    ? 'auto'
    : 'smooth'
}
