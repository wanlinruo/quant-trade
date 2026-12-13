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
const CELL = { consistent: ['ok', '一致'], inconsistent: ['bad', '不一致'], unknown: ['idle', '未对账'], not_started: ['closed', '未启动'] } as const
type CellState = ReconCell['state']
const CELL_ORDER: CellState[] = ['consistent', 'inconsistent', 'unknown', 'not_started']
const CELL_LABEL: Record<CellState, string> = { consistent: '● 一致', inconsistent: '✕ 不一致', unknown: '○ 未对账', not_started: '— 未启动' }
const cellColor = (p: Palette, s: CellState) => s === 'consistent' ? p.ok : s === 'inconsistent' ? p.bad : s === 'unknown' ? p.idle : p.panel2
/** 不一致条数：只认对账明细里写明的数字，取不到就不标数字。 */
const countOf = (c: ReconCell) => { const m = c.detail?.match(/(\d+)\s*(条|项|处)/); return m ? Number(m[1]) : null }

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
      const state: CellState = c?.state ?? 'unknown'
      const n = c && state === 'inconsistent' ? countOf(c) : null
      return {
        value: [x, y, CELL_ORDER.indexOf(state)], day: dt, layer, state, detail: c?.detail ?? null, at: c?.at ?? null,
        itemStyle: { color: cellColor(p, state), borderColor: p.panel, borderWidth: 2, borderRadius: 2 },
        label: { show: state === 'inconsistent', formatter: n == null ? '✕' : String(n), color: '#fff', fontSize: 11, fontWeight: 600 },
      }
    }))
    return {
      animation: false,
      grid: { left: 90, right: 10, top: 4, bottom: 24 },
      tooltip: { trigger: 'item', formatter: (raw: unknown) => {
        const c = (raw as { data: typeof cells[number] }).data
        return `<b>${escapeHtml(LAYER_NAME[c.layer])}</b>　${escapeHtml(c.day)}<br/>${escapeHtml(CELL_LABEL[c.state])}${c.detail ? `<br/><span style="opacity:.75">${escapeHtml(c.detail)}</span>` : ''}${c.at ? `<br/><span style="opacity:.6">${escapeHtml(dateTime(c.at))}</span>` : ''}<br/><span style="opacity:.6">点击查看当天原始对账记录</span>`
      } },
      xAxis: { type: 'category', data: days.map((x) => x.slice(5)), axisLabel: { color: p.muted, interval: 2 }, axisTick: { show: false }, axisLine: { lineStyle: { color: p.border } } },
      yAxis: { type: 'category', inverse: true, data: LAYERS.map((l) => LAYER_NAME[l]), axisLabel: { color: p.text, fontSize: 12 }, axisTick: { show: false }, axisLine: { show: false } },
      series: [{ type: 'heatmap', data: cells, emphasis: { itemStyle: { borderColor: p.head, borderWidth: 1 } } }],
    }
  }, [data, days, p])

  if (!data) return <Hero s={error ? 'bad' : 'running'} title={error ?? '加载中'} />
  if (!data.enabled) return <Result status="info" title="对账查询未启用" />
  const d = data; const failed = d.records.filter((x) => !x.consistent).length
  const cell = (dt: string, layer: ReconCell['layer']) => d.heatmap.find((x) => x.day === dt && x.layer === layer)
  // 影子模式可忽略现金差，联合记录不能证明各分项状态。
  const jointOnly = d.day.selected && !days.includes(d.day.selected) && d.records.length > 0
  // 标题只讲所选交易日：逐层写出一致 / 未对账，不把未对账算成一致
  const selectedLayers = LAYERS.map((layer) => ({ layer, state: d.day.selected ? cell(d.day.selected, layer)?.state ?? 'unknown' : 'unknown' }))
  const okLayers = selectedLayers.filter((x) => x.state === 'consistent').map((x) => LAYER_NAME[x.layer])
  const openLayers = selectedLayers.filter((x) => x.state === 'unknown' || x.state === 'not_started').map((x) => LAYER_NAME[x.layer])
  const dayTitle = !d.day.selected ? '没有对账记录'
    : jointOnly ? `${d.day.selected.slice(5)} 联合对账记录一致，分项状态未知`
    : `${d.day.selected.slice(5)} ${okLayers.length ? `${okLayers.join('、')}对账一致` : '没有一致的对账层'}${openLayers.length ? `，${openLayers.join('、')}未对账` : ''}`
  const inconsistent = d.heatmap.filter((x) => x.state === 'inconsistent').sort((a, b) => b.day.localeCompare(a.day) || a.layer.localeCompare(b.layer))
  const badDays = new Set(inconsistent.map((x) => x.day)).size
  const reviewState = !d.review ? 'idle' : d.review.stale || d.review.overall === 'blocked' ? 'bad' : d.review.overall === 'needs_confirmation' ? 'warn' : 'ok'
  // 原型：停机闸生效（或核对正在进行）时才展开解除前核对清单
  const showReview = d.kill.state !== 'clear'
  // 原型：点格子 / 不一致行打开当天的对账明细抽屉（切换到当天并取当天原始记录）
  const pick = (dt: string) => { setSearch({ day: dt }); setDrawerDay(dt) }

  return <>
    <Hero className="qs-recon-hero" s={failed ? 'bad' : d.missing.reconciliation ? 'warn' : reviewState}
      title={d.missing.reconciliation ?? (failed ? `${failed} 次对账不一致` : dayTitle)}
      subtitle={`${dayNote(d.day)} · 页面只读，不提供解除入口；解除必须走受管入口。`}
      kpis={[
        ...LAYERS.map((layer) => {
          const c = d.day.selected ? cell(d.day.selected, layer) : undefined
          const v = c ? CELL[c.state] : CELL.unknown
          if (d.missing.reconciliation) return { k: LAYER_NAME[layer], v: <Missing why={d.missing.reconciliation} /> }
          if (jointOnly) return { k: LAYER_NAME[layer], v: '分项未知', color: p.muted }
          return { k: LAYER_NAME[layer], v: `${v[0] === 'ok' ? '✓' : v[0] === 'bad' ? '✕' : '○'} ${v[1]}`, color: v[0] === 'ok' ? p.ok : v[0] === 'bad' ? p.bad : p.muted }
        }),
        { k: '近 30 日不一致', v: d.missing.heatmap ? <Missing why={d.missing.heatmap} /> : `${badDays} 天`, color: badDays || d.missing.heatmap ? p.warn : p.ok, sub: d.missing.heatmap ?? `共 ${days.length} 个有记录交易日` },
        { k: '下一次对账', v: '15:30', sub: '每个交易日收盘后自动运行', color: p.muted },
        { k: '停机闸', v: d.kill.state === 'stopped' ? '已触发' : d.kill.state === 'clear' ? '已解除' : '未知', sub: d.kill.label, color: d.kill.state === 'stopped' ? p.bad : d.kill.state === 'clear' ? p.ok : p.muted, onClick: () => document.getElementById('kill-log')?.scrollIntoView({ behavior: scrollBehavior() }) },
      ]} />
    {(d.kill.state === 'stopped' || failed > 0) && <div role={d.kill.state === 'stopped' || !day ? 'alert' : 'note'} style={{ border: `1px solid ${p.bad}`, background: `${p.bad}14`, color: p.bad, padding: '8px 12px', borderRadius: 4, marginBottom: 10, fontSize: 12 }}>
      <b>风控告警：</b>
      {[d.kill.state === 'stopped' ? `停机闸已触发（${d.kill.label}），解除必须走受管入口` : null, failed > 0 ? `${day ? `${d.day.selected ?? day} ` : '当日'}存在 ${failed} 次对账不一致` : null].filter(Boolean).join('；')}。
    </div>}
    {showReview && <Panel title="解除停机闸前还差什么？" info="读取 kill.py review live --record 的机器可读输出；记录过期也不能当通过。" extra={<Tag color="error">只读 · 解除走受管入口</Tag>}>
      {!d.review ? <Missing why={d.missing.kill_review ?? '核对记录缺失'} /> : <>
        <div style={{ marginBottom: 8 }}><StatusTag s={reviewState} text={`${d.review.overall}${d.review.stale ? ' · 已过期' : ''}`} /> <span style={{ color: p.muted }}>核对于 {dateTime(d.review.reviewed_at)}</span></div>
        <Table size="small" pagination={false} rowKey="id" dataSource={d.review.items} columns={[
          { title: '项目', dataIndex: 'label' }, { title: '判定', dataIndex: 'state', render: (v) => <StatusTag s={REVIEW[v as keyof typeof REVIEW][0]} text={REVIEW[v as keyof typeof REVIEW][1]} /> },
          { title: '事实与说明', dataIndex: 'detail' },
        ]} />
        <div style={{ marginTop: 8, color: p.warn }}>本页没有解除按钮。确认与解除继续使用受管命令。</div>
      </>}
    </Panel>}
    {day && !days.includes(day) && d.records.length > 0 &&
      <button type="button" onClick={() => pick(day)}>查看 {day} 对账明细</button>}
    <Panel title="最近 30 个交易日每一层都对上了吗？" info="每列一个有记录的交易日、每行一个对账层；红格里的数字取自对账明细。委托 / 成交尚无独立对账层时显示未对账。点格子查看当天原始记录。">
      <div aria-label="对账状态图例" style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'flex-end', gap: '4px 12px', fontSize: 11, color: p.muted, marginBottom: 4 }}>
        {CELL_ORDER.map((s) => <span key={s} style={{ display: 'inline-flex', alignItems: 'center', gap: 4 }}>
          <i style={{ display: 'inline-block', width: 12, height: 10, borderRadius: 2, background: cellColor(p, s), outline: s === 'not_started' ? `1px solid ${p.border}` : undefined }} />{CELL_LABEL[s]}</span>)}
      </div>
      {matrix ? <div data-testid="recon-matrix" style={{ minWidth: 640 }}><EChart option={matrix} height={150}
        onClick={(raw) => { const x = (raw as { data?: { day?: string } }).data; if (x?.day) pick(x.day) }} /></div>
        : <Missing why={d.missing.heatmap ?? '近 30 日没有对账记录'} />}
    </Panel>
    <div className="qs-grid-32 qs-recon-grid">
      <Panel title="风控门禁都在吗？" flush info="只读配置与当前可计算值；修改走配置发布。" extra={<Tag>只读 · 修改走配置发布</Tag>}>
        <Table size="small" pagination={false} rowKey="id" dataSource={d.risks} columns={[
          { title: '规则', dataIndex: 'label', render: (v) => <span style={{ color: p.head }}>{v}</span> },
          { title: '上限', key: 'l', align: 'right', render: (_, r) => <Num>{r.unit === 'ratio' ? pct(r.limit) : yuan(r.limit)}</Num> },
          { title: '当前', key: 'v', align: 'right', render: (_, r) => r.value == null ? <Missing why="当前事实不足" /> : <Num>{r.unit === 'ratio' ? pct(r.value) : yuan(r.value)}</Num> },
          { title: '状态', dataIndex: 'state', width: 100, render: (v) => <StatusTag s={v === 'blocked' ? 'bad' : v === 'warning' ? 'warn' : v === 'ok' ? 'ok' : 'idle'} text={{ blocked: '阻断', warning: '接近上限', ok: '正常', unknown: '无数据' }[v as string]} /> },
        ]} />
        <div style={{ padding: '6px 12px 8px', color: p.muted, fontSize: 11, lineHeight: 1.45 }}>
          当前表格展示接口已提供的四项组合限额；交易时段、价格偏离、换手、委托频率、流动性、北交所买入禁令及停机闸属于独立交易前/安全门禁，不以缺失的当前用量冒充正常。当前无法计算的项目会显示“无数据”。
        </div>
      </Panel>
      <Panel title="急停记录" region="kill-log" info="页面只展示状态与历史；清除急停走受管入口，不在网页上提供按钮。" extra={<Tag>只读 · 清除走受管入口</Tag>}>
        <span id="kill-log" style={{ scrollMarginTop: 60 }} />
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
    <Panel title="不一致记录" flush info="近 30 个有记录交易日内的全部不一致格；点击查看当天的原始对账记录。">
      {<Table size="small" pagination={false} rowKey={(r) => `${r.day}-${r.layer}`} dataSource={inconsistent} locale={{ emptyText: d.missing.heatmap ?? '近 30 日没有不一致' }}
        onRow={(r) => clickableRowProps(() => pick(r.day))} columns={[
          { title: '交易日', dataIndex: 'day', width: 110, render: (v) => <Num>{v}</Num> },
          { title: '层级', dataIndex: 'layer', width: 110, render: (v: ReconCell['layer']) => LAYER_NAME[v] },
          { title: '差异条数', key: 'n', width: 90, align: 'right', render: (_, r) => { const n = countOf(r); return n == null ? <Missing why="对账明细没有写明条数" /> : <Num color={p.bad}>{n}</Num> } },
          { title: '结论', key: 's', width: 100, render: () => <StatusTag s="bad" text="不一致" /> },
          { title: '说明', dataIndex: 'detail', render: (v) => v || <Missing why="对账明细没有说明" /> },
        ]} />}
    </Panel>
    {drawerDay && <Drawer open size="large" title={`对账明细 · ${drawerDay}`} onClose={() => setDrawerDay(null)}>
      {d.day.selected !== drawerDay ? <span style={{ color: p.muted }}>加载中…</span> : <>
        <div style={{ display: 'flex', gap: 8, marginBottom: 10, flexWrap: 'wrap' }}>
          {LAYERS.map((layer) => { const c = cell(drawerDay, layer); const v = c ? CELL[c.state] : CELL.unknown; return <span key={layer}>{LAYER_NAME[layer]} <StatusTag s={v[0]} text={jointOnly ? '分项未知' : v[1]} /></span> })}
        </div>
        <Table size="small" pagination={false} rowKey={(r) => `${r.at}-${r.layer}`} dataSource={d.records} scroll={{ x: 'max-content' }} locale={{ emptyText: d.missing.reconciliation ?? '当天没有原始对账记录' }} columns={[
          { title: '时间', dataIndex: 'at', render: dateTime }, { title: '层', dataIndex: 'layer' }, { title: '模式', dataIndex: 'mode' },
          { title: '结果', dataIndex: 'consistent', render: (v) => <StatusTag s={v ? 'ok' : 'bad'} text={v ? '一致' : '不一致'} /> },
          { title: '现金差', dataIndex: 'cash_diff', render: (v) => v == null ? <Missing why="无法判定" /> : yuan(v) },
          { title: '不符项', dataIndex: 'mismatches' }, { title: '明细', dataIndex: 'detail' },
        ]} />
      </>}
    </Drawer>}
  </>
}
