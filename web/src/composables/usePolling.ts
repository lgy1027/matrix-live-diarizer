import { onBeforeUnmount } from 'vue'

export interface PollingOptions {
  baseMs?: number
  maxMs?: number
  stepMs?: number
}

/**
 * Shared backoff polling helper that deduplicates in-flight requests and
 * pauses automatically while the document tab is hidden.
 */
export function usePolling(
  fn: () => Promise<boolean>,
  opts: PollingOptions = {},
) {
  const baseMs = opts.baseMs ?? 2500
  const maxMs = opts.maxMs ?? 8000
  const stepMs = opts.stepMs ?? 1000

  let timer: ReturnType<typeof setTimeout> | null = null
  let inFlight = false
  let unchanged = 0
  let active = false

  function clearTimer() {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  function scheduleNext() {
    clearTimer()
    if (!active) return
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') return
    const delay = Math.min(maxMs, baseMs + unchanged * stepMs)
    timer = setTimeout(() => {
      void tick()
    }, delay)
  }

  async function tick() {
    if (!active || inFlight) return
    inFlight = true
    try {
      const changed = await fn()
      unchanged = changed ? 0 : unchanged + 1
    } finally {
      inFlight = false
      scheduleNext()
    }
  }

  function onVisibilityChange() {
    if (!active || typeof document === 'undefined') return
    if (document.visibilityState === 'hidden') {
      clearTimer()
    } else if (timer === null) {
      void tick()
    }
  }

  function start() {
    if (active) {
      scheduleNext()
      return
    }
    active = true
    unchanged = 0
    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', onVisibilityChange)
    }
    scheduleNext()
  }

  function stop() {
    active = false
    clearTimer()
    if (typeof document !== 'undefined') {
      document.removeEventListener('visibilitychange', onVisibilityChange)
    }
  }

  function resetBackoff() {
    unchanged = 0
  }

  onBeforeUnmount(stop)

  return { start, stop, resetBackoff }
}
