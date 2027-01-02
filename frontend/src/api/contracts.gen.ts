// 由 scripts/gen_frontend_contracts.py 生成，勿手改。契约来源：src/qsys/webapp/contracts/

export interface AccountPoint {
  at: string
  total_value: number | null
  cash: number | null
  market_value: number | null
}

export interface AckInfo {
  by: string
  acked_at: string
  through: string
}

export interface AckResult {
  schema_version: 1
  ack: AckInfo
}

export interface AiluEquityPoint {
  session: string
  expanded_cum_return: number | null
  zt_only_cum_return: number | null
  bench_regime_cum_return: number | null
  bench_mkt_cum_return: number | null
}

export interface AiluFunnelStep {
  id: number
  step: string
  count: number
  pass_count: number
  drop_count: number
  desc: string
  rule: string
}

export interface AiluGateStatus {
  settled_days: number
  min_days: number
  closed_trades: number
  min_trades: number
  cum_return: number
  excess_vs_regime: number
  max_drawdown: number
  profit_factor: number
  win_rate: number
}

export interface AiluLedger {
  book: "expanded" | "zt_only"
  chain_verified: boolean
  chain_message: string
  total_trades: number
  open_count: number
  win_count: number
  loss_count: number
  trades: AiluTradeItem[]
}

export interface AiluLiveReconcile {
  live_selected: string[]
  settled_selected: string[]
  matched: boolean
  live_theme_source: string
}

export interface AiluOverview {
  schema_version: 2
  stage: "uninitialized" | "premarket_ready" | "intraday_live" | "settled" | "degraded"
  message: string
  book: "expanded" | "zt_only"
  session: string | null
  available_days: string[]
  frozen_at: string | null
  updated_at: string | null
  chain_verified: boolean
  chain_message: string
  theme_source: string
  degraded: boolean
  hot_threshold: number
  sentiment: AiluSentimentSummary
  funnel_steps: AiluFunnelStep[]
  top_themes: AiluThemeItem[]
  current_signals: AiluSignalItem[]
  all_pool: AiluSignalItem[]
  equity_curve: AiluEquityPoint[]
  gate: AiluGateStatus
  live_reconcile: AiluLiveReconcile | null
}

export interface AiluSentimentSummary {
  regime: "strong" | "neutral" | "frozen" | "unknown"
  max_exposure: number
  max_slots: number
  per_slot_budget: number
  n_zt: number
  n_zb: number
  n_dt: number
  zb_rate: number
}

export interface AiluSignalItem {
  symbol: string
  name: string
  stage_reached: number
  passed_final: boolean
  status: "buy" | "wait" | "drop"
  theme_code: string
  theme_name: string
  open_pct: number
  bid_amt_ratio_pct: number
  rel_slope: number | null
  rel_tail: number | null
  hot_num: number
  buy_price: number | null
  reason: string
  drop_note: string
}

export interface AiluThemeItem {
  code: string
  name: string
  score: number
  yiziban_count: number
  strong_count: number
  leader_text: string
}

export interface AiluTickPoint {
  t: string
  price: number
  vol: number
}

export interface AiluTickTrace {
  schema_version: 2
  book: "expanded" | "zt_only" | null
  session: string | null
  symbol: string
  name: string
  found: boolean
  points: AiluTickPoint[]
  brothers: string[]
}

export interface AiluTimelineStep {
  type: string
  time: string
  title: string
  tag: string
  desc: string
  pills: string[]
}

export interface AiluTradeItem {
  id: string
  book: "expanded" | "zt_only"
  state: "open" | "win" | "loss"
  state_label: string
  buy_date: string
  sell_date: string
  symbol: string
  name: string
  theme: string
  buy_price: number
  sell_price: number
  qty: number
  hold_days: number
  net_ret: number
  pnl_rmb: number
  exit_reason: string
  snapshot_hash: string
  timeline: AiluTimelineStep[]
}

export interface AlertCenter {
  schema_version: 1
  enabled: true
  state: "ok" | "warning" | "critical" | "unknown"
  day: string
  window_start: string
  window_end: string
  unhandled: number | null
  unhandled_critical: number | null
  acknowledged: number | null
  notices: number | null
  items: AlertItem[]
  trend: AlertTrendDay[]
  missing: Record<string, string>
}

export interface AlertDetail {
  schema_version: 1
  enabled: true
  item: AlertItem
  events: AlertEventInfo[]
}

export interface AlertEventInfo {
  event_id: string
  occurred_at: string
  severity: "INFO" | "WARNING" | "CRITICAL"
  state: "firing" | "resolved" | "notice"
  title: string
  detail: string
  evidence: Record<string, JsonValue>
  delivered: number
  failed: string[]
}

export interface AlertItem {
  key: string
  subject: string
  source: string
  kind: "incident" | "notice" | "unregistered"
  severity: "INFO" | "WARNING" | "CRITICAL"
  status: "unhandled" | "acknowledged" | "resolved" | "notice"
  first_at: string
  last_at: string
  resolved_at: string | null
  count: number
  title: string
  detail: string
  description: string | null
  ack: AckInfo | null
}

export interface AlertTrendDay {
  day: string
  critical: number
  warning: number
  info: number
  resolved: number
}

export interface AlertsDisabled {
  schema_version: 1
  enabled: false
}

export interface Article {
  link: string
  title: string
  category: "政策" | "监管" | "产业" | "公司" | "机构" | "宏观" | "海外" | "公共事件"
  stage: "传闻" | "官方回应" | "征求意见" | "正式发布" | "细则" | "执行" | "数据发布" | "解读" | "日程" | "政策索引"
  published: string
  revised: string | null
  scheduled: string | null
  important_reason: string | null
  topics: string[]
  symbols: string[]
  upstream: string | null
  downstream: string | null
  withdrawn: boolean
}

export interface ArtifactInfo {
  path: string
  bytes: number | null
  sha256: string | null
}

export interface BacktestCoverage {
  checkpoint_requires_minute: boolean
  dynamic_param: string | null
  non_checkpoint_values: string[]
  minute_start: string | null
  minute_end: string | null
  unavailable_reason: string | null
}

export interface BacktestJobInfo {
  id: string
  strategy_name: string
  status: string
  progress: number
  total: number
  percent: number
  current_session: string | null
  error: string | null
  config: Record<string, JsonValue>
}

export interface BacktestList {
  schema_version: 1
  enabled: true
  rows: BacktestRow[]
}

export interface BacktestPending {
  schema_version: 1
  enabled: true
  report: false
  strategy_id: string
  job: BacktestJobInfo
  log_tail: string
}

export interface BacktestReport {
  schema_version: 1
  enabled: true
  report: true
  name: string
  strategy_id: string | null
  job: BacktestJobInfo | null
  summary: RunSummary
  metrics: Record<string, number>
  series: ReturnPoint[]
  episodes: Episode[]
  monthly: MonthReturn[]
  fills: (Record<string, string | number | boolean | null>)[]
  fills_total: number
  lots: (Record<string, string | number | boolean | null>)[] | null
  lots_total: number
  rejects: (Record<string, string | number | boolean | null>)[]
  files: RunFileInfo[]
  warnings: string[]
}

export interface BacktestRow {
  entry_fill_mode: string | null
  execution_model: string | null
  id: string
  strategy: string
  strategy_id: string | null
  start: string | null
  end: string | null
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  duration_seconds: number | null
  status: string
  cost_model: string | null
  total_return: number | null
  benchmark_return: number | null
  max_drawdown: number | null
  sharpe: number | null
  has_report: boolean
  source: "web" | "cli"
  progress: number | null
  total: number | null
  current_session: string | null
  version_id: string | null
  benchmark: string | null
}

export interface Board {
  schema_version: 1
  available: true
  message: string
  day: string
  days: string[]
  mode: "live" | "final" | "history"
  provisional: boolean
  is_replay: boolean
  reconciled: boolean
  at: string | null
  times: string[]
  meta: BoardMeta
  sentiment: BoardSentiment | null
  columns: BoardColumn[]
  rows: LadderRow[]
  cards: Record<string, BoardCard>
  compare: CompareGroup[]
  compare_unknown: number
  shadow: BoardShadow | null
  timeline: BoardEvent[]
  curves: ConceptCurve[]
  mismatch_count: number
  mismatches: BoardMismatch[]
  effect: MoneyEffect | null
  layers: LayerRow[]
  schedule: MarketSchedule | null
  errors: Record<string, "读取失败">
}

export interface BoardCard {
  symbol: string
  name: string
  status: "sealed" | "unknown" | "broken" | "touched" | "rush"
  column: string | null
  height: number | null
  prev_height: number | null
  first_seal: string | null
  open_times: number
  resealed: boolean
  pct: number | null
  is_st: boolean | null
  is_bj: boolean
  entered_at: string
  reason: string
  diffs: Record<string, string | number | null>
}

export interface BoardColumn {
  code: string
  name: string
  sealed_count: number | null
  first_seal: string | null
  gradient: Record<string, number>
}

export interface BoardEvent {
  at: string
  symbol: string
  name: string
  kind: string
  detail: string
}

export interface BoardMeta {
  prev_day: string | null
  concept_fetched_at: string | null
  concept_error: string | null
  st_published: boolean
  heights_error: string | null
  compacted_at: string | null
  compact_error: string | null
  reconciled_at: string | null
  reconcile_error: string | null
  has_raw: boolean
}

export interface BoardMismatch {
  symbol: string
  name: string
  field: string
  observed: string | number | null
  direct: string | number | null
  in_cards: boolean
}

export interface BoardRelay {
  schema_version: 1
  available: boolean
  message: string
  days: RelayDay[]
}

export interface BoardSentiment {
  published_at: string
  quotes: number
  sealed: number
  limit_down: number
  touched: number
  broken: number
  seal_rate: number | null
  max_height: number | null
  promote_1_2: [number | null, number | null]
  promote_2_3: [number | null, number | null]
  promote_3_up: [number | null, number | null]
  rushing: number
  missing_limit: number
  seal_unknown: number
}

export interface BoardSentimentLatest {
  schema_version: 1
  available: boolean
  message: string
  day: string | null
  mode: "live" | "final" | "history" | null
  sentiment: BoardSentiment | null
}

export interface BoardSeries {
  schema_version: 1
  available: boolean
  message: string
  symbol: string
  name: string
  limit_up: number | null
  prev_close: number | null
  first_seal: string | null
  points: BoardSeriesPoint[]
  events: BoardSeriesEvent[]
}

export interface BoardSeriesEvent {
  at: string
  kind: string
  detail: string
}

export interface BoardSeriesPoint {
  at: string
  price: number
  volume: number | null
}

export interface BoardShadow {
  state: string
  message: string
  prediction_date: string | null
  model_version: string | null
  precision_at_20: number | null
  scored: number
  hits: number | null
}

export interface BoardUnavailable {
  schema_version: 1
  available: false
  message: string
  day: string | null
  days: string[]
}

export interface Cancelled {
  schema_version: 1
  status: "cancelled" | "cancellation-requested"
}

export interface CatalogSummary {
  total: number
  by_kind: Record<string, number>
  covered: number
  pending: number
  passed: number
  failed: number
  known_issue: number
  unverified: number
  uncovered: number
  unknown: number
  latest_run: string | null
}

export interface CompanyEvents {
  schema_version: 1
  created: string
  batches: EventBatch[]
  scan: MoveScan | null
  scan_error: string | null
}

export interface CompareGroup {
  level: number
  items: CompareItem[]
  promoted: number
}

export interface CompareItem {
  symbol: string
  name: string
  pct: number | null
  column: string | null
  status: "promoted" | "broken" | "rush" | "limit_down" | "unknown" | "missed"
  first_seal: string | null
  open_times: number | null
  prediction: number | null
}

export interface ComponentRelease {
  id: string
  label: string
  current_sha: string | null
  rollback_sha: string | null
  released_at: string | null
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  three_way_consistent: boolean | null
  workflow_id: string | null
  deployment_id: string | null
  record_id: string | null
  steps: ReleaseStep[]
  pr_number: number | null
  retained_releases: number | null
}

export interface ConceptCurve {
  code: string
  name: string
  points: [string, number][]
}

export interface Coverage {
  rows: number
  symbols: number
  first_dt: string | null
  last_dt: string | null
  measured_at: string | null
}

export interface Created {
  schema_version: 1
  id: string
}

export interface DataArrival {
  schema_version: 1
  available: boolean
  message: string
  session: string | null
  expected: number
  arrived: number
  latest: TableArrival | null
  tables: TableArrival[]
}

export interface DataDisabled {
  schema_version: 1
  enabled: false
}

export interface DataOverview {
  schema_version: 1
  enabled: true
  tables: OverviewTable[]
  domains: DomainSummary[]
  lineage: Lineage
  rule_count: number
}

export interface DataTableDetail {
  schema_version: 1
  enabled: true
  row: DataTableRow
  contract: DatasetContract
  sources: SourceRef[]
  root_sources: SourceRef[]
  dimensions: Record<string, "red" | "yellow" | "green" | "gray">
  reasons: HealthReasonInfo[]
  evidence: Record<string, JsonValue>[]
  upstream: DependencyInfo[]
  downstream: DependencyInfo[]
  fields: FieldInfo[]
  rules: string[]
}

export interface DataTableList {
  schema_version: 1
  enabled: true
  rows: DataTableRow[]
}

export interface DataTableRow {
  id: string
  name: string
  layer: string
  domain: DomainRef
  status: "red" | "yellow" | "green" | "gray"
  purpose: string
  grain: string
  coverage: Coverage | null
  coverage_state: "ready" | "pending" | "failed" | "none"
  has_time_column: boolean | null
}

export interface DatasetContract {
  id: string
  name: string
  purpose: string
  layer: string
  role: string
  status: string
  grain: string
  primary_key: string[]
  time_columns: string[]
  partition_keys: string[]
  sort_keys: string[]
  schema_id: string | null
  schema_version: number
  compatibility: string
  builder: string
  update_mode: string
  finalized_at: string
  lifecycle: string
  sources: string[]
  consumers: string[]
  health_policy: string | null
  domain: DomainRef
  physical: boolean
}

export interface DependencyInfo {
  upstream: string
  downstream: string
  kind: string
  join_keys: [string, string][]
  cardinality: string
  requirement: string
  allowed_lag: string
  metrics: string[]
  health_policy: string | null
  note: string
}

export interface DirectLineage {
  source_id: string
  provider: string | null
  api: string | null
  field: string
  multiplier: number
}

export interface DiskInfo {
  id: string
  label: string
  mount: string
  free_bytes: number | null
  total_bytes: number | null
  fail_below_bytes: number | null
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  used_bytes: number | null
}

export interface DomainRef {
  code: string
  unclassified_reason: string | null
}

export interface DomainSummary {
  domain: DomainRef
  tables: number
  sources: number
  status_counts: Record<string, number>
}

export interface DragonEntry {
  symbol: string
  name: string
  reason: string
  period: "单日" | "多日" | "分类披露" | "待核"
  buy: string | null
  sell: string | null
  seats: DragonSeat[]
}

export interface DragonName {
  name: string
  orgs: string[]
}

export interface DragonReport {
  schema_version: 1
  created: string
  session: string
  start: string
  fingerprint: string
  entries: DragonEntry[]
  directory: DragonName[]
  windows: DragonWindow[]
}

export interface DragonSeat {
  side: "0" | "1"
  exalter: string
  buy: string | null
  sell: string | null
}

export interface DragonWindow {
  length: 5 | 10 | 20
  cutoff: string
  eligible: number
  valid: number
  starts: number
  symbols: number
  average: number | null
  middle: number | null
  index_mean: number | null
  wins: number | null
}

export interface EffectItem {
  symbol: string
  name: string
  pct: number | null
  status: "promoted" | "broken" | "rush" | "limit_down" | "unknown" | "missed"
}

export interface Episode {
  peak_date: string
  trough_date: string
  recovery_date: string | null
  depth: number
}

export interface EquityPoint {
  day: string
  total_value: number | null
}

export interface ErrorBody {
  error: ErrorDetail
}

export interface ErrorDetail {
  code: string
  message: string
}

export interface EventBatch {
  source: "stk_holdertrade" | "share_float" | "repurchase" | "forecast" | "express"
  label: string
  announced: string
  error: string | null
  received: string | null
  changed: string | null
  revision: number
  fingerprint: string | null
  rejected: number
  items: EventGroup[]
}

export interface EventGroup {
  symbol: string
  kind: string
  stage: string
  action: string | null
  period: string | null
  count: number
  fingerprint: string
}

export interface EventWatch {
  symbol: string
  benchmark: string
  windows: Window[]
  usable: number
  clues: string[]
  up: number
  down: number
  required: number
}

export interface ExchangeCoverage {
  market: "SH" | "SZ" | "BJ"
  expected: number
  received: number
  valid: number
  suspended: number
  missing: number
  invalid: number
  other_session: number
  missing_samples: string[]
  source_at_min: string | null
  source_at_max: string | null
}

export interface FieldCounts {
  total: number
  passed: number
  blocking: number
  warning: number
}

export interface FieldInfo {
  name: string
  type: string
  meaning: string | null
}

export interface HealthReasonInfo {
  code: string
  message: string
  dimension: "freshness" | "completeness" | "structure" | "validity" | "lineage" | null
  check_id: string | null
}

export interface HoldingSymbols {
  schema_version: 1
  enabled: true
  at: string
  valid_for_ms: number
  symbols: string[]
}

export interface IndexIntraday {
  symbol: string
  name: string
  session: string
  interval_seconds: number
  prev_close: number | null
  points: IndexPoint[]
}

export interface IndexPoint {
  at: string
  price: number
  change_pct: number
}

export interface IndexQuote {
  symbol: string
  name: string
  price: number
  change_pct: number
  amount: number
}

export type JsonValue = unknown

export interface KillEventInfo {
  observed_at: string
  source: "redis" | "linux_local" | "windows_gateway"
  state: "engaged" | "clear" | "unknown"
  reason: string | null
  stamp: string | null
  baseline: boolean
}

export interface KillReviewInfo {
  reviewed_at: string
  overall: "ready" | "blocked" | "needs_confirmation"
  engaged: boolean
  stale: boolean
  items: KillReviewItemInfo[]
}

export interface KillReviewItemInfo {
  id: string
  label: string
  state: "pass" | "fail" | "unknown" | "confirm" | "info"
  detail: string
  observed: Record<string, JsonValue>
}

export interface KillSource {
  id: string
  name: string
  state: string
  reason: string
  recorded_at: string | null
}

export interface KillStatus {
  state: "stopped" | "clear" | "unknown"
  label: string
  message: string
  sources: KillSource[]
}

export interface KplCandidate {
  symbol: string
  status: "buy" | "wait" | "drop"
  stage_reached: number
  theme_code: string
  theme_name: string
  reason: string
  open_pct: number | null
  bid_amt_ratio_pct: number | null
  rel_slope: number | null
  rel_tail: number | null
}

export interface KplLeader {
  symbol: string
  code: string
  change: number
  edge: number
}

export interface KplMetric {
  name: string | null
  day_change: number | null
  recent: number | null
  amount: number | null
  rank: number | null
}

export interface KplMinute {
  clock: string
  price: number | null
  amount: number | null
}

export interface KplPoint {
  clock: string
  seen: number | null
  rise: number | null
  fall: number | null
  locked: boolean | null
  sectors: KplSector[]
  leaders: KplLeader[] | null
  cap: number[] | null
}

export interface KplReview {
  source: "盘后分钟重建 · 非实收"
  total: number
  points: KplPoint[]
  metrics: Record<string, KplMetric>
}

export interface KplSector {
  code: string
  name: string
  size: number
  seen: number
  rise: number
  strong: boolean | null
}

export interface KplShadowBalance {
  cash: number
  market_value: number
  total_equity: number
  cum_return: number
  settled_days: number
  closed_trades: number
  positions: KplShadowPosition[]
}

export interface KplShadowPosition {
  symbol: string
  buy_date: string
  qty: number
  avg_cost: number
  last_price: number
  market_value: number
}

export interface KplTail {
  generated_at: string
  state: "冻结缺证" | "门禁拦截" | "终筛未决" | "部分缺证" | "完成"
  selected: string[] | null
  rows: KplTailRow[]
  freeze_gaps: number
  fade: ("Y" | "N" | "?")[]
}

export interface KplTailRow {
  symbol: string
  tags: boolean[]
  sector: string
  status: "门禁拦截" | "微观缺证" | "微观淘汰" | "主线缺证" | "主线淘汰" | "终筛缺证" | "终筛淘汰" | "入选"
  main: string | null
  gap: string | null
}

export interface KplTrace {
  source: "盘后分钟重建 · 非实收"
  session: string
  cutoff: string
  book: "expanded" | "zt_only"
  symbol: string
  minutes: KplMinute[] | null
}

export interface KplWorkbench {
  schema_version: 1
  session: string
  cutoff: string
  book: "expanded" | "zt_only"
  stage: "missing" | "premarket" | "intraday" | "radar"
  message: string
  frozen_at: string | null
  prev_day: string | null
  sentiment: AiluSentimentSummary | null
  pool: string[] | null
  recorded_at: string | null
  candidates: KplCandidate[] | null
  themes: AiluThemeItem[] | null
  funnel: number[] | null
  review: KplReview | null
  tail: KplTail | null
  shadow_balance: KplShadowBalance | null
}

export interface LadderRow {
  key: string
  label: string
  yesterday: number | null
  cells: Record<string, string[]>
}

export interface LayerRow {
  level: number
  total: number
  promoted: number
  broken: number
  break_up: number
  break_down: number
  limit_down: number
  unknown: number
  no_quote: number
  rate: number | null
  prev_rate: number | null
  avg_pct: number | null
}

export interface LimitCheck {
  session: string
  checked_at: string | null
  checked: number
  mismatched: number
  unbounded_equivalent: number
  missing_in_qmt: number
  samples: LimitCheckSample[]
  missing_samples: LimitCheckSample[]
  missing_in_roster: string[] | null
  missing_outside_roster: string[] | null
  missing_split_complete: boolean | null
}

export interface LimitCheckSample {
  symbol: string
  tushare: LimitPair | null
  qmt: LimitPair | null
}

export interface LimitPair {
  up: number | null
  down: number | null
}

export interface Lineage {
  nodes: LineageNode[]
  edges: LineageEdge[]
}

export interface LineageEdge {
  source: string
  target: string
}

export interface LineageNode {
  id: string
  label: string
  kind: string
  ref: string | null
  status: "red" | "yellow" | "green" | "gray" | null
}

export interface LinkEvent {
  at: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  detail: string
}

export interface LinkInfo {
  id: string
  label: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  last_ok_at: string | null
  latency_ms: MetricPoint[]
  last_error: string | null
  series_label: string | null
  direction: string | null
  note: string | null
  method: string | null
  last_check_at: string | null
  events: LinkEvent[]
}

export interface LiveMarket {
  available: boolean
  stale: boolean
  snapshot: MarketSnapshot | null
}

export interface LivePosture {
  state: "trading" | "reduce_only" | "unknown"
  label: string
}

export interface LiveTradingOverview {
  schema_version: 1
  enabled: true
  historical: boolean
  day: TradingDayInfo
  posture: "trading" | "reduce_only" | "closed" | "unknown"
  posture_label: string
  observation: MoneyObservation
  positions: TradingPosition[]
  heartbeats: TradingHeartbeat[]
  kill: KillStatus
  risks: RiskLimit[]
  equity: EquityPoint[]
  intraday: AccountPoint[] | null
  order_count: number | null
  link_faults: number | null
  missing: Record<string, string>
}

export interface MarketCoverage {
  status: "complete" | "incomplete" | "unknown"
  universe_source: string | null
  universe_session: string | null
  expected: number | null
  excluded_non_a: number | null
  invalid_identity_count: number | null
  unexpected_count: number | null
  by_market: ExchangeCoverage[]
}

export interface MarketDisabled {
  schema_version: 1
  enabled: false
}

export interface MarketOverview {
  schema_version: 1
  enabled: true
  live: LiveMarket | null
  schedule: MarketSchedule | null
  limit_check: LimitCheck | null
  regime: RegimeDay[] | null
  index_intraday: IndexIntraday | null
  missing: Record<string, string>
  errors: Record<string, "读取失败">
}

export interface MarketSchedule {
  checked_at: string
  is_trading_day: boolean
  is_open: boolean
  next_open_at: string | null
}

export interface MarketSnapshot {
  session: string
  published_at: string
  indices: IndexQuote[]
  valid_stock_count: number
  advance_count: number
  decline_count: number
  flat_count: number
  limit_up_count: number
  limit_down_count: number
  touched_limit_up_count: number
  broken_board_count: number
  broken_board_rate: number | null
  seal_rate: number | null
  market_advance_ratio: number
  market_median_return_1d: number
  market_total_money: number
  limit_price_missing_count: number
  limit_up_unknown_count: number | null
  limit_down_unknown_count: number | null
  coverage: MarketCoverage | null
  return_distribution: ReturnDistribution | null
}

export interface MetricCheckRow {
  run_id: string
  checked_at: string | null
  metric_id: string
  check_id: string
  category: string | null
  scope_start: string | null
  scope_end: string | null
  passed: boolean | null
  severity: string | null
  known_issue: string | null
  violations: number | null
  checked_rows: number | null
  detail: string | null
  sample_file: string | null
}

export interface MetricDetail {
  schema_version: 1
  enabled: true
  row: MetricRow
  upstream: string[]
  downstream: string[]
  ext_consumers: string[]
  formula: string | null
  params: Record<string, JsonValue>
  checks: MetricCheckRow[]
  history: MetricCheckRow[]
  evidence: MetricEvidence[]
}

export interface MetricEvidence {
  metric_id: string
  symbol: string | null
  dt: string | null
  our_value: string | null
  reference_value: string | null
  reference_source: string | null
  verdict: string | null
  checked_by: string | null
  checked_at: string | null
  note: string | null
}

export interface MetricList {
  schema_version: 1
  enabled: true
  summary: CatalogSummary
  rows: MetricRow[]
  datasets: string[]
  kinds: string[]
}

export interface MetricPoint {
  at: string
  value: number | null
}

export interface MetricRow {
  id: string
  dataset: string
  column: string
  kind: string
  validity: string
  meaning: string | null
  direct: DirectLineage | null
  roots: string[]
  status: "failed" | "unknown" | "uncovered" | "unverified" | "known_issue" | "ok"
  issues: string[]
  last_checked_at: string | null
}

export interface MoneyEffect {
  total: number
  priced: number
  no_quote: number
  avg_pct: number | null
  red_rate: number | null
  multi_avg_pct: number | null
  big_loss: number
  top_level: number
  top_items: EffectItem[]
}

export interface MoneyObservation {
  at: string | null
  cash: number | null
  market_value: number | null
  total_value: number | null
  return_ratio: null
}

export interface MonthReturn {
  month: string
  value: number | null
}

export interface MoveScan {
  session: string
  covered: number
  incomplete: number
  watches: EventWatch[]
}

export interface NewsEdition {
  source: string
  channel: "release" | "analysis" | "fed" | "gov" | "bcreg" | "enforcement" | "manual"
  revision: number
  raw_time: string | null
  first_received: string
  received: string
  available: string
  article: Article | null
}

export interface NewsHealth {
  seven_days: NewsStats | null
  channel: "release" | "analysis" | "fed" | "gov" | "bcreg" | "enforcement" | "manual"
  attempted: string
  success: string | null
  state: "ok" | "error" | "stale"
}

export interface NewsStats {
  cycles: number
  completed: number
  succeeded: number
  retries: number
  added: number
  duplicates: number
  median_cycle_ms: number | null
}

export interface NewsUnavailable {
  schema_version: 1
  reason: string
}

export interface NewsView {
  schema_version: 1
  day: string | null
  as_of: string
  items: NewsEdition[]
  calendar: NewsEdition[]
  health: NewsHealth[]
  truncated: boolean
}

export interface NodeInfo {
  id: string
  label: string
  platform: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  cpu: MetricPoint[]
  memory: MetricPoint[]
  io: MetricPoint[]
  disks: DiskInfo[]
}

export interface NodesView {
  schema_version: 1
  enabled: true
  captured_at: string
  ttl_seconds: number
  stale: boolean
  nodes: NodeInfo[]
  links: LinkInfo[]
  processes: ProcessInfo[]
  security: SecurityCheck[]
  missing: Record<string, string>
}

export interface OperationsDisabled {
  schema_version: 1
  enabled: false
}

export interface OrderStage {
  state: string
  at: string | null
  detail: string | null
}

export interface OverviewTable {
  id: string
  name: string
  layer: string
  domain: DomainRef
  status: "red" | "yellow" | "green" | "gray"
  dimensions: Record<string, "red" | "yellow" | "green" | "gray">
  impact_tier: "live" | "paper" | "research" | "other"
  missing_dimensions: ("freshness" | "completeness" | "structure" | "validity" | "lineage")[]
  downstream_direct: string[]
  latest_evidence_at: string | null
}

export interface PaperAccountDetail {
  id: string
  name: string
  strategy_name: string
  version_id: string
  status: string
  activation_date: string
  error: string | null
  total_value: number | null
  return_ratio: number | null
  max_drawdown_ratio: number | null
  position_count: number | null
  recent_nav: number[]
  schema_version: 1
  enabled: true
  backtest_id: string
  strategy_id: string
  initial_cash: number
  cash: number
  notify_mask: string | null
  positions: Record<string, JsonValue>[]
  orders: Record<string, JsonValue>[]
  fills: Record<string, JsonValue>[]
  rejects: Record<string, JsonValue>[]
  events: Record<string, JsonValue>[]
  logs: Record<string, JsonValue>[]
  runs: StrategyRunInfo[]
  equity: PaperEquityPoint[]
  source_backtest: PaperBacktestPoint[]
  day: TradingDayInfo
  missing: Record<string, string>
  cost_assumption: string | null
  source_cost_assumption: string | null
}

export interface PaperAccountRow {
  id: string
  name: string
  strategy_name: string
  version_id: string
  status: string
  activation_date: string
  error: string | null
  total_value: number | null
  return_ratio: number | null
  max_drawdown_ratio: number | null
  position_count: number | null
  recent_nav: number[]
}

export interface PaperAccounts {
  schema_version: 1
  enabled: true
  accounts: PaperAccountRow[]
}

export interface PaperActionResult {
  schema_version: 1
  id: string
  status: string
  notify_mask: string | null
}

export interface PaperBacktestPoint {
  day: string
  total_value: number | null
  return_ratio: number | null
}

export interface PaperEquityPoint {
  at: string | null
  day: string
  total_value: number
  strategy_ratio: number | null
  benchmark_ratio: number | null
}

export interface ParameterSpec {
  name: string
  type: "int" | "float" | "bool" | "str"
  default: number | boolean | string | null
  label: string
  description: string
  minimum: number | null
  maximum: number | null
  choices: (number | boolean | string)[]
}

export interface ProcessInfo {
  id: string
  label: string
  node_id: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  pid: number | null
  restart_count: number | null
  identity: string | null
  resource_limit: string | null
  last_log: string | null
  memory_bytes: number | null
  started_at: string | null
  source: string | null
}

export interface QmtLink {
  id: string
  label: string
  state: "ok" | "warning" | "failed" | "unknown"
  last_ok_at: string | null
}

export interface QmtStatus {
  state: "ok" | "warning" | "failed" | "unknown"
  label: string
  captured_at: string
  links: QmtLink[]
}

export interface QualityRun {
  run_id: string
  checked_at: string | null
  fields: FieldCounts | null
  tables: Record<string, number> | null
  relations: Record<string, number> | null
  relations_required: Record<string, number> | null
}

export interface QualitySummary {
  schema_version: 1
  enabled: true
  runs: QualityRun[]
  warning_sources: WarningSource[]
  rules: RuleRow[]
}

export interface ReconCell {
  day: string
  layer: "cash" | "positions" | "orders"
  state: "consistent" | "inconsistent" | "unknown" | "not_applicable" | "not_started"
  at: string | null
  detail: string | null
  reason: string | null
  mismatch_count: number | null
}

export interface ReconciliationRecord {
  at: string | null
  layer: string
  mode: string
  consistent: boolean | null
  cash_diff: number | null
  mismatches: number | null
  detail: string
}

export interface RegimeDay {
  dt: string
  limit_up_count: number | null
  limit_down_count: number | null
  limit_up_down_ratio: number | null
  touched_limit_up_count: number | null
  broken_board_count: number | null
  broken_board_rate: number | null
  first_board_count: number | null
  market_advance_ratio: number | null
  market_median_return_1d: number | null
  market_total_money: number | null
  prior_limitup_nextday_return_mean: number | null
  prior_limitup_nextday_return_median: number | null
  valid_stock_count: number | null
  index_ma20_slope_5d: number | null
}

export interface RelayDay {
  day: string
  prev_day: string
  rates: RelayRate[]
  max_height: number | null
}

export interface RelayRate {
  level: number
  base: number | null
  promoted: number | null
  rate: number | null
}

export interface ReleaseEvent {
  id: string
  component_id: string
  at: string
  sha: string | null
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  current: boolean
  detail: string | null
  run_id: string | null
  steps: ReleaseStep[]
}

export interface ReleaseStep {
  id: string
  label: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  at: string | null
  detail: string | null
}

export interface ReleasesView {
  schema_version: 1
  enabled: true
  captured_at: string
  ttl_seconds: number
  stale: boolean
  main_sha: string | null
  consistent_components: number | null
  component_count: number | null
  components: ComponentRelease[]
  events: ReleaseEvent[]
  missing: Record<string, string>
  main_sha_at: string | null
  whitelist_consistent: boolean | null
  pending_prune: number | null
}

export interface ResearchDisabled {
  schema_version: 1
  enabled: false
}

export interface ResearchJob {
  id: string
  state: string
  detail: string
  task: string | null
  parameters: Record<string, JsonValue>
  timeout_seconds: number | null
  created_at: string | null
  code_sha: string | null
  snapshot_id: string | null
  snapshot_content_sha256: string | null
  artifacts: ArtifactInfo[]
}

export interface ResearchJobList {
  schema_version: 1
  enabled: true
  submission_enabled: boolean
  jobs: ResearchJob[]
}

export interface Resubmitted {
  schema_version: 1
  id: string
  resubmitted_from: string
}

export interface ReturnBin {
  kind: "limit_down" | "range" | "flat" | "limit_up"
  label: string
  lower: number | null
  upper: number | null
  lower_inclusive: boolean
  upper_inclusive: boolean
  count: number
}

export interface ReturnDistribution {
  sample_count: number
  bins: ReturnBin[]
}

export interface ReturnPoint {
  date: string
  strategy: number | null
  benchmark: number | null
  excess: number | null
  drawdown: number | null
}

export interface RiskLimit {
  id: string
  label: string
  value: number | null
  limit: number
  ratio: number | null
  unit: "ratio" | "yuan"
  state: "ok" | "warning" | "blocked" | "unknown"
}

export interface RuleDetail {
  schema_version: 1
  enabled: true
  id: string
  name: string
  category: string
  condition: string
  limitation: string
  implementation: string
  targets: string[]
  latest: RuleResult[]
  history: RuleResult[]
}

export interface RuleResult {
  run_id: string | null
  checked_at: string | null
  metric_id: string | null
  dataset_id: string | null
  upstream: string | null
  downstream: string | null
  check_id: string
  category: string | null
  dimension: string | null
  scope_start: string | null
  scope_end: string | null
  passed: boolean | null
  severity: string | null
  known_issue: string | null
  status: string | null
  evidence_at: string | null
  expires_at: string | null
  required: boolean | null
  violations: number | null
  checked_rows: number | null
  upstream_rows: number | null
  downstream_rows: number | null
  matched_rows: number | null
  orphan_rows: number | null
  detail: string | null
  input_version: string | null
  sample_file: string | null
}

export interface RuleRow {
  id: string
  name: string
  category: string
  scope: string
  known_issues: string[]
  upstream_self_consistency: boolean
  latest_status: "blocking" | "warning" | "unknown" | "passed"
}

export interface RunBinding {
  version_id: string | null
  paper_account_name: string | null
  release_sha: string | null
  released_at: string | null
  strategy_id: string | null
  strategy_name: string | null
}

export interface RunFileInfo {
  name: string
  size: number
}

export interface RunSummary {
  entry_fill_mode: string | null
  execution_model: string | null
  name: string
  run_id: string
  strategy: string
  start: string | null
  end: string | null
  initial_value: number | null
  total_value: number | null
  cumulative_return: number | null
  buys: number | null
  sells: number | null
  rejects: number | null
  closed_lots: number | null
  cost_model: string | null
  entry_fill: string | null
  strategy_version: string | null
  benchmark: string | null
  universe_size: number | null
  out_of_sample: string | null
  params: Record<string, JsonValue>
  generated_at: string | null
  source: "web" | "cli"
}

export interface SearchIndex {
  schema_version: 1
  items: SearchItem[]
  missing: Record<string, string>
}

export interface SearchItem {
  kind: "委托" | "服务" | "策略" | "数据表" | "指标" | "告警" | "节点"
  key: string
  label: string
  hint: string
  page: string
  params: Record<string, string>
}

export interface SectorConcept {
  rotation: SectorRotation | null
  code: string
  name: string
  members: number
  valid: number
  excluded: number
  missing: number
  advancing: number
  comparable: number | null
  metrics: SectorMetrics
  history: SectorPoint[]
  earliest: SectorLeaders
  highest: SectorLeaders
  largest: SectorLeaders
}

export interface SectorHistory {
  schema_version: 2
  requested: string
  days: string[]
  selected_day: string
  result: SectorResearch | SectorReviewed | SectorOfficial | SectorUnavailable
}

export interface SectorLeaders {
  symbols: string[]
  missing: string | null
}

export interface SectorMetrics {
  up: SectorValue | SectorMissing
  broken: SectorValue | SectorMissing
  highest: SectorValue | SectorMissing
  advance: SectorValue | SectorMissing
  change: SectorValue | SectorMissing
}

export interface SectorMissing {
  value: null
  rank: null
  missing: string
}

export interface SectorOfficial {
  schema_version: 1
  scope: "official"
  day: string
  version: string
  review: SectorReviewData
  published_at: string
  snapshot_sha256: string
}

export interface SectorPoint {
  day: string
  ratio: number | null
  available: true
}

export interface SectorResearch {
  schema_version: 1
  scope: "research"
  day: string
  version: string
  review: SectorReviewData
}

export interface SectorReviewData {
  day: string
  version: string
  headline: string
  summary: SectorSummary
  concepts: SectorConcept[]
  stocks: SectorStock[]
  reconciled_at: string
  reviewed_at: string | null
  checked_at: string
  differences: number
}

export interface SectorReviewed {
  schema_version: 2
  scope: "research"
  basis: "suspension_review"
  excluded_symbol: string
  day: string
  version: string
  review: SectorReviewData
}

export interface SectorRotation {
  common: number
  risingBoth: number
  turnedUp: number
  lostAdvance: number
}

export interface SectorStock {
  symbol: string
  name: string | null
  kind: "U" | "Z" | null
  firstSeal: string | null
  height: number | null
  opens: number | null
  amount: number | null
  concepts: string[]
}

export interface SectorSummary {
  withUp: number | null
  majority: number
  advancing: number
  valid: number
  ratio: number | null
  up: number
  broken: number
}

export interface SectorUnavailable {
  schema_version: 1
  scope: "unavailable"
  reason: string
}

export interface SectorValue {
  value: number
  rank: number
}

export interface SecurityCheck {
  id: string
  label: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  mismatches: string[]
  failed_logins_24h: number | null
  rejected_unauthenticated_24h: number | null
}

export interface ServiceCell {
  day: string
  state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  run_id: string | null
  detail: string | null
}

export interface ServiceDurationPoint {
  run_id: string
  started_at: string
  duration_seconds: number
}

export interface ServiceRow {
  id: string
  name: string
  kind: string
  cadence: string
  node: string
  schedule: string
  latest_state: "ok" | "warning" | "failed" | "running" | "fixed" | "paused" | "unknown" | "not_due"
  latest_at: string | null
  completion_ratio_30d: number | null
  duration_seconds: number | null
  average_duration_seconds: number | null
  duration_history: ServiceDurationPoint[]
  recent_runs: ServiceRunItem[]
  version: string | null
  cells: ServiceCell[]
}

export interface ServiceRunItem {
  run_id: string
  service_id: string
  session: string | null
  started_at: string
  finished_at: string | null
  state: string
  note: string
  error: string
  steps: ServiceStep[]
}

export interface ServiceStep {
  name: string
  state: string
  started_at: string | null
  finished_at: string | null
  detail: string
  affects_run: boolean
}

export interface ServicesView {
  schema_version: 2
  enabled: true
  selected_day: string
  days: string[]
  services: ServiceRow[]
  runs: ServiceRunItem[]
  missing: Record<string, string>
  trading_days: Record<string, boolean>
}

export interface ShellStatus {
  schema_version: 1
  checked_at: string
  kill: KillStatus
  live: LivePosture
  agent_heartbeat_at: string | null
  qmt: QmtStatus | null
  alerts_open: number | null
  missing: Record<string, string>
}

export interface SourceRef {
  kind: "source" | "table" | "note"
  id: string
  provider: string | null
  api: string | null
  status: "active" | "frozen" | "dead" | null
}

export interface StageVersionRef {
  label: string
  version_id: string
}

export interface StockDay {
  dt: string
  open: number
  high: number
  low: number
  close: number
  factor: number | null
  amount: number
  volume: number
  pre_close: number | null
  pct_change: number | null
  turnover_ratio: number | null
  market_cap: number | null
  pe_ttm: number | null
  pb: number | null
}

export interface StockLimit {
  kind: "U" | "Z"
  first: string | null
  height: number | null
  opens: number | null
}

export interface StockLookup {
  scope: "matches"
  day: string
  expires: string
  items: StockMatch[]
}

export interface StockMatch {
  symbol: string
  name: string
}

export interface StockPeer {
  symbol: string
  name: string
  change: number
  concepts: string[]
}

export interface StockResearch {
  schema_version: 1
  scope: "close"
  symbol: string
  day: string
  name: string | null
  checked: string
  status: string
  version: string | null
  daily: StockDay | null
  candles: StockDay[]
  minutes: [string, number, number][]
  amount_diff: number | null
  volume_diff: number | null
  flow: number | null
  buckets: (number | null)[]
  limit: StockLimit | null
  topics: StockTopic[]
  total: number | null
  peers: StockPeer[]
  news: [string, string][]
  disclosures: [string, string, string][]
  watch: EventWatch | null
  missing: Record<string, string>
}

export interface StockTopic {
  code: string
  name: string
  valid: number
  advancing: number
  up: number | null
  broken: number | null
  rank: number | null
}

export interface StockUnavailable {
  scope: "unavailable"
  reason: string
}

export interface StrategyDetail {
  id: string
  name: string
  updated_at: string | null
  version_id: string
  stage: "live" | "paper" | "backtest" | "draft"
  stage_label: string
  stage_detail: string
  in_use: boolean
  used_by: string[]
  paper_versions: StageVersionRef[]
  live_version_id: string | null
  latest_backtest: BacktestRow | null
  latest_backtest_nav: (number | null)[]
  research_0932_enabled: boolean
  schema_version: 1
  enabled: true
  core_label: string
  source: string
  parameters: ParameterSpec[]
  versions: StrategyVersion[]
  backtests: BacktestRow[]
  backtest_coverage: BacktestCoverage | null
}

export interface StrategyList {
  schema_version: 1
  enabled: true
  core_label: string
  templates: string[]
  strategies: StrategyRow[]
}

export interface StrategyRow {
  id: string
  name: string
  updated_at: string | null
  version_id: string
  stage: "live" | "paper" | "backtest" | "draft"
  stage_label: string
  stage_detail: string
  in_use: boolean
  used_by: string[]
  paper_versions: StageVersionRef[]
  live_version_id: string | null
  latest_backtest: BacktestRow | null
  latest_backtest_nav: (number | null)[]
}

export interface StrategyRunInfo {
  event_key: string
  phase: string
  scheduled_at: string | null
  started_at: string | null
  finished_at: string | null
  duration_ms: number
  status: "completed" | "failed"
  candidates: number | null
  routed: number | null
  passed: number | null
  orders: number
  rejects: number
  summary: string
  reasons: Record<string, number>
  note: string
  error: string
  event_status: string | null
  event_detail: string | null
  details: Record<string, JsonValue>[]
}

export interface StrategyVersion {
  id: string
  created_at: string | null
  used_by: string[]
}

export interface TableArrival {
  table: string
  services: string[]
  arrived_at: string | null
  by: string | null
  due_at: string | null
  state: "arrived" | "pending" | "overdue"
  reason: "arrived" | "pending" | "task_failed" | "monitoring_missing" | "evidence_missing" | null
}

export interface TableSample {
  schema_version: 1
  enabled: true
  available: boolean
  reason: "ok" | "logical_view" | "no_file" | "empty_file" | "read_failed"
  file: string | null
  row_group: number | null
  columns: string[]
  rows: Record<string, JsonValue>[]
  limit: number
}

export interface TodayConcern {
  id: string
  severity: "critical" | "warning" | "info" | "unknown"
  label: string
  detail: string | null
  page: string
  at: string | null
  source: string | null
  snapshot_at: string | null
  snapshot_note: string | null
}

export interface TodayDisabled {
  schema_version: 1
  enabled: false
}

export interface TodayEvent {
  event_key: string
  phase: string
  scheduled_at: string | null
  started_at: string | null
  finished_at: string | null
  state: "completed" | "failed"
  summary: string
  detail: string | null
}

export interface TodayKpis {
  account_total: number | null
  account_at: string | null
  index_name: string | null
  index_price: number | null
  index_change_ratio: number | null
  limit_up: number | null
  limit_down: number | null
  touched_limit_up: number | null
  broken_board: number | null
  limit_up_unknown: number | null
  seal_ratio: number | null
  broken_board_ratio: number | null
  link_max_age_seconds: number | null
  link_fresh: number | null
  link_total: number | null
}

export interface TodayLink {
  source: string
  points: TodayLinkPoint[]
}

export interface TodayLinkPoint {
  sampled_at: string
  age_seconds: number | null
  threshold_seconds: number | null
  fresh: boolean | null
}

export interface TodayPhase {
  id: string
  label: string
  time_label: string
  state: "ok" | "warning" | "failed" | "running" | "not_started" | "unknown" | "not_due"
  completed: number
  recorded: number
}

export interface TodaySentimentPoint {
  day: string
  limit_up: number | null
  limit_down: number | null
  broken_board_ratio: number | null
  prior_limitup_return_ratio: number | null
}

export interface TodayView {
  schema_version: 1
  enabled: true
  day: string
  days: string[]
  is_trading_day: boolean | null
  market_session: string | null
  market_published_at: string | null
  index_not_due: boolean
  state: "running" | "closed" | "reduce_only" | "waiting" | "unknown"
  title: string
  kill: KillStatus | null
  concerns: TodayConcern[]
  kpis: TodayKpis
  phases: TodayPhase[]
  events: TodayEvent[]
  links: TodayLink[]
  sentiment: TodaySentimentPoint[]
  index_intraday: IndexIntraday | null
  missing: Record<string, string>
}

export interface TradingDayInfo {
  selected: string | null
  available: string[]
}

export interface TradingDisabled {
  schema_version: 1
  enabled: false
}

export interface TradingFill {
  order_id: string
  symbol: string
  side: string
  qty: number
  price: number
  fee: number
  filled_at: string
  broker_order_id: string | null
  broker_trade_id: string | null
}

export interface TradingHeartbeat {
  source: string
  at: string | null
  age_seconds: number | null
  threshold_seconds: number | null
  fresh: boolean | null
  detail: string | null
  version: string | null
}

export interface TradingOrder {
  id: string
  event_key: string
  symbol: string
  side: string
  qty: number
  remaining_qty: number
  order_type: string
  limit_price: number | null
  status: string
  created_at: string
  updated_at: string | null
  broker_order_id: string | null
  broker_accepted_at: string | null
  unknown_no_retry: boolean
  stages: OrderStage[]
}

export interface TradingOrders {
  schema_version: 1
  enabled: true
  day: TradingDayInfo
  orders: TradingOrder[]
  fills: TradingFill[]
  rejects: TradingReject[]
  missing: Record<string, string>
}

export interface TradingPosition {
  symbol: string
  name: string | null
  total_qty: number
  available_qty: number
  avg_cost: number | null
  last_price: number | null
  market_value: number | null
  reserved_qty: number | null
  pre_close: number | null
  pre_close_day: string | null
}

export interface TradingReconciliation {
  schema_version: 1
  enabled: true
  day_scope: "historical" | "today" | "future"
  day: TradingDayInfo
  selected_layers: ReconCell[]
  heatmap: ReconCell[]
  records: ReconciliationRecord[]
  risks: RiskLimit[]
  kill: KillStatus
  review: KillReviewInfo | null
  kill_events: KillEventInfo[] | null
  missing: Record<string, string>
}

export interface TradingReject {
  order_id: string
  symbol: string
  side: string
  qty: number
  reason: string
  at: string
}

export interface TradingRuns {
  schema_version: 1
  enabled: true
  day: TradingDayInfo
  runs: StrategyRunInfo[]
  binding: RunBinding
  report_text: string | null
  missing: Record<string, string>
}

export interface WarningSample {
  metric_id: string
  check_id: string
  detail: string | null
  known_issue: string | null
}

export interface WarningSource {
  key: "upstream" | "registered" | "unclassified"
  issue: string | null
  count: number
  samples: WarningSample[]
}

export interface Window {
  span: number
  start: string
  points: number
  threshold: number
  hit: boolean
}
