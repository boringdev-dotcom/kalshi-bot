import clsx from 'clsx'
import { Briefcase, ChevronRight } from 'lucide-react'
import { Link, useSearchParams } from 'react-router-dom'
import { api, type PortfolioResults, type PortfolioScope } from '../api'
import Positions from '../components/Positions'
import { Empty, Segmented, Select, Skeleton, Tabs } from '../components/ui'
import { money, pnlColor } from '../format'
import { soccerApi } from '../soccer'
import { useStore } from '../store'
import { usePoll } from '../usePoll'
import { AccountValue, PnlChart } from './portfolio/PortfolioCharts'
import PropPositions from './portfolio/PropPositions'
import TradeHistory from './portfolio/TradeHistory'

const markets: { value: PortfolioScope; label: string }[] = [
  { value: 'all', label: 'Games + props' },
  { value: 'games', label: 'NBA games' },
  { value: 'props', label: 'Player props' },
  { value: 'soccer', label: 'Soccer' },
]

function Summary({ results, count }: { results: PortfolioResults | null; count: number }) {
  return (
    <div className="flex min-w-0 flex-col justify-center gap-5 p-4 sm:gap-7 sm:p-6">
      <div>
        <h2 className="label">All-time settled P&amp;L</h2>
        <div
          className={clsx(
            'num mt-1 break-words text-[32px] font-semibold leading-tight tracking-tight sm:text-[38px]',
            pnlColor(results?.pnl_total),
          )}
        >
          {money(results?.pnl_total, { sign: true })}
        </div>
      </div>
      <dl className="grid grid-cols-[1.15fr_1fr_auto] gap-2 border-t border-hair pt-4 sm:gap-4 sm:pt-5">
        <div className="min-w-0">
          <dt className="text-xs text-mute sm:text-[13px]">Wins / losses</dt>
          <dd className="num mt-1.5 break-words text-[15px] font-semibold text-white sm:text-lg">
            {results ? `${results.wins}W · ${results.losses}L` : '—'}
          </dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs text-mute sm:text-[13px]">
            Open<span className="max-[479px]:sr-only md:max-lg:sr-only"> positions</span>
          </dt>
          <dd className="num mt-1.5 text-[15px] font-semibold text-white sm:text-lg">{results ? count : '—'}</dd>
        </div>
        <div className="min-w-0">
          <dt className="text-xs text-mute sm:text-[13px]">At risk</dt>
          <dd className="num mt-1.5 break-words text-[15px] font-semibold text-white sm:text-lg">
            {money(results?.exposure)}
          </dd>
        </div>
      </dl>
    </div>
  )
}

// Never sum account balances. A filter changes settled results and held cost only.
function nbaResults(
  scope: PortfolioScope,
  live: boolean,
  games: PortfolioResults | null | undefined,
  props: PortfolioResults | undefined,
): PortfolioResults | null {
  if (scope === 'props') return props ?? null
  if (scope === 'games' || !live) return games ?? null
  if (!games || !props) return null
  return {
    pnl_total: games.pnl_total + props.pnl_total,
    wins: games.wins + props.wins,
    losses: games.losses + props.losses,
    exposure: games.exposure + props.exposure,
  }
}

export default function Portfolio() {
  const { account, settings } = useStore((s) => s.app)!
  const positions = useStore((s) => s.positions)
  const [params, setParams] = useSearchParams()
  const market = markets.find((m) => m.value === params.get('market')) ?? markets[0]
  const scope = market.value
  const tab = params.get('tab') === 'history' ? 'history' : 'open'
  const live = settings.trading_mode === 'live'
  const practice = settings.data_source === 'sim'
  const book = live ? 'live' : practice ? 'sim' : 'paper'
  const soccer = scope === 'soccer'
  // This changes only the displayed ledger. Never switch the trading mode to inspect live results.
  const readOnly = !live && !soccer && params.get('view') === 'live'
  const select = (market: PortfolioScope, view = tab, inspectLive = readOnly) => {
    const next = new URLSearchParams()
    if (params.get('range') === '1D') next.set('range', '1D')
    if (market !== 'all') next.set('market', market)
    if (view === 'history') next.set('tab', view)
    if (inspectLive && market !== 'soccer') next.set('view', 'live')
    setParams(next, { replace: true })
  }

  const games = scope === 'all' || scope === 'games'
  const props = scope === 'props' || (scope === 'all' && (live || readOnly))
  const nba = usePoll(api.portfolio, 10_000, book)
  const matches = usePoll(soccerApi.board, 10_000, book)
  const fills = nba.data?.props
  const liveGames = nba.data?.live_games
  const gamePositions = games
    ? positions.filter((p) =>
        live || readOnly ? p.mode === 'live' : p.mode === 'paper' && Boolean(p.simulated) === practice,
      )
    : []
  const propPositions = props ? (fills?.positions ?? []) : []
  const soccerPositions = soccer ? (matches.data?.positions ?? []) : []
  const total = gamePositions.length + propPositions.length + soccerPositions.length
  const results = soccer
    ? (matches.data?.account ?? null)
    : nbaResults(scope, live || readOnly, readOnly ? liveGames : account, fills)
  const closedCount = results ? results.wins + results.losses + (props ? (fills?.voids ?? 0) : 0) : null
  const showBalance = !readOnly && (live || games)
  const source = soccer ? matches : props || readOnly ? nba : null
  const marketName = soccer ? 'soccer' : scope === 'props' ? 'player prop' : 'NBA'
  const hasLive =
    positions.some((p) => p.mode === 'live') ||
    !!(liveGames?.wins || liveGames?.losses || fills?.positions.length || fills?.wins || fills?.losses || fills?.voids)
  const browse = soccer ? '/soccer' : scope === 'props' ? '/props' : '/'
  return (
    <div className="page">
      <div className="page-head">
        <h1 className="h-page">Portfolio</h1>
        <div className="hidden sm:block">
          <Segmented<PortfolioScope> id="portfolio-market" value={scope} options={markets} onChange={(v) => select(v)} />
        </div>
        <Select
          className="sm:hidden"
          aria-label="Portfolio filter"
          value={scope}
          onChange={(e) => select(e.target.value as PortfolioScope)}
        >
          {markets.map(({ value, label }) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </Select>
      </div>
      <section className="surface grid md:grid-cols-[1fr_1.2fr]" aria-label="Portfolio overview">
        <Summary results={results} count={total} />
        {closedCount === null && !source?.error ? (
          <Skeleton className="m-4 h-40" />
        ) : (
          <PnlChart
            scope={scope}
            label={scope === 'all' && !props ? 'NBA games' : market.label}
            book={book}
            liveOnly={readOnly}
            closedCount={closedCount}
          />
        )}
        {showBalance && <AccountValue book={book} />}
        {soccer && !live && matches.data && (
          <div className="inset hint col-span-full border-t border-hair py-3">
            Soccer paper cash · {money(matches.data.account.cash)}
          </div>
        )}
      </section>
      {!live && !soccer && (
        <div className="hint mt-2 flex flex-wrap items-center gap-x-2">
          {readOnly ? (
            <>
              <span>Live results · View only. Trading remains on paper.</span>
              <button className="text-link !text-accent" onClick={() => select('all', tab, false)}>
                Back to paper
              </button>
            </>
          ) : (
            <>
              {scope === 'all' && <span>Paper results include NBA games only. Player props trade live.</span>}
              {scope === 'props' && <span>Live player prop results. Paper scans don’t place orders.</span>}
              {hasLive && (
                <button className="text-link !text-accent" onClick={() => select('all', tab, true)}>
                  View live results
                </button>
              )}
            </>
          )}
        </div>
      )}
      {source?.error && (
        <p role="alert" className="hint mt-3 text-gold">
          {soccer ? 'Soccer' : readOnly ? 'Live portfolio' : 'Player prop'} data{' '}
          {source.data ? 'may be out of date.' : 'is unavailable.'}{' '}
          <button className="underline" onClick={source.reload}>
            Retry
          </button>
        </p>
      )}
      <Tabs<'open' | 'history'>
        id="positions"
        value={tab}
        onChange={(v) => select(scope, v)}
        className="mb-4 mt-3 sm:mt-5"
        tabs={[
          { value: 'open', label: 'Open positions' },
          { value: 'history', label: 'History' },
        ]}
      />
      {tab === 'history' ? (
        <TradeHistory key={book + scope + readOnly} scope={scope} liveOnly={readOnly} />
      ) : (
        <div className="space-y-4">
          <Positions title="NBA games" positions={gamePositions} readOnly={readOnly} />
          <PropPositions positions={propPositions} />
          <Positions title="Soccer" positions={soccerPositions} reload={matches.reload} />
          {!results && !source?.error && <Skeleton className="h-28" />}
          {results && total === 0 && (
            <Empty
              className="surface"
              icon={<Briefcase size={18} />}
              title={`No open ${marketName} positions`}
              body={
                scope === 'props'
                  ? 'Filled player props appear here until they settle.'
                  : 'Your open positions will appear here.'
              }
              action={
                <Link to={browse} className="text-link">
                  {scope === 'props' ? 'View prop orders' : 'Browse markets'} <ChevronRight size={14} />
                </Link>
              }
            />
          )}
        </div>
      )}
    </div>
  )
}
