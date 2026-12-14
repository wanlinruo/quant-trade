import { fireEvent, render, screen } from '@testing-library/react'
import { ThemeProvider } from '../../shell/ThemeProvider'
import { ServicesPage } from './ServicesPage'
import { NodesPage } from './NodesPage'
import { ReleasesPage } from './ReleasesPage'

// 输出矩阵/时间线的 y 轴类目，便于断言哪些服务进入了图表
const charts: Record<string, unknown>[] = []
vi.mock('../../page/EChart', () => ({ EChart: ({ option, onClick }: { option: { yAxis?: { data?: string[] } }; onClick?: (q: unknown) => void }) => {
  charts.push(option as Record<string, unknown>)
  const first = ((option as { series?: { data?: unknown[] }[] }).series?.[0]?.data ?? [])[0]
  return <div data-testid="echart" onClick={() => onClick?.({ data: first })}>{JSON.stringify(option.yAxis?.data ?? [])}</div>
} }))

const wrap = (node: React.ReactNode) => render(<ThemeProvider>{node}</ThemeProvider>)
const days = Array.from({ length: 30 }, (_, i) => `2026-10-${String(21 + i).padStart(2, '0')}`)
let payload: unknown
beforeEach(() => { charts.length = 0; history.replaceState(null, '', '/app/services'); vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(payload), { status: 200 }))) })
afterEach(() => vi.unstubAllGlobals())

test('services keeps historical failure visible and has no rerun control', async () => {
  payload = { schema_version: 2, enabled: true, selected_day: '2026-11-19', days,
    services: [{ id: 'sync', name: '同步', kind: 'timer', cadence: 'daily', node: 'Linux', schedule: '17:00', latest_state: 'fixed', latest_at: '2026-11-19T17:01:00+08:00', completion_ratio_30d: 1, duration_seconds: 60,
      average_duration_seconds: 60, duration_history: [{ run_id: 'r2', started_at: '2026-11-19T17:00:00+08:00', duration_seconds: 60 }], recent_runs: [], version: null,
      cells: days.map((day, i) => ({ day, state: i === 28 ? 'failed' : i === 29 ? 'fixed' : 'unknown', run_id: null, detail: null })) }],
    runs: [], missing: { versions: '没有受管快照' } }
  wrap(<ServicesPage />)
  expect(await screen.findAllByText(/已修复/)).not.toHaveLength(0)
  expect(screen.getAllByText(/失败/).length).toBeGreaterThan(0)
  expect(screen.queryByRole('button', { name: /补跑|重启|停用/ })).toBeNull()
})

// 2026-10-23 … 2026-11-21（周六），夹具显式给出 trade_cal 开闭市事实
const novDays = Array.from({ length: 30 }, (_, i) => new Date(Date.UTC(2026, 9, 23 + i)).toISOString().slice(0, 10))
const novCalendar = Object.fromEntries(novDays.map((d) => [d, ![0, 6].includes(new Date(`${d}T00:00:00Z`).getUTCDay())]))
const svc = (over: Record<string, unknown>) => ({ id: 'sync', name: '同步', kind: 'timer', cadence: 'daily', node: 'Linux', schedule: '17:00',
  latest_state: 'ok', latest_at: '2026-11-20T17:01:00+08:00', completion_ratio_30d: 1, duration_seconds: 60, average_duration_seconds: 60,
  duration_history: [], recent_runs: [], version: null,
  cells: novDays.map((day) => ({ day, state: novCalendar[day] ? 'ok' : 'not_due', run_id: null, detail: null })), ...over })
const run = (id: string, service: string, day: string, hour: number) => ({ run_id: id, service_id: service, session: day,
  started_at: `${day}T${hour}:00:00+08:00`, finished_at: `${day}T${hour}:01:00+08:00`, state: 'succeeded', note: '', error: '', steps: [] })

test('closed day concludes on the previous trading day and keeps monthly tasks out of the matrix', async () => {
  payload = { schema_version: 2, enabled: true, selected_day: '2026-11-21', days: novDays, trading_days: novCalendar,
    services: [svc({}),
      svc({ id: 'digest', name: '日报', cadence: 'everyday', cells: novDays.map((day) => ({ day, state: 'ok', run_id: null, detail: null })) }),
      svc({ id: 'study', name: '月度研究', cadence: 'monthly', cells: novDays.map((day) => ({ day, state: 'not_due', run_id: null, detail: null })) }),
      svc({ id: 'paper', name: '模拟交易', kind: 'resident', cadence: 'daily', schedule: '常驻' })],
    runs: [run('r1', 'sync', '2026-11-20', 17), run('r2', 'digest', '2026-11-21', 20)],
    missing: {} }
  wrap(<ServicesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('上一交易日 11-20 定时任务全部正常')
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('11-21 休市')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[0]).toContain('休市')
  expect(kpis[0]).toContain('上一交易日 11-20')
  expect(kpis[3]).toContain('sync · 11-20')
  // 月度任务和常驻进程不进矩阵，只在服务清单
  expect(screen.getByTestId('echart').textContent).toBe(JSON.stringify(['同步', '日报']))
  expect(screen.getByText('月度研究')).toBeInTheDocument()
  expect(screen.getByText('模拟交易')).toBeInTheDocument()
  // 休市日的 everyday 运行不能抢走“上一交易日”时间线
  fireEvent.click(screen.getByText('上一交易日时间线'))
  expect(await screen.findByText('2026-11-20 的时间花在哪？')).toBeInTheDocument()
  expect(screen.getByTestId('echart').textContent).toBe(JSON.stringify(['sync 17:00']))
})

test('without a trading calendar the timeline falls back to the latest run day and says so', async () => {
  payload = { schema_version: 2, enabled: true, selected_day: '2026-11-21', days: novDays, trading_days: {},
    services: [svc({ cells: novDays.map((day) => ({ day, state: 'unknown', run_id: null, detail: null })) })],
    runs: [run('r1', 'sync', '2026-11-20', 17)],
    missing: { calendar: '交易日历读取失败，休市日保持未知' } }
  wrap(<ServicesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('上一交易日 11-20 还没有可判定的任务结论')
  fireEvent.click(screen.getByText('最近运行日时间线'))
  expect(await screen.findByText('2026-11-20 的时间花在哪？')).toBeInTheDocument()
})

test('trading day failure is the headline with the failing task and its reason', async () => {
  payload = { schema_version: 2, enabled: true, selected_day: '2026-11-20', days: novDays, trading_days: novCalendar,
    services: [svc({ cells: novDays.map((day) => ({ day, state: day === '2026-11-20' ? 'failed' : 'ok', run_id: null, detail: day === '2026-11-20' ? '源接口超时' : null })) }),
      svc({ id: 'verify', name: '质检', cells: novDays.map((day) => ({ day, state: day === '2026-11-20' ? 'warning' : 'ok', run_id: null, detail: null })) })],
    runs: [run('r1', 'sync', '2026-11-20', 17)], missing: {} }
  wrap(<ServicesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('2026-11-20 1 项失败')
  expect(screen.getByRole('img', { name: '失败' })).toBeInTheDocument()
  const sub = screen.getByTestId('hero-subtitle').textContent!
  // 多项问题只列任务名保持一行，原因进悬停提示
  expect(sub).toBe('失败：同步 · 警告：质检')
  expect(screen.getByTitle(/同步（源接口超时）/)).toBeInTheDocument()
  expect(screen.getByText('当日时间线')).toBeInTheDocument()
})

test('hero reason comes from the failing step of the run, not invented', async () => {
  const warned = { ...run('w1', 'verify', '2026-11-20', 19), state: 'warning',
    steps: [{ name: '字段级检查', state: 'warning', started_at: null, finished_at: null, detail: '28 个历史字段缺口', affects_run: true }] }
  payload = { schema_version: 2, enabled: true, selected_day: '2026-11-20', days: novDays, trading_days: novCalendar,
    services: [svc({ id: 'verify', name: '质检', cells: novDays.map((day) => ({ day, state: day === '2026-11-20' ? 'warning' : 'ok', run_id: day === '2026-11-20' ? 'w1' : null, detail: null })) }),
      svc({ id: 'paper', name: '模拟交易', kind: 'resident', schedule: '常驻', average_duration_seconds: null })],
    runs: [warned], missing: {} }
  wrap(<ServicesPage />)
  expect((await screen.findByTestId('hero-subtitle')).textContent).toBe('警告：质检（字段级检查：28 个历史字段缺口）')
  // 常驻进程的耗时列不适用，显示“—”，不是“缺失”
  expect(screen.getAllByTitle('常驻进程不按次运行，不适用')).toHaveLength(2)
})

test('services separates completion rate, no-warning rate, coverage, resident four-state and links batch runs with first failure (#856)', async () => {
  const warnedCells = novDays.map((day, idx) => ({
    day,
    state: !novCalendar[day] ? 'not_due' : idx === 28 ? 'warning' : idx === 27 ? 'fixed' : idx === 26 ? 'unknown' : 'ok',
    run_id: idx === 28 ? 'r-sync-2' : null,
    detail: null,
  }))
  payload = {
    schema_version: 2, enabled: true, selected_day: '2026-11-20', days: novDays, trading_days: novCalendar,
    services: [
      svc({ id: 'tushare-sync', name: 'Tushare 收盘同步', cells: warnedCells }),
      svc({ id: 'paper', name: '模拟交易', kind: 'resident', schedule: '常驻', latest_state: 'warning', cells: [] }),
      svc({ id: 'watchdog', name: '看门狗', kind: 'supervisor', schedule: '每 5 分钟', latest_state: 'unknown', cells: [] }),
    ],
    runs: [
      { ...run('r-sync-1', 'tushare-sync', '2026-11-20', 17), state: 'failed', error: '首次网络超时' },
      { ...run('r-sync-2', 'tushare-sync', '2026-11-20', 19), state: 'succeeded', note: '补跑成功' },
      { ...run('r-cat-1', 'catalog-verify', '2026-11-20', 19), state: 'warning', note: '历史字段警告' },
    ],
    missing: {},
  }
  wrap(<ServicesPage />)
  const kpis = (await screen.findAllByTestId('hero-kpi')).map((x) => x.textContent)
  expect(kpis[1]).toContain('近 30 日执行完成率')
  expect(kpis[1]).toContain('含警告 1')
  expect(kpis[1]).toContain('无告警')
  expect(kpis[1]).toContain('监测覆盖')
  expect(kpis[2]).toContain('1 项警告')
  expect(kpis[2]).toContain('1 项未知（无可信观测，不标离线）')
  // 切到当日时间线并打开运行抽屉：应串联同批次采集与质检，保留首次失败并展示补跑修复与告警链接
  fireEvent.click(screen.getByText('当日时间线'))
  fireEvent.click(screen.getByTestId('echart'))
  expect(await screen.findByText('同批次运行链路（2026-11-20）')).toBeInTheDocument()
  expect(screen.getByText('首次失败已保留')).toBeInTheDocument()
  expect(screen.getByText('补跑修复')).toBeInTheDocument()
  expect(screen.getByText('数据质检')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: '查看截至 2026-11-20 的告警记录（14 日窗口，只读）' })).toHaveAttribute('href', '/app/alerts?day=2026-11-20')
})

test('services batch drawer distinguishes first vs subsequent failure, avoids false rerun, isolates null session and validates ?day (#856)', async () => {
  const seenUrls: string[] = []
  payload = {
    schema_version: 2, enabled: true, selected_day: '2026-11-20', days: novDays, trading_days: novCalendar,
    services: [svc({ id: 'tushare-sync', name: 'Tushare 收盘同步' })],
    runs: [
      // 先成功后两次失败：成功在失败之前，不能标“补跑修复”；第二次失败应标“后续失败已保留”
      { ...run('r-ok-early', 'tushare-sync', '2026-11-20', 16), state: 'succeeded', note: '首次成功' },
      { ...run('r-fail-1', 'tushare-sync', '2026-11-20', 17), state: 'failed', error: '第一次失败' },
      { ...run('r-fail-2', 'tushare-sync', '2026-11-20', 18), state: 'failed', error: '第二次失败' },
    ],
    missing: {},
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string) => {
    seenUrls.push(String(url))
    return new Response(JSON.stringify(payload), { status: 200 })
  }))
  window.history.pushState({}, '', '/app/services?day=2026-11-18')
  try {
    wrap(<ServicesPage />)
    expect(await screen.findByText('当日时间线')).toBeInTheDocument()
    expect(seenUrls.some((u) => u.includes('day=2026-11-18'))).toBe(true)
    fireEvent.click(screen.getByText('当日时间线'))
    fireEvent.click(screen.getByTestId('echart'))
    expect(await screen.findByText('同批次运行链路（2026-11-20）')).toBeInTheDocument()
    expect(screen.getAllByText('首次失败已保留')).toHaveLength(1)
    expect(screen.getAllByText('后续失败已保留')).toHaveLength(1)
    expect(screen.queryByText('补跑修复')).toBeNull()
  } finally {
    window.history.pushState({}, '', '/app/services')
  }

  // 非法日历日期 ?day=2026-02-31 应被过滤（不发给后端）
  seenUrls.length = 0
  window.history.pushState({}, '', '/app/services?day=2026-02-31')
  try {
    wrap(<ServicesPage />)
    await screen.findAllByTestId('hero-kpi')
    expect(seenUrls.every((u) => !u.includes('day='))).toBe(true)
  } finally {
    window.history.pushState({}, '', '/app/services')
  }
})

const CAP = '2026-11-19T14:00:00+08:00'
const pts = (n: number, v: number) => Array.from({ length: n }, (_, i) => ({ at: new Date(Date.parse(CAP) - (n - 1 - i) * 60_000).toISOString(), value: v }))
const disk = (id: string, label: string, free: number, state = 'ok') => ({ id, label, mount: id === 'system' ? '/' : '/data', free_bytes: free, total_bytes: 100 * 2 ** 30, used_bytes: 100 * 2 ** 30 - free, fail_below_bytes: 10 * 2 ** 30, state })
const nodesPayload = (over: Record<string, unknown> = {}) => ({ schema_version: 1, enabled: true, captured_at: CAP, ttl_seconds: 300, stale: false,
  nodes: [{ id: 'linux', label: 'Linux 主节点', platform: 'linux', state: 'warning', cpu: pts(10, 0.2), memory: pts(10, 0.58), io: pts(10, 0.05),
    disks: [disk('system', '系统盘', 20 * 2 ** 30), disk('data', '数据盘', 15 * 2 ** 30, 'warning')] },
  { id: 'windows', label: 'Windows 交易节点', platform: 'windows', state: 'ok', cpu: [], memory: [], io: [], disks: [] }],
  links: [{ id: 'agent', label: '执行网关心跳', state: 'unknown', last_ok_at: CAP, latency_ms: pts(5, 1200), last_error: null, series_label: '心跳年龄',
    direction: 'Windows → Linux', note: 'live-core 依赖', method: '读取心跳键', last_check_at: CAP, events: [] }],
  processes: [{ id: 'core', label: 'live-core', node_id: 'linux', state: 'ok', pid: 42, restart_count: 0, identity: 'qsys-live-core', resource_limit: '内存 2G',
    last_log: 'heartbeat ok', memory_bytes: 400 * 2 ** 20, started_at: '2026-11-14T10:00:00+08:00', source: 'systemd show' }],
  security: [], missing: { windows_metrics: 'Windows 节点的 CPU / 内存 / 磁盘未采集（快照不 SSH）', security: '安全核验尚未接入运维快照' }, ...over })

test('nodes hero groups warnings and unobserved separately, shows headroom, sample time and #126 link', async () => {
  payload = nodesPayload()
  wrap(<NodesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('2 个节点在线 · 1 项警告 · 3 项无观测')
  expect(screen.getByRole('img', { name: '警告' })).toBeInTheDocument()
  const sub = screen.getByTestId('hero-subtitle').textContent!
  expect(sub).toContain('警告：Linux 主节点 数据盘')
  expect(sub).toContain('无观测：执行网关心跳、Windows 资源指标、安全核验')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis).toHaveLength(4)
  expect(kpis[0]).toContain('20.0 GiB'); expect(kpis[0]).toContain('距失败线余 +10.0 GiB'); expect(kpis[0]).toContain('失败线 10.0 GiB'); expect(kpis[0]).toContain('采样 14:00')
  expect(kpis[1]).toContain('距失败线余 +5.0 GiB')
  expect(kpis[2]).toContain('缺失'); expect(kpis[3]).toContain('58%')
  expect(screen.queryByText(/时钟偏差/)).toBeNull()
  // 容量条：不预测耗尽日期 + #126 外链
  const strip = document.querySelector('[data-region="nodes-capacity-strip"]')!
  expect(strip.textContent).toContain('不预测耗尽日期')
  expect(screen.getByRole('link', { name: /#126/ })).toHaveAttribute('href', 'https://github.com/wanlinruo/quant-trade/issues/126')
  // Linux 三张小图（百分比、0–100、交易时段灰底），Windows 不画空图
  expect(charts).toHaveLength(3)
  const s0 = (charts[0].series as { data: [number, number][]; markArea: { data: unknown[] } }[])[0]
  expect(s0.data[0][1]).toBeCloseTo(20); expect(s0.markArea.data.length).toBeGreaterThan(0)
  expect(screen.getByText('Windows 交易节点 的资源够用吗？')).toBeInTheDocument()
  expect(screen.getAllByText(/快照不 SSH/).length).toBeGreaterThan(0)
  expect(screen.getAllByTestId('disk-bar')).toHaveLength(2)
  // 安全核验为空：缺失 + 原因，不出现 antd 的“暂无数据”
  expect(screen.getByText('安全核验尚未接入运维快照')).toBeInTheDocument()
  expect(screen.queryByText('暂无数据')).toBeNull()
  // 进程：内存与运行时长（快照时刻 − 启动时刻）
  expect(screen.getByText('400 MiB')).toBeInTheDocument(); expect(screen.getByText('5 天')).toBeInTheDocument()
  expect(screen.getByText('1200 ms')).toBeInTheDocument()
})

test('nodes headroom handles negative, zero, sub-GiB MiB, unknown Windows disk and active disk alerts (#855)', async () => {
  const GIB = 2 ** 30
  const MIB = 2 ** 20
  const nodesData = nodesPayload({
    nodes: [
      {
        id: 'linux', label: 'Linux 主节点', platform: 'linux', state: 'failed',
        cpu: pts(5, 0.2), memory: pts(5, 0.5), io: pts(5, 0.05),
        disks: [
          // 低于失败线 512 MiB（负裕量不能出现双负号）
          disk('system', '系统盘', 10 * GIB - 512 * MIB, 'failed'),
          // 距失败线余 200 MiB（< 1 GiB 按 MiB 显示）
          disk('data', '数据盘', 10 * GIB + 200 * MIB, 'warning'),
          // 恰好在失败线上（0 MiB）
          disk('extra', '扩展盘', 10 * GIB, 'warning'),
        ],
      },
      {
        id: 'windows', label: 'Windows 交易节点', platform: 'windows', state: 'unknown',
        cpu: [{ at: '2026-11-19T13:45:00+08:00', value: 0.3 }], memory: [], io: [],
        // 心跳过期残留旧读数：必须标观测未知，不能冒用 Linux 14:00 采样时刻
        disks: [{ id: 'c', label: 'C:', mount: 'C:', free_bytes: 25 * GIB, total_bytes: 100 * GIB, used_bytes: 75 * GIB, fail_below_bytes: 10 * GIB, state: 'unknown' }],
      },
    ],
    missing: {},
  })
  const alertsData = {
    schema_version: 1, enabled: true, state: 'warning', day: '2026-11-19', window_start: '2026-11-19', window_end: '2026-11-19',
    unhandled: 1, unhandled_critical: 0, acknowledged: 0, trend: [], missing: {},
    items: [{
      key: 'infra.disk.free', subject: '/data/qsys', source: 'health-observer', kind: 'incident',
      severity: 'WARNING', status: 'unhandled', first_at: '2026-11-19T13:50:00+08:00', last_at: '2026-11-19T13:50:00+08:00',
      resolved_at: null, count: 1, title: '数据盘余量警告', detail: '剩余 11.3 GiB', description: null, ack: null,
    }],
  }
  vi.stubGlobal('fetch', vi.fn(async (url: string) =>
    new Response(JSON.stringify(String(url).includes('/alerts') ? alertsData : nodesData), { status: 200 }),
  ))
  wrap(<NodesPage />)
  const kpis = (await screen.findAllByTestId('hero-kpi')).map((x) => x.textContent)
  expect(kpis[0]).toContain('低于失败线 512 MiB')
  expect(kpis[0]).not.toContain('-512')
  expect(kpis[1]).toContain('距失败线余 +200 MiB')
  expect(kpis[2]).toContain('观测未知')
  expect(kpis[2]).toContain('采样 13:45')
  expect(document.body.textContent).toContain('恰好在失败线上（0 MiB）')
  const strip = document.querySelector('[data-region="nodes-capacity-strip"]')!
  expect(strip.textContent).toContain('来源 health-observer')
  expect(strip.textContent).toContain('数据盘余量警告')
  expect(screen.queryByRole('button', { name: /清理|扩容|重启/ })).toBeNull()
})

test('nodes alert fetch failure shows missing instead of no-alert and failed node is not masked by warning disk', async () => {
  const nodesData = nodesPayload({
    nodes: [{
      id: 'linux', label: 'Linux 主节点', platform: 'linux', state: 'failed',
      cpu: pts(3, 0.2), memory: pts(3, 0.5), io: pts(3, 0.1),
      disks: [disk('data', '数据盘', 15 * 2 ** 30, 'warning')],
    }],
    links: [],
    missing: {},
  })
  vi.stubGlobal('fetch', vi.fn(async (url: string) =>
    String(url).includes('/alerts')
      ? new Response('', { status: 503 })
      : new Response(JSON.stringify(nodesData), { status: 200 }),
  ))
  wrap(<NodesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toContain('1 项故障')
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('故障：Linux 主节点')
  const strip = document.querySelector('[data-region="nodes-capacity-strip"]')!
  expect(strip.textContent).not.toContain('当前无未处理磁盘告警')
  expect(strip.textContent).toContain('缺失')
})

test('nodes series gaps longer than 3 minutes break the line', async () => {
  const gapped = [...pts(3, 0.1), { at: new Date(Date.parse(CAP) + 10 * 60_000).toISOString(), value: 0.2 }]
  payload = nodesPayload({ captured_at: new Date(Date.parse(CAP) + 10 * 60_000).toISOString(),
    nodes: [{ id: 'linux', label: 'Linux', platform: 'linux', state: 'ok', cpu: gapped, memory: [], io: [], disks: [] }] })
  wrap(<NodesPage />)
  await screen.findByTestId('hero-title')
  const data = (charts[0].series as { data: [number, number | null][] }[])[0].data
  expect(data.map((x) => x[1])).toEqual([10, 10, 10, null, 20])
})

test('stale nodes snapshot keeps content and turns the hero red', async () => {
  payload = nodesPayload({ stale: true })
  wrap(<NodesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('快照已过期（采集于 2026-11-19 14:00:00）')
  expect(screen.getByRole('img', { name: '失败' })).toBeInTheDocument()
  expect(screen.getByText('节点之间的链路通吗？')).toBeInTheDocument()
})

test('link and process drawers show details and stay read-only', async () => {
  payload = nodesPayload()
  wrap(<NodesPage />)
  fireEvent.click(await screen.findByText('执行网关心跳'))
  expect(await screen.findByText('读取心跳键')).toBeInTheDocument()
  expect(screen.getByText(/近 24 小时 · 心跳年龄/)).toBeInTheDocument()
  expect(screen.getByText('近 24 小时没有异常')).toBeInTheDocument()
  fireEvent.click(screen.getAllByText('live-core')[0])
  expect(await screen.findByText('systemd show')).toBeInTheDocument()
  expect(screen.getByText('heartbeat ok')).toBeInTheDocument()
  expect(screen.getByText('页面只读：重启、停用不在网页提供。')).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /重启|停用/ })).toBeNull()
})

const SHA = 'abcdef0123456789abcdef0123456789abcdef01'
const comp = (over: Record<string, unknown> = {}) => ({ id: 'web', label: 'web', current_sha: SHA, rollback_sha: null, released_at: '2026-11-18T18:00:00+08:00', state: 'ok',
  three_way_consistent: null, workflow_id: null, deployment_id: null, record_id: 'web-r1', steps: [], pr_number: 722, retained_releases: 2, ...over })
const relPayload = (over: Record<string, unknown> = {}) => ({ schema_version: 1, enabled: true, captured_at: CAP, ttl_seconds: 300, stale: false,
  main_sha: null, consistent_components: null, component_count: 1, components: [comp()],
  events: [
    { id: 'e2', component_id: 'web', at: '2026-11-18T18:00:00+08:00', sha: SHA, state: 'ok', current: true, detail: 'PR #722', run_id: 'web-r1',
      steps: [{ id: 'ci', label: 'CI（精确 SHA）', state: 'ok', at: null, detail: null }, { id: 'sw', label: '切换 current', state: 'failed', at: null, detail: '已补偿' }] },
    { id: 'e1', component_id: 'web', at: '2026-11-17T18:00:00+08:00', sha: '1111111222', state: 'failed', current: false, detail: null },
    { id: 'old', component_id: 'web', at: '2026-10-01T18:00:00+08:00', sha: '2222222333', state: 'ok', current: false, detail: null }],
  missing: { main_sha: '节点访问不到 GitHub，main 版本未采集', three_way: '节点 record 不含 workflow / Deployment id' }, ...over })

test('releases does not claim consistency when evidence is incomplete', async () => {
  payload = relPayload()
  wrap(<ReleasesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('三方一致性未知')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis).toHaveLength(4)
  expect(kpis[0]).toContain('2'); expect(kpis[0]).toContain('失败 1') // 10-01 不在近 30 日
  expect(kpis[1]).toContain('0 / 1'); expect(kpis[2]).toContain('缺失'); expect(kpis[3]).toContain('缺失')
  expect(screen.getByText('abcdef0')).toBeInTheDocument()
  expect(screen.getByText('abcdef0').closest('[title]')?.getAttribute('title')).toBe(SHA)
  expect(screen.queryByText('近 30 日发布发生了什么？')).toBeNull()
})

test('releases headline uses short main sha and whitelist state', async () => {
  payload = relPayload({ main_sha: SHA, consistent_components: 1, component_count: 1, main_sha_at: '2026-11-18T18:20:00+08:00', whitelist_consistent: false, pending_prune: 3,
    components: [comp({ three_way_consistent: true, rollback_sha: '9999999888' })] })
  wrap(<ReleasesPage />)
  expect((await screen.findByTestId('hero-title')).textContent).toBe('main abcdef0 · 1/1 个组件三方一致')
  expect(screen.getByTestId('hero-subtitle').textContent).toContain('main 取得于 2026-11-18 18:20:00')
  const kpis = screen.getAllByTestId('hero-kpi').map((x) => x.textContent)
  expect(kpis[2]).toContain('3'); expect(kpis[3]).toContain('不一致')
})

test('release scatter marks failed with triangles, outlines current and opens step drawer', async () => {
  payload = relPayload()
  wrap(<ReleasesPage />)
  await screen.findByTestId('hero-title')
  const scatter = charts.find((c) => (c.series as { type: string }[])[0].type === 'scatter')!
  const data = (scatter.series as { data: { symbol: string; id: string; itemStyle: { borderWidth: number } }[] }[])[0].data
  expect(data.map((x) => x.id)).toEqual(['e2', 'e1'])
  expect(data.find((x) => x.id === 'e1')!.symbol).toBe('triangle')
  expect(data.find((x) => x.id === 'e2')!.itemStyle.borderWidth).toBeGreaterThan(0)
  expect(data.find((x) => x.id === 'e1')!.itemStyle.borderWidth).toBe(0)
  expect((scatter.xAxis as { max: number }).max).toBe(Date.parse(CAP))
  fireEvent.click(screen.getByTestId('echart'))
  expect(await screen.findByText('web · abcdef0')).toBeInTheDocument()
  expect(screen.getByText('切换 current')).toBeInTheDocument()
  expect(document.querySelector('.ant-steps-item-error')).not.toBeNull()
  // 组件抽屉没有步骤明细：显示缺失原因
  fireEvent.click(screen.getAllByText('web')[0])
  expect(await screen.findByText('target SHA')).toBeInTheDocument()
})

test('releases lists separate three-way and rollback gap components, supports one-click filtering, and exposes no rollback action', async () => {
  payload = relPayload({
    main_sha: SHA,
    consistent_components: 1,
    component_count: 2,
    components: [
      comp({
        id: 'paper', label: 'paper', state: 'ok',
        three_way_consistent: false, workflow_id: null, deployment_id: 'dep-1', record_id: 'paper-r2',
        rollback_sha: '9999999888',
      }),
      comp({
        id: 'web', label: 'web', state: 'ok',
        three_way_consistent: true, workflow_id: 'wf-2', deployment_id: 'dep-2', record_id: 'web-r9',
        rollback_sha: '   ',
      }),
    ],
  })
  wrap(<ReleasesPage />)

  // 1) 标题分别列出三方缺口组件与无回退目标组件（绝不凭 1/2 推定同一组件）
  const titleText = (await screen.findByTestId('hero-title')).textContent ?? ''
  expect(titleText).toContain('三方缺口：paper')
  expect(titleText).toContain('无回退目标：web')
  // 副标题区分当前在用版本与近 30 日历史失败
  const subText = screen.getByTestId('hero-subtitle').textContent ?? ''
  expect(subText).toContain('当前在用版本无失败')
  expect(subText).toContain('近 30 日历史失败 1 次')
  expect(subText).toContain('不由页面触发回滚')

  // 2) 一键定位条分别展示两组例外（发布记录、回退目标、采集时间）
  const twBtn = screen.getByRole('button', { name: '查看 paper 三方证据缺口详情' })
  const rbBtn = screen.getByRole('button', { name: '查看 web 回退目标缺口详情' })
  expect(twBtn.textContent).toContain('paper-r2')
  expect(twBtn.textContent).toContain('三方不一致')
  expect(rbBtn.textContent).toContain('web-r9')
  expect(rbBtn.textContent).toContain('无回退目标')

  // 3) 点击定位芯片直接打开对应组件只读抽屉，含采集时间与缺口说明
  fireEvent.click(twBtn)
  expect(await screen.findByText('快照采集时间')).toBeInTheDocument()
  expect(screen.getByText('缺口说明')).toBeInTheDocument()
  expect(screen.getByText('paper-r2')).toBeInTheDocument()

  // 4) 一键筛选切换至「无回退目标 (1)」：自动关闭旧抽屉并只展示 web
  fireEvent.click(screen.getByRole('button', { name: '无回退目标 (1)' }))
  expect(screen.getByRole('button', { name: '无回退目标 (1)' })).toHaveAttribute('aria-pressed', 'true')
  const tableRows = document.querySelectorAll('tbody tr.ant-table-row')
  expect(tableRows).toHaveLength(1)
  expect(tableRows[0].textContent).toContain('web')
  expect(tableRows[0].textContent).not.toContain('paper')

  // 5) 负例：页面绝不提供回滚/重启/删除/清理写操作按钮
  expect(screen.queryByRole('button', { name: /回滚|重启|删除|清理/ })).toBeNull()
})

test('releases rejects non-hex rollback_sha, flags count mismatch, and surfaces missing three-way IDs in drawer', async () => {
  payload = relPayload({
    main_sha: SHA,
    consistent_components: 2, // 故意与实际明细（1 个一致）冲突
    component_count: 2,
    components: [
      comp({
        id: 'alpha', label: 'alpha', state: 'warning',
        three_way_consistent: true, workflow_id: null, deployment_id: 'dep-a', record_id: 'alpha-r1',
        rollback_sha: 'none',
      }),
      comp({
        id: 'beta', label: 'beta', state: 'failed',
        three_way_consistent: null, workflow_id: 'wf-b', deployment_id: null, record_id: 'beta-r1',
        rollback_sha: 'invalid-sha',
      }),
    ],
  })
  wrap(<ReleasesPage />)
  const titleText = (await screen.findByTestId('hero-title')).textContent ?? ''
  expect(titleText).toContain('当前失败：beta')
  expect(titleText).toContain('汇总计数与明细不一致')
  expect(screen.getByRole('button', { name: '无回退目标 (2)' })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: '当前异常 (2)' })).toBeInTheDocument()

  // 打开 alpha 抽屉：即使 three_way_consistent=true，缺失的 workflow 凭据与无效回退值也明确展示
  fireEvent.click(screen.getByRole('button', { name: '查看 alpha 回退目标缺口详情' }))
  expect(await screen.findByText(/三方凭据不完整（缺 workflow）/)).toBeInTheDocument()
  expect(screen.getByText(/无效值\(none\)/)).toBeInTheDocument()
})
