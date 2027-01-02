import { Reading, useJourney } from '../pages/stock/journey'
import { Component, lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Badge, Button, Layout, Menu, Modal, Tooltip } from 'antd'
import { useShellStatus } from '../api/shell'
import { usePreviewInfo } from '../api/preview'
import { usePalette } from '../theme/context'
import { KillBanner } from './KillBanner'
import { APP_NAV, kplMenu, pageByKey, DEFAULT_PAGE } from './nav'
import { Hero } from '../page/Hero'
import { PAGE_HEAD_SLOT } from '../page/PageHead'
import { PAGE_COMPONENTS } from '../pages/registry'
import { Placeholder } from './Placeholder'
import { refreshPage } from './refresh'
import { goTo, navigate, setSearch as setQuery, keyFromPath, isKplQuery, useSearch } from './router'
import { hms } from './time'
import { SearchPalette } from './SearchPalette'
import { createShortcutHandler, HELP } from './shortcuts'
import { useTheme } from './ThemeProvider'
import { TopBar } from './TopBar'
import './shell.css'
import {
  AlertOutlined, AppstoreOutlined, BookOutlined, CheckSquareOutlined, CloudServerOutlined, ClusterOutlined, CodeOutlined, DashboardOutlined,
  DatabaseOutlined, ExperimentOutlined, FileTextOutlined, FireOutlined, FundOutlined, HistoryOutlined, RobotOutlined,
  RocketOutlined, SafetyOutlined, SwapOutlined, TableOutlined, WalletOutlined,
} from '@ant-design/icons'

/** 导航图标：与原型 App.tsx 一致。 */
const NAV_ICON: Record<string, React.ReactNode> = {
  today: <DashboardOutlined />, alerts: <AlertOutlined />, live: <WalletOutlined />, orders: <SwapOutlined />,
  recon: <SafetyOutlined />, runs: <FileTextOutlined />, paper: <ExperimentOutlined />, market: <FundOutlined />,
  news: <FileTextOutlined />, sector: <AppstoreOutlined />, board: <FireOutlined />, strategies: <CodeOutlined />, backtest: <HistoryOutlined />, kpl: <ExperimentOutlined />, ailu: <RobotOutlined />,
  dataov: <DatabaseOutlined />, tables: <TableOutlined />, catalog: <BookOutlined />, quality: <CheckSquareOutlined />,
  services: <CloudServerOutlined />, nodes: <ClusterOutlined />, releases: <RocketOutlined />,
}

const SIDER_KEY = 'qs-sider'
const RECENT_KEY = 'qs-recent'

function readRecent(): string[] {
  try {
    const v = JSON.parse(localStorage.getItem(RECENT_KEY) || '[]')
    return Array.isArray(v) ? v.filter((k) => typeof k === 'string' && pageByKey(k)) : []
  } catch { return [] }
}

class PageErrorBoundary extends Component<{ children: ReactNode }, { error: Error | null }> {
  state: { error: Error | null } = { error: null }

  static getDerivedStateFromError(error: Error) {
    return { error }
  }

  render() {
    if (this.state.error) {
      return (
        <div role="alert">
          <Hero
            s="bad"
            title="页面模块加载失败"
            subtitle="可能是系统已发布新版本导致旧分包失效，或网络波动；刷新页面即可恢复，也可通过左侧导航切换到其他页面。"
          />
          <Button type="primary" onClick={() => window.location.reload()}>刷新页面</Button>
        </div>
      )
    }
    return this.props.children
  }
}

const StockPage = lazy(() => import('../pages/stock/StockPage'))

export function AppShell() {
  const p = usePalette()
  const theme = useTheme()
  const { reading, source, mounted, address } = useJourney()
  const current = keyFromPath(location.pathname)
  const route = mounted?.route ?? current
  const query = useSearch()
  const rawDay = query.get('day')
  const kpl = route === 'ailu' && isKplQuery(query)
  const openMenu = (key: string) => {
    if (key === kplMenu.key) goTo('ailu', { view: 'kpl-overview' })
    else if (kpl && key === 'ailu') goTo('ailu')
    else navigate(key)
  }
  // 板块复盘只显示审定历史日期，没有可切回的今日榜。
  const day = !reading && route !== 'sector' && rawDay && /^\d{4}-\d{2}-\d{2}$/.test(rawDay) ? rawDay : null
  const page = pageByKey(route) ?? pageByKey(DEFAULT_PAGE)!
  const heading = kpl ? kplMenu.label : page.label
  const PageComponent = PAGE_COMPONENTS[page.key]
  const status = useShellStatus()
  const preview = usePreviewInfo()
  // 宽屏用保存的偏好；窄屏（< 992px，antd lg 断点）自动收起，手动展开只在本次窄屏期间生效。
  // antd 在断点变化时会以 'responsive' 类型回调 onCollapse，不能写进用户偏好。
  const [pref, setPref] = useState(() => localStorage.getItem(SIDER_KEY) === '1')
  const [narrow, setNarrow] = useState(false)
  const [narrowOpen, setNarrowOpen] = useState(false)
  const collapsed = narrow ? !narrowOpen : pref
  const setCollapsed = useCallback((c: boolean) => { if (narrow) setNarrowOpen(!c); else setPref(c) }, [narrow])
  const toggleSider = useCallback(() => { if (narrow) setNarrowOpen((o) => !o); else setPref((c) => !c) }, [narrow])
  const [search, setSearch] = useState(false)
  const [help, setHelp] = useState(false)
  const [recent, setRecent] = useState<string[]>(readRecent)
  // 顶栏与停机闸横幅一起吸顶；侧栏按其实际高度下移，横幅出现或换行时不遮住导航。
  const topRef = useRef<HTMLDivElement>(null)
  const [topH, setTopH] = useState(44)
  useEffect(() => {
    const el = topRef.current
    if (!el) return
    const update = () => setTopH(Math.round(el.getBoundingClientRect().height))
    update()
    const ro = new ResizeObserver(update)
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  useEffect(() => { localStorage.setItem(SIDER_KEY, pref ? '1' : '0') }, [pref])
  useEffect(() => {
    if (reading) { document.title = '个股研究 · qsys'; return }
    document.title = `${heading} · qsys`
    setRecent((r) => {
      const n = [page.key, ...r.filter((x) => x !== page.key)].slice(0, 5)
      localStorage.setItem(RECENT_KEY, JSON.stringify(n))
      return n
    })
  }, [page.key, heading, reading])

  const { refresh } = status
  useEffect(() => {
    const f = createShortcutHandler({
      navigate, openSearch: () => setSearch(true), openHelp: () => setHelp(true),
      toggleSider, toggleTheme: theme.toggle,
      refresh: () => { refresh(); if (!reading) refreshPage() },
    })
    addEventListener('keydown', f)
    return () => removeEventListener('keydown', f)
  }, [theme.toggle, refresh, toggleSider, reading])

  const items = useMemo(() => APP_NAV.map((g) => ({
    type: 'group' as const, label: g.group,
    children: g.pages.map((x) => {
      const count = x.key === 'alerts' ? status.data?.alerts_open : null
      const bad = status.data?.kill.state === 'stopped' && (x.key === 'live' || x.key === 'recon')
      const unknown = x.key === 'nodes' && (!!status.data?.missing.qmt || (!!status.data?.qmt && status.data.qmt.state !== 'ok'))
      const mark = count != null && count > 0
        ? <Badge count={count} size="small" overflowCount={99}><span>{x.label}</span></Badge>
        : bad || unknown
          ? (
            <Tooltip title={bad ? '停机闸已触发' : status.data?.missing.qmt ?? `QMT ${status.data?.qmt?.label ?? ''}`}>
              <span aria-label={`${x.label}（${bad ? '停机闸已触发' : '状态异常'}）`}>
                {x.label} <span aria-hidden="true" style={{ color: bad ? p.bad : p.warn, fontSize: 11 }}>{bad ? '✕' : '▲'} <Badge status={bad ? 'error' : 'warning'} /></span>
              </span>
            </Tooltip>
          )
          : x.label
      return { key: x.key, icon: NAV_ICON[x.key], label: mark }
    }),
  })), [status.data])

  return (
    <Layout className="qs-shell">
      <div ref={topRef} className="qs-top" style={{ position: 'sticky', top: 0, zIndex: 100 }}>
        <Layout.Header style={{ borderBottom: `1px solid ${p.border}`, lineHeight: 'normal' }}>
          <TopBar status={status.data} error={status.error} collapsed={collapsed} onOpenSearch={() => setSearch(true)} onOpenHelp={() => setHelp(true)} />
        </Layout.Header>
        <KillBanner status={status.data} />
        {preview && <div role="status" data-testid="preview-banner" style={{ background: `${p.info}20`, borderBottom: `1px solid ${p.info}66`, color: p.info, padding: '6px 16px', fontSize: 12 }}>
          <b>生产数据只读预览</b>
          <span style={{ color: p.muted, marginLeft: 8 }}>候选版本 {preview.candidate_sha?.slice(0, 7) ?? '未知'} · 页面读取生产实时数据，所有写操作由网关拒绝。</span>
        </div>}
        {day && <div role="status" className="qs-history-banner" style={{ background: `${p.warn}20`, borderBottom: `1px solid ${p.warn}66`, color: p.warn, padding: '6px 16px', fontSize: 12, display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '4px 10px' }}>
          <b><span aria-hidden="true">▲ </span>正在回看 {day} · 只读</b>
          <span style={{ color: p.muted }}>页面不改变任何实时或交易状态。</span>
          <button type="button" onClick={() => setQuery({ day: null })} style={{ color: p.warn, background: 'transparent', border: `1px solid ${p.warn}66`, borderRadius: 3, padding: '1px 8px', cursor: 'pointer' }}>回到今天</button>
        </div>}
      </div>
      <Layout>
        <Layout.Sider className="qs-sider" width={196} collapsible collapsed={collapsed} onCollapse={(c, type) => { if (type !== 'responsive') setCollapsed(c) }} collapsedWidth={56}
          breakpoint="lg" onBreakpoint={(broken) => { setNarrow(broken); setNarrowOpen(false) }}
          style={{ borderRight: `1px solid ${p.border}`, position: 'sticky', top: topH, ['--qs-top-h' as string]: `${topH}px`, overflow: 'auto' }}>
          <Menu mode="inline" selectedKeys={reading && !source ? [] : [kpl ? kplMenu.key : page.key]} items={items} onClick={(e) => openMenu(e.key)} style={{ borderInlineEnd: 'none', paddingTop: 4, paddingBottom: 56 }} />{/* 底部留出折叠按钮的高度，滚到底时最后一项（发布与版本）不被挡住 */}
        </Layout.Sider>
        {/* isolation：页面内的 sticky / 固定列 z-index 只在内容区内比较，不能画到顶栏上（11-23 服务看板固定列盖住停机闸标签） */}
        <Layout.Content id="qs-main-content" role="main" className="qs-content" tabIndex={-1} style={{ padding: '12px 16px 32px', minWidth: 0, isolation: 'isolate', outline: 'none' }}>
          {reading && <PageErrorBoundary><Suspense fallback={<Hero s="running" title="加载个股研究" />}>
            <StockPage key={address} from={source ? page.label : undefined} label={source?.label} />
          </Suspense></PageErrorBoundary>}
          <Reading.Provider value={reading}><div hidden={reading} inert={reading || undefined}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 10, minHeight: 28 }}>
            <span style={{ color: p.muted, fontSize: 12 }}>{page.group} /</span>
            <h1 style={{ color: p.head, fontSize: 18, fontWeight: 600, margin: 0 }}>{heading}</h1>
            <span style={{ flex: 1 }} />
            {/* 页面级“数据截至 · 暂停 / 刷新”由各页经 PageHead 放入；没有时显示全局状态时间 */}
            <span id={PAGE_HEAD_SLOT} className="qs-page-head-slot" style={{ display: 'inline-flex', alignItems: 'center' }} />
            <span className="qs-page-head-fallback" style={{ color: p.muted, fontSize: 12 }}>{status.data?.checked_at ? `状态截至 ${hms(new Date(status.data.checked_at))} · R 刷新` : '状态时间未知'}</span>
          </div>
          <div key={page.key} className="qs-page">
            {reading && !mounted ? null : PageComponent
              ? <PageErrorBoundary><Suspense fallback={<Hero s="running" title="加载页面中" />}><PageComponent /></Suspense></PageErrorBoundary>
              : <Placeholder page={page} />}
          </div>
          </div></Reading.Provider>
        </Layout.Content>
      </Layout>
      <SearchPalette open={search} recent={recent} onClose={() => setSearch(false)} onPick={(key, params) => params && Object.keys(params).length ? goTo(key, params) : openMenu(key)} />
      <Modal open={help} onCancel={() => setHelp(false)} footer={null} title="快捷键" width={420}>
        {HELP.map(([k, v]) => (
          <div key={k} style={{ display: 'flex', justifyContent: 'space-between', padding: '6px 0', borderBottom: `1px solid ${p.border}` }}>
            <span>{v}</span><kbd className="qs-kbd">{k}</kbd>
          </div>
        ))}
      </Modal>
    </Layout>
  )
}
