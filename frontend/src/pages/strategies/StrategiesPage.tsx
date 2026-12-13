import { useCallback, useRef, useState } from 'react'
import { Button, Input, Modal, Result, Select, Table, Tag } from 'antd'
import { createStrategy, fetchStrategies, importTemplate, type StrategyList } from '../../api/research'
import { clickableRowProps, shouldHandleSpaClick } from '../../page/a11y'
import { useConfirmAction } from '../../page/ConfirmAction'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { usePolling } from '../../page/usePolling'
import { goTo, setSearch, useSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import { Missing } from '../../ui/Missing'
import { MONO, Num } from '../../ui/Num'
import { Spark } from '../../ui/Spark'
import { StageSteps } from './StageSteps'
import { StrategyDetail } from './StrategyDetail'
import { signedDrawdown, signedPct } from '../../page/format'

const BLANK = 'from qsys.strategy.base import Strategy\n\nPARAMETERS = {}\n\n\nclass MyStrategy(Strategy):\n    pass\n'

export function StrategiesPage() {
  const p = usePalette()
  const q = useSearch()
  const id = q.get('id')
  const fetcher = useCallback((s: AbortSignal) => fetchStrategies(s), [])
  const poll = usePolling(fetcher, { intervalMs: 60_000, enabled: false })
  const { confirm, holder } = useConfirmAction()
  const [creating, setCreating] = useState(false)
  const [createBusy, setCreateBusy] = useState(false)
  const creatingRef = useRef(false)
  const [newName, setNewName] = useState('')
  const [createErr, setCreateErr] = useState<string | null>(null)
  const [tpl, setTpl] = useState<string | undefined>()
  const [err, setErr] = useState<string | null>(null)
  const d = poll.data as StrategyList | null

  if (!d) return poll.error ? <Hero s="bad" title="策略接口无法访问" subtitle={poll.error} /> : <Hero s="running" title="加载中" />
  if (!d.enabled) return <Result status="info" title="策略工作台未启用" subTitle="当前部署没有接入策略工作台。" />

  const count = (k: string) => d.strategies.filter((s) => s.stage === k).length
  const live = d.strategies.filter((s) => s.stage === 'live')
  // 原型：默认展开在实盘的策略（没有则第一个），URL 里指定 id 时以 URL 为准
  const shown = id && d.strategies.some((x) => x.id === id) ? id : (live[0] ?? d.strategies[0])?.id ?? null
  const create = async () => {
    if (creatingRef.current) return
    if (!newName.trim()) { setCreateErr('名称不能为空'); return }
    creatingRef.current = true
    setCreateErr(null)
    try {
      if (!(await confirm('新建策略', `新建空白策略「${newName.trim()}」。`))) return
      setCreateBusy(true)
      const r = await createStrategy(newName.trim(), BLANK)
      setCreating(false); setNewName(''); setCreateErr(null); poll.refresh(); setSearch({ id: r.id })
    } catch (e) {
      setCreateErr((e as Error).message)
    } finally {
      setCreateBusy(false)
      creatingRef.current = false
    }
  }
  const doImport = async () => {
    if (!tpl) return
    if (!(await confirm('从模板导入', `从仓库模板 ${tpl} 新建一个策略。`))) return
    try { const r = await importTemplate(tpl); setTpl(undefined); poll.refresh(); setSearch({ id: r.id }) } catch (e) { setErr((e as Error).message) }
  }

  return (
    <>
      <Hero s={d.strategies.length ? 'ok' : 'idle'}
        title={`${d.strategies.length} 个策略 · ${count('live')} 个在${d.core_label}`}
        subtitle={live.length ? `${d.core_label}：${live.map((s) => `${s.name}（${s.live_version_id ? s.live_version_id.slice(0, 8) : '版本未知'}）`).join('、')}` : '推进位置：部署承袭 → 未结束的模拟账户 → 成功回测 → 草稿，命中即停。'}
        kpis={[
          { k: `在${d.core_label}`, v: count('live'), color: count('live') ? p.accent : undefined, sub: `模拟中 ${count('paper')}` },
          { k: '仅回测', v: count('backtest') },
          { k: '草稿', v: count('draft'), color: p.muted },
        ]} />
      <Panel title="策略走到哪一步了？" flush info="最近回测指标与回测页同一行数据（§9.5）。实盘或模拟正在使用的版本只读。"
        extra={<div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, maxWidth: '100%', minWidth: 0 }}>
          <Button size="small" onClick={() => { setCreating(true); setCreateErr(null); setErr(null) }}>新建策略</Button>
          <Select size="small" style={{ flex: '1 1 120px', width: 180, maxWidth: '100%', minWidth: 0 }} placeholder="从模板导入" value={tpl} onChange={setTpl} options={d.templates.map((t) => ({ value: t, label: t }))} />
          <Button size="small" disabled={!tpl} onClick={doImport}>导入</Button>
        </div>}>
        {err && <div role="alert" style={{ color: p.bad, marginBottom: 8 }}>{err}</div>}
        <Table size="small" rowKey="id" dataSource={d.strategies} pagination={{ pageSize: 20, hideOnSinglePage: true }} scroll={{ x: 'max-content' }}
          rowClassName={(r) => (r.id === shown ? 'ant-table-row-selected' : '')}
          onRow={(r) => clickableRowProps(() => setSearch({ id: r.id }))}
          columns={[
            { title: '策略', dataIndex: 'name', render: (v: string, r) => <div><span style={{ fontFamily: MONO, color: p.head }}>{v}</span>
              <div style={{ color: p.muted, fontSize: 12 }}>{r.in_use ? `${r.used_by.join('、')}使用中` : r.stage_detail}</div></div> },
            { title: '版本（草稿 / 回测 / 模拟 / 实盘）', dataIndex: 'version_id', render: (v: string, r) => {
              const btVer = r.latest_backtest?.version_id ?? null
              const staleBt = btVer !== null && btVer !== v
              const paperList = r.paper_versions ?? []
              return (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                  <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4, alignItems: 'center' }}>
                    <Tag style={{ fontFamily: MONO, marginInlineEnd: 0 }}>草稿 {v.slice(0, 8)}</Tag>
                    {btVer && <Tag color={staleBt ? 'gold' : undefined} style={{ fontFamily: MONO, marginInlineEnd: 0 }}>回测 {btVer.slice(0, 8)}</Tag>}
                    {r.live_version_id && <Tag color="red" style={{ fontFamily: MONO, marginInlineEnd: 0 }}>{d.core_label} {r.live_version_id.slice(0, 8)}</Tag>}
                  </div>
                  {paperList.length > 0 && (
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                      {paperList.map((pv) => (
                        <Tag key={`${pv.label}:${pv.version_id}`} color="blue" style={{ fontFamily: MONO, marginInlineEnd: 0 }}>
                          模拟 {pv.label} {pv.version_id.slice(0, 8)}
                        </Tag>
                      ))}
                    </div>
                  )}
                  {staleBt && <span style={{ fontSize: 11, color: p.warn }}>旧版回测（草稿未重测）</span>}
                </div>
              )
            } },
            { title: '推进', key: 's', render: (_, r) => <span title={r.stage_detail}><StageSteps stage={r.stage} coreLabel={d.core_label} /></span> },
            { title: '累计收益（最近回测）', key: 'ret', align: 'right', render: (_, r) => {
              const bt = r.latest_backtest
              if (!bt) return <span style={{ color: p.muted }}>—</span>
              const range = bt.start && bt.end ? `${bt.start} ~ ${bt.end}` : '区间未知'
              return (
                <div style={{ textAlign: 'right' }}>
                  {bt.total_return == null
                    ? <span style={{ color: p.muted }}>—</span>
                    : <span style={{ fontFamily: MONO, color: bt.total_return >= 0 ? p.up : p.down }}>{signedPct(bt.total_return)}</span>}
                  <div style={{ fontSize: 11, color: p.muted, fontFamily: MONO }}>
                    {range} · <a href={`/app/backtest?id=${encodeURIComponent(bt.id)}`} onClick={(e) => { e.stopPropagation(); if (!shouldHandleSpaClick(e)) return; e.preventDefault(); goTo('backtest', { id: bt.id }) }}>{bt.id.slice(0, 8)}</a>
                  </div>
                </div>
              )
            } },
            { title: '夏普', key: 'sharpe', align: 'right', render: (_, r) => !r.latest_backtest ? <span style={{ color: p.muted }}>—</span>
              : r.latest_backtest.sharpe == null ? <Missing why="该回测报告的 metrics.csv 没有 sharpe" /> : <Num>{r.latest_backtest.sharpe.toFixed(2)}</Num> },
            { title: '最大回撤', key: 'dd', align: 'right', render: (_, r) => {
              const text = signedDrawdown(r.latest_backtest?.max_drawdown)
              return text == null ? <span style={{ color: p.muted }}>—</span>
                : <span style={{ fontFamily: MONO, color: p.down }}>{text}</span>
            } },
            { title: '回测净值', key: 'nav', width: 140, render: (_, r) => {
              if (!r.latest_backtest) return <span style={{ color: p.muted }}>—</span>
              const nav = r.latest_backtest_nav
              const ends = nav.filter((x): x is number => x != null)
              if (ends.length < 2) return <Missing why="该回测报告没有可画的逐日净值（daily_nav.csv）" />
              return <Spark data={nav} color={ends[ends.length - 1] >= ends[0] ? p.up : p.down} label="最近一次回测逐日总资产" />
            } },
            { title: '更新', dataIndex: 'updated_at', render: (v: string | null) => <span style={{ fontFamily: MONO, color: p.muted, fontSize: 12 }}>{dateTime(v).slice(5, 16)}</span> },
          ]} />
      </Panel>
      {shown && <StrategyDetail key={shown} id={shown} onChanged={poll.refresh} />}
      <Modal open={creating} title="新建策略" okText="创建" confirmLoading={createBusy} onOk={create} onCancel={() => { setCreating(false); setNewName(''); setCreateErr(null) }} destroyOnHidden>
        <form onSubmit={(e) => { e.preventDefault(); void create() }} noValidate style={{ display: 'grid', gap: 8 }}>
          <label htmlFor="new-strategy-name" style={{ color: p.head, fontSize: 12 }}>策略名称</label>
          <Input
            id="new-strategy-name"
            placeholder="策略名称"
            value={newName}
            aria-invalid={!!createErr}
            aria-describedby={createErr ? 'new-strategy-err' : undefined}
            onChange={(e) => { setNewName(e.target.value); if (createErr) setCreateErr(null) }}
          />
          {createErr && <div id="new-strategy-err" role="alert" style={{ color: p.bad, fontSize: 12 }}>{createErr}</div>}
        </form>
      </Modal>
      {holder}
    </>
  )
}
