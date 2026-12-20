import { lazy, type ComponentType } from 'react'

/** 按页面路由懒加载（#842），避免首屏一次性加载全部页面代码。 */
export const PAGE_COMPONENTS: Partial<Record<string, ComponentType>> = {
  today: lazy(() => import('./today/TodayPage').then((m) => ({ default: m.TodayPage }))),
  alerts: lazy(() => import('./alerts/AlertsPage').then((m) => ({ default: m.AlertsPage }))),
  market: lazy(() => import('./market/MarketPage').then((m) => ({ default: m.MarketPage }))),
  ailu: lazy(() => import('./ailu/AiluPage').then((m) => ({ default: m.AiluPage }))),
  news: lazy(() => import('./news/NewsPage').then((m) => ({ default: m.NewsPage }))),
  sector: lazy(() => import('./sector/SectorPage').then((m) => ({ default: m.SectorPage }))),
  board: lazy(() => import('./board/BoardPage').then((m) => ({ default: m.BoardPage }))),
  strategies: lazy(() => import('./strategies/StrategiesPage').then((m) => ({ default: m.StrategiesPage }))),
  backtest: lazy(() => import('./backtest/BacktestPage').then((m) => ({ default: m.BacktestPage }))),
  live: lazy(() => import('./trading/LivePage').then((m) => ({ default: m.LivePage }))),
  orders: lazy(() => import('./trading/OrdersPage').then((m) => ({ default: m.OrdersPage }))),
  recon: lazy(() => import('./trading/ReconciliationPage').then((m) => ({ default: m.ReconciliationPage }))),
  runs: lazy(() => import('./trading/RunsPage').then((m) => ({ default: m.RunsPage }))),
  paper: lazy(() => import('./trading/PaperPage').then((m) => ({ default: m.PaperPage }))),
  dataov: lazy(() => import('./data/DataOverviewPage').then((m) => ({ default: m.DataOverviewPage }))),
  tables: lazy(() => import('./data/TablesPage').then((m) => ({ default: m.TablesPage }))),
  catalog: lazy(() => import('./data/CatalogPage').then((m) => ({ default: m.CatalogPage }))),
  quality: lazy(() => import('./data/QualityPage').then((m) => ({ default: m.QualityPage }))),
  services: lazy(() => import('./operations/ServicesPage').then((m) => ({ default: m.ServicesPage }))),
  nodes: lazy(() => import('./operations/NodesPage').then((m) => ({ default: m.NodesPage }))),
  releases: lazy(() => import('./operations/ReleasesPage').then((m) => ({ default: m.ReleasesPage }))),
}
