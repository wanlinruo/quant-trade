import { useEffect, useRef, useState } from 'react'
import { Checkbox, Input, InputNumber, Modal, Select, Switch } from 'antd'
import { createBacktest, type ParameterSpec } from '../../api/research'
import { useConfirmAction } from '../../page/ConfirmAction'
import { goTo } from '../../shell/router'
import { usePalette } from '../../theme/context'

const DAY = /^\d{4}-\d{2}-\d{2}$/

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

/** 新建回测：参数按策略声明的 ParameterSpec 生成；提交前确认，成功后跳到回测页。 */
export function NewBacktestDialog({ open, onClose, strategyId, strategyName, specs }: { open: boolean; onClose(): void; strategyId: string; strategyName: string; specs: ParameterSpec[] }) {
  const p = usePalette()
  const { confirm, holder } = useConfirmAction()
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [cash, setCash] = useState<number | null>(100000)
  const [entry, setEntry] = useState<'open' | 'continuous'>('continuous')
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
    if (open) { setError(null); setInvalidField(null) }
  }, [open])

  const submit = async () => {
    if (submittingRef.current || busy) return
    if (!DAY.test(start) || !DAY.test(end) || start > end) {
      setInvalidField('date')
      setError('请填写有效的起止日期（YYYY-MM-DD，开始不晚于结束）')
      return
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
      if (!(await confirm('提交回测', `将为「${strategyName}」排队一次回测：${start} ~ ${end}，初始资金 ${cash}。`))) return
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
          <div style={row}><label htmlFor="bt-start">开始日期</label><Input id="bt-start" placeholder="YYYY-MM-DD" spellCheck={false} aria-invalid={invalidField === 'date'} aria-describedby={error && invalidField === 'date' ? 'bt-form-err' : undefined} value={start} onChange={(e) => { setStart(e.target.value); if (invalidField === 'date') { setInvalidField(null); setError(null) } }} /></div>
          <div style={row}><label htmlFor="bt-end">结束日期</label><Input id="bt-end" placeholder="YYYY-MM-DD" spellCheck={false} aria-invalid={invalidField === 'date'} aria-describedby={error && invalidField === 'date' ? 'bt-form-err' : undefined} value={end} onChange={(e) => { setEnd(e.target.value); if (invalidField === 'date') { setInvalidField(null); setError(null) } }} /></div>
          <div style={row}><label htmlFor="bt-cash">初始资金</label><InputNumber id="bt-cash" aria-invalid={invalidField === 'cash'} aria-describedby={error && invalidField === 'cash' ? 'bt-form-err' : undefined} style={{ width: '100%' }} min={1} value={cash} onChange={(v) => { setCash(v); if (invalidField === 'cash') { setInvalidField(null); setError(null) } }} /></div>
          <div style={row}><label htmlFor="bt-entry">竞价入场</label>
            <Select id="bt-entry" aria-label="竞价入场口径" value={entry} onChange={setEntry} options={[{ value: 'continuous', label: '连续竞价判定（09:31 分钟线）' }, { value: 'open', label: '开盘价成交（原口径）' }]} />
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
