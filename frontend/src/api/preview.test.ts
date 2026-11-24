import { fetchPreviewInfo } from './preview'

afterEach(() => vi.unstubAllGlobals())

test('detects production read-only preview health metadata', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({
    status: 'ok', mode: 'production-read-only-preview', candidate_sha: 'a'.repeat(40),
  }), { status: 200 })))
  expect(await fetchPreviewInfo()).toEqual({
    mode: 'production-read-only-preview', candidate_sha: 'a'.repeat(40),
  })
})

test('ordinary production health is not treated as preview', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ status: 'ok' }), { status: 200 })))
  expect(await fetchPreviewInfo()).toBeNull()
})
