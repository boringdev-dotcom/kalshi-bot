import clsx from 'clsx'
import { ChevronDown } from 'lucide-react'
import { memo, useId, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Area, AreaChart, ReferenceDot, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api, type AccountHistory, type PortfolioScope } from '../../api'
import { Select, Skeleton } from '../../components/ui'
import { money, pnlColor, shortDate } from '../../format'
import { useStore } from '../../store'
import { usePoll } from '../../usePoll'

const GREEN = '#51d8a2'
const RED = '#ff7b7e'
const AXIS_WIDTH = 64
const PT = { timeZone: 'America/Los_Angeles', hour: 'numeric', minute: '2-digit' } as const
const pacificTime = new Intl.DateTimeFormat('en-US', PT)
const pacificTimeWithZone = new Intl.DateTimeFormat('en-US', { ...PT, timeZoneName: 'short' })
const RANGES = {
  '1D': 'Today (PT)',
  '1W': 'Past week',
  '1M': 'Past month',
  '1Y': 'Past year',
  YTD: 'This year',
  MAX: 'All time',
}
type Range = keyof typeof RANGES
type Point = { ts: string; value: number }

function sinceFor(range: Range, dayStart: string) {
  const now = new Date()
  const day = 86_400_000
  switch (range) {
    case '1D':
      return dayStart
    case '1W':
      return new Date(now.getTime() - 7 * day).toISOString()
    case '1M':
    case '1Y': {
      // Clamp the date for short months and leap days.
      const start = new Date(now)
      start.setDate(1)
      start.setMonth(now.getMonth() - (range === '1M' ? 1 : 12))
      const last = new Date(start.getFullYear(), start.getMonth() + 1, 0).getDate()
      start.setDate(Math.min(last, now.getDate()))
      return start.toISOString()
    }
    case 'YTD':
      return new Date(now.getFullYear(), 0, 1).toISOString()
    case 'MAX':
      return undefined
  }
}

function useRange(key: string, initial: Range, label: string) {
  const [params, setParams] = useSearchParams()
  const fromMarkets = key === 'courtside.pnl-range' && params.get('range') === '1D'
  const [saved, setRange] = useState<Range>(() => {
    try {
      const value = localStorage.getItem(key) as Range | null
      if (value && Object.keys(RANGES).includes(value)) return value
    } catch {
      // Private browsing may block storage.
    }
    return initial
  })
  const range = fromMarkets ? '1D' : saved
  const dayStart = useStore((s) => (range === '1D' ? s.app!.account.pnl_day_start : ''))
  const choose = (r: Range) => {
    setRange(r)
    if (fromMarkets) {
      const next = new URLSearchParams(params)
      next.delete('range')
      setParams(next, { replace: true })
    }
    try {
      localStorage.setItem(key, r)
    } catch {
      // The selection still works for this visit.
    }
  }
  const picker = (
    <Select aria-label={label} value={range} onChange={(e) => choose(e.target.value as Range)}>
      {Object.entries(RANGES).map(([r, text]) => (
        <option key={r} value={r}>
          {text}
        </option>
      ))}
    </Select>
  )
  return { range, picker, dayStart }
}

type TipProps = { active?: boolean; payload?: { payload: Point }[]; pnl: boolean; today: boolean }

function ChartTip({ active, payload, pnl, today }: TipProps) {
  if (!active || !payload?.length) return null
  const p = payload[0].payload
  return (
    <div className="rounded-xl border border-hair bg-ink-800 px-3 py-2 shadow-lift">
      <div className={clsx('num text-sm font-semibold', pnl ? pnlColor(p.value) : 'text-white')}>
        {money(p.value, { sign: pnl })}
      </div>
      <div className="num text-xs text-dim">{today ? pacificTimeWithZone.format(Date.parse(p.ts)) : shortDate(p.ts)}</div>
    </div>
  )
}

const compactDollar = new Intl.NumberFormat('en-US', {
  style: 'currency',
  currency: 'USD',
  notation: 'compact',
  minimumFractionDigits: 0,
  maximumFractionDigits: 1,
})

function axisDollar(value: number) {
  if (Math.abs(value) >= 1000) return compactDollar.format(value)
  return money(value, { decimals: Number.isInteger(value) ? 0 : 2 })
}

type CurveProps = { points: Point[]; change: number; pnl: boolean; label: string; today: boolean }

const Curve = memo(function Curve({ points, change, pnl, label, today }: CurveProps) {
  const id = useId()
  const data = points.map((p) => ({ ...p, time: Date.parse(p.ts) }))
  const first = data[0]
  const last = data[data.length - 1]
  const values = points.map((p) => p.value)
  const low = Math.min(...values)
  const high = Math.max(...values)
  const span = high - low
  const color = change < 0 ? RED : change > 0 ? GREEN : '#a2acb8'
  const line = pnl && !change && span ? (low < 0 ? RED : GREEN) : color
  const offset = span ? high / span : 0
  const split = pnl && low < 0 && high > 0
  const ticks = [...new Set([low, 0, high])].filter((v) => v === 0 || Math.abs(v) > span * 0.22)
  const sameDay = new Date(first.time).toDateString() === new Date(last.time).toDateString()
  const sameYear = new Date(first.time).getFullYear() === new Date(last.time).getFullYear()
  const stamp = (time: number) => {
    if (today) return pacificTime.format(time)
    const d = new Date(time)
    if (sameDay) return d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
    if (last.time - first.time < 2 * 86_400_000) return shortDate(d.toISOString())
    return d.toLocaleDateString([], { month: 'short', day: 'numeric', year: sameYear ? undefined : 'numeric' })
  }
  return (
    <div role="img" aria-label={label}>
      <div className="h-24 sm:h-28">
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={data} margin={{ top: 10, right: 0, bottom: 10, left: 0 }}>
            <defs>
              {split && (
                <linearGradient id={id} x1="0" y1="0" x2="0" y2="1">
                  <stop offset={offset} stopColor={GREEN} />
                  <stop offset={offset} stopColor={RED} />
                </linearGradient>
              )}
              <linearGradient id={id + '-fill'} x1="0" y1="0" x2="0" y2="1">
                <stop stopColor={pnl ? GREEN : color} stopOpacity={0.18} />
                <stop offset={pnl ? offset : 1} stopColor={color} stopOpacity={0.01} />
                {pnl && <stop offset={1} stopColor={RED} stopOpacity={0.18} />}
              </linearGradient>
            </defs>
            {/* Leave a hover target past the last dot, even when several trades share a pixel. */}
            <XAxis dataKey="time" type="number" domain={['dataMin', 'dataMax']} padding={{ right: 9 }} hide />
            <YAxis
              hide={!pnl}
              width={AXIS_WIDTH}
              axisLine={false}
              tickLine={false}
              tickSize={0}
              tickMargin={8}
              ticks={pnl ? ticks : undefined}
              tickFormatter={axisDollar}
              domain={span ? [low, high] : [low - 1, high + 1]}
            />
            {pnl && <ReferenceLine y={0} stroke="rgba(255,255,255,0.22)" strokeDasharray="3 4" />}
            <Tooltip
              content={<ChartTip pnl={pnl} today={today} />}
              isAnimationActive={false}
              cursor={{ stroke: 'rgba(255,255,255,0.22)' }}
            />
            <Area
              type={pnl ? 'stepAfter' : 'linear'}
              dataKey="value"
              baseValue={pnl ? 0 : 'dataMin'}
              stroke={split ? `url(#${id})` : line}
              strokeWidth={2}
              fill={`url(#${id}-fill)`}
              fillOpacity={1}
              dot={false}
              activeDot={{ r: 4, fill: '#fff', stroke: '#191c21' }}
              isAnimationActive={false}
            />
            <ReferenceDot x={last.time} y={last.value} r={3.5} fill={color} stroke="#191c21" strokeWidth={1.5} />
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <div
        className="num mt-0.5 flex justify-between gap-1 text-[11px] text-dim sm:text-xs"
        style={{ paddingLeft: pnl ? AXIS_WIDTH : 0 }}
      >
        <span>{stamp(first.time)}</span>
        <span className="text-right">{stamp(last.time)}</span>
      </div>
    </div>
  )
})

function ChartError({ stale, reload }: { stale: boolean; reload: () => void }) {
  return (
    <p className="hint my-2 text-gold" role="alert">
      {stale ? 'This chart may be out of date.' : 'Chart unavailable.'}{' '}
      <button type="button" className="underline" onClick={reload}>
        Retry
      </button>
    </p>
  )
}

export function PnlChart({
  scope,
  label,
  book,
  liveOnly,
  closedCount,
}: {
  scope: PortfolioScope
  label: string
  book: string
  liveOnly: boolean
  closedCount: number | null
}) {
  const { range, picker, dayStart } = useRange('courtside.pnl-range', 'MAX', 'Chart range')
  // Refresh when any ledger settles a trade, and roll the time window forward while idle.
  const { data, error, reload } = usePoll(
    () => api.portfolioPnl(scope, sinceFor(range, dayStart), liveOnly),
    30_000,
    `${book}:${liveOnly}:${scope}:${range}:${dayStart}:${closedCount}`,
  )
  return (
    <div className="inset flex min-w-0 flex-col justify-center gap-2 border-t border-hair py-3 sm:py-5 md:border-l md:border-t-0">
      <div className="flex items-center justify-between gap-2">
        <div className="min-w-0">
          <h2 className="text-[13px] font-medium text-white sm:text-sm">{label} P&amp;L</h2>
          {data && range !== 'MAX' && (
            <div className={clsx('num mt-0.5 break-words text-sm font-semibold', pnlColor(data.change))}>
              {money(data.change, { sign: true })}
            </div>
          )}
        </div>
        {picker}
      </div>
      {error && <ChartError stale={!!data} reload={reload} />}
      {data ? (
        data.count ? (
          <Curve
            points={data.points}
            change={data.change}
            pnl
            today={range === '1D'}
            label={`${label} cumulative settled P&L · ${RANGES[range]} · ${money(data.change, { sign: true })} from ${data.count} closed ${data.count === 1 ? 'trade' : 'trades'}`}
          />
        ) : (
          <p className="hint flex h-28 items-center justify-center rounded-xl bg-ink-950/40 px-2 text-center sm:h-32">
            {range === 'MAX' ? 'Your P&L chart will appear after the first trade closes.' : 'No trades closed in this period.'}
          </p>
        )
      ) : (
        !error && <Skeleton className="h-28 sm:h-32" />
      )}
    </div>
  )
}

function RangeChange({ h }: { h: AccountHistory }) {
  if (h.start == null) return null
  const moved = h.net_deposits
  return (
    <div className="min-w-0 text-[13px]">
      <span className={clsx('num font-medium', pnlColor(h.change))}>
        {money(h.change, { sign: true })} ({h.change >= 0 ? '+' : ''}
        {(h.change_pct * 100).toFixed(2)}%)
      </span>
      {Math.abs(moved) >= 0.01 && (
        <span className="num block text-xs text-dim">
          Leaves out {money(Math.abs(moved))} {moved > 0 ? 'deposited' : 'withdrawn'}
        </span>
      )}
    </div>
  )
}

function AccountChart({ book }: { book: string }) {
  const { range, picker, dayStart } = useRange('courtside.chart-range', '1D', 'Account history period')
  const tick = useStore((s) => s.tradeTick)
  const { data, error, reload } = usePoll(
    () => api.accountHistory(sinceFor(range, dayStart)),
    30_000,
    `${book}:${range}:${dayStart}:${tick}`,
  )
  return (
    <div className="pb-4">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
            <h2 className="label">Account value change</h2>
            {data && <RangeChange h={data} />}
          </div>
          <p className="mt-1 text-xs text-dim">
            {book === 'live' ? 'Includes all markets and open positions. Excludes deposits and withdrawals.' : 'Includes open NBA positions.'}
          </p>
        </div>
        {picker}
      </div>
      {error && <ChartError stale={!!data} reload={reload} />}
      {data ? (
        data.points.length >= 2 ? (
          <Curve
            points={data.points}
            change={data.change}
            pnl={false}
            today={range === '1D'}
            label={`Account value · ${RANGES[range]} · ${money(data.end)}`}
          />
        ) : (
          <p className="hint py-4">Your chart will appear as the account updates.</p>
        )
      ) : (
        !error && <Skeleton className="h-28" />
      )}
    </div>
  )
}

export function AccountValue({ book }: { book: string }) {
  const account = useStore((s) => s.app!.account)
  const [expanded, setExpanded] = useState(false)
  const label = book === 'live' ? 'Kalshi account value' : book === 'sim' ? 'NBA practice value' : 'NBA paper value'
  return (
    <div className="inset col-span-full min-w-0 border-t border-hair">
      <button
        className="flex w-full items-center justify-between gap-2 py-3.5 text-left sm:justify-start sm:gap-8"
        type="button"
        aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}
      >
        <span className="min-w-0 sm:flex sm:items-baseline sm:gap-2">
          <span className="block text-xs text-mute sm:text-[13px]">{label}</span>
          <span className="num mt-1 block break-words font-semibold text-white sm:mt-0">{money(account.equity)}</span>
        </span>
        <span className="min-w-0 sm:flex sm:items-baseline sm:gap-2">
          <span className="block text-xs text-mute sm:text-[13px]">Available cash</span>
          <span className="num mt-1 block break-words font-semibold text-white sm:mt-0">{money(account.cash)}</span>
        </span>
        <span className="flex shrink-0 items-center gap-1.5 text-[13px] text-mute sm:ml-auto">
          <span className="max-sm:sr-only">Account chart</span>
          <ChevronDown className={clsx('transition-transform', expanded && 'rotate-180')} size={16} />
        </span>
      </button>
      {expanded && <AccountChart book={book} />}
    </div>
  )
}
