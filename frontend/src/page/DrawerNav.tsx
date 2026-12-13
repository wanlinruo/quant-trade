import { Button, Space, Tooltip } from 'antd'
import { CheckOutlined, CopyOutlined, DownOutlined, UpOutlined } from '@ant-design/icons'
import { useEffect, useRef, useState } from 'react'

export function DrawerNav<T>({ rows, current, identify, onPick, copyText }: {
  rows: T[]; current: T; identify(row: T): string; onPick(row: T): void; copyText?: string
}) {
  const index = rows.findIndex((x) => identify(x) === identify(current))
  const pick = (delta: number) => { const row = rows[index + delta]; if (row) onPick(row) }
  const [copyState, setCopyState] = useState<'idle' | 'ok' | 'err'>('idle')
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  useEffect(() => {
    setCopyState('idle')
    clearTimeout(timer.current)
    return () => clearTimeout(timer.current)
  }, [copyText])

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.isComposing || e.keyCode === 229 || e.metaKey || e.ctrlKey || e.altKey) return
      const target = e.target
      if (target instanceof Element && target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"])')) return
      if (e.key === 'ArrowUp' || e.key.toLowerCase() === 'k') { e.preventDefault(); pick(-1) }
      if (e.key === 'ArrowDown' || e.key.toLowerCase() === 'j') { e.preventDefault(); pick(1) }
    }
    addEventListener('keydown', onKey)
    return () => removeEventListener('keydown', onKey)
  }, [index, rows, current, identify, onPick])

  const copy = async () => {
    if (!copyText) return
    clearTimeout(timer.current)
    try {
      if (!navigator.clipboard?.writeText) throw new Error('clipboard unavailable')
      await navigator.clipboard.writeText(copyText)
      setCopyState('ok')
    } catch {
      setCopyState('err')
    }
    timer.current = setTimeout(() => setCopyState('idle'), 2000)
  }

  const tip = copyState === 'ok' ? '已复制编号' : copyState === 'err' ? '复制失败（请检查剪贴板权限）' : '复制编号'
  return <Space size={4}>
    <Tooltip title="上一条（↑ / K）"><Button size="small" aria-label="上一条" icon={<UpOutlined />} disabled={index <= 0} onClick={() => pick(-1)} /></Tooltip>
    <Tooltip title="下一条（↓ / J）"><Button size="small" aria-label="下一条" icon={<DownOutlined />} disabled={index < 0 || index >= rows.length - 1} onClick={() => pick(1)} /></Tooltip>
    {copyText && <Tooltip title={tip}><Button size="small" aria-label={tip} icon={copyState === 'ok' ? <CheckOutlined /> : <CopyOutlined />} onClick={() => void copy()} /></Tooltip>}
    <span role="status" aria-live="polite" style={{ position: 'absolute', width: 1, height: 1, overflow: 'hidden', clipPath: 'inset(50%)' }}>
      {copyState === 'ok' ? '已复制编号' : copyState === 'err' ? '复制编号失败' : ''}
    </span>
  </Space>
}
