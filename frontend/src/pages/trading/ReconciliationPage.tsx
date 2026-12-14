import { Drawer, Result, Table, Tag } from 'antd'
import { useEffect, useMemo, useState } from 'react'
import { fetchReconciliation } from '../../api/trading'
import type { ReconCell } from '../../api/contracts.gen'
import { clickableRowProps, scrollBehavior } from '../../page/a11y'
import { EChart, type EChartsOption } from '../../page/EChart'
import { Hero } from '../../page/Hero'
import { Panel } from '../../page/Panel'
import { escapeHtml, pct } from '../../page/format'
import { useFetch } from '../../page/useFetch'
import { setSearch } from '../../shell/router'
import { dateTime } from '../../shell/time'
import { usePalette } from '../../theme/context'
import type { Palette } from '../../theme/palette'
import { Missing } from '../../ui/Missing'
import { Num } from '../../ui/Num'
import { StatusTag } from '../../ui/StatusTag'
import { dayNote, useTradingDay, yuan } from './common'

const REVIEW = { pass: ['ok', '通过'], fail: ['bad', '失败'], unknown: ['idle', '未知'], confirm: ['warn', '待确认'], info: ['idle', '信息'] } as const
const LAYERS = ['cash', 'positions', 'orders'] as const
const LAYER_NAME = { cash: '资金', positions: '持仓', orders: '委托 / 成交' } as const
const CELL = {
  consistent: ['ok', '已核对一致'],
  inconsistent: ['bad', '不一致'],
  unknown: ['idle', '未核对'],
  not_applicable: ['closed', '不适用'],
  not_started: ['closed', '未启动'],
} as const
type CellState = ReconCell['state']
const CELL_ORDER: CellState[] = ['consistent', 'inconsistent', 'unknown', 'not_applicable', 'not_started']
const CELL_LABEL: Record<CellState, string> = {
  consistent: '● 已核对一致',
  inconsistent: '✕ 不一致',
  unknown: '○ 未核对',
  not_applicable: '⊘ 不适用',
  not_started: '— 未启动',
}
const cellMeta = (s: string) => CELL[s as CellState] ?? CELL.unknown
const cellColor = (p: Palette, s: CellState) =>
  s === 'consistent' ? p.ok : s === 'inconsistent' ? p.bad : s === 'unknown' ? p.idle : s === 'not_applicable' ? p.border : p.panel2

const KILL_SOURCE = { redis: 'Redis 停机键', linux_local: 'Linux 本地闸', windows_gateway: 'Windows 网关闸' } as const

export function ReconciliationPage() {
  const p = usePalette(); const day = useTradingDay(); const { data, error } = useFetch((s) => fetchReconciliation(day, s), [day])
  const [drawerDay, setDrawerDay] = useState<string | null>(null)
  useEffect(() => {
    if (drawerDay && drawerDay !== day) setDrawerDay(null)
  }, [day, drawerDay])
  const days = useMemo(() => data?.enabled ? [...new Set(data.heatmap.map((x) => x.day))].sort() : [], [data])

  /** 30 日 × 3 层热力格：每列一个有记录的交易日、每行一个对账层；点格子切换到当天。 */
  const matrix = useMemo<EChartsOption | null>(() => {
    if (!data?.enabled || !days.length) return null
    const cellMap = new Map(data.heatmap.map((h) => [`${h.day}|${h.layer}`, h]))
    const cells = LAYERS.flatMap((layer, y) => days.map((dt, x) => {
      const c = cellMap.get(`${dt}|${layer}`)
      const state: CellState = (c?.state && c.state in CELL ? c.state : 'unknown') as CellState
      const n = c && state === 'inconsistent' && c.mismatch_count != null && c.mismatch_count > 0 ? c.mismatch_count : null
      return {
        value: [x, y, CELL_ORDER.indexOf(state)], day: dt, layer, state,
        reason: c?.reason ?? null, detail: c?.detail ?? null, at: c?.at ?? null,
        itemStyle: { color: cellColor(p, state), borderColor: p.panel, borderWidth: 2, borderRadius: 2 },
        label: { show: state === 'inconsistent', formatter: n == null ? '✕' : String(n), color: '#fff', fontSize: 11, fontWeight: 600 },
      }
    }))
    return {
      animation: false,
      grid: { left: 90, right: 10, top: 4, bottom: 24 },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => {
        const c = (raw as { data: typeof cells[number] }).data
        const reasonLine = c.reason ? `<br/><span style="opacity:.85">${escapeHtml(c.reason)}</span>` : ''
        const detailLine = c.detail && c.detail !== c.reason ? `<br/><span style="opacity:.65">${escapeHtml(c.detail)}</span>` : ''
        return `<b>${escapeHtml(LAYER_NAME[c.layer])}</b>　${escapeHtml(c.day)}<br/>${escapeHtml(CELL_LABEL[c.state])}${reasonLine}${detailLine}${c.at ? `<br/><span style="opacity:.6">${escapeHtml(dateTime(c.at))}</span>` : ''}<br/><span style="opacity:.6">点击查看当天原始对账记录</span>`
      } },
      xAxis: { type: 'category', data: days.map((x) => x.slice(5)), axisLabel: { color: p.muted, interval: 2 }, axisTick: { show: false }, axisLine: { lineStyle: { color: p.border } } },
      yAxis: { type: 'category', inverse: true, data: LAYERS.map((l) => LAYER_NAME[l]), axisLabel: { color: p.text, fontSize: 12 }, axisTick: { show: false }, axisLine: { show: false } },
      series: [{ type: 'heatmap', data: cells, emphasis: { itemStyle: { borderColor: p.head, borderWidth: 1 } } }],
    }
  }, [data, days, p])

  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="对账查询未启用" />
  const d = data
  const dayScope = d.day_scope ?? 'today'
  const isHistorical = dayScope === 'historical'
  const isFuture = dayScope === 'future'
  const isNonToday = isHistorical || isFuture

  // 所选日三层统一消费后端 selected_layers（兼容旧 fixture 时回退到 heatmap 同日格）
  const selectedCells: ReconCell[] = LAYERS.map((layer) => {
    const fromSelected = d.selected_layers?.find((x) => x.layer === layer)
    if (fromSelected) return fromSelected
    const fromHeatmap = d.day.selected ? d.heatmap.find((x) => x.day === d.day.selected && x.layer === layer) : undefined
    if (fromHeatmap) return fromHeatmap
    const fallbackReason = d.missing.reconciliation
      ?? (layer === 'orders' ? (d.missing.orders_reconciliation ?? '尚未接入券商委托/成交逐笔对账；无本地委托不自动免核') : '当日没有对账记录')
    return { day: d.day.selected ?? '', layer, state: 'unknown', at: null, detail: null, reason: fallbackReason, mismatch_count: null }
  })

  const okLayers = selectedCells.filter((x) => x.state === 'consistent')
  const badLayers = selectedCells.filter((x) => x.state === 'inconsistent')
  const openLayers = selectedCells.filter((x) => x.state === 'unknown' || x.state === 'not_started')
  const naLayers = selectedCells.filter((x) => x.state === 'not_applicable')
  // 区分明确分层不一致、实盘台账联合失败（如 EOD 未终结委托）与脏字段（consistent === null 或非法 mode 不误报不一致）
  const jointFailed = d.records.filter((x) => {
    const layer = (x.layer ?? '').trim().toLowerCase()
    const mode = (x.mode ?? '').trim().toLowerCase()
    return x.consistent === false && (layer === 'intraday' || layer === 'eod') && mode === 'live'
  }).length
  const hasInvalidRecords = d.records.some((x) => {
    const layer = (x.layer ?? '').trim().toLowerCase()
    const mode = (x.mode ?? '').trim().toLowerCase()
    const invalidMode = (layer === 'intraday' || layer === 'eod') && mode !== 'live' && mode !== 'shadow'
    return x.consistent === null || x.mismatches === null || invalidMode
  })
  const anyInconsistent = badLayers.length > 0 || jointFailed > 0
  const unattributedJointOnly = badLayers.length === 0 && jointFailed > 0
  const allVerifiedConsistent = okLayers.length === LAYERS.length && !anyInconsistent && !hasInvalidRecords

  // Hero 仅反映所选交易日对账结论，不混用当前停机闸核对状态；缺任一必需层不亮绿灯
  const heroState = anyInconsistent ? 'bad' : (d.missing.reconciliation || hasInvalidRecords) ? 'warn' : allVerifiedConsistent ? 'ok' : 'idle'
  const dayTitle = !d.day.selected ? '没有对账记录'
    : isFuture && d.records.length === 0 ? `${d.day.selected.slice(5)} 未来日期，尚未发生对账`
    : unattributedJointOnly ? `${d.day.selected.slice(5)} 存在 ${jointFailed} 次联合对账未通过（未拆分至单层）`
    : anyInconsistent ? `${d.day.selected.slice(5)} 存在 ${jointFailed || badLayers.length} 次对账不一致`
    : allVerifiedConsistent ? `${d.day.selected.slice(5)} 全部必需层已核对一致`
    : `${d.day.selected.slice(5)} ${[
        okLayers.length ? `仅${okLayers.map((x) => LAYER_NAME[x.layer]).join('、')}已核对一致` : '尚无已核对一致层',
        openLayers.length ? `${openLayers.map((x) => LAYER_NAME[x.layer]).join('、')}未核对` : null,
        naLayers.length ? `${naLayers.map((x) => LAYER_NAME[x.layer]).join('、')}不适用` : null,
      ].filter(Boolean).join('；')}`

  const inconsistent = d.heatmap.filter((x) => x.state === 'inconsistent').sort((a, b) => b.day.localeCompare(a.day) || a.layer.localeCompare(b.layer))
  const badDays = new Set(inconsistent.map((x) => x.day)).size
  const unverifiedDays = new Set(d.heatmap.filter((x) => x.state === 'unknown' || x.state === 'not_started').map((x) => x.day)).size
  const reviewState = !d.review ? 'idle' : d.review.stale || d.review.overall === 'blocked' ? 'bad' : d.review.overall === 'needs_confirmation' ? 'warn' : 'ok'
  // 原型：停机闸生效（或核对正在进行）时才展开解除前核对清单
  const showReview = d.kill.state !== 'clear'
  // 原型：点格子 / 不一致行打开当天的对账明细抽屉（切换到当天并取当天原始记录）
  const pick = (dt: string) => { setSearch({ day: dt }); setDrawerDay(dt) }

  return <>
    <Hero className="qs-recon-hero" s={heroState}
      title={d.missing.reconciliation ?? dayTitle}
      subtitle={`${dayNote(d.day)} · 缺任一必需层不给出全量一致结论；页面只读，不提供解除入口。`}
      kpis={[
        ...selectedCells.map((c) => {
          const v = cellMeta(c.state)
          if (d.missing.reconciliation && c.layer !== 'orders') return { k: LAYER_NAME[c.layer], v: <Missing why={d.missing.reconciliation} /> }
          const icon = c.state === 'consistent' ? '✓' : c.state === 'inconsistent' ? '✕' : c.state === 'not_applicable' ? '⊘' : '○'
          return {
            k: LAYER_NAME[c.layer],
            v: `${icon} ${v[1]}`,
            color: v[0] === 'ok' ? p.ok : v[0] === 'bad' ? p.bad : p.muted,
          }
        }),
        {
          k: '近 30 日不一致',
          v: d.missing.heatmap ? <Missing why={d.missing.heatmap} /> : `${badDays} 天`,
          color: badDays || d.missing.heatmap ? p.warn : unverifiedDays > 0 || days.length === 0 ? p.muted : p.ok,
          sub: d.missing.heatmap ?? (days.length
            ? `已核对层 ${badDays} 天不一致 · ${unverifiedDays}/${days.length} 个有记录交易日存在未核对层`
            : '共 0 个有记录交易日'),
        },
        isHistorical
          ? { k: '收盘对账时点', v: '15:30', sub: '所选历史日收盘对账计划', color: p.muted }
          : isFuture
            ? { k: '计划对账时点', v: '15:30', sub: '未来交易日尚未运行', color: p.muted }
            : { k: '下一次对账', v: '15:30', sub: '每个交易日收盘后自动运行', color: p.muted },
        {
          k: '当前停机闸',
          v: d.kill.state === 'stopped' ? '已触发' : d.kill.state === 'clear' ? '已解除' : '未知',
          sub: isHistorical || isFuture ? `${d.kill.label} · 当前实时状态，非所选日历史` : d.kill.label,
          color: d.kill.state === 'stopped' ? p.bad : d.kill.state === 'clear' ? p.ok : p.muted,
          onClick: () => document.getElementById('kill-log')?.scrollIntoView({ behavior: scrollBehavior() }),
        },
      ]} />
    {d.kill.state === 'stopped' && <div role="alert" style={{ border: `1px solid ${p.bad}`, background: `${p.bad}14`, color: p.bad, padding: '8px 12px', borderRadius: 4, marginBottom: 10, fontSize: 12 }}>
      <b>当前实时停机闸已触发：</b>{d.kill.label}，解除必须走受管入口{isNonToday ? '（此为当前实时状态，非所选日历史状态）' : ''}。
    </div>}
    {anyInconsistent && <div role={dayScope === 'today' ? 'alert' : 'note'} style={{ border: `1px solid ${p.bad}`, background: `${p.bad}14`, color: p.bad, padding: '8px 12px', borderRadius: 4, marginBottom: 10, fontSize: 12 }}>
      <b>{isHistorical ? `历史对账记录（${d.day.selected}）：` : '当日对账异常：'}</b>
      {unattributedJointOnly
        ? `存在 ${jointFailed} 次联合对账未通过（未拆分至单层，请核对原始明细，如收盘未终结委托）。`
        : `存在 ${jointFailed || badLayers.length} 次对账不一致，请查看当日原始明细。`}
    </div>}
    {showReview && <Panel title="解除停机闸前还差什么？（当前实时状态）" info="读取 kill.py review live --record 的机器可读输出；记录过期也不能当通过。" extra={<Tag color="error">只读 · 解除走受管入口</Tag>}>
      {!d.review ? <Missing why={d.missing.kill_review ?? '核对记录缺失'} /> : <>
        <div style={{ marginBottom: 8 }}><StatusTag s={reviewState} text={`${d.review.overall}${d.review.stale ? ' · 已过期' : ''}`} /> <span style={{ color: p.muted }}>核对于 {dateTime(d.review.reviewed_at)}</span></div>
        <Table size="small" pagination={false} rowKey="id" dataSource={d.review.items} columns={[
          { title: '项目', dataIndex: 'label' }, { title: '判定', dataIndex: 'state', render: (v) => <StatusTag s={REVIEW[v as keyof typeof REVIEW][0]} text={REVIEW[v as keyof typeof REVIEW][1]} /> },
          { title: '事实与说明', dataIndex: 'detail' },
        ]} />
        <div style={{ marginTop: 8, color: p.warn }}>本页没有解除按钮。确认与解除继续使用受管命令。</div>
      </>}
    </Panel>}
    <Panel title={`所选日分层对账覆盖${d.day.selected ? `（${d.day.selected}）` : ''}`} flush
      info="并列展示各层已核对、未核对、不适用状态与原因；资金/持仓与委托/成交分开呈现，不把未核对或不适用算作一致。"
      extra={d.day.selected && d.records.length > 0 ? <button type="button" onClick={() => pick(d.day.selected!)}>查看 {d.day.selected} 原始对账明细</button> : undefined}>
      <Table size="small" pagination={false} rowKey="layer" dataSource={selectedCells} columns={[
        { title: '层级', dataIndex: 'layer', width: 110, render: (v: ReconCell['layer']) => <span style={{ color: p.head }}>{LAYER_NAME[v]}</span> },
        { title: '结论', dataIndex: 'state', width: 120, render: (v: ReconCell['state']) => { const m = cellMeta(v); return <StatusTag s={m[0]} text={m[1]} /> } },
        { title: '原因与覆盖说明', key: 'reason', render: (_, r) => r.reason || r.detail || <Missing why="未记录原因" /> },
        { title: '核对时刻', dataIndex: 'at', width: 160, render: (v) => v ? <Num size={12}>{dateTime(v)}</Num> : <Missing why="未核对或无记录" /> },
      ]} />
      <div data-testid="recon-coverage-note" style={{ padding: '6px 12px 8px', color: p.muted, fontSize: 11, lineHeight: 1.45 }}>
        边界说明：缺少任一必需层时不给出全量一致结论；委托 / 成交层无本地委托不自动免核（本地无单不能证明券商无单）；#804 执行归因为离线滑点与费用分析，不替代本页委托 / 成交对账。
      </div>
    </Panel>
    <Panel title="最近 30 个交易日每一层都对上了吗？" info="每列一个有记录的交易日、每行一个对账层；红格里的数字为持仓不符项数。影子模式资金不参与判定标为不适用；委托 / 成交尚未接入独立对账层时标为未核对。点格子查看当天原始记录。">
      <div aria-label="对账状态图例" style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'flex-end', gap: '4px 12px', fontSize: 11, color: p.muted, marginBottom: 4 }}>
        {CELL_ORDER.map((s) => <span key={s} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
          <i style={{ display: 'inline-block', width: 12, height: 10, borderRadius: 2, background: cellColor(p, s), outline: s === 'not_started' || s === 'not_applicable' ? `1px solid ${p.border}` : undefined }} />{CELL_LABEL[s]}</span>)}
      </div>
      {matrix ? <div data-testid="recon-matrix" style={{ minWidth: 640 }}><EChart option={matrix} height={150}
        onClick={(raw) => { const x = (raw as { data?: { day?: string } }).data; if (x?.day) pick(x.day) }} /></div>
        : <Missing why={d.missing.heatmap ?? '近 30 日没有对账记录'} />}
    </Panel>
    <div className="qs-grid-32 qs-recon-grid">
      <Panel title="风控门禁都在吗？" flush info={isNonToday ? '所选日留存的可计算限额，单票占比与单日亏损缺少历史事实保持无数据；修改走配置发布。' : '只读配置与当前可计算值；修改走配置发布。'} extra={<Tag>只读 · 修改走配置发布</Tag>}>
        <Table size="small" pagination={false} rowKey="id" dataSource={d.risks} columns={[
          { title: '规则', dataIndex: 'label', render: (v) => <span style={{ color: p.head }}>{v}</span> },
          { title: '上限', key: 'l', align: 'right', render: (_, r) => <Num>{r.unit === 'ratio' ? pct(r.limit) : yuan(r.limit)}</Num> },
          { title: isNonToday ? '所选日' : '当前', key: 'v', align: 'right', render: (_, r) => r.value == null ? <Missing why="当前事实不足" /> : <Num>{r.unit === 'ratio' ? pct(r.value) : yuan(r.value)}</Num> },
          { title: '状态', dataIndex: 'state', width: 100, render: (v) => <StatusTag s={v === 'blocked' ? 'bad' : v === 'warning' ? 'warn' : v === 'ok' ? 'ok' : 'idle'} text={{ blocked: '阻断', warning: '接近上限', ok: '正常', unknown: '无数据' }[v as string]} /> },
        ]} />
        <div style={{ padding: '6px 12px 8px', color: p.muted, fontSize: 11, lineHeight: 1.45 }}>
          当前表格展示接口已提供的四项组合限额；交易时段、价格偏离、换手、委托频率、流动性、北交所买入禁令及停机闸属于独立交易前/安全门禁，不以缺失的当前用量冒充正常。当前无法计算的项目会显示“无数据”。
        </div>
      </Panel>
      <Panel title="急停记录" region="kill-log" info="三道停机闸为当前实时状态；清除急停走受管入口，不在网页上提供按钮。" extra={<Tag>当前实时状态 · 只读 · 清除走受管入口</Tag>}>
        <span id="kill-log" style={{ scrollMarginTop: 60 }} />
        {(isHistorical || isFuture) && <div style={{ marginBottom: 8, fontSize: 12, color: p.muted }}>
          下方三道停机闸展示当前实时状态，不代表所选交易日（{d.day.selected}）的历史停机状态；历史变化见下方近 30 天记录。
        </div>}
        <div style={{ marginBottom: 8 }}><StatusTag s={d.kill.state === 'stopped' ? 'bad' : d.kill.state === 'clear' ? 'ok' : 'idle'} text={d.kill.label} /> <span style={{ color: p.muted, fontSize: 12 }}>{d.kill.message}</span></div>
        {d.kill.sources.length ? <div style={{ display: 'grid', gap: 6 }}>
          {d.kill.sources.map((s) => {
            // 来源状态只有 stopped / clear / unknown（qsys.webapp.live_kill_status）
            const [tone, text] = s.state === 'stopped' ? [p.bad, '✕ 已生效'] : s.state === 'clear' ? [p.ok, '● 未生效'] : [p.muted, '○ 未知']
            return <div key={s.id} data-testid="kill-source" style={{ display: 'grid', gridTemplateColumns: '18px minmax(0, 1fr)', gap: 8, alignItems: 'start' }}>
              <span style={{ width: 10, height: 10, marginTop: 5, borderRadius: 5, background: tone }} />
              <div><b style={{ color: p.head, fontWeight: 500 }}>{s.name}</b> <span style={{ color: tone }}>{text}</span>
                <div style={{ fontSize: 12, color: p.muted }}>{s.recorded_at ? <Num size={12} color={p.muted}>{dateTime(s.recorded_at)}</Num> : '记录时刻未知'}{s.reason ? ` · ${s.reason}` : ''}</div></div>
            </div>
          })}
        </div> : <Missing why="没有读到各闸来源" />}
        <div data-region="kill-history" style={{ marginTop: 10, borderTop: `1px solid ${p.border}`, paddingTop: 8, minWidth: 0 }}>
          <div style={{ fontSize: 12, color: p.muted, marginBottom: 4 }}>近 30 天状态变化（健康观察留存；落闸时刻取写入方记录，解除只有“观测到”的时刻）</div>
          {d.kill_events == null ? <Missing why={d.missing.kill_events ?? '急停事件不可读'} />
            : !d.kill_events.some((e) => !e.baseline) ? <span style={{ fontSize: 12, color: p.muted }}>近 30 天没有落闸或解除{d.kill_events.length ? '（只有观察器启动时记下的初始状态）' : ''}</span>
            : <div style={{ display: 'grid', gap: 4, maxHeight: 220, overflowY: 'auto', overflowX: 'hidden', paddingRight: 4 }}>{d.kill_events.filter((e) => !e.baseline).map((e, i) => {
              const tone = e.state === 'engaged' ? p.bad : e.state === 'clear' ? p.ok : p.muted
              return <div key={i} data-testid="kill-event" style={{ fontSize: 12, minWidth: 0, overflowWrap: 'anywhere', lineHeight: 1.45 }}>
                <Num size={12} color={p.muted}>{dateTime(e.stamp ?? e.observed_at)}</Num>{' '}
                <b style={{ color: p.head, fontWeight: 500 }}>{KILL_SOURCE[e.source]}</b>{' '}
                <span style={{ color: tone }}>{e.state === 'engaged' ? '落闸' : e.state === 'clear' ? '观测到解除' : '状态未知'}</span>
                {e.reason ? <span style={{ color: p.muted }}> · {e.reason}</span> : null}
              </div>
            })}</div>}
        </div>
      </Panel>
    </div>
    <Panel title="不一致记录" flush info="近 30 个有记录交易日内已核对层的全部不一致格；委托 / 成交等未核对层不计入一致。点击查看当天的原始对账记录。">
      {<Table size="small" pagination={false} rowKey={(r) => `${r.day}-${r.layer}`} dataSource={inconsistent} locale={{ emptyText: d.missing.heatmap ?? '近 30 日已核对层未发现不一致（委托 / 成交等未核对层不计入一致）' }}
        onRow={(r) => clickableRowProps(() => pick(r.day))} columns={[
          { title: '交易日', dataIndex: 'day', width: 110, render: (v) => <Num>{v}</Num> },
          { title: '层级', dataIndex: 'layer', width: 110, render: (v: ReconCell['layer']) => LAYER_NAME[v] },
          { title: '差异条数', key: 'n', width: 90, align: 'right', render: (_, r) => r.mismatch_count == null || r.mismatch_count <= 0 ? <Missing why="该层未提供结构化差异条数" /> : <Num color={p.bad}>{r.mismatch_count}</Num> },
          { title: '结论', key: 's', width: 100, render: () => <StatusTag s="bad" text="不一致" /> },
          { title: '说明', key: 'desc', render: (_, r) => r.reason || r.detail || <Missing why="对账明细没有说明" /> },
        ]} />}
    </Panel>
    {drawerDay && <Drawer open size="large" title={`对账明细 · ${drawerDay}`} onClose={() => setDrawerDay(null)}>
      {d.day.selected !== drawerDay ? <span style={{ color: p.muted }}>加载中…</span> : <>
        <div style={{ display: 'flex', gap: 8, marginBottom: 10, flexWrap: 'wrap' }}>
          {selectedCells.map((c) => { const v = cellMeta(c.state); return <span key={c.layer}>{LAYER_NAME[c.layer]} <StatusTag s={v[0]} text={v[1]} /></span> })}
        </div>
        <Table size="small" pagination={false} rowKey={(r, i) => `${r.at ?? 'na'}-${r.layer}-${i}`} dataSource={d.records} scroll={{ x: 'max-content' }} locale={{ emptyText: d.missing.reconciliation ?? '当天没有原始对账记录' }} columns={[
          { title: '时间', dataIndex: 'at', render: (v) => v ? dateTime(v) : <Missing why="无时间戳" /> }, { title: '层', dataIndex: 'layer' }, { title: '模式', dataIndex: 'mode' },
          { title: '结果', dataIndex: 'consistent', render: (v) => v == null ? <Missing why="结果字段无效" /> : <StatusTag s={v ? 'ok' : 'bad'} text={v ? '一致' : '不一致'} /> },
          { title: '现金差', dataIndex: 'cash_diff', render: (v) => v == null ? <Missing why="无法判定" /> : yuan(v) },
          { title: '不符项', dataIndex: 'mismatches', render: (v) => v == null ? <Missing why="不符项字段无效" /> : v }, { title: '明细', dataIndex: 'detail' },
        ]} />
      </>}
    </Drawer>}
  </>
}
