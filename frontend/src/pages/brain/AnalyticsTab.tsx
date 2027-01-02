import clsx from 'clsx'
import { RefreshCw } from 'lucide-react'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  Bar,
  BarChart,
  CartesianGrid,
  Cell,
  ComposedChart,
  Line,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts'
import { api, ApiError } from '../../api'
import { Badge, Button, Card, Disclosure, Empty, SectionTitle, Select, Skeleton, Stat } from '../../components/ui'
import type { AnalyticsGroup, AnalyticsPayload } from '../../types'

type MetricKey = 'actual_pnl' | 'held_pnl' | 'edge_pct' | 'watch_delta'
type DaysOption = '1' | '3' | '7' | '14'
type CentView = 'bucket' | 'exact'

const GREEN = '#51d8a2'
const RED = '#ff7b7e'
const BLUE = '#60a5fa'
const GOLD = '#e5a44c'

function fmtMoney(v: number, sign = true): string {
  const s = sign && v > 0 ? '+' : v < 0 ? '-' : ''
  return `${s}$${Math.abs(v).toFixed(2)}`
}

function fmtPct(v: number, sign = false): string {
  const s = sign && v > 0 ? '+' : ''
  return `${s}${v.toFixed(1)}%`
}

function metricValue(g: AnalyticsGroup, m: MetricKey): number {
  return g[m]
}

function formatMetric(v: number, m: MetricKey): string {
  return m === 'edge_pct' ? fmtPct(v, true) : fmtMoney(v, true)
}

function ChartTooltip({
  active,
  payload,
  metric,
}: {
  active?: boolean
  payload?: Array<{ payload: AnalyticsGroup }>
  metric: MetricKey
}) {
  if (!active || !payload?.length) return null
  const g = payload[0].payload
  return (
    <div className="rounded-xl border border-white/10 bg-[#121318]/95 px-3.5 py-2.5 text-xs shadow-xl backdrop-blur">
      <div className="font-semibold text-white">{g.label}</div>
      <div className="mt-1.5 space-y-0.5 num tabular-nums text-slate-300">
        <div>
          Record:{' '}
          <span className="text-white">
            {g.wins}W–{g.losses}L
          </span>{' '}
          ({g.win_rate.toFixed(1)}% vs {g.breakeven.toFixed(1)}% BE)
        </div>
        <div>
          Edge vs BE: <span className={g.edge_pct >= 0 ? 'text-mint' : 'text-coral'}>{fmtPct(g.edge_pct, true)}</span>
        </div>
        <div>
          Actual P&amp;L: <span className={g.actual_pnl >= 0 ? 'text-mint' : 'text-coral'}>{fmtMoney(g.actual_pnl)}</span> (
          {fmtPct(g.actual_roi, true)} ROI)
        </div>
        <div>
          Held P&amp;L: <span className={g.held_pnl >= 0 ? 'text-mint' : 'text-coral'}>{fmtMoney(g.held_pnl)}</span> (
          {fmtPct(g.held_roi, true)} ROI)
        </div>
        <div>
          Early sales: <span className={g.watch_delta >= 0 ? 'text-mint' : 'text-coral'}>{fmtMoney(g.watch_delta)}</span> (
          {g.saves}sv / {g.shakes}sh)
        </div>
        <div className="pt-0.5 text-[11px] text-mute">
          Staked ${g.staked.toFixed(2)} · Avg {g.avg_entry.toFixed(1)}¢ · Active metric{' '}
          {formatMetric(metricValue(g, metric), metric)}
        </div>
      </div>
    </div>
  )
}

function SummaryTable({ rows, title }: { rows: AnalyticsGroup[]; title?: string }) {
  if (!rows.length) return null
  return (
    <Disclosure className="mt-4 border-t border-hair" title="View data table">
      <div className="overflow-x-auto">
        {title && <div className="mb-2 text-xs font-medium text-mute">{title}</div>}
        <table className="w-full min-w-[540px] border-collapse text-left text-xs">
          <thead>
            <tr className="border-b border-hair text-xs text-mute">
              <th className="py-2 pr-3 font-medium">Group</th>
              <th className="px-2 py-2 text-right font-medium">Record</th>
              <th className="px-2 py-2 text-right font-medium">Win % vs. break-even</th>
              <th className="px-2 py-2 text-right font-medium">Actual</th>
              <th className="px-2 py-2 text-right font-medium">Held</th>
              <th className="px-2 py-2 text-right font-medium">Early sales</th>
              <th className="pl-2 py-2 text-right font-medium">Staked</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-white/[0.04] num tabular-nums">
            {rows.map((r) => (
              <tr key={r.label} className="hover:bg-white/[0.02]">
                <td className="py-2 pr-3 font-sans font-medium text-slate-200">{r.label}</td>
                <td className="px-2 py-2 text-right text-slate-300">
                  {r.wins}W–{r.losses}L <span className="text-mute">({r.trades})</span>
                </td>
                <td className="px-2 py-2 text-right">
                  <span className="text-slate-200">{r.win_rate.toFixed(1)}%</span>{' '}
                  <span className={r.edge_pct >= 0 ? 'text-mint' : 'text-coral'}>({fmtPct(r.edge_pct, true)})</span>
                </td>
                <td className={clsx('px-2 py-2 text-right font-semibold', r.actual_pnl >= 0 ? 'text-mint' : 'text-coral')}>
                  {fmtMoney(r.actual_pnl)}
                </td>
                <td className={clsx('px-2 py-2 text-right', r.held_pnl >= 0 ? 'text-mint' : 'text-coral')}>
                  {fmtMoney(r.held_pnl)}
                </td>
                <td
                  className={clsx(
                    'px-2 py-2 text-right',
                    r.watch_delta > 0 ? 'text-mint' : r.watch_delta < 0 ? 'text-coral' : 'text-mute',
                  )}
                >
                  {r.exits > 0 ? `${fmtMoney(r.watch_delta)} (${r.saves}/${r.exits})` : '—'}
                </td>
                <td className="pl-2 py-2 text-right text-mute">${r.staked.toFixed(0)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Disclosure>
  )
}

function ComparisonPill({ group }: { group: AnalyticsGroup }) {
  return (
    <div className="rounded-xl border border-hair bg-white/[0.02] p-3.5">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-semibold text-white">{group.label}</span>
        <span className="num text-[11px] text-mute">
          {group.wins}W–{group.losses}L
        </span>
      </div>
      <div className="mt-2 flex items-baseline justify-between gap-2 num tabular-nums">
        <span className={clsx('text-lg font-semibold', group.actual_pnl >= 0 ? 'text-mint' : 'text-coral')}>
          {fmtMoney(group.actual_pnl)}
        </span>
        <span className={clsx('text-xs', group.edge_pct >= 0 ? 'text-mint' : 'text-coral')}>
          {group.win_rate.toFixed(1)}% ({fmtPct(group.edge_pct, true)})
        </span>
      </div>
      <div className="mt-1 flex items-center justify-between text-[11px] num text-mute">
        <span>Held {fmtMoney(group.held_pnl)}</span>
        <span>Early sales {fmtMoney(group.watch_delta)}</span>
      </div>
    </div>
  )
}

export default function AnalyticsTab() {
  const [view, setView] = useState('daily')
  const revision = useRef(0)
  const [days, setDays] = useState<DaysOption>('7')
  const [postWs, setPostWs] = useState(false)
  const [metric, setMetric] = useState<MetricKey>('actual_pnl')
  const [centView, setCentView] = useState<CentView>('bucket')
  const [kindFilter, setKindFilter] = useState<'all' | 'spread' | 'total'>('all')
  const [sideFilter, setSideFilter] = useState<'all' | 'over' | 'under'>('all')
  const [data, setData] = useState<AnalyticsPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState('')

  const load = useCallback(async (d: DaysOption, ws: boolean) => {
    const request = ++revision.current
    setLoading(true)
    setErr('')
    try {
      const res = await api.analytics(Number(d), ws)
      if (request === revision.current) setData(res)
    } catch (e) {
      if (request !== revision.current) return
      setData(null)
      setErr(e instanceof ApiError ? e.message : 'Could not load analytics')
    } finally {
      if (request === revision.current) setLoading(false)
    }
  }, [])

  useEffect(() => {
    setData(null)
    void load(days, postWs)
    return () => {
      revision.current++
    }
  }, [days, postWs, load])

  const centRows = useMemo(() => {
    if (!data) return []
    return centView === 'bucket' ? data.by_cent_bucket : data.by_exact_cent
  }, [data, centView])

  const filteredTrades = useMemo(() => {
    if (!data) return []
    return data.recent_trades.filter((t) => {
      if (kindFilter !== 'all' && t.kind !== kindFilter) return false
      const isOver = t.side === 'OVER' || t.side === 'YES'
      if (sideFilter === 'over' && !isOver) return false
      if (sideFilter === 'under' && isOver) return false
      return true
    })
  }, [data, kindFilter, sideFilter])

  const metricLabel: Record<MetricKey, string> = {
    actual_pnl: 'Actual P&L',
    held_pnl: 'P&L if held',
    edge_pct: 'Win rate vs. break-even',
    watch_delta: 'Early sale impact',
  }

  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="h-section">Analytics</h2>
        <div className="flex items-center gap-2">
          <Select aria-label="Date range" value={days} onChange={(e) => setDays(e.target.value as DaysOption)}>
            <option value="1">Past day</option>
            <option value="3">Past 3 days</option>
            <option value="7">Past 7 days</option>
            <option value="14">Past 14 days</option>
          </Select>
          <Button
            variant="ghost"
            size="sm"
            aria-label="Refresh analytics"
            title="Refresh analytics"
            onClick={() => void load(days, postWs)}
            loading={loading}
          >
            {!loading && <RefreshCw size={15} />}
          </Button>
        </div>
      </div>
      {err ? (
        <Card className="p-4 text-sm text-coral">{err}</Card>
      ) : loading && !data ? (
        <Skeleton className="h-40 w-full" />
      ) : !data || data.summary.trades === 0 ? (
        <Empty
          className="surface"
          title="No settled NBA trades"
          body="Try a longer date range or check the filter below."
        />
      ) : (
        <>
          <Card className="inset py-5">
            <div className="grid grid-cols-2 gap-x-3 gap-y-5 lg:grid-cols-4">
              <Stat label="Actual P&L" sub={`${fmtPct(data.summary.actual_roi, true)} return`}>
                <span className={data.summary.actual_pnl >= 0 ? 'text-mint' : 'text-coral'}>
                  {fmtMoney(data.summary.actual_pnl)}
                </span>
              </Stat>
              <Stat label="P&L if held" sub={`${fmtPct(data.summary.held_roi, true)} return`}>
                <span className={data.summary.held_pnl >= 0 ? 'text-mint' : 'text-coral'}>
                  {fmtMoney(data.summary.held_pnl)}
                </span>
              </Stat>
              <Stat
                label="Win rate"
                sub={`${data.summary.wins}W · ${data.summary.losses}L · ${data.summary.breakeven.toFixed(1)}% to break even`}
              >
                {data.summary.win_rate.toFixed(1)}%
              </Stat>
              <Stat
                label="Early sales"
                sub={`${data.summary.exits} sold · ${data.summary.saves} helped · ${data.summary.shakes} hurt`}
              >
                <span className={data.summary.watch_delta >= 0 ? 'text-mint' : 'text-coral'}>
                  {fmtMoney(data.summary.watch_delta)}
                </span>
              </Stat>
            </div>
            <p className="hint mt-4 border-t border-hair pt-3">
              {data.summary.trades} settled trades · {fmtMoney(data.summary.staked, false)} staked ·{' '}
              {fmtMoney(data.summary.fees, false)} in fees · {data.source === 'kalshi' ? 'Kalshi fills' : 'Local history'}
            </p>
          </Card>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <Select aria-label="Analytics report" value={view} onChange={(e) => setView(e.target.value)}>
              <option value="daily">Daily results</option>
              <option value="price">Entry prices</option>
              <option value="market">Market types</option>
              <option value="quarter">Quarters and exits</option>
              <option value="ledger">Trade log</option>
            </Select>
            {view !== 'daily' && view !== 'ledger' && (
              <Select aria-label="Chart metric" value={metric} onChange={(e) => setMetric(e.target.value as MetricKey)}>
                {Object.entries(metricLabel).map(([key, label]) => (
                  <option key={key} value={key}>
                    {label}
                  </option>
                ))}
              </Select>
            )}
          </div>
          {view === 'daily' && (
            <>
              {data.by_day.length > 0 && (
                <Card className="p-5">
                  <SectionTitle>Daily profit and loss</SectionTitle>
                  <p className="hint mt-0.5">
                    Bars show daily results. The blue line shows cumulative P&amp;L and the dashed line shows P&amp;L if
                    held.
                  </p>
                  <div className="mt-4 h-[250px] w-full">
                    <ResponsiveContainer width="100%" height="100%">
                      <ComposedChart data={data.by_day} margin={{ top: 10, right: 12, left: 0, bottom: 0 }}>
                        <CartesianGrid strokeDasharray="3 3" stroke="rgba(255,255,255,0.06)" vertical={false} />
                        <XAxis dataKey="label" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                        <YAxis
                          tick={{ fill: '#9ca3af', fontSize: 12 }}
                          axisLine={false}
                          tickLine={false}
                          tickFormatter={(v) => `$${v}`}
                        />
                        <ReferenceLine y={0} stroke="rgba(255,255,255,0.2)" />
                        <Tooltip content={<ChartTooltip metric="actual_pnl" />} />
                        <Bar dataKey="actual_pnl" radius={[5, 5, 0, 0]} maxBarSize={36}>
                          {data.by_day.map((d) => (
                            <Cell
                              key={d.label}
                              fill={d.actual_pnl >= 0 ? 'rgba(25,195,125,0.75)' : 'rgba(242,89,75,0.75)'}
                            />
                          ))}
                        </Bar>
                        <Line type="monotone" dataKey="cum_actual_pnl" stroke={BLUE} strokeWidth={2.5} dot={{ r: 3.5 }} />
                        <Line
                          type="monotone"
                          dataKey="cum_held_pnl"
                          stroke={GOLD}
                          strokeWidth={2}
                          strokeDasharray="4 4"
                          dot={{ r: 3 }}
                        />
                      </ComposedChart>
                    </ResponsiveContainer>
                  </div>
                  <SummaryTable rows={data.by_day} />
                </Card>
              )}
            </>
          )}
          {view === 'price' && (
            <>
              <Card className="p-5">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <SectionTitle>Results by entry price</SectionTitle>
                    <p className="hint mt-0.5">{metricLabel[metric]}</p>
                  </div>
                  <Select
                    aria-label="Price grouping"
                    value={centView}
                    onChange={(e) => setCentView(e.target.value as CentView)}
                  >
                    <option value="bucket">Price ranges</option>
                    <option value="exact">Exact prices</option>
                  </Select>
                </div>
                <div className="mt-4 h-[250px] w-full">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart data={centRows} margin={{ top: 10, right: 12, left: 0, bottom: 0 }}>
                      <CartesianGrid strokeDasharray="3 3" stroke="rgba(255,255,255,0.06)" vertical={false} />
                      <XAxis dataKey="label" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                      <YAxis
                        tick={{ fill: '#9ca3af', fontSize: 12 }}
                        axisLine={false}
                        tickLine={false}
                        tickFormatter={(v) => (metric === 'edge_pct' ? `${v}%` : `$${v}`)}
                      />
                      <ReferenceLine y={0} stroke="rgba(255,255,255,0.2)" />
                      <Tooltip content={<ChartTooltip metric={metric} />} cursor={{ fill: 'rgba(255,255,255,0.04)' }} />
                      <Bar dataKey={metric} radius={[6, 6, 0, 0]} maxBarSize={52}>
                        {centRows.map((entry) => (
                          <Cell key={entry.label} fill={metricValue(entry, metric) >= 0 ? GREEN : RED} />
                        ))}
                      </Bar>
                    </BarChart>
                  </ResponsiveContainer>
                </div>
                <SummaryTable rows={centRows} />
              </Card>
            </>
          )}
          {view === 'market' && (
            <>
              <div className="grid gap-4 lg:grid-cols-3">
                <Card className="p-4">
                  <SectionTitle>Spreads and totals</SectionTitle>
                  <div className="mt-3 space-y-2.5">
                    {data.by_kind.map((g) => (
                      <ComparisonPill key={g.label} group={g} />
                    ))}
                  </div>
                </Card>
                <Card className="p-4">
                  <SectionTitle>Over and under</SectionTitle>
                  <div className="mt-3 space-y-2.5">
                    {data.by_side.map((g) => (
                      <ComparisonPill key={g.label} group={g} />
                    ))}
                  </div>
                </Card>
                <Card className="p-4">
                  <SectionTitle>Quarters and full games</SectionTitle>
                  <div className="mt-3 space-y-2.5">
                    {data.by_scope.map((g) => (
                      <ComparisonPill key={g.label} group={g} />
                    ))}
                  </div>
                </Card>
              </div>
              <Card className="p-5">
                <SectionTitle>Market combinations</SectionTitle>
                <p className="hint mt-0.5">{metricLabel[metric]}</p>
                <div className="mt-4 h-[310px] w-full">
                  <ResponsiveContainer width="100%" height="100%">
                    <BarChart
                      data={data.by_market_type}
                      layout="vertical"
                      margin={{ top: 4, right: 20, left: 20, bottom: 4 }}
                    >
                      <CartesianGrid strokeDasharray="3 3" stroke="rgba(255,255,255,0.06)" horizontal={false} />
                      <XAxis
                        type="number"
                        tick={{ fill: '#9ca3af', fontSize: 12 }}
                        axisLine={false}
                        tickLine={false}
                        tickFormatter={(v) => (metric === 'edge_pct' ? `${v}%` : `$${v}`)}
                      />
                      <YAxis
                        type="category"
                        dataKey="label"
                        width={120}
                        tick={{ fill: '#e5e7eb', fontSize: 12 }}
                        axisLine={false}
                        tickLine={false}
                      />
                      <ReferenceLine x={0} stroke="rgba(255,255,255,0.22)" />
                      <Tooltip content={<ChartTooltip metric={metric} />} cursor={{ fill: 'rgba(255,255,255,0.04)' }} />
                      <Bar dataKey={metric} radius={[0, 6, 6, 0]} maxBarSize={26}>
                        {data.by_market_type.map((entry) => (
                          <Cell key={entry.label} fill={metricValue(entry, metric) >= 0 ? GREEN : RED} />
                        ))}
                      </Bar>
                    </BarChart>
                  </ResponsiveContainer>
                </div>
                <SummaryTable rows={data.by_market_type} />
              </Card>
            </>
          )}
          {view === 'quarter' && (
            <>
              <div className="grid gap-5 lg:grid-cols-2">
                <Card className="p-5">
                  <SectionTitle>Results by period</SectionTitle>
                  <div className="mt-4 h-[220px] w-full">
                    <ResponsiveContainer width="100%" height="100%">
                      <BarChart data={data.by_segment} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                        <CartesianGrid strokeDasharray="3 3" stroke="rgba(255,255,255,0.06)" vertical={false} />
                        <XAxis dataKey="label" tick={{ fill: '#9ca3af', fontSize: 12 }} axisLine={false} tickLine={false} />
                        <YAxis
                          tick={{ fill: '#9ca3af', fontSize: 12 }}
                          axisLine={false}
                          tickLine={false}
                          tickFormatter={(v) => (metric === 'edge_pct' ? `${v}%` : `$${v}`)}
                        />
                        <ReferenceLine y={0} stroke="rgba(255,255,255,0.2)" />
                        <Tooltip content={<ChartTooltip metric={metric} />} cursor={{ fill: 'rgba(255,255,255,0.04)' }} />
                        <Bar dataKey={metric} radius={[6, 6, 0, 0]} maxBarSize={44}>
                          {data.by_segment.map((entry) => (
                            <Cell key={entry.label} fill={metricValue(entry, metric) >= 0 ? GREEN : RED} />
                          ))}
                        </Bar>
                      </BarChart>
                    </ResponsiveContainer>
                  </div>
                </Card>

                <Card className="p-5">
                  <SectionTitle>Impact of early sales</SectionTitle>
                  <p className="hint mt-0.5">Difference from holding to settlement, grouped by sale price.</p>
                  {data.by_watch_exit.length === 0 ? (
                    <div className="mt-8 text-center text-xs text-mute">No early sales in this period.</div>
                  ) : (
                    <div className="mt-4 h-[220px] w-full">
                      <ResponsiveContainer width="100%" height="100%">
                        <BarChart data={data.by_watch_exit} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
                          <CartesianGrid strokeDasharray="3 3" stroke="rgba(255,255,255,0.06)" vertical={false} />
                          <XAxis
                            dataKey="label"
                            tick={{ fill: '#9ca3af', fontSize: 12 }}
                            axisLine={false}
                            tickLine={false}
                          />
                          <YAxis
                            tick={{ fill: '#9ca3af', fontSize: 12 }}
                            axisLine={false}
                            tickLine={false}
                            tickFormatter={(v) => `$${v}`}
                          />
                          <ReferenceLine y={0} stroke="rgba(255,255,255,0.2)" />
                          <Tooltip
                            content={<ChartTooltip metric="watch_delta" />}
                            cursor={{ fill: 'rgba(255,255,255,0.04)' }}
                          />
                          <Bar dataKey="watch_delta" radius={[6, 6, 0, 0]} maxBarSize={48}>
                            {data.by_watch_exit.map((entry) => (
                              <Cell key={entry.label} fill={entry.watch_delta >= 0 ? GREEN : RED} />
                            ))}
                          </Bar>
                        </BarChart>
                      </ResponsiveContainer>
                    </div>
                  )}
                </Card>
              </div>
            </>
          )}
          {view === 'ledger' && (
            <>
              <Card className="p-5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <SectionTitle>Settled NBA trades ({filteredTrades.length})</SectionTitle>
                    {(() => {
                      const withCushion = filteredTrades.filter((t) => t.cushion_pts != null)
                      if (!withCushion.length) return null
                      const winCushions = withCushion.filter((t) => t.won_held).map((t) => t.cushion_pts as number)
                      const avgWin = winCushions.length ? winCushions.reduce((a, b) => a + b, 0) / winCushions.length : null
                      const tightWins = winCushions.filter((c) => c <= 3.5).length
                      const comfyWins = winCushions.filter((c) => c >= 7.5).length
                      return (
                        <p className="hint mt-0.5">
                          {avgWin != null ? `Avg winning cushion +${avgWin.toFixed(1)} pts` : 'Target vs final result'}
                          {winCushions.length > 0 && ` · ${comfyWins} comfortable (≥7.5) · ${tightWins} tight (≤3.5)`}
                        </p>
                      )
                    })()}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Select
                      aria-label="Market type"
                      value={kindFilter}
                      onChange={(e) => setKindFilter(e.target.value as typeof kindFilter)}
                    >
                      <option value="all">All markets</option>
                      <option value="spread">Spreads</option>
                      <option value="total">Totals</option>
                    </Select>
                    <Select
                      aria-label="Trade side"
                      value={sideFilter}
                      onChange={(e) => setSideFilter(e.target.value as typeof sideFilter)}
                    >
                      <option value="all">Both sides</option>
                      <option value="over">Over / Yes</option>
                      <option value="under">Under / No</option>
                    </Select>
                  </div>
                </div>
                <div className="mt-3 overflow-x-auto">
                  <table className="w-full min-w-[780px] border-collapse text-left text-xs">
                    <thead>
                      <tr className="border-b border-hair text-xs text-mute">
                        <th className="py-2 pr-2 font-medium">Date</th>
                        <th className="px-2 py-2 font-medium">Game / Market</th>
                        <th className="px-2 py-2 font-medium">Target</th>
                        <th className="px-2 py-2 font-medium">Made / Margin</th>
                        <th className="px-2 py-2 text-right font-medium">Entry</th>
                        <th className="px-2 py-2 text-right font-medium">Exit / Res</th>
                        <th className="px-2 py-2 text-right font-medium">Actual</th>
                        <th className="pl-2 py-2 text-right font-medium">Held</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-white/[0.04] num tabular-nums">
                      {filteredTrades.slice(0, 60).map((t) => {
                        const cushion = t.cushion_pts
                        const cushionTone =
                          cushion == null
                            ? 'text-mute'
                            : cushion >= 6
                              ? 'text-mint'
                              : cushion > 0
                                ? 'text-amber-300'
                                : 'text-coral'
                        return (
                          <tr key={`${t.t}-${t.ticker}`} className="hover:bg-white/[0.02]">
                            <td className="py-2 pr-2 text-mute">{t.date.slice(5)}</td>
                            <td className="px-2 py-2 font-sans text-slate-200">
                              <span className="font-semibold text-white">{t.game}</span>{' '}
                              <span className="text-mute">
                                {t.segment} {t.kind}
                              </span>{' '}
                              <Badge tone={t.side === 'OVER' || t.side === 'YES' ? 'gold' : undefined}>{t.side}</Badge>
                            </td>
                            <td className="px-2 py-2 text-slate-200">{t.target_label ?? '—'}</td>
                            <td className="px-2 py-2" title={t.score_detail ?? undefined}>
                              {t.actual_label ? (
                                <span className="inline-flex items-baseline gap-1.5">
                                  <span className="text-white">{t.actual_label}</span>
                                  {cushion != null && (
                                    <span className={clsx('text-[11px] font-semibold', cushionTone)}>
                                      ({cushion > 0 ? `+${cushion.toFixed(1)}` : cushion.toFixed(1)})
                                    </span>
                                  )}
                                </span>
                              ) : (
                                <span className="text-mute">—</span>
                              )}
                            </td>
                            <td className="px-2 py-2 text-right text-slate-300">
                              {t.contracts.toFixed(0)}× @ {t.entry_px.toFixed(0)}¢
                            </td>
                            <td className="px-2 py-2 text-right">
                              {t.exited && t.exit_px != null ? (
                                <span className={t.watch_delta >= 0 ? 'text-mint' : 'text-coral'}>
                                  Sold {t.exit_px.toFixed(0)}¢ ({fmtMoney(t.watch_delta)})
                                </span>
                              ) : (
                                <span className={t.won_held ? 'text-mint' : 'text-coral'}>
                                  {t.won_held ? 'WIN' : 'LOSS'}
                                </span>
                              )}
                            </td>
                            <td
                              className={clsx(
                                'px-2 py-2 text-right font-semibold',
                                t.actual_pnl >= 0 ? 'text-mint' : 'text-coral',
                              )}
                            >
                              {fmtMoney(t.actual_pnl)}
                            </td>
                            <td className={clsx('pl-2 py-2 text-right', t.held_pnl >= 0 ? 'text-mint' : 'text-coral')}>
                              {fmtMoney(t.held_pnl)}
                            </td>
                          </tr>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              </Card>
            </>
          )}
        </>
      )}
      <Disclosure className="surface inset" title={postWs ? 'Trade filter · After Dec 17 only' : 'Trade filter'}>
        <label className="flex items-center gap-2 pb-4 text-[13px] text-mute">
          <input
            type="checkbox"
            className="size-4 accent-accent"
            checked={postWs}
            onChange={(e) => setPostWs(e.target.checked)}
          />
          Only include trades since the December 2026 feed update
        </label>
      </Disclosure>
    </div>
  )
}
