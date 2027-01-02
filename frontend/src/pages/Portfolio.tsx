import { usePoll } from '../usePoll'
import { AnimatePresence, motion } from 'framer-motion'
import clsx from 'clsx'
import { Briefcase, ChevronDown, ChevronRight, History } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { Area, AreaChart, ResponsiveContainer, Tooltip, YAxis } from 'recharts'
import { api, type AccountHistory } from '../api'
import { Badge, Empty, Select, SimTag, Skeleton, Tabs, Ticker } from '../components/ui'
import Positions from '../components/Positions'
import { cents, money, pnlColor, segmentLabel, shortDate, tradeLabel } from '../format'
import { soccerApi, type STrade } from '../soccer'
import { useStore } from '../store'
import type { Trade } from '../types'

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
function useAccountHistory(range: Range, book: string, refresh: number) {
  const [data, setData] = useState<{ range: Range; book: string; h: AccountHistory | null } | null>(null)
  useEffect(() => {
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
  }, [range, book, refresh])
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
  if (h === undefined) return <Skeleton className="mt-4 h-24 w-full" />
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
      <div className="h-24 sm:h-32">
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

const who = (by: 'agent' | 'user') => (by === 'agent' ? 'Agent' : 'You')

function outcome(t: Trade | STrade): { text: string; className: string } {
  switch (t.exit_reason) {
    case 'settled_win':
      return { text: 'Won', className: 'text-mint' }
    case 'settled_loss':
      return { text: 'Lost', className: 'text-coral' }
    case 'take_profit':
      return { text: 'Took profit', className: 'text-mint' }
    case 'manual':
      return { text: 'Closed by you', className: 'text-mute' }
    case 'sold_on_kalshi':
      return { text: 'Sold on Kalshi', className: 'text-mute' }
    default: {
      if (!('opened_by' in t)) return { text: 'Sold early', className: 'text-mute' }
      const who = t.opened_by === 'user' ? 'Agent sold it' : 'Sold early' // your bet, sold because you had it watched
      if (t.exit_verdict === 'saved') return { text: `${who}: avoided a loss`, className: 'text-mint' }
      if (t.exit_verdict === 'shaken_out') return { text: `${who}: would have won`, className: 'text-gold' }
      return { text: who, className: 'text-mute' }
    }
  }
}

function Fact({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="text-[11px] text-dim">{label}</div>
      <div className="num text-[13px] text-slate-200">{children}</div>
    </div>
  )
}

function TradeRow({ t }: { t: Trade | STrade }) {
  const [open, setOpen] = useState(false)
  const o = outcome(t)
  const nba = 'game_label' in t
  const settled = !nba
    ? null
    : t.final_total == null
      ? 'Game not finished'
      : t.kind === 'spread'
        ? `${t.team ?? 'Backed team'} ${t.final_total > 0 ? `+${t.final_total}` : t.final_total} in ${segmentLabel(t.segment)}`
        : `${t.final_total} points`
  return (
    <li className="border-b border-hair last:border-b-0">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        aria-expanded={open}
        className="flex w-full items-center gap-4 rounded-xl px-1 py-3.5 text-left transition-colors hover:bg-white/[0.035]"
      >
        <span className="min-w-0 flex-1">
          <span className="block break-words text-sm font-semibold text-white">
            {nba ? tradeLabel(t) : t.label}{' '}
            <span className="font-normal text-mute">· {nba ? t.game_label : t.match_label}</span>
          </span>
          <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs text-dim">
            <span className={o.className}>{o.text}</span>
            <span>·</span>
            <span>{nba ? who(t.opened_by) : 'Soccer'}</span>
            <span>·</span>
            <span>{shortDate(t.closed_at)}</span>
            {nba && t.simulated ? <SimTag /> : t.mode === 'paper' && <Badge>Paper</Badge>}
            {t.mode === 'live' && <Badge tone="coral">Live</Badge>}
          </span>
        </span>
        <span className={clsx('num shrink-0 text-sm font-semibold', pnlColor(t.pnl))}>{money(t.pnl, { sign: true })}</span>
        <ChevronDown size={15} className={clsx('shrink-0 text-dim transition-transform', open && 'rotate-180')} />
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: 'auto', opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ duration: 0.16 }}
            className="overflow-hidden"
          >
            <div className="mb-3 grid grid-cols-2 gap-x-6 gap-y-3 rounded-xl bg-ink-800 px-4 py-3 sm:grid-cols-4">
              <Fact label="Bought at → sold at">
                {cents(t.entry_price)} → {cents(t.exit_price)}
              </Fact>
              <Fact label="Cost">
                {money(t.cost)} for {t.contracts}
              </Fact>
              {nba ? (
                <>
                  <Fact label="Settled on">{settled}</Fact>
                  <Fact label="If held to the end">
                    {t.counterfactual_pnl == null ? (
                      'Waiting for the final'
                    ) : (
                      <span className={pnlColor(t.counterfactual_pnl)}>{money(t.counterfactual_pnl, { sign: true })}</span>
                    )}
                  </Fact>
                </>
              ) : (
                <>
                  <Fact label="League">{t.league.toUpperCase()}</Fact>
                  <Fact label="Period">{t.segment === '1h' ? 'First half' : 'Full match'}</Fact>
                </>
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </li>
  )
}

/* ───────────────────────── Page ───────────────────────── */

type Filter = 'all' | 'agent' | 'user' | 'soccer'

function TradeHistory({ mode }: { mode: string }) {
  const trades = useStore((s) => s.trades)
  const [filter, setFilter] = useState<Filter>('all')
  const { data, error } = usePoll(() => soccerApi.trades(100), 15_000, mode)
  const rows = useMemo(() => {
    if (filter === 'soccer') return data ?? []
    if (filter !== 'all') return trades.filter((t) => t.opened_by === filter)
    return [...trades, ...(data ?? [])].sort((a, b) => Date.parse(b.closed_at) - Date.parse(a.closed_at))
  }, [trades, data, filter])
  return (
    <section className="surface inset pb-1 pt-4 sm:pt-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="h-section">Recent trades</h2>
        <Select aria-label="Filter trades" value={filter} onChange={(e) => setFilter(e.target.value as Filter)}>
          <option value="all">All trades</option>
          <option value="agent">NBA · Agent</option>
          <option value="user">NBA · You</option>
          <option value="soccer">Soccer</option>
        </Select>
      </div>
      {error && (filter === 'all' || filter === 'soccer') && (
        <p className="hint my-3 text-gold">Soccer history is unavailable.</p>
      )}
      {rows.length > 0 ? (
        <ul className="mt-2">
          {rows.map((t) => (
            <TradeRow key={('game_label' in t ? 'nba' : 'soccer') + t.id} t={t} />
          ))}
        </ul>
      ) : !data && !error && (filter === 'all' || filter === 'soccer') ? (
        <Skeleton className="my-4 h-20" />
      ) : (
        <Empty
          icon={<History size={18} />}
          title="No finished trades here yet"
          body="Closed and settled positions will appear here."
        />
      )}
    </section>
  )
}

export default function Portfolio() {
  const { account, settings } = useStore((s) => s.app)!
  const positions = useStore((s) => s.positions)
  const tradeTick = useStore((s) => s.tradeTick)
  const [tab, setTab] = useState<'open' | 'history'>('open')
  const live = settings.trading_mode === 'live'
  const practice = settings.data_source === 'sim'
  const book = live ? 'live' : practice ? 'sim' : 'paper'
  const { data: soccer, error, reload } = usePoll(soccerApi.board, 10_000, book)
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
  const history = useAccountHistory(range, book, tradeTick)
  const total = positions.length + (soccer?.positions.length ?? 0)
  const stats = [
    ['Available cash', money(account.cash)],
    ['NBA at risk', money(account.exposure)],
    ['NBA record', `${account.wins}W · ${account.losses}L`],
    ['NBA settled P&L', money(account.pnl_total, { sign: true }), pnlColor(account.pnl_total)],
  ]

  return (
    <div className="page">
      <div className="page-head">
        <h1 className="h-page">Portfolio</h1>
        <Link to="/props" className="text-link">
          Player prop orders <ChevronRight size={14} />
        </Link>
      </div>
      <section className="surface grid md:grid-cols-[1.8fr_1fr]">
        <div className="min-w-0 p-4 sm:p-6">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div>
              <h2 className="label">
                {live ? 'Kalshi account value' : practice ? 'NBA practice value' : 'NBA paper value'}
              </h2>
              <div className="mt-1 text-[28px] font-semibold leading-tight tracking-tight text-white sm:text-4xl">
                <Ticker value={account.equity} format={(n) => money(n)} flash={false} />
              </div>
              {history && (
                <div className="mt-1 text-[13px]">
                  <RangeChange h={history} />
                </div>
              )}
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
        </div>
        <dl className="grid grid-cols-2 gap-4 border-t border-hair p-4 sm:p-6 md:block md:divide-y md:divide-hair md:self-center md:border-l md:border-t-0 md:py-1">
          {stats.map(([label, value, color]) => (
            <div
              key={label}
              className="flex flex-col gap-x-3 gap-y-1 md:flex-row md:flex-wrap md:items-baseline md:justify-between md:py-4"
            >
              <dt className="label">{label}</dt>
              <dd className={clsx('num text-base font-semibold', color || 'text-white')}>{value}</dd>
            </div>
          ))}
        </dl>
      </section>

      <Tabs
        id="positions"
        value={tab}
        onChange={setTab}
        className="mb-4 mt-5 sm:mt-7"
        tabs={[
          { value: 'open', label: 'Open positions', count: total },
          { value: 'history', label: 'History' },
        ]}
      />
      {tab === 'history' ? (
        <TradeHistory mode={settings.trading_mode} />
      ) : (
        <div className="space-y-4">
          <Positions title="NBA" positions={positions} />
          {soccer && soccer.positions.length > 0 && (
            <Positions
              title="Soccer"
              positions={soccer.positions}
              reload={reload}
              summary={`${soccer.account.mode === 'paper' ? money(soccer.account.cash) + ' paper cash · ' : ''}${money(soccer.account.exposure)} at risk`}
            />
          )}
          {error && <p className="hint text-gold">Soccer positions could not be updated.</p>}
          {!soccer && !error && !positions.length && <Skeleton className="h-36 w-full" />}
          {total === 0 && (soccer || error) && (
            <Empty
              className="surface"
              icon={<Briefcase size={18} />}
              title={error ? 'No open NBA positions' : 'No open positions'}
              body="Open NBA and soccer positions appear here."
              action={
                <Link to="/" className="text-link text-accent">
                  Browse markets <ChevronRight size={14} />
                </Link>
              }
            />
          )}
        </div>
      )}
    </div>
  )
}
