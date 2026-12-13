import { useEffect, useState } from 'react'
import { Button, Tooltip } from 'antd'
import { CaretRightOutlined, PauseOutlined, ReloadOutlined } from '@ant-design/icons'
import { hms } from '../shell/time'
import { usePalette } from '../theme/context'
import { Num } from '../ui/Num'

/** 数据时间与刷新控制（原型页头 §5.4）：绿点 + 数据截至 + n 秒前 + 暂停 / 刷新。
 *  刷新失败时明确标出“显示的是上一次结果”，不把旧数据当新数据。 */
export function Freshness({ at, timeLabel = '数据截至', paused, onTogglePause, onRefresh, error }: { at: Date | null; timeLabel?: string; paused: boolean; onTogglePause(): void; onRefresh(): void; error?: string | null }) {
  const p = usePalette()
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!at) return
    let t: ReturnType<typeof setInterval> | undefined
    const stop = () => { if (t !== undefined) { clearInterval(t); t = undefined } }
    const start = () => {
      stop()
      if (typeof document !== 'undefined' && document.hidden) return
      setNow(Date.now())
      t = setInterval(() => setNow(Date.now()), 1000)
    }
    start()
    const onVis = () => { if (document.hidden) stop(); else start() }
    document.addEventListener('visibilitychange', onVis)
    return () => { document.removeEventListener('visibilitychange', onVis); stop() }
  }, [at])
  const ago = at ? Math.max(0, Math.round((now - at.getTime()) / 1000)) : null
  return (
    <span data-region="freshness" style={{ display: 'inline-flex', alignItems: 'center', gap: 6, color: p.muted, fontSize: 12, flexWrap: 'wrap' }}>
      <span aria-live="polite" style={{ color: p.warn }}>{error ? '▲ 刷新失败，显示的是上一次结果' : null}</span>
      <span aria-hidden style={{ width: 6, height: 6, borderRadius: 3, background: paused ? p.idle : p.ok, boxShadow: paused ? undefined : `0 0 0 3px ${p.ok}22` }} />
      {at ? <span>{timeLabel} <Num size={12} color={p.text}>{hms(at)}</Num> {ago != null && ago <= 1 ? '刚刚' : `${ago} 秒前`}</span> : <span>尚未取得数据</span>}
      <Tooltip title={paused ? '恢复自动刷新' : '暂停自动刷新'}>
        <Button size="small" type="text" aria-label={paused ? '继续刷新' : '暂停'} icon={paused ? <CaretRightOutlined /> : <PauseOutlined />} onClick={onTogglePause} />
      </Tooltip>
      <Tooltip title="立即刷新（R）">
        <Button size="small" type="text" aria-label="刷新" icon={<ReloadOutlined />} onClick={onRefresh} />
      </Tooltip>
    </span>
  )
}
