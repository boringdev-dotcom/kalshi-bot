import { useCallback, useEffect, useRef, useState } from 'react'

/** Poll visible views without overlapping slow reads. A manual refresh or a successful
 * save supersedes outstanding reads, so an older result can't undo the latest edit. */
export function usePoll<T>(load: () => Promise<T>, ms: number, key: string) {
  const [result, setResult] = useState<{ key: string; data: T | null; error: string | null }>()
  const loadRef = useRef(load)
  loadRef.current = load
  const revision = useRef(0)
  const pending = useRef(false)

  const update = useCallback(
    (data: T) => {
      revision.current++
      pending.current = false
      setResult({ key, data, error: null })
    },
    [key],
  )

  const reload = useCallback(async () => {
    const request = ++revision.current
    pending.current = true
    try {
      const data = await loadRef.current()
      if (revision.current === request) update(data)
    } catch (e) {
      if (revision.current !== request) return
      pending.current = false
      const error = e instanceof Error ? e.message : 'Could not load data.'
      setResult((previous) => ({ key, data: previous?.key === key ? previous.data : null, error }))
    }
  }, [key, update])

  useEffect(() => {
    void reload()
    const refresh = () => {
      if (!pending.current && document.visibilityState === 'visible') void reload()
    }
    const timer = window.setInterval(refresh, ms)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      revision.current++
      window.clearInterval(timer)
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [ms, reload])

  const current = result?.key === key ? result : null
  return { data: current?.data ?? null, error: current?.error ?? null, reload, update }
}
