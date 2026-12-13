import type { CSSProperties, ReactNode } from 'react'
import { Tooltip } from 'antd'
import { InfoCircleOutlined } from '@ant-design/icons'
import { usePalette } from '../theme/context'

/** 面板（原型 ui.tsx）：标题写成它回答的问题；ⓘ 写口径与数据来源；右上角放操作。标题区不加分隔线。 */
export function Panel({ title, info, extra, children, flush = false, style, region }: {
  title: ReactNode; info?: ReactNode; extra?: ReactNode; children: ReactNode; flush?: boolean; style?: CSSProperties; region?: string
}) {
  const p = usePalette()
  return (
    <section className="qs-panel" data-region={region} style={{ background: p.panel, border: `1px solid ${p.border}`, borderRadius: 4, marginBottom: 10, minWidth: 0, display: 'flex', flexDirection: 'column', ...style }}>
      <header style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6, padding: '8px 12px 0', minHeight: 30 }}>
        <h3 style={{ margin: 0, fontSize: 13, fontWeight: 600, color: p.head }}>{title}</h3>
        {info !== undefined && (
          <Tooltip title={info} placement="topLeft">
            <button type="button" aria-label="口径说明" style={{ background: 'transparent', border: 'none', padding: 0, display: 'inline-flex', alignItems: 'center', color: p.muted, fontSize: 12, cursor: 'help' }}>
              <InfoCircleOutlined aria-hidden />
            </button>
          </Tooltip>
        )}
        <span style={{ flex: 1 }} />
        {extra}
      </header>
      <div style={{ padding: flush ? '4px 0 0' : '6px 12px 10px', flex: 1, minWidth: 0, overflowX: 'auto' }}>{children}</div>
    </section>
  )
}
