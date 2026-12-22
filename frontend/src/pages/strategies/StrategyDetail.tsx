import { entryLabel } from '../backtest/entry'
import { useEffect, useState } from 'react'
import { Button, Input, Space, Table, Tabs, Tag } from 'antd'
import { CodeOutlined } from '@ant-design/icons'
import { createStrategy, fetchStrategy, saveStrategy, type StrategyDetail as Detail } from '../../api/research'
import { clickableRowProps, shouldHandleSpaClick } from '../../page/a11y'
import { useConfirmAction } from '../../page/ConfirmAction'
import { Panel } from '../../page/Panel'
import { goTo, setSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { MONO } from '../../ui/Num'
import { NewBacktestDialog } from './NewBacktestDialog'
import { signedDrawdown, signedPct } from '../../page/format'

const BT_STATUS: Record<string, string> = { research_completed: '研究完成', invalid_report: '报告校验失败', queued: '排队中', running: '运行中', succeeded: '已完成', failed: '失败', cancelled: '已取消', interrupted: '已中断' }

/** 策略详情：源码、参数、版本、回测记录。使用中的版本只读，只能另存为新策略（§6.3、§8.10）。 */
export function StrategyDetail({ id, onChanged }: { id: string; onChanged(): void }) {
  const p = usePalette()
  const { confirm, holder } = useConfirmAction()
  const [d, setD] = useState<Detail | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [source, setSource] = useState('')
  const [name, setName] = useState('')
  const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [newBt, setNewBt] = useState(false)

  useEffect(() => {
    const c = new AbortController()
    setD(null); setMsg(null)
    fetchStrategy(id, c.signal).then((x) => {
      if (!x.enabled) { setError('策略工作台未启用'); return }
      if (!Array.isArray(x.parameters) || typeof x.source !== 'string') { setError('策略接口格式不符'); return }
      setD(x); setSource(x.source); setName(x.name)
    }, (e: Error) => { if (e.name !== 'AbortError') setError(e.message) })
    return () => c.abort()
  }, [id])

  if (error) return <Panel title="策略详情"><div style={{ color: p.bad }}>{error}</div></Panel>
  if (!d) return <Panel title="策略详情"><div style={{ color: p.muted }}>加载中</div></Panel>

  const save = async () => {
    if (!(await confirm('保存策略', `原地保存「${d.name}」的草稿（版本 ${d.version_id.slice(0, 8)} 之后的修改）。`))) return
    try { await saveStrategy(d.id, name, source); setMsg({ ok: true, text: '已保存' }); onChanged() } catch (e) { setMsg({ ok: false, text: (e as Error).message }) }
  }
  const saveAs = async () => {
    const newName = `${name} 副本`
    if (!(await confirm('另存为新策略', `以当前编辑内容新建策略「${newName}」，原策略与其正在使用的版本保持不变。`))) return
    try { const r = await createStrategy(newName, source); onChanged(); setSearch({ id: r.id }) } catch (e) { setMsg({ ok: false, text: (e as Error).message }) }
  }

  return (
    <>
      {/* 原型：一个面板内左侧源码（3/5）、右侧 参数 / 版本 / 回测记录（2/5） */}
      <Panel title={<span><CodeOutlined /> {d.name}</span>} info="版本号 = 源码哈希前 16 位；回测与模拟按版本冻结源码，草稿修改不会改动已冻结的版本。"
        extra={<Space wrap>
          {d.in_use && <Tag color="orange" style={{ whiteSpace: 'normal', maxWidth: '100%', marginInlineEnd: 0 }}>{d.used_by.join('、')}使用中 · {d.version_id.slice(0, 8)} 只读</Tag>}
          {!d.in_use && <Button size="small" type="primary" onClick={save}>保存</Button>}
          <Button size="small" onClick={saveAs}>保存为新版本</Button>
          <Button size="small" onClick={() => setNewBt(true)}>用此版本回测</Button>
        </Space>}>
        {msg && <div role="status" style={{ color: msg.ok ? p.ok : p.bad, marginBottom: 8 }}>{msg.text}</div>}
        <div className="qs-grid-32" style={{ gap: 12 }}>
          <div data-region="source" style={{ minWidth: 0 }}>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', marginBottom: 6, flexWrap: 'wrap' }}>
              <span style={{ color: p.muted, fontSize: 12 }}>名称</span>
              <Input size="small" style={{ maxWidth: 240 }} value={name} readOnly={d.in_use} onChange={(e) => setName(e.target.value)} />
              <span style={{ color: p.muted, fontSize: 12 }}>版本 <span style={{ fontFamily: MONO }}>{d.version_id}</span></span>
            </div>
            <Input.TextArea aria-label="策略源码" value={source} readOnly={d.in_use} onChange={(e) => setSource(e.target.value)}
              autoSize={{ minRows: 14, maxRows: 18 }} spellCheck={false} style={{ fontFamily: MONO, fontSize: 12, lineHeight: '19px', background: p.bg }} />
          </div>
          <Tabs size="small" items={[
            { key: 'params', label: '参数', children: <>
              {d.parameters.length === 0 ? <div style={{ color: p.muted }}>该策略没有声明参数</div> : (
                <Table size="small" pagination={false} rowKey="name" dataSource={d.parameters} scroll={{ x: 'max-content' }}
                  columns={[
                    { title: '参数', key: 'n', render: (_, s) => <div><div style={{ color: p.head }}>{s.label || s.name}</div><div style={{ color: p.muted, fontSize: 11, fontFamily: MONO }}>{s.name} · {s.type}</div></div> },
                    { title: '默认值', dataIndex: 'default', render: (v) => <span style={{ fontFamily: MONO }}>{String(v)}</span> },
                    { title: '范围', key: 'r', render: (_, s) => s.choices.length ? s.choices.join(' / ') : `${s.minimum ?? '—'} ~ ${s.maximum ?? '—'}` },
                  ]} />
              )}
              <div style={{ color: p.muted, fontSize: 12, lineHeight: '18px', marginTop: 8 }}>{d.in_use ? `${d.core_label}正在使用的版本参数只读；要调整请另存为新版本，再按 回测 → 模拟 → ${d.core_label} 推进。` : '修改后需保存才会生效。'}冻结阈值（S6_*）只读，不在此修改。</div>
            </> },
            { key: 'versions', label: '版本', children: d.versions.length === 0 ? <div style={{ color: p.muted }}>没有版本记录</div> : (
              <Table size="small" pagination={false} rowKey="id" dataSource={d.versions} columns={[
                { title: '源码哈希', dataIndex: 'id', render: (v: string) => <span style={{ fontFamily: MONO, fontSize: 12 }}>{v.slice(0, 16)}</span> },
                { title: '创建', dataIndex: 'created_at', render: (v: string | null) => <span style={{ color: p.muted, fontSize: 12 }}>{v ? dateTime(v) : '—'}</span> },
                { title: '使用', key: 'u', render: (_, v) => {
                  const usedBy = (v.used_by && v.used_by.length > 0) ? v.used_by : (v.id === d.version_id && d.in_use ? d.used_by : [])
                  const tags: { text: string; color?: string }[] = []
                  if (v.id === d.version_id) tags.push({ text: '当前草稿' })
                  if (v.id === d.latest_backtest?.version_id) tags.push({ text: '最近回测', color: 'geekblue' })
                  if (usedBy.length > 0) tags.push({ text: usedBy.join('、'), color: 'orange' })
                  return tags.length > 0
                    ? <Space size={4} wrap>{tags.map((t) => <Tag key={t.text} color={t.color} style={{ marginInlineEnd: 0 }}>{t.text}</Tag>)}</Space>
                    : '—'
                } },
              ]} />) },
            { key: 'backtests', label: '回测记录', children: d.backtests.length === 0 ? <div style={{ color: p.muted }}>还没有回测</div> : (
              <Table size="small" pagination={{ pageSize: 8, hideOnSinglePage: true }} rowKey="id" dataSource={d.backtests} scroll={{ x: 'max-content' }}
                onRow={(r) => clickableRowProps(() => goTo('backtest', { id: r.id }))}
                columns={[
                  { title: '回测', dataIndex: 'id', render: (v: string) => <a href={`/app/backtest?id=${encodeURIComponent(v)}`} onClick={(e) => { e.stopPropagation(); if (!shouldHandleSpaClick(e)) return; e.preventDefault(); goTo('backtest', { id: v }) }} style={{ fontFamily: MONO }}>{v.slice(0, 8)}</a> },
                  { title: '版本', dataIndex: 'version_id', render: (v: string | null | undefined) => v ? <span style={{ fontFamily: MONO, fontSize: 12 }}>{v.slice(0, 8)}</span> : <span style={{ color: p.muted }}>未知</span> },
                  { title: '区间', key: 'r', render: (_, r) => <span style={{ fontSize: 12 }}>{r.start} ~ {r.end}</span> },
                  { title: '竞价入场', key: 'entry', render: (_, r) => entryLabel(r.entry_fill_mode, r.execution_model) },
                  { title: '状态', dataIndex: 'status', render: (v: string) => BT_STATUS[v] ?? v },
                  { title: '收益', dataIndex: 'total_return', align: 'right', render: (v) => v == null ? '—' : <span style={{ fontFamily: MONO, color: v >= 0 ? p.up : p.down }}>{signedPct(v)}</span> },
                  { title: '最大回撤', dataIndex: 'max_drawdown', align: 'right', render: (v) => {
                    const text = signedDrawdown(v)
                    return text == null ? '—' : <span style={{ fontFamily: MONO, color: p.down }}>{text}</span>
                  } },
                ]} />) },
          ]} />
        </div>
      </Panel>
      <NewBacktestDialog
        open={newBt}
        onClose={() => setNewBt(false)}
        strategyId={d.id}
        strategyName={d.name}
        specs={d.parameters}
        researchEnabled={d.research_0932_enabled}
        coverage={d.backtest_coverage}
        hasUnsavedChanges={!d.in_use && (source !== d.source || name !== d.name)}
      />
      {holder}
    </>
  )
}
