import { escapeHtml, int, pct, signedDrawdown, signedPct, yi } from './format'

test('formatters return null for null and keep sign', () => {
  expect(pct(null)).toBeNull(); expect(pct(0.623)).toBe('62.3%')
  expect(signedPct(null)).toBeNull(); expect(yi(null)).toBeNull(); expect(int(null)).toBeNull()
  expect(signedPct(0.0123)).toBe('+1.23%'); expect(signedPct(-0.005)).toBe('-0.50%')
  expect(signedDrawdown(0.236)).toBe('-23.60%')
  expect(signedDrawdown(-0.236)).toBe('-23.60%')
  expect(signedDrawdown(0)).toBe('0.00%')
  expect(signedDrawdown(null)).toBeNull()
  expect(signedDrawdown(Number.NaN)).toBeNull()
  expect(signedDrawdown(Number.POSITIVE_INFINITY)).toBeNull()
  expect(yi(123_400_000_000)).toBe('1234 亿'); expect(int(5441)).toBe('5,441')
  expect(pct(0)).toBe('0.0%'); expect(int(0)).toBe('0')
})

test('escapeHtml neutralizes HTML special characters and nullish values', () => {
  expect(escapeHtml('<img src=x onerror="alert(1)">')).toBe('&lt;img src=x onerror=&quot;alert(1)&quot;&gt;')
  expect(escapeHtml("A&B 'quote'")).toBe('A&amp;B &#39;quote&#39;')
  expect(escapeHtml(null)).toBe('')
  expect(escapeHtml(undefined)).toBe('')
  expect(escapeHtml(42)).toBe('42')
})
