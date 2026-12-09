import { onBeforeUnmount } from 'vue'
import { useAuthStore } from '../stores/auth'

export interface JobUpdateEvent {
  type: 'job_update'
  job_id: string
  meeting_id?: string
  status?: 'queued' | 'running' | 'completed' | 'failed' | 'cancelled'
  stage?: string
  progress?: number
}

/**
 * Subscribe to /v1/jobs/events via authenticated fetch SSE stream,
 * falling back to the provided callback if streaming is unavailable.
 */
export function useJobEvents(
  onUpdate: (event: JobUpdateEvent) => void,
  onFallback?: () => void,
) {
  const auth = useAuthStore()
  let controller: AbortController | null = null
  let active = false

  async function connect() {
    if (!active || typeof fetch === 'undefined') return
    controller?.abort()
    controller = new AbortController()
    const headers: Record<string, string> = {}
    if (auth.token) headers.Authorization = `Bearer ${auth.token}`

    try {
      const resp = await fetch('/v1/jobs/events', {
        headers,
        signal: controller.signal,
      })
      if (!resp.ok || !resp.body) {
        if (active) onFallback?.()
        return
      }
      const reader = resp.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      let currentEvent = ''
      while (active) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? ''
        for (const rawLine of lines) {
          const line = rawLine.replace(/\r$/, '')
          if (!line) {
            currentEvent = ''
            continue
          }
          if (line.startsWith('event:')) {
            currentEvent = line.slice(6).trim()
          } else if (line.startsWith('data:') && currentEvent === 'job_update') {
            try {
              const payload = JSON.parse(line.slice(5).trim()) as JobUpdateEvent
              onUpdate(payload)
            } catch {
              // ignore malformed SSE frame
            }
          }
        }
      }
      if (active) onFallback?.()
    } catch {
      if (active && !controller?.signal.aborted) {
        onFallback?.()
      }
    }
  }

  function start() {
    if (active) return
    active = true
    void connect()
  }

  function stop() {
    active = false
    controller?.abort()
    controller = null
  }

  onBeforeUnmount(stop)

  return { start, stop }
}
