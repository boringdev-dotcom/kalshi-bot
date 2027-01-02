import { BookOpen, ChevronRight } from 'lucide-react'
import { useEffect, useState } from 'react'
import { api } from '../../api'
import { Card, Empty, Skeleton, Toggle } from '../../components/ui'
import { fmtUnit, money, pct } from '../../format'
import { useStore } from '../../store'
import type { ParamSpec, Strategy } from '../../types'
import { formatLimit, NumberEditor, type NumberPair } from '../settings/controls'

const groups = [
  { title: 'Trade size', group: 'sizing' },
  { title: 'When to buy', group: 'entry' },
  { title: 'When to sell', group: 'exit' },
  { title: 'Advanced rules', group: 'advanced' },
] as const
const advanced = new Set(['min_edge', 'max_ot_risk', 'skip_close_margin', 'take_profit'])

const ranges: NumberPair[] = [
  {
    title: 'Time left in the fourth quarter',
    detail: 'The clock counts down. 2.5 minutes means 2 minutes and 30 seconds.',
    keys: ['max_minutes_left', 'min_minutes_left'],
    labels: ['Start looking', 'Stop opening'],
  },
  {
    title: 'Points above the line',
    detail: 'A 10-point cushion on a line of 240 means looking at 250 or higher.',
    keys: ['buffer_min', 'buffer_max'],
    labels: ['Minimum', 'Maximum'],
  },
  {
    title: 'Price per contract',
    keys: ['min_price', 'max_price'],
    labels: ['Lowest price', 'Highest price'],
  },
]

const wording: Record<string, { label: string; help: string }> = {
  min_p_win: { label: 'Win chance', help: 'Consider selling if the model’s estimate falls below this level.' },
  stop_loss: { label: 'Price drop', help: 'Consider selling if the price falls this far below your entry price.' },
  min_edge: {
    label: 'Minimum edge',
    help: 'The model’s win chance minus the price. At 0%, the agent skips prices above its estimate.',
  },
  skip_close_margin: {
    label: 'Skip tight games',
    help: 'In the last five minutes, skip games with a lead this small or smaller.',
  },
  max_ot_risk: {
    label: 'Overtime chance',
    help: 'Consider selling if overtime is this likely and could turn a win into a loss.',
  },
  take_profit: { label: 'Take profit', help: 'Sell when a buyer offers this price. Set 100¢ to turn off this rule.' },
}

function validate(values: Record<string, number>) {
  if (values.max_minutes_left < values.min_minutes_left)
    return 'Start time must be at least as high as stop time. The clock counts down.'
  if (values.buffer_min > values.buffer_max) return 'The minimum cushion cannot exceed the maximum.'
  if (values.min_price > values.max_price) return 'The lowest price cannot exceed the highest.'
}

function Summary({ fields, cap }: { fields: ParamSpec[]; cap: number }) {
  const get = (key: string) => fields.find((f) => f.key === key)?.value
  const low = get('min_price')
  const high = get('max_price')
  const floor = get('min_p_win')
  const stop = get('stop_loss')
  const target = get('stake')
  if (target != null)
    return (
      <>
        {formatLimit(target)} target · {formatLimit(cap)} per-trade limit
      </>
    )
  if (low != null && high != null)
    return (
      <>
        {low}–{high}¢ per contract · {get('buffer_min')}–{get('buffer_max')} points above the line
      </>
    )
  if (floor != null && stop != null)
    return (
      <>
        Review below a {floor}% win chance or after a {stop}¢ price drop
      </>
    )
  if (fields.length === 1) return <>{fmtUnit(fields[0].value, fields[0].unit, fields[0].step)} per trade</>
  return <>Minimum edge, close games, overtime and profit taking</>
}

function StrategyCard({ strategy, onUpdate }: { strategy: Strategy; onUpdate: (s: Strategy) => void }) {
  const toast = useStore((s) => s.toast)
  const cap = useStore((s) => s.app!.settings.max_stake_per_trade)
  const [editing, setEditing] = useState<(typeof groups)[number] | null>(null)
  const [busy, setBusy] = useState(false)
  const { trades, win_rate, pnl } = strategy.stats
  const toggle = async (enabled: boolean) => {
    setBusy(true)
    try {
      onUpdate(await api.updateStrategy(strategy.id, { enabled }))
    } catch (e) {
      toast({ level: 'error', title: 'Could not change this strategy', body: e instanceof Error ? e.message : '' })
    } finally {
      setBusy(false)
    }
  }
  const fieldsFor = (group: string) =>
    strategy.params
      .filter((p) => (advanced.has(p.key) ? 'advanced' : p.group) === group)
      .map((p) =>
        p.key === 'stake'
          ? {
              ...p,
              label: 'Target per trade',
              help: `The per-trade limit in Settings caps this at ${money(cap)}.`,
            }
          : { ...p, ...wording[p.key] },
      )

  return (
    <Card className="inset">
      <div className="setting-row">
        <div>
          <h2 className="h-section">{strategy.name}</h2>
          <p className="hint mt-1">
            {strategy.id === 'nba_q4_under'
              ? 'Applies to practice games and games without a live model forecast.'
              : strategy.description}
          </p>
          {trades > 0 && (
            <p className="mt-1 text-xs text-dim">
              {trades} trades · {pct(win_rate)} won · {money(pnl, { sign: true })}
            </p>
          )}
        </div>
        <Toggle checked={strategy.enabled} onChange={toggle} disabled={busy} label={strategy.name} />
      </div>
      {groups.map((item) => {
        const fields = fieldsFor(item.group)
        if (!fields.length) return null
        return (
          <button
            key={item.group}
            type="button"
            onClick={() => setEditing(item)}
            className="setting-row group w-full text-left"
            disabled={busy}
          >
            <span className="min-w-0">
              <span className="block font-medium text-white">{item.title}</span>
              <span className="hint mt-0.5 block">
                <Summary fields={fields} cap={cap} />
              </span>
            </span>
            <ChevronRight size={16} className="shrink-0 text-dim group-hover:text-white" />
          </button>
        )
      })}
      {editing && (
        <NumberEditor
          title={editing.title}
          pairs={ranges}
          fields={fieldsFor(editing.group)}
          validate={validate}
          onClose={() => setEditing(null)}
          onSave={async (params) => onUpdate(await api.updateStrategy(strategy.id, { params }))}
        />
      )}
    </Card>
  )
}

export default function Rules() {
  const [strategies, setStrategies] = useState<Strategy[] | null>(null)
  const [failed, setFailed] = useState(false)
  const connected = useStore((s) => s.connected)

  useEffect(() => {
    let alive = true
    api
      .playbook()
      .then((p) => {
        if (!alive) return
        setStrategies(p)
        setFailed(false)
      })
      .catch(() => alive && setFailed(true))
    return () => {
      alive = false
    }
  }, [connected])

  if (!strategies && !failed) return <Skeleton className="h-56 w-full" />
  if (!strategies?.length)
    return <Empty className="surface" icon={<BookOpen size={18} />} title={failed ? 'Rules unavailable' : 'No rules yet'} />

  return (
    <div className="space-y-4">
      {strategies.map((s) => (
        <StrategyCard
          key={s.id}
          strategy={s}
          onUpdate={(next) =>
            setStrategies((list) => list && list.map((current) => (current.id === next.id ? next : current)))
          }
        />
      ))}
    </div>
  )
}
