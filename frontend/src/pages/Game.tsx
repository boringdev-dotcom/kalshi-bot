import clsx from 'clsx'
import { ArrowLeft, ChartNoAxesCombined, ChevronDown, TriangleAlert } from 'lucide-react'
import { lazy, Suspense, useEffect, useMemo, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { ActivityFeed } from '../components/Activity'
import LineBar from '../components/game/LineBar'
import MarketList from '../components/game/MarketList'
import GameAnalysis from '../components/game/GameAnalysis'
import OnTheFloor from '../components/game/OnTheFloor'
import OrderPanel from '../components/game/OrderPanel'
import Scoreboard from '../components/game/Scoreboard'
import SpreadBar from '../components/game/SpreadBar'
import Positions from '../components/Positions'
import { Button, Disclosure, Empty, Segmented, Select, Skeleton } from '../components/ui'
import { mmss } from '../format'
import {
  gameLine,
  impliedLine,
  impliedSpread,
  marginText,
  quarterNumber,
  spreadWinZone,
  useGameDetail,
  useMediaQuery,
  type Pick,
} from '../lib'
import { useStore } from '../store'
import type { Game, LadderRung, QuarterSummary, Segment, Side } from '../types'

const TotalChart = lazy(() => import('../components/TotalChart'))

const SEGMENTS: Segment[] = ['game', 'q1', 'q2', 'q3', 'q4']

/** The other games on tonight, one tap away. */
function GameSwitcher({ games, current }: { games: Game[]; current: string }) {
  const navigate = useNavigate()
  const others = games.filter((g) => g.state !== 'final' || g.id === current)
  if (others.length < 2) return null
  return (
    <Select aria-label="Switch game" value={current} onChange={(e) => navigate('/game/' + e.target.value)}>
      {others.map((g) => (
        <option key={g.id} value={g.id}>
          {g.away.abbr} @ {g.home.abbr}
          {g.state === 'live' ? ` · ${g.away.score}–${g.home.score}` : g.state === 'final' ? ' · Final' : ''}
        </option>
      ))}
    </Select>
  )
}

/** One or two plain sentences saying where this market stands right now. */
function story(
  game: Game,
  segment: Segment,
  kind: 'total' | 'spread',
  line: number | null,
  q: QuarterSummary | undefined,
): string {
  const full = segment === 'game'
  const period = full ? 'the game' : segment.toUpperCase()
  const finished = full ? game.state === 'final' : q?.status === 'final'
  const upcoming = full ? game.state === 'pre' : q?.status === 'upcoming'
  const overtime = full ? ' Overtime counts.' : segment === 'q4' ? ' Overtime is excluded.' : ''
  const pts = full ? game.total : q ? q.home_points + q.away_points : null
  if (finished) {
    if (kind === 'total') return `${pts} points in ${period}.${line == null ? '' : ` The line was ${line}.`}`
    return `Final score for ${period} · ${game.away.abbr} ${q?.away_points ?? game.away.score}, ${game.home.abbr} ${q?.home_points ?? game.home.score}.`
  }
  if (kind === 'spread') {
    const margin = full ? game.margin_projection?.margin_mean : q?.projection?.margin_mean
    if (upcoming || margin == null) return `Choose a team and winning margin for ${period}.${overtime}`
    const expected = Math.abs(margin) < 0.75 ? 'an even finish' : marginText(margin, game.home.abbr, game.away.abbr, true)
    return `The model expects ${expected} in ${period}.${overtime}`
  }
  if (upcoming || pts == null) return `Over or under the combined points for ${period}.${overtime}`
  const projection = full ? game.projection?.mean : q?.projection?.total_mean
  const remaining = q ? ` in ${period}, ${mmss(q.seconds_remaining)} left` : ' so far'
  return `${pts} points${remaining}.${projection == null ? '' : ` The model projects ${projection.toFixed(0)}.`}${segment === 'q4' ? overtime : ''}`
}

export default function GamePage() {
  const { id = '' } = useParams()
  const navigate = useNavigate()
  const games = useStore((s) => s.games)
  const loaded = useStore((s) => s.gamesLoaded)
  const allPositions = useStore((s) => s.positions)
  const game = useMemo(() => games.find((g) => g.id === id) ?? null, [games, id])
  const { detail } = useGameDetail(game ? id : null)

  const [segment, setSegment] = useState<Segment>('game')
  const [kind, setKind] = useState<'total' | 'spread'>('total')
  const [pick, setPick] = useState<Pick | null>(null)
  const [showChart, setShowChart] = useState(false)
  const desktop = useMediaQuery('(min-width: 1024px)')

  useEffect(() => {
    setSegment('game')
    setShowChart(false)
    setKind('total')
    setPick(null)
  }, [id])

  const positions = useMemo(() => allPositions.filter((p) => p.game_id === id), [allPositions, id])
  const quarterMarkets = detail?.quarter_markets ?? null
  const gameSpreads = detail?.game_spreads ?? null
  const allRungs = useMemo<LadderRung[]>(
    () => [
      ...(game?.ladder ?? []),
      ...(gameSpreads ?? []),
      ...(quarterMarkets ?? []).flatMap((m) => [...(m.totals ?? []), ...(m.spreads ?? [])]),
    ],
    [game?.ladder, gameSpreads, quarterMarkets],
  )

  if (!game) {
    if (!loaded)
      return (
        <div className="page">
          <Skeleton className="h-64 w-full" />
        </div>
      )
    return (
      <div className="page">
        <Empty
          title="That game is no longer on the board"
          body="It may have finished and been cleared."
          action={<Button onClick={() => navigate('/')}>Back to markets</Button>}
        />
      </div>
    )
  }

  const q = segment === 'game' ? undefined : game.quarters?.[quarterNumber(segment) - 1]
  const market = segment === 'game' ? null : quarterMarkets?.find((m) => m.segment === segment)
  const spreadRungs: LadderRung[] | null = segment === 'game' ? gameSpreads : market ? market.spreads : null
  const rungs: LadderRung[] | null =
    kind === 'spread' ? spreadRungs : segment === 'game' ? game.ladder : market ? market.totals : null

  const gl = gameLine(game)
  const line = kind !== 'total' ? null : segment === 'game' ? gl.value : market ? impliedLine(market.totals ?? []) : null
  const lineSource = segment === 'game' ? gl.source : 'the point where Kalshi prices over and under at 50/50'

  const closedSegments = new Set<string>()
  if (game.state === 'final') SEGMENTS.forEach((s) => closedSegments.add(s))
  game.quarters?.forEach((x) => x.status === 'final' && closedSegments.add(x.segment))

  const pickedRung = pick ? allRungs.find((r) => r.ticker === pick.ticker) : null
  const pickOnBar =
    pickedRung && (pickedRung.segment ?? 'game') === segment && (pickedRung.kind ?? 'total') === 'total' && kind === 'total'
      ? pickedRung
      : null
  const heldStrikes = positions
    .filter((p) => (p.segment ?? 'game') === segment && (p.kind ?? 'total') === 'total')
    .map((p) => p.strike)

  const now =
    segment === 'game'
      ? game.state === 'pre'
        ? null
        : game.total
      : q && q.status !== 'upcoming'
        ? q.home_points + q.away_points
        : null
  const projected = segment === 'game' ? (game.projection?.mean ?? null) : (q?.projection?.total_mean ?? null)
  const spread = segment === 'game' ? game.projection?.sd : q?.projection?.total_sd
  const risky = game.state === 'live' && game.risk.level !== 'low' && game.risk.flags.length > 0

  // Spreads: everything as the home team's margin (home points minus away points).
  const spreadLine = kind === 'spread' && spreadRungs ? impliedSpread(spreadRungs, game.home.abbr) : null
  const marginNow =
    segment === 'game'
      ? game.state === 'pre'
        ? null
        : game.home.score - game.away.score
      : q && q.status !== 'upcoming'
        ? q.home_points - q.away_points
        : null
  const marginProj = segment === 'game' ? (game.margin_projection ?? null) : (q?.projection ?? null)
  const spreadOpen = segment === 'game' ? game.state !== 'final' : !!q && q.status !== 'final'
  const spreadPickRung =
    pickedRung && (pickedRung.segment ?? 'game') === segment && pickedRung.kind === 'spread' && kind === 'spread'
      ? pickedRung
      : null
  const spreadPick =
    spreadPickRung && pick
      ? {
          ...spreadWinZone(spreadPickRung, pick.side, game.home.abbr),
          label: pick.side === 'under' ? spreadPickRung.no_label : spreadPickRung.yes_label,
        }
      : null
  const heldSpreads = positions
    .filter((p) => (p.segment ?? 'game') === segment && p.kind === 'spread')
    .map((p) => spreadWinZone(p, p.side, game.home.abbr).threshold)

  const canChart = game.state !== 'pre' && (segment === 'game' ? kind === 'total' : q && q.status !== 'upcoming')
  const closed = closedSegments.has(segment)
  const onFavorite = (ticker: string, side: string) => {
    const target = allRungs.find((r) => r.ticker === ticker)
    if (!target) {
      useStore.getState().toast({ level: 'warn', title: 'Price unavailable', body: 'This market is no longer listed.' })
      return
    }
    setSegment(target.segment ?? 'game')
    setKind(target.kind ?? 'total')
    setPick({ ticker, side: side as Side })
  }
  const list = (
    <MarketList
      key={game.id + segment + kind}
      game={game}
      rungs={rungs}
      kind={kind}
      line={line}
      spreadLine={spreadLine}
      pick={pick}
      onPick={setPick}
      owned={new Set(positions.map((p) => p.ticker))}
      closed={closed}
      loading={(segment !== 'game' || kind === 'spread') && !detail}
      emptyText={`No ${segment === 'game' ? 'full-game' : segment.toUpperCase()} ${kind === 'total' ? 'totals' : 'spreads'} are listed right now.`}
    />
  )
  const analysis = game.state !== 'final' && <GameAnalysis game={game} onPickFav={onFavorite} />
  const order = pick && (
    <OrderPanel game={game} rungs={allRungs} pick={pick} onPick={setPick} closedSegments={closedSegments} bare={!desktop} />
  )

  return (
    <div className="page">
      <div className="mb-5 flex items-center justify-between gap-3">
        <Link to="/" className="text-link shrink-0">
          <ArrowLeft size={15} /> NBA games
        </Link>
        <GameSwitcher games={games} current={game.id} />
      </div>
      <div className="grid items-start gap-5 lg:grid-cols-[minmax(0,1fr)_364px] lg:gap-6 xl:grid-cols-[minmax(0,1fr)_380px]">
        <div className="min-w-0 space-y-5">
          <Scoreboard game={game} />
          {risky && (
            <div
              className={clsx(
                'flex items-start gap-2.5 rounded-xl px-4 py-3 text-[13px] leading-relaxed',
                game.risk.level === 'high' ? 'bg-coral/10 text-coral' : 'bg-gold/10 text-gold',
              )}
            >
              <TriangleAlert size={15} className="mt-0.5 shrink-0" />
              <span>{game.risk.flags.join(' · ')}</span>
            </div>
          )}
          {!desktop && <Positions positions={positions} rungs={allRungs} />}
          <section className="surface inset pb-2 pt-4 sm:pt-5">
            <h2 className="sr-only">Game markets</h2>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <Segmented
                id="kind"
                value={kind}
                options={[
                  {
                    value: 'total',
                    label: (
                      <span>
                        Total<span className="max-[410px]:sr-only"> points</span>
                      </span>
                    ),
                  },
                  { value: 'spread', label: 'Spread' },
                ]}
                onChange={(next) => {
                  if (next !== kind) setPick(null)
                  setKind(next)
                }}
              />
              <Select
                aria-label="Game period"
                value={segment}
                onChange={(e) => {
                  setPick(null)
                  setSegment(e.target.value as Segment)
                }}
              >
                {SEGMENTS.map((s) => {
                  const qs = s === 'game' ? null : game.quarters?.[quarterNumber(s) - 1]
                  return (
                    <option key={s} value={s}>
                      {s === 'game' ? 'Full game' : s.toUpperCase()}
                      {qs?.status === 'live' ? ' · Live' : qs?.status === 'final' ? ' · Final' : ''}
                    </option>
                  )
                })}
              </Select>
            </div>
            <p className="hint mt-4">{story(game, segment, kind, kind === 'spread' ? spreadLine : line, q)}</p>
            {!closed && kind === 'total' && (line != null || projected != null) && (
              <div className="my-3" title={line != null ? lineSource : undefined}>
                <LineBar
                  now={now}
                  line={line}
                  projected={projected}
                  spread={spread}
                  pick={pickOnBar?.strike ?? null}
                  pickLabel={pickOnBar && pick ? (pick.side === 'under' ? 'Under' : 'Over') : undefined}
                  held={heldStrikes}
                />
              </div>
            )}
            {kind === 'spread' && spreadOpen && (spreadLine != null || marginProj != null) && (
              <div className="my-3">
                <SpreadBar
                  home={game.home}
                  away={game.away}
                  now={marginNow}
                  line={spreadLine}
                  projected={marginProj?.margin_mean ?? null}
                  spread={marginProj?.margin_sd ?? null}
                  pick={spreadPick}
                  held={heldSpreads}
                />
              </div>
            )}
            {closed ? (
              rungs?.length ? (
                <Disclosure title="Closed market" summary="View the last listed prices">
                  {list}
                </Disclosure>
              ) : (
                <p className="my-5 text-sm text-mute">This market has closed.</p>
              )
            ) : (
              <>
                <div className="mt-4 flex items-center justify-between gap-2 border-b border-hair pb-2 text-xs text-mute">
                  <span>{kind === 'total' ? 'Total points' : 'Winning margin'}</span>
                  <span>Select a price to trade</span>
                </div>
                {list}
              </>
            )}
          </section>
          {!desktop && analysis}
          {canChart && (
            <div className="surface inset">
              <button
                onClick={() => setShowChart(!showChart)}
                aria-expanded={showChart}
                className="flex min-h-14 w-full items-center gap-2 text-sm font-medium text-white"
              >
                <ChartNoAxesCombined size={17} className="text-mute" /> Projection chart
                <ChevronDown
                  size={16}
                  className={clsx('ml-auto text-mute transition-transform', showChart && 'rotate-180')}
                />
              </button>
              {showChart && (
                <div className="pb-4">
                  <p className="hint mb-3">
                    {kind === 'total' ? `Line source — ${lineSource}. ` : ''}The shaded band shows the model’s estimated
                    range.
                  </p>
                  <Suspense fallback={<Skeleton className="h-56" />}>
                    <TotalChart
                      key={segment + kind}
                      game={game}
                      segment={segment}
                      kind={kind}
                      timeline={detail ? detail.timeline : null}
                      quarterTimeline={segment === 'game' ? null : (detail?.quarter_timelines?.[segment] ?? [])}
                      positions={positions}
                      loading={!detail}
                    />
                  </Suspense>
                </div>
              )}
            </div>
          )}
          <OnTheFloor game={game} players={detail?.players ?? null} />
        </div>

        <aside className="min-w-0 space-y-5 lg:sticky lg:top-[88px]">
          {order}
          {desktop && <Positions positions={positions} rungs={allRungs} />}
          {desktop && analysis}
          <Disclosure title="Agent activity" defaultOpen={desktop} className="surface inset">
            <ActivityFeed gameId={game.id} limit={6} compact />
          </Disclosure>
        </aside>
      </div>
    </div>
  )
}
