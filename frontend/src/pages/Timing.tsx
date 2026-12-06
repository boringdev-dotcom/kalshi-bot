import clsx from 'clsx'
import { ChevronRight, Clock, ShieldCheck, Sparkles, Trophy, TriangleAlert } from 'lucide-react'
import { Link } from 'react-router-dom'
import { Page } from '../components/Layout'
import { gameStatus } from '../components/game/Scoreboard'
import { Badge, Card, Empty, LiveDot, SimTag } from '../components/ui'
import { cents, dayAndTime, pct, teamColor } from '../format'
import { gameLine } from '../lib'
import { useStore } from '../store'
import type { Game } from '../types'

type WindowTone = 'mint' | 'gold' | 'coral' | 'slate'

interface TimingRead {
  /** Sort priority: lower appears higher on the page. */
  rank: number
  tone: WindowTone
  badge: string
  headline: string
  detail: string
  markets: string[]
}

/** Seconds left in the current quarter, read from the live quarter summary or game clock. */
function quarterSecsLeft(game: Game): number {
  if (game.state !== 'live' || game.period < 1 || game.period > 4) return 0
  const q = game.quarters.find((x) => x.segment === `q${game.period}`)
  if (q) return q.seconds_remaining
  return Math.max(0, game.seconds_remaining - (4 - game.period) * 720)
}

/** Classify where a game sits relative to the trained ML model's highest-edge buy windows. */
function classifyTiming(game: Game): TimingRead {
  if (game.state === 'final') {
    return {
      rank: 4,
      tone: 'slate',
      badge: 'Final',
      headline: 'Game finished',
      detail: 'All markets have settled.',
      markets: [],
    }
  }
  if (game.state === 'pre') {
    return {
      rank: 3,
      tone: 'slate',
      badge: 'Upcoming',
      headline: `Tips ${dayAndTime(game.start_time)}`,
      detail: 'First buy window opens about 4–5 minutes into Q1 once live tempo, shooting, and fouls settle.',
      markets: [],
    }
  }
  if (game.period > 4) {
    return {
      rank: 2,
      tone: 'coral',
      badge: 'Overtime — pass',
      headline: 'High variance in overtime',
      detail: 'Overtime adds ~24 points on average with rapid fouling. Avoid fresh unders here.',
      markets: [],
    }
  }

  const qSecs = quarterSecsLeft(game)
  const qMins = qSecs / 60
  const p = game.period
  const closeLateQ4 = p === 4 && qMins <= 3.5 && game.margin <= 8
  const veryLateQ = qMins < 2.0

  if (closeLateQ4) {
    return {
      rank: 2,
      tone: 'coral',
      badge: 'Tight finish — pass',
      headline: `${game.margin}-point game with ${game.clock} left`,
      detail: 'Intentional fouls and overtime risk spike inside 3:30. Skip fresh Q4 unders unless cushion is huge.',
      markets: [],
    }
  }

  // Peak Q4 Under window: 10:00 down to 5:00 left in Q4
  if (p === 4 && qMins >= 5.0 && qMins <= 10.0) {
    const peak = qMins >= 5.5 && qMins <= 9.0
    const inQWindow = qMins <= 7.5
    return {
      rank: 0,
      tone: 'mint',
      badge: peak ? 'Peak Q4 window' : 'In Q4 window',
      headline: 'Press Show favs now',
      detail: '128-play sequence model has full game flow, shooting regression, bonus fouls, and bench signals active.',
      markets: inQWindow ? ['Full-game Q4 under', 'Q4 total & spread'] : ['Full-game Q4 under'],
    }
  }

  // Q2 starter-return transition: bench units run early Q2 and fresh starters sub back in around 5:30–5:00
  if (p === 2) {
    if (qMins > 6.5) {
      const waitMin = Math.max(1, Math.ceil(qMins - 4.5))
      return {
        rank: 1,
        tone: 'gold',
        badge: 'Warming up',
        headline: `Wait ~${waitMin} min for Q2 starters`,
        detail: 'Bench units run early Q2. Wait until starters check back in around 5:30–4:30 before buying Q2 unders.',
        markets: [],
      }
    }
    if (qMins > 4.5) {
      return {
        rank: 1,
        tone: 'gold',
        badge: 'Q2 starter return — wait',
        headline: 'Starters checking back in',
        detail:
          'Fresh starters usually return around the 5:30–5:00 timeout, which can flip a quiet bench quarter into a scoring burst. Wait until 4:30 or demand extra cushion on Q2 unders.',
        markets: [],
      }
    }
    if (qMins >= 2.0) {
      return {
        rank: 0,
        tone: 'mint',
        badge: 'Q2 window open',
        headline: 'Good spot to press Show favs',
        detail: 'Starters are back on the floor, foul counts are clear, and Q2 pace reflects real closing-half lineups while prices stay liquid.',
        markets: ['Q2 total'],
      }
    }
  }

  // Quarter sweet spot: 7:30 down to 4:00 left in Q1, Q3, Q4
  if (qMins >= 4.0 && qMins <= 7.5) {
    const markets = [`Q${p} total`]
    if (p === 3 && qMins <= 6.0) markets.push('Full-game spread & total')
    if (p === 4) markets.push('Full-game Q4 under')
    return {
      rank: 0,
      tone: 'mint',
      badge: `Q${p} window open`,
      headline: 'Good spot to press Show favs',
      detail: 'Enough live possessions for rolling 5-minute tempo, 3-point luck, subs, and bonus fouls while prices stay liquid.',
      markets,
    }
  }

  // Late Q3 (4:00 to 2:00 left): still strong for full-game spreads / totals
  if (p === 3 && qMins >= 2.0 && qMins < 4.0) {
    return {
      rank: 0,
      tone: 'mint',
      badge: 'Q3 full-game window',
      headline: 'Check full-game spreads & totals',
      detail: 'Quarter prices are tightening, but full-game totals and spreads still have strong liquidity ahead of Q4.',
      markets: ['Full-game spread', 'Full-game total'],
    }
  }

  // Early in a quarter (more than 7:30 left)
  if (qMins > 7.5) {
    const waitMin = Math.max(1, Math.ceil(qMins - 7.5))
    return {
      rank: 1,
      tone: 'gold',
      badge: p === 4 ? 'Q4 opening' : 'Warming up',
      headline: p === 4 ? 'Q4 window opens in ~2 min (or check now)' : `Wait ~${waitMin} min for Q${p} window`,
      detail:
        p === 1
          ? 'Too few possessions yet — early hot shooting is mostly noise. Let live tempo and fouls build first.'
          : `Let ${p === 4 ? 'early Q4 lineups and fouls' : `Q${p} pace and rotations`} settle for a couple of minutes.`,
      markets: p === 4 ? ['Full-game Q4 under'] : [],
    }
  }

  // Under 2:00 left in Q1-Q3, or Q4 2:00-4:00 (not close)
  if (veryLateQ) {
    return {
      rank: 2,
      tone: 'slate',
      badge: `End of Q${p} — wait`,
      headline: `Under 2:00 left in Q${p}`,
      detail:
        p < 4
          ? `Safe Q${p} lines are already 94–99¢ with thin bids. Wait for Q${p + 1} to warm up.`
          : 'Safe lines leave almost no payout and bids thin out quickly.',
      markets: [],
    }
  }

  return {
    rank: 1,
    tone: 'gold',
    badge: `Late Q${p}`,
    headline: 'Be selective here',
    detail: 'Prices are tightening — only take a bet if the model shows at least a 3¢ cushion over the ask.',
    markets: p === 4 ? ['Full-game Q4 under'] : ['Full-game spread & total'],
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
      if (ask == null || ask < 72 || ask > 90 || prob < 0.80 || prob > 0.96) continue
      const edge = prob - ask / 100
      if (edge >= 0.01 && edge <= 0.12 && (!best || edge > best.edge)) {
        best = { label, ask, prob, edge }
      }
    }
  }
  return best
}

function LiveGameTimingCard({ game }: { game: Game }) {
  const read = classifyTiming(game)
  const line = gameLine(game).value
  const proj = game.projection?.mean
  const pOt = game.projection?.p_ot
  const burst = game.patterns?.ml_burst_prob
  const drivers = game.patterns?.ml_drivers ?? []
  const best = game.state === 'live' ? bestLadderLook(game) : null
  const started = game.state !== 'pre'

  return (
    <Link
      to={`/game/${game.id}`}
      className={clsx(
        'surface group block min-w-0 p-4 transition-colors hover:border-hair2 hover:bg-ink-800/60 sm:p-5',
        read.tone === 'mint' && 'border-mint/30',
      )}
    >
      {/* Top status row */}
      <div className="flex flex-wrap items-center gap-2 text-[13px]">
        {game.state === 'live' && <LiveDot size={7} color={read.tone === 'coral' ? '#f2594b' : '#19c37d'} />}
        <span className={clsx('font-medium', game.state === 'live' ? 'text-white' : 'text-mute')}>{gameStatus(game)}</span>
        <Badge tone={read.tone}>{read.badge}</Badge>
        {game.state === 'live' && game.patterns?.ml_model && <Badge tone="peri">{game.patterns.ml_model}</Badge>}
        {game.simulated && <SimTag />}
        <span className="ml-auto inline-flex items-center gap-1 text-xs text-dim group-hover:text-white">
          Open game
          <ChevronRight size={15} className="transition-transform group-hover:translate-x-0.5" />
        </span>
      </div>

      {/* Matchup + Score */}
      <div className="mt-3.5 flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-1.5">
            <span className="h-4 w-1 rounded-full" style={{ background: teamColor(game.away.color) }} />
            <span className="text-[16px] font-semibold text-white">{game.away.abbr}</span>
            {started && <span className="num text-[17px] font-semibold text-slate-200">{game.away.score}</span>}
          </div>
          <span className="text-xs text-dim">@</span>
          <div className="flex items-center gap-1.5">
            <span className="h-4 w-1 rounded-full" style={{ background: teamColor(game.home.color) }} />
            <span className="text-[16px] font-semibold text-white">{game.home.abbr}</span>
            {started && <span className="num text-[17px] font-semibold text-slate-200">{game.home.score}</span>}
          </div>
        </div>

        <div className="flex items-center gap-4 text-xs">
          <div>
            <span className="text-dim">Line </span>
            <span className="num font-medium text-white">{line != null ? line : '—'}</span>
          </div>
          {game.state !== 'final' && (
            <div>
              <span className="text-dim">{started ? 'Heading for ' : 'Model expects '}</span>
              <span className="num font-medium text-white">{proj != null ? proj.toFixed(0) : '—'}</span>
            </div>
          )}
          {game.state === 'live' && pOt != null && pOt >= 0.04 && (
            <div>
              <span className="text-dim">OT </span>
              <span className={clsx('num font-medium', pOt >= 0.12 ? 'text-coral' : 'text-gold')}>{pct(pOt, 0)}</span>
            </div>
          )}
          {game.state === 'live' && burst != null && (
            <div>
              <span className="text-dim">Burst risk </span>
              <span className={clsx('num font-medium', burst >= 0.25 ? 'text-gold' : 'text-mint')}>{pct(burst, 0)}</span>
            </div>
          )}
        </div>
      </div>

      {/* Actionable timing read */}
      <div className="mt-3.5 border-t border-hair pt-3.5">
        <div className="text-sm font-medium text-white">{read.headline}</div>
        <p className="mt-0.5 text-[13px] leading-snug text-mute">{read.detail}</p>

        {read.markets.length > 0 && (
          <div className="mt-2.5 flex flex-wrap items-center gap-1.5">
            {read.markets.map((m) => (
              <span key={m} className="rounded-full bg-mint/10 px-2.5 py-0.5 text-xs font-medium text-mint">
                {m}
              </span>
            ))}
          </div>
        )}

        {best && (
          <div className="mt-3 flex flex-wrap items-center justify-between gap-2 rounded-xl bg-ink-800 px-3 py-2 text-xs">
            <span className="text-slate-200">
              Best full-game look: <strong className="font-semibold text-white">{best.label}</strong> at{' '}
              <span className="num font-semibold text-white">{cents(best.ask)}</span>
            </span>
            <span className="num font-medium text-mint">
              {pct(best.prob, 0)} chance (+{(best.edge * 100).toFixed(1)}%)
            </span>
          </div>
        )}

        {game.state === 'live' && drivers.length > 0 && (
          <div className="mt-2.5 flex flex-wrap gap-1.5">
            {drivers.slice(0, 3).map((d) => (
              <span
                key={d.feature}
                className={clsx(
                  'rounded-full border border-hair px-2.5 py-0.5 text-[11px]',
                  d.direction === 'up' ? 'text-gold' : 'text-slate-300',
                )}
              >
                {d.text}
              </span>
            ))}
          </div>
        )}
      </div>
    </Link>
  )
}

const MARKET_TIERS: {
  rank: string
  market: string
  badge: string
  tone: WindowTone
  sweetSpot: string
  why: string
}[] = [
  {
    rank: '1',
    market: 'Full-game Q4 unders',
    badge: 'Best play',
    tone: 'mint',
    sweetSpot: '10:00 – 5:00 left in Q4 · 10+ pt lead ideal',
    why: "Apollo v2's #1 edge — error drops to 7.91 RMSE in Q4 (24–1 / 96% on the 50-game Q4 test, 93.4% on ultra-confident holdout picks). Double-check with Analyse game on top spots.",
  },
  {
    rank: '2',
    market: 'Q1 & Q3 quarter unders',
    badge: 'Strong',
    tone: 'mint',
    sweetSpot: '7:30 – 4:00 left · burst risk < 25%',
    why: 'Starters open Q1 and Q3 and bench units usually sub in later, slowing pace instead of sparking a late burst. Best when neither team is in early bonus.',
  },
  {
    rank: '3',
    market: 'Q2 unders (after 4:30) & overs',
    badge: 'Selective',
    tone: 'gold',
    sweetSpot: 'Q2 4:30 – 2:00 · prefer +3¢+ edge',
    why: 'Wait until Q2 starters return after the ~5:15 timeout so closing-half pace is visible. For overs, look for genuine fast tempo or early bonus free throws.',
  },
  {
    rank: '4',
    market: 'Full-game spreads (Q3 & Q4)',
    badge: 'Higher variance',
    tone: 'slate',
    sweetSpot: 'Q3 6:00 through mid-Q4 · +3¢+ edge',
    why: 'Solid once a lead is established, though noisier than totals. Stick to +3¢+ edge and keep Watch on.',
  },
]

const WINDOWS = [
  {
    market: 'Quarter totals (Q1, Q3, Q4)',
    window: '7:30 – 4:00 left in the quarter',
    why: 'Enough live possessions for rolling 5-minute tempo, 3-point shooting regression, bench subs, and bonus fouls — while Kalshi still has liquid 72–90¢ strikes and room for Watch to exit if needed.',
  },
  {
    market: 'Q2 totals (after starter return)',
    window: '4:30 – 2:00 left in Q2',
    why: 'Bench units play early Q2 and fresh starters return around the 5:30–5:00 timeout. Waiting until 4:30 lets you read real closing-half lineups and fouls before taking a Q2 under.',
  },
  {
    market: 'Full-game Q4 unders (core play)',
    window: '10:00 – 5:00 left in Q4 (peak 9:00 – 5:30)',
    why: 'The 128-play sequence model has full game rhythm, and our biggest statistical edges kick in here: early Q4 bonus, bench/garbage-time collapse in 15+ point games, and 36+ minutes of shooting regression.',
  },
  {
    market: 'Full-game spreads & early totals',
    window: '6:00 – 0:00 left in Q3',
    why: 'Catches sustainable leads and unsustainable 3-point heaters before Q4 pricing tightens up.',
  },
]

const SKIP_RULES = [
  {
    title: 'First 3–4 minutes of a quarter',
    body: 'Too few possessions — two quick threes distort the pace while Kalshi still mostly reflects pregame odds.',
  },
  {
    title: 'Q2 6:30 – 4:30 starter-return transition',
    body: 'Early Q2 bench scoring often looks slow right before fresh starters check back in around the 5:15 timeout. Wait until 4:30 or demand extra cushion before buying Q2 unders.',
  },
  {
    title: 'Under 3:30 left in a close Q4 (≤ 8 pt margin)',
    body: 'Intentional fouling and overtime risk spike fast. Pass unless the cushion is unusually large.',
  },
  {
    title: 'Under 2:00 left in any quarter',
    body: 'Safe strikes jump to 94–99¢ (tiny payout) and bids dry up if Watch needs to get you out.',
  },
]

export default function Timing() {
  const games = useStore((s) => s.games)
  const equity = useStore((s) => s.app?.account?.equity ?? 0)
  const ordered = [...games].sort((a, b) => {
    const ra = classifyTiming(a).rank
    const rb = classifyTiming(b).rank
    if (ra !== rb) return ra - rb
    return a.start_time.localeCompare(b.start_time)
  })
  const openNow = ordered.filter((g) => classifyTiming(g).rank === 0).length
  const sizeAt = (frac: number) => (equity > 0 ? `$${Math.max(5, Math.round(equity * frac))}` : `${(frac * 100).toFixed(1).replace(/\.0$/, '')}%`)

  return (
    <Page
      title="Best time to buy"
      subtitle="Live buy windows for tonight's slate, powered by Apollo v2 — updating projections and chances every 2 seconds on every live game, even before you bet."
      right={
        <div className="flex flex-wrap items-center gap-2">
          {openNow > 0 && (
            <Badge tone="mint">
              {openNow} {openNow === 1 ? 'game' : 'games'} in window now
            </Badge>
          )}
          <Link
            to="/agent?tab=benchmarks"
            className="inline-flex items-center gap-1.5 rounded-full border border-hair2 bg-white/[0.04] px-3 py-1.5 text-xs font-medium text-slate-200 transition-colors hover:border-mint/40 hover:text-white"
          >
            <Sparkles size={12} className="text-mint" />
            Apollo v2 benchmarks
            <ChevronRight size={12} className="text-dim" />
          </Link>
        </div>
      }
    >
      {/* Live slate radar */}
      <section>
        <div className="mb-3 flex items-baseline justify-between gap-3">
          <h2 className="h-section">Tonight's games</h2>
          <span className="text-[13px] text-dim">{games.length} on the board</span>
        </div>
        {ordered.length === 0 ? (
          <Empty title="No NBA games on the board" body="When tonight's games load, each one will show its live buy window and ML read here." />
        ) : (
          <div className="grid gap-4 md:grid-cols-2">
            {ordered.map((g) => (
              <LiveGameTimingCard key={g.id} game={g} />
            ))}
          </div>
        )}
      </section>

      {/* Best market types ranking */}
      <section className="mt-10">
        <div className="mb-3 flex items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Trophy size={16} className="text-mint" />
            <h2 className="h-section">Best market types</h2>
          </div>
          <span className="text-xs text-dim">Ranked strongest → weakest</span>
        </div>
        <Card className="divide-y divide-hair">
          {MARKET_TIERS.map((t) => (
            <div key={t.market} className="flex flex-col gap-2 p-4 sm:flex-row sm:items-start sm:justify-between sm:gap-6 sm:p-5">
              <div className="flex min-w-0 items-start gap-3 sm:w-72 sm:shrink-0">
                <span className="num mt-0.5 flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-white/[0.06] text-xs font-semibold text-white">
                  {t.rank}
                </span>
                <div className="min-w-0">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-sm font-medium text-white">{t.market}</span>
                    <Badge tone={t.tone}>{t.badge}</Badge>
                  </div>
                  <div className="num mt-1 text-xs text-mint">{t.sweetSpot}</div>
                </div>
              </div>
              <p className="min-w-0 flex-1 pl-9 text-[13px] leading-relaxed text-mute sm:pl-0">{t.why}</p>
            </div>
          ))}
        </Card>
      </section>

      {/* Buy window cheat sheet */}
      <section className="mt-10">
        <div className="mb-3 flex items-center gap-2">
          <Clock size={16} className="text-mint" />
          <h2 className="h-section">When to press Show favs</h2>
        </div>
        <Card className="divide-y divide-hair">
          {WINDOWS.map((w) => (
            <div key={w.market} className="flex flex-col gap-1.5 p-4 sm:flex-row sm:items-start sm:justify-between sm:gap-6 sm:p-5">
              <div className="min-w-0 sm:w-64 sm:shrink-0">
                <div className="text-sm font-medium text-white">{w.market}</div>
                <div className="num mt-0.5 text-[13px] font-semibold text-mint">{w.window}</div>
              </div>
              <p className="min-w-0 flex-1 text-[13px] leading-relaxed text-mute">{w.why}</p>
            </div>
          ))}
        </Card>
      </section>

      {/* Skip zones & checklist */}
      <section className="mt-10 grid gap-6 lg:grid-cols-2">
        <div>
          <div className="mb-3 flex items-center gap-2">
            <TriangleAlert size={16} className="text-coral" />
            <h2 className="h-section">When to pass</h2>
          </div>
          <Card className="divide-y divide-hair">
            {SKIP_RULES.map((r) => (
              <div key={r.title} className="p-4 sm:p-5">
                <div className="text-sm font-medium text-white">{r.title}</div>
                <p className="mt-1 text-[13px] leading-relaxed text-mute">{r.body}</p>
              </div>
            ))}
          </Card>
        </div>

        <div>
          <div className="mb-3 flex items-center gap-2">
            <ShieldCheck size={16} className="text-peri" />
            <h2 className="h-section">Quick check before you buy</h2>
          </div>
          <Card className="divide-y divide-hair">
            <div className="p-4 sm:p-5">
              <div className="flex items-center gap-2 text-sm font-medium text-white">
                <Sparkles size={14} className="text-mint" />
                1. Look for a +1¢+ edge (80–96% chance)
              </div>
              <p className="mt-1 text-[13px] leading-relaxed text-mute">
                Show favs only surfaces positive-EV favorites priced 72–90¢ where Apollo beats the ask by at least +1¢ (e.g. 83% at 78¢ or 91% at 88¢).
              </p>
            </div>
            <div className="p-4 sm:p-5">
              <div className="text-sm font-medium text-white">2. Check burst risk &amp; Apollo drivers</div>
              <p className="mt-1 text-[13px] leading-relaxed text-mute">
                For unders, watch out for early bonus free throws or a high 3-minute scoring burst risk unless you have extra cushion.
              </p>
            </div>
            <div className="p-4 sm:p-5">
              <div className="text-sm font-medium text-white">3. Turn Watch on right away</div>
              <p className="mt-1 text-[13px] leading-relaxed text-mute">
                Apollo Watch checks open bets every 2 seconds for free and wakes the Watch analyst in 10 seconds if a rapid burst hits.
              </p>
            </div>
            <div className="p-4 sm:p-5">
              <div className="text-sm font-medium text-white">4. Size by edge &amp; take 1 best line per game</div>
              <p className="mt-1 text-[13px] leading-relaxed text-mute">
                With +3¢+ edge, risk around <span className="num font-medium text-slate-200">{sizeAt(0.04)}</span> at 78¢,{' '}
                <span className="num font-medium text-slate-200">{sizeAt(0.055)}</span> at 84¢, or{' '}
                <span className="num font-medium text-slate-200">{sizeAt(0.065)}</span> at 89¢ (half size on +1–2¢ picks; skip 89¢ at +1¢).
              </p>
            </div>
          </Card>
        </div>
      </section>
    </Page>
  )
}
