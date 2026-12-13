import { Tooltip } from 'antd'
import { usePalette } from '../theme/context'

const ISSUE_URL = 'https://github.com/wanlinruo/quant-trade/issues/'

/** 数据缺失只显示“缺失”并说明原因，绝不补值（设计文档 §6.2、§9，数据铁律）。样式与原型一致：黄字虚线。 */
export function Missing({ why }: { why: string }) {
  const p = usePalette()
  return (
    <Tooltip title={why}>
      <span data-missing="inline" tabIndex={0} style={{ color: p.warn, fontSize: 12, borderBottom: `1px dashed ${p.warn}`, cursor: 'help' }}>缺失</span>
    </Tooltip>
  )
}

/** 区域级缺失：保留原型的图表 / 区块位置与高度，写明原因与承接 Issue，不画假数据（维护者 2026-11-22 同意）。 */
export function MissingBlock({ why, issue, height = 180 }: { why: string; issue?: number; height?: number }) {
  const p = usePalette()
  return (
    <div data-missing="block" style={{ height, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 6,
      border: `1px dashed ${p.border}`, borderRadius: 4, color: p.muted, fontSize: 12, textAlign: 'center', padding: '0 16px' }}>
      <span style={{ color: p.warn, fontSize: 13 }}>缺失</span>
      <span>{why}</span>
      {issue != null && <a href={`${ISSUE_URL}${issue}`} target="_blank" rel="noreferrer">#{issue} 承接</a>}
    </div>
  )
}
