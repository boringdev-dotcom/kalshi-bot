import clsx from 'clsx'
import { ChevronDown } from 'lucide-react'
import { useState } from 'react'
import { cents, noLabel, teamColor, yesLabel } from '../../format'
import { askOf, type Pick } from '../../lib'
import type { Game, LadderRung, Side } from '../../types'
import { Empty, Skeleton } from '../ui'

interface Props {
  game: Game
  rungs: LadderRung[] | null
  kind: 'total' | 'spread'
  line: number | null
  spreadLine: number | null
  pick: Pick | null
  onPick: (p: Pick) => void
  owned: Set<string>
  closed: boolean
  loading: boolean
  emptyText: string
}

function Quote({
  rung,
  side,
  selected,
  closed,
  onPick,
}: {
  rung: LadderRung
  side: Side
  selected: boolean
  closed: boolean
  onPick: Props['onPick']
}) {
  const ask = askOf(rung, side)
  const label = side === 'over' ? yesLabel(rung) : noLabel(rung)
  const short = rung.kind === 'spread' ? label : side === 'over' ? 'Over' : 'Under'
  const disabled = closed || ask == null
  return (
    <button
      type="button"
      onClick={() => onPick({ ticker: rung.ticker, side })}
      disabled={disabled}
      aria-pressed={selected}
      title={closed ? 'Market closed' : disabled ? 'No sellers right now' : `Buy ${label} at ${cents(ask)}`}
      className={clsx(
        'flex min-h-11 min-w-0 flex-col items-center justify-center gap-x-2 rounded-lg border px-1.5 py-1 text-xs font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40 sm:flex-row sm:justify-between sm:px-3 sm:text-[13px]',
        selected
          ? 'border-accent bg-accent/10 text-accent'
          : 'border-transparent bg-ink-800 text-slate-200 enabled:hover:border-hair2 enabled:hover:bg-ink-700',
      )}
    >
      <span className="break-words">{short}</span> <span className="num text-sm font-semibold">{cents(ask)}</span>
      {rung.kind !== 'spread' && <span className="sr-only"> for {rung.strike} points</span>}
    </button>
  )
}

function LineRow({ rung, label, sub, props }: { rung: LadderRung; label: string; sub: string; props: Props }) {
  const { owned, onPick, pick, closed, kind } = props
  const sides: Side[] = kind === 'spread' ? ['over', 'under'] : ['under', 'over']
  const under = (rung.edge_under ?? 0) >= 0.02
  const over = (rung.edge_over ?? 0) >= 0.02
  const edge = under ? noLabel(rung) : over ? yesLabel(rung) : null
  return (
    <div className="grid grid-cols-[minmax(0,1fr)_minmax(0,26%)_minmax(0,26%)] items-center gap-2 border-b border-hair py-2.5 last:border-b-0 sm:grid-cols-[minmax(0,1fr)_minmax(0,24%)_minmax(0,24%)]">
      <div className="flex min-w-0 items-center gap-3">
        <div className="min-w-0">
          <div className="num text-base font-semibold text-white">{label}</div>
          <div className="mt-0.5 text-xs text-dim">
            {owned.has(rung.ticker) ? <span className="text-mint">You own this</span> : sub}
          </div>
        </div>
        {!closed && edge && (
          <span className="ml-auto mr-2 hidden text-xs text-mute xl:block">
            Model favors <span className="font-medium text-slate-100">{edge}</span>
          </span>
        )}
      </div>
      {sides.map((side) => (
        <Quote
          key={side}
          rung={rung}
          side={side}
          selected={pick?.ticker === rung.ticker && pick.side === side}
          closed={closed}
          onPick={onPick}
        />
      ))}
    </div>
  )
}

export default function MarketList(props: Props) {
  const { game, rungs, kind, line, spreadLine, pick, owned, loading, emptyText } = props
  const [all, setAll] = useState(false)
  if (loading) return <Skeleton className="h-48 w-full" />
  if (!rungs?.length) return <Empty title="No markets available" body={emptyText} />

  const sorted = [...rungs].sort((a, b) => a.strike - b.strike)
  // Prices around the line first. An open position or selected price always stays visible.
  const nearby = (list: LadderRung[], center: number | null, count: number) => {
    if (all || list.length <= count) return list
    const at = center ?? list[Math.floor(list.length / 2)].strike
    const distance = (rung: LadderRung) => Math.abs(rung.strike - at)
    const nearest = new Set([...list].sort((a, b) => distance(a) - distance(b)).slice(0, count))
    return list.filter((r) => nearest.has(r) || owned.has(r.ticker) || r.ticker === pick?.ticker)
  }
  const totals = kind === 'total' ? nearby(sorted, line, 5) : []
  const spreads =
    kind === 'spread'
      ? [game.away, game.home].map((team) => {
          const rows = sorted.filter((r) => r.team === team.abbr)
          const center = spreadLine == null ? null : team === game.home ? spreadLine : -spreadLine
          return { team, rows: nearby(rows, center, 3) }
        })
      : []
  const displayed = totals.length + spreads.reduce((sum, group) => sum + group.rows.length, 0)
  return (
    <div>
      {totals.map((r) => {
        const diff = line == null ? null : r.strike - line
        const sub =
          diff == null
            ? 'points'
            : Math.abs(diff) < 0.75
              ? 'At the line'
              : `${Math.abs(diff)} ${diff > 0 ? 'above' : 'below'} line`
        return <LineRow key={r.ticker} rung={r} label={String(r.strike)} sub={sub} props={props} />
      })}
      {spreads.map(
        ({ team, rows }) =>
          rows.length > 0 && (
            <div key={team.abbr}>
              <div className="mt-2 flex items-center gap-2 py-2 text-[13px] font-medium text-mute">
                <span className="size-2.5 rounded-full" style={{ background: teamColor(team.color) }} />
                {team.abbr} winning margin
              </div>
              {rows.map((r) => (
                <LineRow key={r.ticker} rung={r} label={`${Math.ceil(r.strike)}+ pts`} sub={yesLabel(r)} props={props} />
              ))}
            </div>
          ),
      )}
      {(displayed < sorted.length || all) && (
        <button onClick={() => setAll(!all)} className="text-link mt-2 w-full justify-center py-2" aria-expanded={all}>
          {all ? 'Show fewer lines' : `Show all ${sorted.length} lines`}
          <ChevronDown size={15} className={clsx(all && 'rotate-180')} />
        </button>
      )}
    </div>
  )
}
