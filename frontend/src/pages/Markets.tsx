import clsx from 'clsx'
import { AlertTriangle, Bot, ChevronRight, Clock3, Dribbble, FlaskConical } from 'lucide-react'
import { Link } from 'react-router-dom'
import { api } from '../api'
import { agentStatus } from '../components/Layout'
import MarketHeader from '../components/MarketHeader'
import Jersey from '../components/game/Jersey'
import { Empty, LiveDot, Skeleton, Ticker } from '../components/ui'
import { gameClock, money, pnlColor, tradeLabel } from '../format'
import { gameLine } from '../lib'
import { useStore } from '../store'
import type { AppState, Game, Position } from '../types'
import { usePoll } from '../usePoll'

function LivePositionCount({ games }: { games: number }) {
  const { data, error } = usePoll(api.portfolio, 10_000, 'live')
  if (error) return <span title="Open player props unavailable">—</span>
  return <>{data ? games + data.props.positions.length : '—'}</>
}

function TodayPnl({ app }: { app: AppState }) {
  const { account, settings } = app
  const live = settings.trading_mode === 'live'
  // Match Portfolio's combined Today view. The agent's loss check also marks open NBA positions.
  const { data, error } = usePoll(
    () => api.portfolioPnl('all', account.pnl_day_start, false),
    10_000,
    `${settings.trading_mode}:${settings.data_source}:${account.pnl_day_start}:${account.wins + account.losses}`,
  )
  const change = error ? null : data?.change
  const detail = live ? 'Settled NBA games and player props' : 'Closed paper NBA games'
  return (
    <div title={error ? 'Today’s P&L is unavailable' : `${detail} since midnight Pacific time`}>
      <div className="text-xs text-mute sm:text-[13px]">
        Today’s P&amp;L<span className="hidden lg:inline"> (PT)</span>
      </div>
      <div className={clsx('num mt-1.5 text-[17px] font-semibold tracking-tight sm:text-[23px]', pnlColor(change))}>
        {error ? <span className="text-sm text-mute">Unavailable</span> : money(change, { sign: true })}
      </div>
    </div>
  )
}

function Overview() {
  const app = useStore((s) => s.app)
  if (!app) return null
  const { account } = app
  const tone = agentStatus(app)

  return (
    <div className="surface mb-7 grid overflow-hidden md:grid-cols-[2fr_1fr] sm:mb-8">
      <Link
        to="/portfolio?range=1D"
        className="grid grid-cols-[1.2fr_1fr_auto] items-center gap-3 px-4 py-4 transition-colors hover:bg-white/[0.025] sm:grid-cols-3 sm:gap-6 sm:px-6 sm:py-5"
      >
        <div>
          <div className="text-xs text-mute sm:text-[13px]">Portfolio value</div>
          <Ticker
            value={account.equity}
            format={money}
            flash={false}
            className="mt-1.5 block text-[17px] font-semibold tracking-tight text-white sm:text-[23px]"
          />
        </div>
        <TodayPnl app={app} />
        <div>
          <div className="text-xs text-mute sm:text-[13px]">
            <span className="hidden lg:inline">Open </span>
            <span className="lg:lowercase">Positions</span>
          </div>
          <div className="num mt-1.5 text-[17px] font-semibold tracking-tight text-white sm:text-[23px]">
            {app.settings.trading_mode === 'live' ? (
              <LivePositionCount games={account.open_positions} />
            ) : (
              account.open_positions
            )}
          </div>
        </div>
      </Link>
      <Link
        to="/agent"
        className="agent-summary group relative flex items-center gap-2 sm:gap-3 overflow-hidden border-t border-hair px-4 py-3 transition-colors hover:bg-white/[0.035] sm:px-6 md:border-l md:border-t-0"
      >
        <Bot size={21} className="shrink-0 text-accent sm:size-6" />
        <div className="relative flex flex-1 items-center gap-2 md:block">
          <div className="whitespace-nowrap text-[13px] font-medium text-mute">NBA agent</div>
          <div className="flex items-center gap-1.5 text-[13px] font-medium text-white md:mt-1 md:text-[15px] lg:text-base">
            <LiveDot color={tone.color} pulse={app.agent.state === 'acting'} />
            {tone.label}
          </div>
        </div>
        <ChevronRight
          size={18}
          className="relative shrink-0 text-mute transition-transform group-hover:translate-x-0.5 group-hover:text-white"
        />
      </Link>
    </div>
  )
}

function GameCard({ game, mine }: { game: Game; mine: Position[] }) {
  const started = game.state !== 'pre'
  const live = game.state === 'live'
  const line = gameLine(game)
  const pnl = mine.reduce((sum, p) => sum + p.pnl, 0)
  const teams = [game.away, game.home]
  const highRisk = live && game.risk.level === 'high'
  return (
    <Link
      to={`/game/${game.id}`}
      className="surface group block min-w-0 px-4 transition-colors hover:border-white/20 hover:bg-[#1e2127] sm:px-5"
    >
      <div className="flex h-[52px] items-center gap-2 text-[13px]">
        {live && <LiveDot size={7} color="#51d8a2" pulse={false} />}
        <span className={clsx('num font-medium', live ? 'text-mint' : 'text-mute')}>{gameClock(game)}</span>
        {highRisk && (
          <span className="inline-flex items-center gap-1 text-xs text-gold">
            <AlertTriangle size={13} /> Tight finish
          </span>
        )}
        {mine.length > 0 && (
          <span
            className={clsx(
              'num ml-auto min-w-0 truncate rounded-md bg-white/[0.05] px-2 py-1 text-xs font-medium',
              pnlColor(pnl),
            )}
          >
            <span className={clsx('mr-1.5 text-mute', highRisk && 'hidden')}>
              {mine.length === 1 ? tradeLabel(mine[0]) : `${mine.length} positions`}
            </span>
            {money(pnl, { sign: true })}
          </span>
        )}
        <ChevronRight
          size={16}
          className={clsx(
            'shrink-0 text-dim transition-transform group-hover:translate-x-0.5 group-hover:text-white',
            !mine.length && 'ml-auto',
          )}
        />
      </div>
      <div className="space-y-2 pb-4">
        {teams.map((team, i) => (
          <div key={team.abbr} className="flex min-h-9 items-center gap-3">
            <Jersey team={team} />
            <span className="min-w-0 flex-1 text-[15px] font-medium tracking-[-0.02em] text-white sm:text-base">
              {team.name || team.abbr}
            </span>
            {started && (
              <span
                className={clsx(
                  'num text-[23px] font-semibold leading-none tracking-tight',
                  team.score >= teams[1 - i].score ? 'text-white' : 'text-mute',
                )}
              >
                {team.score}
              </span>
            )}
          </div>
        ))}
      </div>
      <div className="grid grid-cols-3 gap-2 border-t border-hair py-3.5">
        <Fact label="Total" value={started ? game.total : null} />
        <Fact label="Line" value={line.value} title={line.source} />
        <Fact label="Projected" value={game.state === 'final' ? null : game.projection?.mean.toFixed(0)} />
      </div>
    </Link>
  )
}

function Fact({ label, value, title }: { label: string; value?: number | string | null; title?: string }) {
  return (
    <div title={title}>
      <div className="text-xs text-dim">{label}</div>
      <div className="num mt-1 text-[15px] font-semibold text-slate-100">{value ?? '—'}</div>
    </div>
  )
}

const SECTIONS = [
  { state: 'live', label: 'Live now' },
  { state: 'pre', label: 'Upcoming' },
  { state: 'final', label: 'Finished' },
]

export default function Markets() {
  const games = useStore((s) => s.games)
  const loaded = useStore((s) => s.gamesLoaded)
  const positions = useStore((s) => s.positions)
  const practice = useStore((s) => s.app?.settings.data_source === 'sim')
  const groups = SECTIONS.map(({ state, label }) => ({
    state,
    label,
    games: games.filter((game) => game.state === state),
  })).filter((group) => group.games.length)
  const grid = 'grid gap-4 md:grid-cols-2 lg:grid-cols-3'
  return (
    <div className="page">
      <MarketHeader />
      <Overview />
      {!loaded ? (
        <div className={grid}>
          {Array.from({ length: 6 }, (_, i) => (
            <Skeleton key={i} className="h-[216px] !rounded-xl2" />
          ))}
        </div>
      ) : !games.length ? (
        <Empty
          className="surface !py-16"
          icon={<Dribbble size={20} />}
          title="No NBA games right now"
          body={
            practice
              ? 'Practice games will appear here as soon as the simulator starts.'
              : 'New games will appear here when the schedule is available.'
          }
          action={
            <div className="flex flex-wrap justify-center gap-x-5">
              <Link to="/settings" className="text-link">
                {practice ? 'Practice settings' : 'Try practice games'} <ChevronRight size={15} />
              </Link>
              <Link to="/timing" className="text-link">
                <Clock3 size={15} /> Timing
              </Link>
            </div>
          }
        />
      ) : (
        <div className="space-y-8">
          {groups.map(({ state, label, games: group }, index) => (
            <section key={state}>
              <div className="mb-3 flex flex-wrap items-center gap-2.5">
                <h2 className="h-section">{label}</h2>
                <span className="num text-sm text-dim">{group.length}</span>
                {practice && (
                  <Link
                    className="inline-flex items-center gap-1.5 border-l border-hair2 pl-2.5 text-xs text-mute hover:text-white"
                    to="/settings"
                    title="Scores and prices are simulated"
                  >
                    <FlaskConical size={13} />{' '}
                    <span>
                      Practice<span className="hidden min-[370px]:inline"> games</span>
                    </span>
                  </Link>
                )}
                {index === 0 && (
                  <Link to="/timing" className="text-link ml-auto max-[370px]:gap-1">
                    <Clock3 size={15} className="max-[370px]:hidden" /> Timing <ChevronRight size={14} />
                  </Link>
                )}
              </div>
              <div className={grid}>
                {group.map((game) => (
                  <GameCard key={game.id} game={game} mine={positions.filter((p) => p.game_id === game.id)} />
                ))}
              </div>
            </section>
          ))}
        </div>
      )}
    </div>
  )
}
