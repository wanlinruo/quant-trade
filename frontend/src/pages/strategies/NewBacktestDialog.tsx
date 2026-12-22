import { useEffect, useRef, useState } from 'react'
import { Checkbox, Input, InputNumber, Modal, Select, Switch } from 'antd'
import { createBacktest, type BacktestCoverage, type ParameterSpec } from '../../api/research'
import { entryLabel, researchWarning, selectionLabel } from '../backtest/entry'
import { useConfirmAction } from '../../page/ConfirmAction'
import { goTo } from '../../shell/router'
import { usePalette } from '../../theme/context'

const DAY = /^(\d{4})-(\d{2})-(\d{2})$/

export function isValidIsoDate(value: string): boolean {
  const m = DAY.exec(value)
  if (!m) return false
  const y = Number(m[1])
  const mo = Number(m[2])
  const d = Number(m[3])
  if (mo < 1 || mo > 12 || d < 1 || d > 31) return false
  const dt = new Date(Date.UTC(y, mo - 1, d))
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === mo - 1 && dt.getUTCDate() === d
}

function parseUtcDate(value: string): Date {
  const [y, m, d] = value.split('-').map(Number)
  return new Date(Date.UTC(y, m - 1, d))
}

/** 检查区间 [fromIso, toIso] 内是否包含周一至周五（O(1) 最多检查 7 天）；纯周末边界放行交由服务端按交易日历复核。 */
function hasWeekdayInSpan(fromIso: string, toIso: string, excludeStart: boolean, excludeEnd: boolean): boolean {
  const cur = parseUtcDate(fromIso)
  const end = parseUtcDate(toIso)
  if (excludeStart) cur.setUTCDate(cur.getUTCDate() + 1)
  if (excludeEnd) end.setUTCDate(end.getUTCDate() - 1)
  if (cur > end) return false
  const spanDays = Math.round((end.getTime() - cur.getTime()) / 86_400_000) + 1
  if (spanDays >= 7) return true
  while (cur <= end) {
    const dow = cur.getUTCDay()
    if (dow !== 0 && dow !== 6) return true
    cur.setUTCDate(cur.getUTCDate() + 1)
  }
  return false
}

function ParamInput({ id, descId, spec, value, onChange }: { id: string; descId?: string; spec: ParameterSpec; value: unknown; onChange(v: unknown): void }) {
  const label = spec.name
  if (spec.choices.length) return <Select id={id} aria-label={label} aria-describedby={descId} style={{ width: '100%' }} value={value as string} onChange={onChange} options={spec.choices.map((c) => ({ value: c as string, label: String(c) }))} />
  if (spec.type === 'bool') return <Switch id={id} aria-label={label} aria-describedby={descId} checked={!!value} onChange={onChange} />
  if (spec.type === 'int' || spec.type === 'float') {
    return <InputNumber id={id} aria-label={label} aria-describedby={descId} style={{ width: '100%' }} value={value as number} precision={spec.type === 'int' ? 0 : undefined}
      min={spec.minimum ?? undefined} max={spec.maximum ?? undefined} onChange={(v) => onChange(v)} />
  }
  return <Input id={id} aria-label={label} aria-describedby={descId} value={String(value ?? '')} onChange={(e) => onChange(e.target.value)} />
}

/** 新建回测：参数按策略声明的 ParameterSpec 生成；提交前校验日期、资金与分钟覆盖并确认，成功后跳到回测页。 */
export function NewBacktestDialog({
  open, onClose, strategyId, strategyName, specs, coverage, researchEnabled = false, hasUnsavedChanges = false,
}: {
  open: boolean
  onClose(): void
  strategyId: string
  strategyName: string
  specs: ParameterSpec[]
  researchEnabled?: boolean
  coverage?: BacktestCoverage | null
  hasUnsavedChanges?: boolean
}) {
  const p = usePalette()
  const { confirm, holder } = useConfirmAction()
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [cash, setCash] = useState<number | null>(100000)
  const [entry, setEntry] = useState<'open' | 'continuous' | 'continuous_0932'>('continuous')
  const [jq, setJq] = useState(false)
  const [params, setParams] = useState<Record<string, unknown>>(() => Object.fromEntries(specs.map((s) => [s.name, s.default])))
  const [error, setError] = useState<string | null>(null)
  const [invalidField, setInvalidField] = useState<'date' | 'cash' | null>(null)
  const [busy, setBusy] = useState(false)
  const submittingRef = useRef(false)

  useEffect(() => {
    setParams(Object.fromEntries(specs.map((s) => [s.name, s.default])))
  }, [specs])

  useEffect(() => {
    if (open) { setEntry('continuous'); setError(null); setInvalidField(null) }
  }, [open, strategyId, researchEnabled])

  const checkpointRequiresMinute = coverage
    ? (coverage.dynamic_param
      ? !coverage.non_checkpoint_values.includes(String(params[coverage.dynamic_param] ?? ''))
      : coverage.checkpoint_requires_minute)
    : false
  const requiresMinute = checkpointRequiresMinute || entry !== 'open'
  const modeLabel = entry === 'continuous' ? '09:31 连续竞价 · 严格' : entryLabel(entry)
  const selection = selectionLabel(params)
  const note = entry === 'continuous_0932' ? researchWarning : ''

  const submit = async () => {
    if (submittingRef.current || busy) return
    if (!isValidIsoDate(start) || !isValidIsoDate(end) || start > end) {
      setInvalidField('date')
      setError('请填写有效的起止日期（YYYY-MM-DD，开始不晚于结束）')
      return
    }
    if (requiresMinute && coverage && !coverage.unavailable_reason) {
      if (!coverage.minute_start || !coverage.minute_end) {
        setInvalidField('date')
        setError('当前配置需要分钟行情，但仓库当前没有可用分钟行情数据')
        return
      }
      const beforeMinuteStart = start < coverage.minute_start && hasWeekdayInSpan(start, coverage.minute_start, false, true)
      const afterMinuteEnd = end > coverage.minute_end && hasWeekdayInSpan(coverage.minute_end, end, true, false)
      if (beforeMinuteStart || afterMinuteEnd) {
        setInvalidField('date')
        setError(`分钟行情仅覆盖 ${coverage.minute_start} ~ ${coverage.minute_end}（当前最大可回测日期为 ${coverage.minute_end}），请调整起止日期后重试`)
        return
      }
    }
    if (!cash || cash <= 0) {
      setInvalidField('cash')
      setError('初始资金必须大于 0')
      return
    }
    submittingRef.current = true
    setInvalidField(null)
    setError(null)
    try {
      const details = [modeLabel, params.auction_at && `决策时间 ${params.auction_at}`, selection,
        jq ? '聚宽兼容费用' : 'qsys 实盘档位费用', note].filter(Boolean).join(' · ')
      if (!(await confirm('提交回测', `将为「${strategyName}」排队一次回测：${start} ~ ${end}，初始资金 ${cash}。${details}`))) return
      setBusy(true)
      const r = await createBacktest({ strategy_id: strategyId, start, end, cash, params, entry_fill: entry, jq_compat: jq })
      onClose()
      goTo('backtest', { id: r.id })
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
      submittingRef.current = false
    }
  }

  const row = { display: 'grid', gridTemplateColumns: '96px minmax(0, 1fr)', gap: 8, alignItems: 'center', marginBottom: 8 }
  return (
    <>
      <Modal open={open} title={`新建回测 · ${strategyName}`} onCancel={onClose} okText="提交回测" onOk={submit} confirmLoading={busy} destroyOnHidden>
        <form onSubmit={(e) => { e.preventDefault(); void submit() }} noValidate>
          {hasUnsavedChanges && (
            <div data-testid="bt-unsaved-note" style={{ fontSize: 12, color: p.warn, marginBottom: 8 }}>
              编辑器有未保存修改；本次回测与覆盖校验均基于当前已保存草稿，如需应用修改请先保存。
            </div>
          )}
          <div style={row}><label htmlFor="bt-start">开始日期</label><Input id="bt-start" placeholder="YYYY-MM-DD" spellCheck={false} aria-invalid={invalidField === 'date'} aria-describedby={error && invalidField === 'date' ? 'bt-form-err' : undefined} value={start} onChange={(e) => { setStart(e.target.value); if (invalidField === 'date') { setInvalidField(null); setError(null) } }} /></div>
          <div style={row}><label htmlFor="bt-end">结束日期</label><Input id="bt-end" placeholder="YYYY-MM-DD" spellCheck={false} aria-invalid={invalidField === 'date'} aria-describedby={error && invalidField === 'date' ? 'bt-form-err' : undefined} value={end} onChange={(e) => { setEnd(e.target.value); if (invalidField === 'date') { setInvalidField(null); setError(null) } }} /></div>
          {coverage && requiresMinute && (
            <div data-testid="bt-minute-coverage" style={{ marginLeft: 104, marginBottom: 8, fontSize: 12, color: coverage.unavailable_reason ? p.warn : (!coverage.minute_end ? p.bad : p.muted) }}>
              {coverage.unavailable_reason
                ? `${coverage.unavailable_reason}，提交时将由服务端复核。`
                : coverage.minute_start && coverage.minute_end
                  ? `分钟行情覆盖：${coverage.minute_start} ~ ${coverage.minute_end}（当前最大可回测日期为 ${coverage.minute_end}；当日行情需待收盘归档后可用）`
                  : '仓库暂无可用分钟行情，当前配置暂不可提交回测。'}
            </div>
          )}
          <div style={row}><label htmlFor="bt-cash">初始资金</label><InputNumber id="bt-cash" aria-invalid={invalidField === 'cash'} aria-describedby={error && invalidField === 'cash' ? 'bt-form-err' : undefined} style={{ width: '100%' }} min={1} value={cash} onChange={(v) => { setCash(v); if (invalidField === 'cash') { setInvalidField(null); setError(null) } }} /></div>
          <div style={row}><label htmlFor="bt-entry">竞价入场</label>
            <Select id="bt-entry" aria-label="竞价入场口径" value={entry} onChange={setEntry} options={[
              { value: 'continuous', label: '09:31 连续竞价 · 严格' },
              ...(researchEnabled ? [{ value: 'continuous_0932', label: entryLabel('continuous_0932') }] : []),
              { value: 'open', label: entryLabel('open') },
            ]} />
          </div>
          <div style={{ margin: '0 0 8px 104px', color: note ? p.warn : p.muted, fontSize: 12 }}>
            {note || (entry === 'continuous' && '缺少必要的独立行情证据会中止回测。')} {selection}
          </div>
          <div style={row}><label htmlFor="bt-jq">费用模型</label><Checkbox id="bt-jq" checked={jq} onChange={(e) => setJq(e.target.checked)}>聚宽兼容（不代表实盘档位）</Checkbox></div>
          {specs.length > 0 && <div style={{ margin: '12px 0 6px', color: p.muted, fontSize: 12 }}>策略参数</div>}
          {specs.map((s) => {
            const fieldId = `bt-param-${s.name}`
            const descId = s.description ? `${fieldId}-desc` : undefined
            return (
              <div key={s.name} style={{ marginBottom: 8 }}>
                <div style={{ ...row, marginBottom: s.description ? 2 : 0 }}>
                  <label htmlFor={fieldId}>{s.label || s.name}</label>
                  <ParamInput id={fieldId} descId={descId} spec={s} value={params[s.name]} onChange={(v) => setParams((x) => ({ ...x, [s.name]: v }))} />
                </div>
                {s.description && <div id={descId} style={{ marginLeft: 104, fontSize: 11, color: p.muted }}>{s.description}</div>}
              </div>
            )
          })}
          {error && <div id="bt-form-err" role="alert" style={{ color: p.bad }}>{error}</div>}
        </form>
      </Modal>
      {holder}
    </>
  )
}
