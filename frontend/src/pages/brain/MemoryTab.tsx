import clsx from 'clsx'
import { ChevronDown, Library, Pin, PinOff, Search, Trash2 } from 'lucide-react'
import { useEffect, useMemo, useRef, useState } from 'react'
import { api, ApiError } from '../../api'
import { Button, Card, Disclosure, Empty, Select, Skeleton, SimTag } from '../../components/ui'
import { pct, relTime } from '../../format'
import { useStore } from '../../store'
import type { Memory, MemoryKind } from '../../types'

const KINDS: MemoryKind[] = ['guidance', 'lesson', 'episode']

const kindMeta: Record<MemoryKind, { title: string; blurb: string }> = {
  guidance: { title: 'Your guidance', blurb: 'Things you told it. It checks these before every trade.' },
  lesson: { title: 'What it learned', blurb: 'Conclusions it drew from how trades turned out.' },
  episode: { title: 'Trade history', blurb: 'A short record of each trade and how it ended.' },
}

const EXAMPLES = [
  'In the 4th quarter I buy the under 10 to 12 points above the line.',
  'In a one-possession game with under two minutes left, get out. Fouls and overtime kill unders.',
  'Never risk more than $300 to make $20.',
  'Skip games where both teams are in the bonus early in the 4th.',
]

/** How well results have backed a memory up, in words. The numbers go in the tooltip. */
function standing(m: Memory): { word: string; className: string; title: string } {
  const total = m.support + m.against
  const title =
    total > 0
      ? `${m.support} ${m.support === 1 ? 'trade' : 'trades'} agreed, ${m.against} disagreed · confidence ${pct(m.confidence)} · weight ${pct(m.importance)}`
      : `No trade has tested this yet · weight ${pct(m.importance)}`
  if (total === 0) return { word: 'untested', className: 'text-dim', title }
  if (m.confidence >= 0.66) return { word: 'well supported', className: 'text-mint', title }
  if (m.confidence >= 0.4) return { word: 'mixed', className: 'text-gold', title }
  return { word: 'not holding up', className: 'text-coral', title }
}

function Teach({ onAdded }: { onAdded: (m: Memory) => void }) {
  const toast = useStore((s) => s.toast)
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const ref = useRef<HTMLTextAreaElement | null>(null)

  const submit = async () => {
    const t = text.trim()
    if (!t || busy) return
    setBusy(true)
    try {
      const m = await api.addGuidance(t)
      onAdded(m)
      setText('')
      const claude = useStore.getState().app?.health.anthropic
      toast(
        claude
          ? { level: 'success', title: 'Guidance saved', body: 'Check Activity for changes to the agent’s rules.' }
          : {
              level: 'warn',
              title: 'Guidance saved',
              body: 'Connect Claude to apply guidance automatically, or edit the NBA agent rules in Settings.',
            },
      )
    } catch (e) {
      toast({ level: 'error', title: 'Could not save that', body: e instanceof ApiError ? e.message : '' })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Disclosure className="surface inset" title="Add guidance">
      <p className="hint max-w-2xl">
        The agent pins your guidance in memory. When Claude is connected, it can use this to change trading rules.
      </p>
      <textarea
        ref={ref}
        value={text}
        onChange={(e) => setText(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) void submit()
        }}
        rows={3}
        placeholder="Describe a rule you want the agent to follow…"
        aria-label="Guidance for the agent"
        className="field mt-3 resize-y leading-relaxed"
      />
      <div className="mt-3 flex flex-wrap items-center justify-between gap-3">
        <span className="hidden text-xs text-dim sm:inline">⌘ or Ctrl + Enter also saves</span>
        <Button
          variant="primary"
          size="md"
          onClick={submit}
          loading={busy}
          disabled={!text.trim()}
          className="w-full sm:w-auto"
        >
          Save guidance
        </Button>
      </div>
      <Disclosure title="Example instructions" className="mt-4 border-t border-hair">
        <div className="mb-5 grid gap-2 sm:grid-cols-2">
          {EXAMPLES.map((ex) => (
            <button
              key={ex}
              type="button"
              title={ex}
              onClick={() => {
                setText(ex)
                ref.current?.focus()
              }}
              className="rounded-lg bg-ink-800 px-3 py-2 text-left text-[13px] text-mute transition-colors hover:bg-ink-700 hover:text-white"
            >
              {ex}
            </button>
          ))}
        </div>
      </Disclosure>
    </Disclosure>
  )
}

function MemoryRow({ m, onPin, onDelete }: { m: Memory; onPin: (m: Memory) => void; onDelete: (m: Memory) => void }) {
  const [open, setOpen] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const s = standing(m)

  return (
    <li className="border-b border-hair py-3.5 last:border-b-0">
      <button
        type="button"
        onClick={() => {
          setOpen(!open)
          setConfirm(false)
        }}
        aria-expanded={open}
        className="flex w-full items-start gap-3 rounded-lg text-left"
      >
        <span className="min-w-0 flex-1">
          <span className={clsx('block break-words text-sm leading-relaxed text-slate-100', !open && 'line-clamp-2')}>
            {m.text}
          </span>
          <span className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-dim">
            {m.pinned && (
              <span className="flex items-center gap-1 text-slate-300">
                <Pin size={11} /> Pinned
              </span>
            )}
            <span>{m.source === 'user' ? 'From you' : 'From the agent'}</span>
            <span>·</span>
            <span className={s.className} title={s.title}>
              {s.word}
            </span>
            <span>·</span>
            <span title={m.last_used_at ? `Last used ${relTime(m.last_used_at)}` : 'Not used yet'}>
              used {m.uses} {m.uses === 1 ? 'time' : 'times'}
            </span>
            <span>·</span>
            <span>{relTime(m.created_at)}</span>
            {m.simulated && <SimTag />}
          </span>
        </span>
        <ChevronDown size={16} className={clsx('mt-1 shrink-0 text-mute transition-transform', open && 'rotate-180')} />
      </button>
      {open && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          {m.tags.map((t) => (
            <span key={t} className="break-all text-xs text-dim">
              {t}
            </span>
          ))}
          <div className="ml-auto flex flex-wrap items-center gap-2">
            {confirm ? (
              <>
                <span className="text-[13px] text-mute">Forget this memory?</span>
                <Button variant="ghost" size="xs" onClick={() => setConfirm(false)}>
                  Cancel
                </Button>
                <Button variant="coral" size="xs" onClick={() => onDelete(m)}>
                  Forget
                </Button>
              </>
            ) : (
              <>
                <Button size="xs" onClick={() => onPin(m)}>
                  {m.pinned ? <PinOff size={14} /> : <Pin size={14} />}
                  {m.pinned ? 'Unpin' : 'Pin'}
                </Button>
                <Button variant="ghost" size="xs" onClick={() => setConfirm(true)}>
                  <Trash2 size={14} /> Forget
                </Button>
              </>
            )}
          </div>
        </div>
      )}
    </li>
  )
}

/** How many rows of a kind show before "Show all". Trade history gets long quickly. */
const PREVIEW = 8

type Filter = 'all' | MemoryKind

export default function MemoryTab() {
  const toast = useStore((s) => s.toast)
  const memoryEvents = useStore((s) => s.memoryEvents)
  const connected = useStore((s) => s.connected)
  const [items, setItems] = useState<Memory[] | null>(null)
  const [filter, setFilter] = useState<Filter>('all')
  const [q, setQ] = useState('')
  const [query, setQuery] = useState('')
  const [hideSim, setHideSim] = useState(false)
  const [expanded, setExpanded] = useState<Partial<Record<MemoryKind, boolean>>>({})

  useEffect(() => {
    const t = window.setTimeout(() => setQuery(q.trim()), 250)
    return () => window.clearTimeout(t)
  }, [q])

  useEffect(() => {
    let alive = true
    api
      .memory('', query)
      .then((list) => alive && Array.isArray(list) && setItems(list))
      .catch(() => alive && setItems((cur) => cur ?? []))
    return () => {
      alive = false
    }
  }, [query, connected])

  // Fold in memories pushed live over the socket (skip while a search is active).
  useEffect(() => {
    if (query || memoryEvents.length === 0) return
    setItems((cur) => {
      if (!cur) return cur
      const byId = new Map(cur.map((m) => [m.id, m]))
      const fresh: Memory[] = []
      for (const m of memoryEvents) {
        if (byId.has(m.id)) byId.set(m.id, m)
        else fresh.push(m)
      }
      if (fresh.length === 0 && memoryEvents.every((m) => cur.find((c) => c.id === m.id) === m)) return cur
      return [...fresh, ...cur.map((m) => byId.get(m.id) ?? m)]
    })
  }, [memoryEvents, query])

  const visible = useMemo(() => (items ?? []).filter((m) => !hideSim || !m.simulated), [items, hideSim])

  const byKind = useMemo(() => {
    const out: Record<MemoryKind, Memory[]> = { guidance: [], lesson: [], episode: [] }
    for (const m of visible) (out[m.kind] ?? out.episode).push(m)
    for (const k of KINDS) out[k] = [...out[k]].sort((a, b) => Number(b.pinned) - Number(a.pinned))
    return out
  }, [visible])

  const hasSim = (items ?? []).some((m) => m.simulated)
  const shownKinds = KINDS.filter((k) => (filter === 'all' ? byKind[k].length > 0 : k === filter))
  const nothing = shownKinds.every((k) => byKind[k].length === 0)

  const onPin = async (m: Memory) => {
    const next = { ...m, pinned: !m.pinned }
    setItems((cur) => cur?.map((x) => (x.id === m.id ? next : x)) ?? cur)
    try {
      const saved = await api.patchMemory(m.id, { pinned: next.pinned })
      setItems((cur) => cur?.map((x) => (x.id === m.id ? saved : x)) ?? cur)
    } catch (e) {
      setItems((cur) => cur?.map((x) => (x.id === m.id ? m : x)) ?? cur)
      toast({ level: 'error', title: 'Could not update that memory', body: e instanceof ApiError ? e.message : '' })
    }
  }

  const onDelete = async (m: Memory) => {
    const before = items
    setItems((cur) => cur?.filter((x) => x.id !== m.id) ?? cur)
    try {
      await api.deleteMemory(m.id)
    } catch (e) {
      setItems(before)
      toast({ level: 'error', title: 'Could not forget that', body: e instanceof ApiError ? e.message : '' })
    }
  }

  const filters: { value: Filter; label: string; count: number }[] = [
    { value: 'all', label: 'All memories', count: visible.length },
    ...KINDS.map((k) => ({ value: k as Filter, label: kindMeta[k].title, count: byKind[k].length })),
  ]

  return (
    <div className="space-y-5">
      <h2 className="h-section">Memory</h2>
      <Teach
        onAdded={(m) => {
          setFilter('all')
          setQ('')
          setItems((cur) => [m, ...(cur ?? []).filter((x) => x.id !== m.id)])
        }}
      />

      <div className="flex flex-wrap items-center gap-2">
        <div className="relative w-full sm:w-64">
          <Search size={15} className="pointer-events-none absolute left-3 top-1/2 -translate-y-1/2 text-dim" />
          <input
            type="search"
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="Search memory"
            aria-label="Search memory"
            className="field !py-2 !pl-9"
          />
        </div>
        <Select aria-label="Memory type" value={filter} onChange={(e) => setFilter(e.target.value as Filter)}>
          {filters.map((f) => (
            <option key={f.value} value={f.value}>
              {f.label} ({f.count})
            </option>
          ))}
        </Select>
        {(hasSim || hideSim) && (
          <label className="ml-auto flex min-h-9 cursor-pointer items-center gap-2 text-[13px] text-mute">
            <input
              type="checkbox"
              className="size-4 accent-accent"
              checked={hideSim}
              onChange={(e) => setHideSim(e.target.checked)}
            />
            Hide practice
          </label>
        )}
      </div>

      {items === null ? (
        <div className="space-y-3">
          {Array.from({ length: 4 }).map((_, i) => (
            <Skeleton key={i} className="h-[60px] w-full !rounded-xl" />
          ))}
        </div>
      ) : nothing ? (
        <Card className="py-10">
          <Empty
            icon={query ? <Search size={18} /> : <Library size={18} />}
            title={query ? `Nothing matches “${query}”` : filter === 'lesson' ? 'No lessons yet' : 'Nothing remembered yet'}
            body={
              query
                ? 'Try a different word, or clear the search.'
                : filter === 'lesson'
                  ? 'After trades finish, the agent looks back at what happened and writes down what it would do differently.'
                  : 'Saved guidance, lessons and trade records will appear here.'
            }
          />
        </Card>
      ) : (
        shownKinds.map((k) => {
          const list = byKind[k]
          const all = expanded[k] || list.length <= PREVIEW
          const rows = all ? list : list.slice(0, PREVIEW)
          return (
            <section key={k} className="surface inset pb-1 pt-5">
              <h3 className="h-section">{kindMeta[k].title}</h3>
              <p className="hint mt-0.5">{kindMeta[k].blurb}</p>
              <ul className="mt-2">
                {rows.map((m) => (
                  <MemoryRow key={m.id} m={m} onPin={onPin} onDelete={onDelete} />
                ))}
              </ul>
              {!all && (
                <button type="button" onClick={() => setExpanded((e) => ({ ...e, [k]: true }))} className="text-link mb-3">
                  Show all {list.length}
                </button>
              )}
            </section>
          )
        })
      )}
    </div>
  )
}
