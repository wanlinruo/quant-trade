import { expect, test, type Page } from '@playwright/test'
import { mockApi } from './mocks'
import { BASELINE, PENDING, type Expect } from './prototype-baseline'

/**
 * 原型结构还原测试（#705）：在生产形状夹具上逐页比对区域、排布与元素。
 * 结构是否对齐以本测试为准；尺寸不要求像素级，同行宽度占比允许 ±0.06。
 */
test.beforeEach(async ({ page }) => { await mockApi(page) })

type Panel = { title: string; x: number; y: number; w: number; h: number; els: string[] }

async function inventory(page: Page) {
  return page.evaluate(() => {
    const txt = (el: Element | null) => ((el as HTMLElement | null)?.innerText ?? '').replace(/\s+/g, ' ').trim()
    const panels = [...document.querySelectorAll('section.qs-panel')].filter((s) => !s.parentElement?.closest('section.qs-panel')).map((s) => {
      const r = s.getBoundingClientRect()
      const els: string[] = []
      if (s.querySelector('canvas')) els.push('chart')
      if (s.querySelector('.ant-table')) els.push('table')
      if (s.querySelector('[data-missing="block"]')) els.push('missing-block')
      if (s.querySelector('svg[role="img"]')) els.push('spark')
      for (const t of s.querySelectorAll('table thead')) els.push('thead:' + [...t.querySelectorAll('th')].map(txt).filter(Boolean).join('|'))
      for (const g of s.querySelectorAll('.ant-segmented')) els.push('seg:' + [...g.querySelectorAll('.ant-segmented-item')].map(txt).join('/'))
      for (const g of s.querySelectorAll('.ant-tabs-nav')) els.push('tabs:' + [...g.querySelectorAll('.ant-tabs-tab')].map(txt).join('/'))
      for (const g of [s, ...s.querySelectorAll('[data-region]')]) if (g.getAttribute('data-region')) els.push('region:' + g.getAttribute('data-region'))
      return { title: txt(s.querySelector(':scope > header h3')), x: r.x, y: r.y, w: r.width, h: r.height, els }
    })
    const strips = [...document.querySelectorAll('[data-region]')].filter((x) => !x.closest('section.qs-panel')).map((x) => x.getAttribute('data-region'))
    return { panels, strips, kpis: document.querySelectorAll('[data-testid="hero-kpi"]').length, hero: !!document.querySelector('section.qs-hero') }
  })
}

function rowsOf(panels: Panel[]) {
  const rows: Panel[][] = []
  for (const p of [...panels].sort((a, b) => a.y - b.y || a.x - b.x)) {
    const row = rows.find((r) => Math.abs(r[0].y - p.y) < 8)
    if (row) row.push(p); else rows.push([p])
  }
  return rows.map((r) => r.sort((a, b) => a.x - b.x))
}

const matches = (t: string, e: Expect['title']) => typeof e === 'string' ? t === e : e.test(t)

function checkElement(p: Panel, spec: string): boolean {
  const [kind, arg] = [spec.split(':')[0], spec.slice(spec.indexOf(':') + 1)]
  if (spec === 'chart') return p.els.includes('chart') || p.els.includes('missing-block')
  if (spec === 'spark') return p.els.includes('spark') || p.els.includes('missing-block')
  if (spec === 'table') return p.els.includes('table')
  if (kind === 'table') return p.els.some((e) => e.startsWith('thead:') && arg.split('|').every((c) => e.slice(6).split('|').includes(c)))
  if (kind === 'seg') return p.els.some((e) => e.startsWith('seg:') && arg.split('/').every((c) => e.slice(4).split('/').some((x) => x.includes(c))))
  if (kind === 'tabs') return p.els.some((e) => e.startsWith('tabs:') && arg.split('/').every((c) => e.slice(5).split('/').some((x) => x.startsWith(c))))
  if (kind === 'region') return p.els.includes(`region:${arg}`)
  return false
}

for (const [name, base] of Object.entries(BASELINE)) {
  test(`${name} matches prototype structure`, async ({ page }) => {
    test.fail(PENDING.has(name), '整改中：结构尚未对齐原型（#705）')
    await page.setViewportSize({ width: 1600, height: 1000 })
    await page.goto(base.path)
    await page.waitForSelector('section.qs-panel')
    await page.waitForTimeout(600)
    const inv = await inventory(page)
    const problems: string[] = []
    if (name === 'live') {
      const chain = await page.locator('[data-region="topology"] b').allTextContents()
      expect(chain, '实盘委托链路顺序').toEqual(['live-core', 'Redis 隧道', '执行网关', 'QMT 执行器'])
      expect(chain, '委托链路不得包含行情节点').not.toContain('行情')
    }
    if (base.hero === null) { if (inv.hero) problems.push('原型没有结论条，生产有') }
    else if (inv.kpis !== base.hero) problems.push(`结论条 KPI ${inv.kpis} 格，原型 ${base.hero} 格`)
    for (const s of base.strips ?? []) if (!inv.strips.includes(s)) problems.push(`缺少区块 ${s}`)
    const rows = rowsOf(inv.panels)
    base.rows.forEach((want, i) => {
      const got = rows[i]
      if (!got) { problems.push(`第 ${i + 1} 行缺失：${want.map((x) => String(x.title)).join(' + ')}`); return }
      const total = got.reduce((a, x) => a + x.w, 0) + (got.length - 1) * 10
      if (got.length !== want.length) problems.push(`第 ${i + 1} 行 ${got.length} 个面板（${got.map((x) => x.title).join(' + ')}），原型 ${want.length} 个`)
      want.forEach((w, j) => {
        const g = got[j]; if (!g) return
        if (!matches(g.title, w.title)) problems.push(`第 ${i + 1} 行第 ${j + 1} 个标题「${g.title}」≠ 原型「${String(w.title)}」`)
        if (Math.abs(g.w / total - w.span) > 0.06) problems.push(`「${g.title}」宽度占比 ${(g.w / total).toFixed(2)}，原型 ${w.span.toFixed(2)}`)
        for (const e of w.el ?? []) if (!checkElement(g, e)) problems.push(`「${g.title}」缺少元素 ${e}（实际：${g.els.join('; ') || '无'}）`)
      })
    })
    if (rows.length > base.rows.length) problems.push(`多出 ${rows.length - base.rows.length} 行：${rows.slice(base.rows.length).map((r) => r.map((x) => x.title).join(' + ')).join(' / ')}`)
    expect(problems, `${name} 与原型结构差异`).toEqual([])
  })
}

for (const width of [390, 1280]) {
  test(`all prototype pages have no horizontal overflow at ${width}`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const bad: string[] = []
    for (const [name, base] of Object.entries(BASELINE)) {
      await page.goto(base.path)
      await page.waitForSelector('section.qs-panel')
      // 只判稳定后的布局：首帧样式挂载前的瞬时超宽不算，持续 2 秒仍超宽才记为溢出
      const over = () => page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
      let ov = await over()
      for (let waited = 0; ov > 0 && waited < 2000; waited += 200) { await page.waitForTimeout(200); ov = await over() }
      if (ov > 0) bad.push(`${name}: 超出 ${ov}px`)
    }
    expect(bad).toEqual([])
  })
}
