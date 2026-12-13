const ok = (v: number | null | undefined): v is number => typeof v === 'number' && Number.isFinite(v)

/** 比例转百分比：0.623 → "62.3%"。 */
export function pct(v: number | null | undefined, digits = 1): string | null {
  return ok(v) ? `${(v * 100).toFixed(digits)}%` : null
}

/** 带符号百分比：0.0123 → "+1.23%"。 */
export function signedPct(v: number | null | undefined, digits = 2): string | null {
  if (!ok(v)) return null
  const s = (v * 100).toFixed(digits)
  return v > 0 ? `+${s}%` : `${s}%`
}

/** 统一带负号的最大回撤展示（#851）：0.236 或 -0.236 → "-23.60%"，0 → "0.00%"。 */
export function signedDrawdown(v: number | null | undefined, digits = 2): string | null {
  if (!ok(v)) return null
  if (v === 0) return `${(0).toFixed(digits)}%`
  return signedPct(-Math.abs(v), digits)
}

/** 元 → 亿元（取整）。 */
export function yi(v: number | null | undefined): string | null {
  return ok(v) ? `${Math.round(v / 1e8)} 亿` : null
}

/** 整数千分位。 */
export function int(v: number | null | undefined): string | null {
  return ok(v) ? Math.round(v).toLocaleString('en-US') : null
}

const HTML_ESCAPE: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

/** 转义 HTML 特殊字符，供 ECharts HTML tooltip 等字符串插值场景防止注入。 */
export function escapeHtml(raw: unknown): string {
  return String(raw ?? '').replace(/[&<>"']/g, (ch) => HTML_ESCAPE[ch])
}
