import type { HTMLAttributes } from 'react'
import { Table } from 'antd'
import type { MarketCoverage } from '../../api/market'
import { int } from '../../page/format'
import { usePalette } from '../../theme/context'
import { StatusTag } from '../../ui/StatusTag'

const NAME = { SH: '沪市', SZ: '深市', BJ: '北交所' } as const

function Unknown() { return <span>未知</span> }
function at(v: string | null) { return v ? <span>{v.replace('T', ' ')}</span> : <Unknown /> }
function CoverageTableElement(props: HTMLAttributes<HTMLTableElement>) {
  return <table {...props} tabIndex={0} aria-label="各市场快照覆盖明细" />
}
const COVERAGE_TABLE_COMPONENTS = { table: CoverageTableElement }

/** 覆盖信息只照实展示；没有绑定或应有数未知时写明，绝不显示 0（#588）。 */
export function CoverageTable({ coverage, hasSnapshot }: { coverage: MarketCoverage | null; hasSnapshot: boolean }) {
  const p = usePalette()
  if (!hasSnapshot) return <div style={{ color: p.muted }}>无实时快照，无法判断覆盖是否完整。</div>
  if (!coverage) return <div style={{ color: p.warn }}>▲ 生产者未绑定覆盖信息，无法判断覆盖是否完整。</div>
  return (
    <>
      <div style={{ color: coverage.status === 'complete' ? p.muted : p.warn, margin: '4px 12px 8px', fontSize: 12 }}>
        {coverage.status === 'complete' ? '请求集合已覆盖；完整数据质量仍须独立验收。' : '▲ 覆盖不完整或范围待核验，温度只统计已返回有效报价的标的。'}
      </div>
      <Table size="small" pagination={false} rowKey="market" scroll={{ x: 'max-content' }}
        components={COVERAGE_TABLE_COMPONENTS}
        dataSource={coverage.by_market}
        columns={[
          { title: '市场', dataIndex: 'market', render: (m: keyof typeof NAME) => NAME[m] ?? m },
          { title: '应有', dataIndex: 'expected', align: 'right', render: (v: number | null) => int(v) ?? <Unknown /> },
          { title: '有效', dataIndex: 'valid', align: 'right', render: (v: number) => int(v) },
          { title: '缺失', dataIndex: 'missing', align: 'right', render: (v: number) => int(v) },
          { title: '无效', dataIndex: 'invalid', align: 'right', render: (v: number, r) => <span title={`其他交易日 ${r.other_session} · 停牌 ${r.suspended}（待核验，不计入无效）`}>{int(v)}</span> },
          { title: '源时间', key: 'src', render: (_, r) => <span style={{ color: p.muted, fontSize: 12 }}>{at(r.source_at_min)} 至 {at(r.source_at_max)}</span> },
          { title: '结论', key: 'verdict', render: (_, r) => <StatusTag s={r.missing || r.invalid ? 'warn' : r.expected == null ? 'idle' : 'ok'}
            text={r.missing || r.invalid ? '有缺口' : r.expected == null ? '应有未知' : '完整'} /> },
        ]} />
    </>
  )
}
