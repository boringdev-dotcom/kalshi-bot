import clsx from 'clsx'
import { ArrowLeft, ChevronRight, Clock3 } from 'lucide-react'
import { Link } from 'react-router-dom'
import Jersey from '../components/game/Jersey'
import { gameStatus } from '../components/game/Scoreboard'
import { Badge, Disclosure, Empty, SimTag, Skeleton, type Tone } from '../components/ui'
import { cents, money, pct } from '../format'
import { gameLine } from '../lib'
import { useStore } from '../store'
import type { Game } from '../types'

interface TimingRead {
  rank: number
  tone: Tone
  badge: string
  detail: string
  markets?: string
}

/** Seconds left in the current quarter, read from the live quarter summary or game clock. */
function quarterSecsLeft(game: Game): number {
  if (game.state !== 'live' || game.period < 1 || game.period > 4) return 0
  const q = game.quarters.find((x) => x.segment === `q${game.period}`)
  if (q) return q.seconds_remaining
  return Math.max(0, game.seconds_remaining - (4 - game.period) * 720)
}

/** These windows are model heuristics, independent of whether the exchange is open. */
function classifyTiming(game: Game): TimingRead {
  if (game.state === 'final') return { rank: 4, tone: 'slate', badge: 'Finished', detail: 'The final score is in.' }
  if (game.state === 'pre')
    return { rank: 3, tone: 'slate', badge: 'Upcoming', detail: 'The first window starts with 7:30 left in Q1.' }
  const p = game.period
  const mins = quarterSecsLeft(game) / 60
  if (p > 4) return { rank: 2, tone: 'coral', badge: 'Overtime', detail: 'The timing model only covers regulation.' }
  if (p === 4 && mins <= 3.5 && game.margin <= 8) {
    return {
      rank: 2,
      tone: 'coral',
      badge: 'Tight finish',
      detail: 'Late fouls and possible overtime can change the total quickly.',
    }
  }
  if (p === 4 && mins >= 5 && mins <= 10) {
    return {
      rank: 0,
      tone: 'mint',
      badge: mins >= 5.5 && mins <= 9 ? 'Peak Q4 window' : 'Q4 window',
      detail: 'The model now has three full quarters of scoring and foul data.',
      markets: mins <= 7.5 ? 'Full-game under, Q4 total and spread' : 'Full-game under',
    }
  }
  if (p === 2) {
    if (mins > 6.5) {
      return {
        rank: 1,
        tone: 'gold',
        badge: 'Early Q2',
        detail: `About ${Math.ceil(mins - 4.5)} minutes of play until the Q2 window.`,
      }
    }
    if (mins > 4.5) {
      return {
        rank: 1,
        tone: 'gold',
        badge: 'Lineup changes',
        detail: 'Returning starters can change the pace. The Q2 window opens at 4:30.',
      }
    }
    if (mins >= 2) {
      return {
        rank: 0,
        tone: 'mint',
        badge: 'Q2 window',
        detail: 'This window follows the usual mid-quarter substitutions.',
        markets: 'Q2 total',
      }
    }
  }
  if (mins >= 4 && mins <= 7.5) {
    const extra = p === 3 && mins <= 6 ? ', full-game spread and total' : p === 4 ? ' and full-game under' : ''
    return {
      rank: 0,
      tone: 'mint',
      badge: `Q${p} window`,
      detail: 'The model uses recent pace, shooting and fouls to estimate the quarter total.',
      markets: `Q${p} total${extra}`,
    }
  }
  if (p === 3 && mins >= 2 && mins < 4) {
    return {
      rank: 0,
      tone: 'mint',
      badge: 'Q3 window',
      detail: 'The quarter window has ended. Full-game timing continues until 2:00.',
      markets: 'Full-game spread and total',
    }
  }
  if (mins > 7.5) {
    const minutes = Math.ceil(mins - (p === 4 ? 10 : 7.5))
    return {
      rank: 1,
      tone: 'gold',
      badge: `Early Q${p}`,
      detail: `About ${minutes} ${minutes === 1 ? 'minute' : 'minutes'} of play until the Q${p} window.`,
      markets: p === 4 ? 'Full-game under' : undefined,
    }
  }
  if (mins < 2) {
    return {
      rank: 2,
      tone: 'slate',
      badge: `End of Q${p}`,
      detail: 'Under two minutes left. The model flags limited time to exit.',
    }
  }
  return {
    rank: 1,
    tone: 'gold',
    badge: `Late Q${p}`,
    detail: 'This quarter is outside the model’s main window.',
    markets: p === 4 ? 'Full-game under' : 'Full-game spread and total',
  }
}

/** Find the strongest full-game total opportunity in the 72–90¢ positive-edge band right now. */
function bestLadderLook(game: Game): { label: string; ask: number; prob: number; edge: number } | null {
  let best: { label: string; ask: number; prob: number; edge: number } | null = null
  for (const r of game.ladder) {
    const pairs: [string, number | null, number][] = [
      [r.no_label, r.no_ask, r.p_under],
      [r.yes_label, r.yes_ask, 1 - r.p_under],
    ]
    for (const [label, ask, prob] of pairs) {
      if (ask == null || ask < 72 || ask > 90 || prob < 0.8 || prob > 0.96) continue
      const edge = prob - ask / 100
      if (edge >= 0.01 && edge <= 0.12 && (!best || edge > best.edge)) {
        best = { label, ask, prob, edge }
      }
    }
  }
  return best
}

function TimingCard({ game, read }: { game: Game; read: TimingRead }) {
  const live = game.state === 'live'
  const line = gameLine(game).value
  const best = live ? bestLadderLook(game) : null
  const signals = [
    ['Total line', line ?? '—'],
    ['Projected points', game.projection?.mean.toFixed(0) ?? '—'],
    ['Overtime chance', pct(game.projection?.p_ot)],
    ['Scoring burst risk', pct(game.patterns?.ml_burst_prob)],
  ]
  return (
    <article className="surface inset flex min-w-0 flex-col">
      <Link to={`/game/${game.id}`} className="group flex-1 py-4 sm:py-5">
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <span className={clsx('font-medium', live ? 'text-mint' : 'text-mute')}>{gameStatus(game)}</span>
          {game.simulated && <SimTag />}
          <ChevronRight size={16} className="ml-auto text-dim group-hover:text-white" />
        </div>
        <h2 className="my-4 flex flex-wrap items-center gap-2 text-base font-semibold text-white">
          <Jersey team={game.away} size={29} />
          {game.away.abbr} {game.state !== 'pre' && game.away.score}
          <span className="mx-0.5 text-sm font-normal text-dim">at</span>
          <Jersey team={game.home} size={29} />
          {game.home.abbr} {game.state !== 'pre' && game.home.score}
        </h2>
        <Badge tone={read.tone}>{read.badge}</Badge>
        <p className="hint mt-2 md:min-h-11">{read.rank === 0 ? read.markets : read.detail}</p>
      </Link>
      {live && (
        <Disclosure title="Timing details" className="border-t border-hair">
          <div className="space-y-3 pb-5">
            {read.rank === 0 && <p className="hint">{read.detail}</p>}
            {read.rank !== 0 && read.markets && <p className="hint">{read.markets}</p>}
            <dl className="grid grid-cols-2 gap-3 text-[13px]">
              {signals.map(([label, value]) => (
                <div key={label}>
                  <dt className="text-mute">{label}</dt>
                  <dd className="num mt-0.5 font-semibold text-white">{value}</dd>
                </div>
              ))}
            </dl>
            {best && (
              <div className="rounded-lg bg-ink-800 px-3 py-2 text-[13px]">
                <div className="font-medium text-white">
                  {best.label} at {cents(best.ask)}
                </div>
                <div className="mt-1 text-mute">
                  Model {pct(best.prob, 0)} · +{(best.edge * 100).toFixed(1)}¢ before fees
                </div>
              </div>
            )}
            {game.patterns?.ml_model && <p className="hint">{game.patterns.ml_model}</p>}
            {game.patterns?.ml_drivers?.slice(0, 3).map((driver) => (
              <p key={driver.feature} className="hint">
                {driver.text}
              </p>
            ))}
          </div>
        </Disclosure>
      )}
    </article>
  )
}

const WINDOWS = [
  [
    'Full-game unders',
    'Q4 · 10:00 to 5:00',
    'The model highlights 9:00 to 5:30. Late fouls or overtime can change the outcome.',
  ],
  [
    'Quarter totals',
    'Q1, Q3 and Q4 · 7:30 to 4:00',
    'The first few possessions can distort the pace. The model waits for more scoring and foul data.',
  ],
  ['Second-quarter totals', 'Q2 · 4:30 to 2:00', 'This window starts later to account for mid-quarter lineup changes.'],
  [
    'Full-game spreads and totals',
    'Q3 · 6:00 to 2:00',
    'The model continues tracking full-game markets after the quarter window ends.',
  ],
]

function TimingGuide() {
  const equity = useStore((s) => s.app?.account.equity ?? 0)
  const sizeAt = (frac: number) => (equity > 0 ? money(Math.max(5, Math.round(equity * frac))) : `${frac * 100}%`)
  return (
    <section className="surface inset mt-6 divide-y divide-hair">
      <Disclosure title="How the timing windows work">
        <p className="hint">
          Each range uses time left on the game clock. The model flags tight finishes, overtime and the last two minutes of
          a quarter separately.
        </p>
        <div className="grid gap-5 py-5 sm:grid-cols-2">
          {WINDOWS.map(([market, times, detail]) => (
            <div key={market}>
              <h3 className="text-sm font-medium text-white">{market}</h3>
              <div className="num my-1 text-[13px] text-accent">{times}</div>
              <p className="hint">{detail}</p>
            </div>
          ))}
        </div>
        <Link to="/agent?tab=benchmarks" className="text-link mb-3">
          Model benchmarks <ChevronRight size={14} />
        </Link>
      </Disclosure>
      <Disclosure title="How to read a pick">
        <div className="hint max-w-3xl space-y-2 pb-5">
          <p>
            Timing details highlight a full-game total when its price is 72–90¢, the model estimates an 80–96% chance and
            the difference is 1–12¢ before fees.
          </p>
          <p>
            On the game page, Show picks opens the model’s other selections. Check recent scoring, the price limit and the
            amount at risk in the order form. Automatic selling is optional and needs an available buyer.
          </p>
          <p>
            The sizing guide uses these examples for a difference of at least 3¢ per contract. At 78¢ it shows{' '}
            {sizeAt(0.04)}, at 84¢ {sizeAt(0.055)} and at 89¢ {sizeAt(0.065)}. It halves sizes at 1–2¢ and excludes 89¢ at
            1¢. These examples do not change your order amount or agent limits.
          </p>
        </div>
      </Disclosure>
    </section>
  )
}

export default function Timing() {
  const games = useStore((s) => s.games)
  const loaded = useStore((s) => s.gamesLoaded)
  const ordered = games
    .map((game) => ({ game, read: classifyTiming(game) }))
    .sort((a, b) => a.read.rank - b.read.rank || a.game.start_time.localeCompare(b.game.start_time))
  const open = ordered.filter(({ read }) => read.rank === 0).length
  return (
    <div className="page">
      <Link to="/" className="text-link mb-4">
        <ArrowLeft size={15} /> NBA games
      </Link>
      <div className="page-head">
        <div>
          <h1 className="h-page">NBA timing</h1>
          <p className="hint mt-1">Games in the model’s preferred time windows appear first.</p>
        </div>
        {loaded && games.length > 0 && (
          <span className="flex items-center gap-2 text-[13px] text-mute">
            <Clock3 size={16} /> {open} of {games.length} in a window
          </span>
        )}
      </div>
      {!loaded ? (
        <Skeleton className="h-60" />
      ) : !games.length ? (
        <Empty className="surface" title="No NBA games right now" />
      ) : (
        <div className="grid items-start gap-4 md:grid-cols-2 lg:grid-cols-3">
          {ordered.map(({ game, read }) => (
            <TimingCard key={game.id} game={game} read={read} />
          ))}
        </div>
      )}
      <TimingGuide />
    </div>
  )
}
