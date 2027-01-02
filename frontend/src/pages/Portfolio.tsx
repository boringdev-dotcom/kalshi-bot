import clsx from 'clsx'
import { Briefcase, ChevronDown, ChevronRight } from 'lucide-react'
import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Area, AreaChart, ResponsiveContainer, Tooltip, YAxis } from 'recharts'
import { api, type AccountHistory, type PortfolioResults, type PortfolioScope } from '../api'
import Positions from '../components/Positions'
import { Empty, Segmented, Select, Skeleton, Tabs, Ticker } from '../components/ui'
import { money, pnlColor, shortDate } from '../format'
import { useMediaQuery } from '../lib'
import { soccerApi } from '../soccer'
import { useStore } from '../store'
import { usePoll } from '../usePoll'
import PropPositions from './portfolio/PropPositions'
import TradeHistory from './portfolio/TradeHistory'

const GREEN = '#51d8a2'
const RED = '#ff7b7e'

/* ───────────────────────── Account chart ───────────────────────── */

function ChartTip({
  active,
  payload,
  range,
}: {
  active?: boolean
  payload?: { payload: { ts: string; value: number } }[]
  range: Range
}) {
  if (!active || !payload?.length) return null
  const p = payload[0].payload
  const d = new Date(p.ts)
  const when =
    range === '1D'
      ? d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
      : range === '1W' || range === '1M'
        ? shortDate(p.ts)
        : d.toLocaleDateString([], { month: 'short', day: 'numeric', year: 'numeric' })
  return (
    <div className="rounded-xl bg-ink-800 px-3 py-2 shadow-lift">
      <div className="num text-sm font-semibold text-white">{money(p.value)}</div>
      <div className="num text-xs text-dim">{when}</div>
    </div>
  )
}

const RANGES = ['1D', '1W', '1M', '1Y', 'YTD', 'MAX'] as const
type Range = (typeof RANGES)[number]
const RANGE_KEY = 'courtside.chart-range'
const RANGE_WORDS: Record<Range, string> = {
  '1D': 'Past day',
  '1W': 'Past week',
  '1M': 'Past month',
  '1Y': 'Past year',
  YTD: 'This year',
  MAX: 'All time',
}

function sinceFor(r: Range): string | undefined {
  const now = new Date()
  const day = 86_400_000
  switch (r) {
    case '1D':
      return new Date(now.getTime() - day).toISOString()
    case '1W':
      return new Date(now.getTime() - 7 * day).toISOString()
    case '1M':
      return new Date(new Date(now).setMonth(now.getMonth() - 1)).toISOString()
    case '1Y':
      return new Date(new Date(now).setFullYear(now.getFullYear() - 1)).toISOString()
    case 'YTD':
      return new Date(now.getFullYear(), 0, 1).toISOString()
    default:
      return undefined
  }
}

/** Account changes exclude deposits and withdrawals. */
function useAccountHistory(range: Range, book: string, refresh: number, visible: boolean) {
  const [data, setData] = useState<{ range: Range; book: string; h: AccountHistory | null } | null>(null)
  useEffect(() => {
    if (!visible) return
    let alive = true
    const load = () =>
      api
        .accountHistory(sinceFor(range))
        .then((h) => alive && setData({ range, book, h }))
        .catch(() => alive && setData({ range, book, h: null }))
    void load()
    const t = window.setInterval(load, 30_000)
    return () => {
      alive = false
      window.clearInterval(t)
    }
  }, [range, book, refresh, visible])
  return data?.range === range && data.book === book ? data.h : undefined
}

function RangeChange({ h }: { h: AccountHistory }) {
  if (h.start == null) return null
  const moved = h.net_deposits
  return (
    <>
      <span className={clsx('num font-medium', pnlColor(h.change))}>
        {money(h.change, { sign: true })} ({h.change >= 0 ? '+' : ''}
        {(h.change_pct * 100).toFixed(2)}%)
      </span>

      {Math.abs(moved) >= 0.01 && (
        <span className="num block text-xs text-dim">
          Leaves out {money(Math.abs(moved))} {moved > 0 ? 'deposited' : 'withdrawn'}
        </span>
      )}
    </>
  )
}

function AccountChart({ h, range }: { h: AccountHistory | null | undefined; range: Range }) {
  if (h === undefined) return <Skeleton className="mt-3 h-20 w-full" />
  if (!h || h.points.length < 2)
    return (
      <p className="hint mt-4 flex h-16 items-center justify-center rounded-xl bg-ink-950/50">
        {h ? 'Your chart will appear as the account updates.' : 'Account history is unavailable.'}
      </p>
    )
  const color = h.change >= 0 ? GREEN : RED
  const stamp = (ts: string) =>
    range === '1D' ? new Date(ts).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : shortDate(ts)
  return (
    <div className="mt-3">
      <div className="h-20">
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={h.points} margin={{ top: 6, right: 0, bottom: 4, left: 0 }}>
            <defs>
              <linearGradient id="value-fill" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor={color} stopOpacity={0.18} />
                <stop offset="100%" stopColor={color} stopOpacity={0.01} />
              </linearGradient>
            </defs>
            <YAxis hide domain={['dataMin', 'dataMax']} />
            <Tooltip content={<ChartTip range={range} />} cursor={{ stroke: 'rgba(255,255,255,0.18)' }} />
            <Area
              dataKey="value"
              type="linear"
              stroke={color}
              fill="url(#value-fill)"
              strokeWidth={2}
              dot={false}
              isAnimationActive={false}
            />
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <div className="num mt-1 flex justify-between text-xs text-dim">
        <span>{stamp(h.points[0].ts)}</span>
        <span>{stamp(h.points[h.points.length - 1].ts)}</span>
      </div>
    </div>
  )
}

function AccountValue({ book }: { book: string }) {
  const account = useStore((s) => s.app!.account)
  const tradeTick = useStore((s) => s.tradeTick)
  const [range, setRangeState] = useState<Range>(() => {
    try {
      const r = localStorage.getItem(RANGE_KEY) as Range | null
      return r && RANGES.includes(r) ? r : '1D'
    } catch {
      return '1D'
    }
  })
  const setRange = (r: Range) => {
    setRangeState(r)
    try {
      localStorage.setItem(RANGE_KEY, r)
    } catch {
      // the choice just won't be remembered
    }
  }
  const wide = useMediaQuery('(min-width: 768px)')
  const [expanded, setExpanded] = useState(false)
  const visible = wide || expanded
  const history = useAccountHistory(range, book, tradeTick, visible)
  const label = book === 'live' ? 'Kalshi account value' : book === 'sim' ? 'NBA practice value' : 'NBA paper value'
  return (
    <div className="inset min-w-0 border-t border-hair md:border-l md:border-t-0 md:py-5">
      {!wide && (
        <button
          className="flex w-full items-center justify-between gap-2 py-3.5 text-left"
          type="button"
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          <span className="min-w-0">
            <span className="block text-xs text-mute">{label}</span>
            <span className="num mt-1 block break-words font-semibold text-white">{money(account.equity)}</span>
          </span>
          <span className="min-w-0">
            <span className="block text-xs text-mute">Available cash</span>
            <span className="num mt-1 block break-words font-semibold text-white">{money(account.cash)}</span>
          </span>
          <span className="sr-only">Account chart</span>
          <ChevronDown className={clsx('shrink-0 text-mute transition-transform', expanded && 'rotate-180')} size={16} />
        </button>
      )}
      {visible && (
        <div className="max-md:pb-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="min-w-0 flex-1">
              {wide && <h2 className="label">{label}</h2>}
              <div className="mt-1 flex flex-wrap items-baseline gap-x-3 gap-y-1">
                {wide && (
                  <Ticker
                    value={account.equity}
                    format={money}
                    flash={false}
                    className="break-words text-xl font-semibold tracking-tight text-white"
                  />
                )}
                {history && (
                  <div className="text-xs">
                    <RangeChange h={history} />
                  </div>
                )}
              </div>
            </div>
            <Select aria-label="Chart range" value={range} onChange={(e) => setRange(e.target.value as Range)}>
              {RANGES.map((r) => (
                <option key={r} value={r}>
                  {RANGE_WORDS[r]}
                </option>
              ))}
            </Select>
          </div>
          <AccountChart h={history} range={range} />
          {wide && (
            <div className="hint mt-2">
              Available cash <span className="num ml-1 font-medium text-white">{money(account.cash)}</span>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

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
  const scope = markets.find((m) => m.value === params.get('market'))?.value ?? 'all'
  const tab = params.get('tab') === 'history' ? 'history' : 'open'
  const live = settings.trading_mode === 'live'
  const practice = settings.data_source === 'sim'
  const book = live ? 'live' : practice ? 'sim' : 'paper'
  const soccer = scope === 'soccer'
  // This changes only the displayed ledger. Never switch the trading mode to inspect live results.
  const readOnly = !live && !soccer && params.get('view') === 'live'
  const select = (market: PortfolioScope, view = tab, inspectLive = readOnly) => {
    const next = new URLSearchParams()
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
  const showChart = !readOnly && (live || games)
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
      <section className={clsx('surface grid', showChart && 'md:grid-cols-[1fr_1.1fr]')} aria-label="Portfolio overview">
        <Summary results={results} count={total} />
        {showChart && <AccountValue book={book} />}
        {soccer && !live && matches.data && (
          <div className="inset hint border-t border-hair py-3">Soccer paper cash · {money(matches.data.account.cash)}</div>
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
