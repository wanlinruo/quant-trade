import { useEffect, useState } from 'react'

export interface PreviewInfo {
  mode: 'production-read-only-preview'
  candidate_sha: string | null
}

export async function fetchPreviewInfo(signal?: AbortSignal): Promise<PreviewInfo | null> {
  try {
    const response = await fetch('/healthz', { cache: 'no-store', signal })
    if (!response.ok) return null
    const body = await response.json() as Partial<PreviewInfo>
    if (body.mode !== 'production-read-only-preview') return null
    return { mode: body.mode, candidate_sha: typeof body.candidate_sha === 'string' ? body.candidate_sha : null }
  } catch (error) {
    if ((error as Error).name === 'AbortError') throw error
    return null
  }
}

export function usePreviewInfo(): PreviewInfo | null {
  const [info, setInfo] = useState<PreviewInfo | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    fetchPreviewInfo(controller.signal).then(setInfo, () => {})
    return () => controller.abort()
  }, [])
  return info
}
