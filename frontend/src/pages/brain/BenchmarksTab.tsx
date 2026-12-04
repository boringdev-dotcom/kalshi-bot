import clsx from 'clsx'
import { motion } from 'framer-motion'
import { ArrowDownRight, ArrowUpRight, Gauge, ShieldCheck, Sparkles, TrendingUp, Zap } from 'lucide-react'
import { useEffect, useMemo, useState } from 'react'
import { api, ApiError } from '../../api'
import { Badge, Card, Empty, SectionTitle, Segmented, Skeleton, Stat } from '../../components/ui'
import type { BenchmarksPayload, FavsLogPayload, FrontierModelResult, WeeklyBenchmarkRun } from '../../types'

type FrontierMetric = 'mae' | 'pnl' | 'win_rate' | 'logloss' | 'speed'
type WeeklyMetric = 'q4_rmse' | 'all_q_rmse' | 'watch_pnl' | 'watch_prec' | 'ultra_win'

const APOLLO_COLOR = '#19c37d'
const PROVIDER_COLOR: Record<string, string> = {
  Courtside: '#19c37d',
  OpenAI: '#7c8aff',
  Google: '#60a5fa',
  Anthropic: '#e5a44c',
  xAI: '#c084fc',
  Baseline: '#64748b',
}

function modelBarColor(m: FrontierModelResult, metric: FrontierMetric): string {
  if (metric === 'pnl') {
    if (m.edge_pnl_cents > 0) return m.kind === 'apollo' ? APOLLO_COLOR : '#60a5fa'
    if (m.edge_pnl_cents < 0) return '#f2594b'
    return '#4b5563'
  }
  if (m.kind === 'apollo') return APOLLO_COLOR
  if (m.kind === 'baseline') return '#4b5563'
  return PROVIDER_COLOR[m.provider] ?? '#7c8aff'
}

function fmtMs(ms: number): string {
  if (ms < 1) return '<1 ms'
  if (ms < 1000) return `${ms.toFixed(1)} ms`
  return `${(ms / 1000).toFixed(1)} s`
}

function fmtCents(v: number, sign = true): string {
  const s = sign && v > 0 ? '+' : ''
  return `${s}${v.toFixed(1)}¢`
}

/* ───────────────────────── 1. Cursor-style Frontier Bar Chart ───────────────────────── */

function FrontierLeaderboard({ models, currentVersion }: { models: FrontierModelResult[]; currentVersion: string }) {
  const [metric, setMetric] = useState<FrontierMetric>('mae')

  const meta: Record<
    FrontierMetric,
    { title: string; subtitle: string; hint: string; lowerBetter: boolean }
  > = {
    mae: {
      title: 'Final score error (MAE)',
      subtitle: 'Average points off the true final total across 50 unseen 2026 Q4 games.',
      hint: 'Lower is better',
      lowerBetter: true,
    },
    pnl: {
      title: 'Edge betting P&L',
      subtitle: 'Simulated net return (cents) on every +2¢ edge bet each model chose to take.',
      hint: 'Higher is better',
      lowerBetter: false,
    },
    win_rate: {
      title: 'Selective edge win rate',
      subtitle: 'Actual win rate on bets where the model saw ≥2¢ of edge over the market.',
      hint: 'Higher is better',
      lowerBetter: false,
    },
    logloss: {
      title: 'Probability calibration (log-loss)',
      subtitle: 'How accurate the model’s under/over probabilities are — penalizes overconfidence.',
      hint: 'Lower is better',
      lowerBetter: true,
    },
    speed: {
      title: 'Inference speed per game',
      subtitle: 'Average latency to score one live Q4 snapshot (log scale).',
      hint: 'Faster is better',
      lowerBetter: true,
    },
  }

  const rows = useMemo(() => {
    const list = [...models]
    if (metric === 'mae') {
      return list
        .filter((m) => m.total_mae != null)
        .sort((a, b) => (a.total_mae ?? 99) - (b.total_mae ?? 99))
    }
    if (metric === 'pnl') {
      return list.sort((a, b) => b.edge_pnl_cents - a.edge_pnl_cents)
    }
    if (metric === 'win_rate') {
      return list
        .filter((m) => m.edge_win_rate != null && m.edge_bets > 0)
        .sort((a, b) => (b.edge_win_rate ?? 0) - (a.edge_win_rate ?? 0))
    }
    if (metric === 'logloss') {
      return list
        .filter((m) => m.strike_logloss != null)
        .sort((a, b) => (a.strike_logloss ?? 99) - (b.strike_logloss ?? 99))
    }
    return list
      .filter((m) => m.kind !== 'baseline')
      .sort((a, b) => a.avg_ms - b.avg_ms)
  }, [models, metric])

  const maxAbsPnl = useMemo(
    () => Math.max(100, ...rows.map((r) => Math.abs(r.edge_pnl_cents))),
    [rows],
  )

  const barWidthPct = (m: FrontierModelResult): number => {
    if (metric === 'mae') {
      const vals = rows.map((r) => r.total_mae ?? 0)
      const hi = Math.max(...vals, 7.2)
      return Math.max(8, Math.min(100, ((m.total_mae ?? 0) / (hi * 1.05)) * 100))
    }
    if (metric === 'win_rate') {
      const pctVal = (m.edge_win_rate ?? 0) * 100
      return Math.max(8, Math.min(100, ((pctVal - 80) / 20) * 100))
    }
    if (metric === 'logloss') {
      const hi = Math.max(...rows.map((r) => r.strike_logloss ?? 0), 0.48)
      return Math.max(10, Math.min(100, ((m.strike_logloss ?? 0) / (hi * 1.05)) * 100))
    }
    if (metric === 'speed') {
      const logV = Math.log10(Math.max(1, m.avg_ms))
      const logMax = Math.log10(60000)
      return Math.max(5, Math.min(100, (logV / logMax) * 100))
    }
    return 0
  }

  const valueLabel = (m: FrontierModelResult): string => {
    if (metric === 'mae') return `${(m.total_mae ?? 0).toFixed(2)} pts`
    if (metric === 'pnl') return fmtCents(m.edge_pnl_cents)
    if (metric === 'win_rate') {
      const wins = Math.round((m.edge_win_rate ?? 0) * m.edge_bets)
      const losses = m.edge_bets - wins
      return `${((m.edge_win_rate ?? 0) * 100).toFixed(1)}% (${wins}–${losses})`
    }
    if (metric === 'logloss') return (m.strike_logloss ?? 0).toFixed(4)
    return fmtMs(m.avg_ms)
  }

  const bestId = rows[0]?.id

  return (
    <Card className="p-5 sm:p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-[17px] font-semibold tracking-tight text-white">
              {currentVersion} vs. frontier LLMs
            </h2>
            <Badge tone="mint">50 unseen Q4 games</Badge>
          </div>
          <p className="hint mt-1">{meta[metric].subtitle}</p>
        </div>
        <span className="text-xs font-medium text-mute">{meta[metric].hint}</span>
      </div>

      <div className="mt-4 overflow-x-auto pb-1">
        <Segmented<FrontierMetric>
          id="bench-frontier-metric"
          size="sm"
          value={metric}
          onChange={setMetric}
          options={[
            { value: 'mae', label: 'Score error' },
            { value: 'pnl', label: 'Betting P&L' },
            { value: 'win_rate', label: 'Win rate' },
            { value: 'logloss', label: 'Calibration' },
            { value: 'speed', label: 'Speed' },
          ]}
        />
      </div>

      <div className="mt-5 space-y-2.5">
        {rows.map((m, i) => {
          const isApollo = m.kind === 'apollo'
          const isBest = m.id === bestId
          const color = modelBarColor(m, metric)
          return (
            <div
              key={m.id}
              className={clsx(
                'rounded-xl border px-3.5 py-2.5 transition-colors',
                isApollo
                  ? 'border-mint/35 bg-mint/[0.06]'
                  : 'border-hair bg-white/[0.015] hover:bg-white/[0.03]',
              )}
            >
              <div className="mb-1.5 flex items-center justify-between gap-2 text-[13px]">
                <div className="flex min-w-0 items-center gap-2">
                  <span className="num w-4 text-xs text-dim">{i + 1}</span>
                  <span className={clsx('truncate font-medium', isApollo ? 'text-white' : 'text-slate-200')}>
                    {m.name}
                  </span>
                  <span className="hidden text-[11px] text-dim sm:inline">{m.provider}</span>
                  {isBest && (
                    <Badge tone="mint" className="!py-0 text-[10px]">
                      #1
                    </Badge>
                  )}
                </div>
                <span
                  className={clsx(
                    'num shrink-0 font-semibold',
                    metric === 'pnl'
                      ? m.edge_pnl_cents > 0
                        ? 'text-mint'
                        : m.edge_pnl_cents < 0
                          ? 'text-coral'
                          : 'text-mute'
                      : isApollo
                        ? 'text-mint'
                        : 'text-slate-100',
                  )}
                >
                  {valueLabel(m)}
                </span>
              </div>

              {metric === 'pnl' ? (
                <div className="relative h-2.5 w-full overflow-hidden rounded-full bg-white/[0.06]">
                  <div className="absolute inset-y-0 left-1/2 w-px bg-white/20" />
                  <motion.div
                    key={`${m.id}-pnl`}
                    initial={{ width: 0 }}
                    animate={{ width: `${Math.min(50, (Math.abs(m.edge_pnl_cents) / maxAbsPnl) * 50)}%` }}
                    transition={{ duration: 0.45, ease: 'easeOut' }}
                    className="absolute inset-y-0 rounded-full"
                    style={{
                      background: color,
                      left: m.edge_pnl_cents >= 0 ? '50%' : undefined,
                      right: m.edge_pnl_cents < 0 ? '50%' : undefined,
                      boxShadow: isApollo ? '0 0 12px rgba(25,195,125,0.45)' : undefined,
                    }}
                  />
                </div>
              ) : (
                <div className="h-2.5 w-full overflow-hidden rounded-full bg-white/[0.06]">
                  <motion.div
                    key={`${m.id}-${metric}`}
                    initial={{ width: 0 }}
                    animate={{ width: `${barWidthPct(m)}%` }}
                    transition={{ duration: 0.45, ease: 'easeOut' }}
                    className="h-full rounded-full"
                    style={{
                      background: color,
                      boxShadow: isApollo ? '0 0 12px rgba(25,195,125,0.45)' : undefined,
                    }}
                  />
                </div>
              )}
            </div>
          )
        })}
      </div>

      {metric === 'win_rate' && (
        <p className="mt-3 text-xs text-dim">
          Old Formula and Gemini 4 Carbon took 0 bets above the +2¢ edge threshold on these 50 games (actual under rate: 88.0%).
        </p>
      )}
    </Card>
  )
}

/* ───────────────────────── 2. Weekly Improvement Tracker ───────────────────────── */

const WEEKLY_METRICS: Record<
  WeeklyMetric,
  {
    label: string
    subtitle: string
    lowerBetter: boolean
    extract: (r: WeeklyBenchmarkRun) => number | null
    format: (v: number) => string
    formatDelta: (d: number) => string
  }
> = {
  q4_rmse: {
    label: 'Q4 error',
    subtitle: 'Full-season Q4 total RMSE across 818 unseen NBA games (lower = sharper).',
    lowerBetter: true,
    extract: (r) => r.q4_rmse,
    format: (v) => `${v.toFixed(2)} pts`,
    formatDelta: (d) => `${d > 0 ? '+' : ''}${d.toFixed(3)} pts`,
  },
  all_q_rmse: {
    label: 'All-Q error',
    subtitle: 'All-quarter live total RMSE across 61,792 unseen snapshots (lower = sharper).',
    lowerBetter: true,
    extract: (r) => r.all_q_rmse,
    format: (v) => `${v.toFixed(2)} pts`,
    formatDelta: (d) => `${d > 0 ? '+' : ''}${d.toFixed(3)} pts`,
  },
  watch_pnl: {
    label: 'Watch gain',
    subtitle: 'Net cents saved by Apollo Watch early exits vs. always holding (~4,900 unseen bets).',
    lowerBetter: false,
    extract: (r) => r.watch_pnl_gain_cents,
    format: (v) => `${v >= 0 ? '+' : ''}${Math.round(v).toLocaleString()}¢`,
    formatDelta: (d) => `${d >= 0 ? '+' : ''}${Math.round(d).toLocaleString()}¢`,
  },
  watch_prec: {
    label: 'Watch precision',
    subtitle: 'Share of Apollo Watch early sells that truly went on to lose.',
    lowerBetter: false,
    extract: (r) => (r.watch_sell_precision != null ? r.watch_sell_precision * 100 : null),
    format: (v) => `${v.toFixed(1)}%`,
    formatDelta: (d) => `${d >= 0 ? '+' : ''}${d.toFixed(1)}%`,
  },
  ultra_win: {
    label: 'Top-pick win %',
    subtitle: 'Actual win rate on Apollo’s cleanest ≥93% confidence spots.',
    lowerBetter: false,
    extract: (r) => (r.ultra_conf_win_rate != null ? r.ultra_conf_win_rate * 100 : null),
    format: (v) => `${v.toFixed(2)}%`,
    formatDelta: (d) => `${d >= 0 ? '+' : ''}${d.toFixed(2)}%`,
  },
}

function WeeklyProgressChart({ runs }: { runs: WeeklyBenchmarkRun[] }) {
  const [metric, setMetric] = useState<WeeklyMetric>('q4_rmse')
  const cfg = WEEKLY_METRICS[metric]

  const pts = useMemo(
    () =>
      runs
        .map((r) => ({ run: r, val: cfg.extract(r) }))
        .filter((x): x is { run: WeeklyBenchmarkRun; val: number } => x.val != null),
    [runs, cfg],
  )

  const latest = pts[pts.length - 1]
  const prev = pts.length >= 2 ? pts[pts.length - 2] : null
  const delta = latest && prev ? latest.val - prev.val : null
  const improved = delta != null ? (cfg.lowerBetter ? delta < 0 : delta > 0) : null

  // SVG coordinates
  const W = 640
  const H = 220
  const padL = 56
  const padR = 32
  const padT = 28
  const padB = 42
  const innerW = W - padL - padR
  const innerH = H - padT - padB

  const rawMin = pts.length ? Math.min(...pts.map((p) => p.val)) : 0
  const rawMax = pts.length ? Math.max(...pts.map((p) => p.val)) : 1
  const span = Math.max(rawMax - rawMin, Math.abs(rawMax) * 0.05 || 1)
  const yMin = rawMin - span * 0.25
  const yMax = rawMax + span * 0.25

  const xAt = (idx: number) =>
    pts.length <= 1 ? padL + innerW / 2 : padL + (idx / (pts.length - 1)) * innerW
  const yAt = (v: number) => padT + (1 - (v - yMin) / (yMax - yMin)) * innerH

  const linePath = pts.map((p, i) => `${i === 0 ? 'M' : 'L'} ${xAt(i).toFixed(1)} ${yAt(p.val).toFixed(1)}`).join(' ')
  const areaPath =
    pts.length >= 2
      ? `${linePath} L ${xAt(pts.length - 1).toFixed(1)} ${(padT + innerH).toFixed(1)} L ${xAt(0).toFixed(1)} ${(padT + innerH).toFixed(1)} Z`
      : ''

  const yTicks = [yMin, (yMin + yMax) / 2, yMax]

  return (
    <Card className="p-5 sm:p-6">
      <div className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-[17px] font-semibold tracking-tight text-white">Weekly model progress</h2>
            {delta != null && prev && (
              <Badge tone={improved ? 'mint' : 'coral'}>
                {improved ? <ArrowUpRight size={12} /> : <ArrowDownRight size={12} />}
                {cfg.formatDelta(delta)} vs {prev.run.version}
              </Badge>
            )}
          </div>
          <p className="hint mt-1">{cfg.subtitle}</p>
        </div>
        {latest && (
          <div className="text-left sm:text-right">
            <div className="num text-xl font-semibold text-mint">{cfg.format(latest.val)}</div>
            <div className="text-[11px] text-dim">Current ({latest.run.version})</div>
          </div>
        )}
      </div>

      <div className="mt-4 overflow-x-auto pb-1">
        <Segmented<WeeklyMetric>
          id="bench-weekly-metric"
          size="sm"
          value={metric}
          onChange={setMetric}
          options={[
            { value: 'q4_rmse', label: 'Q4 error' },
            { value: 'all_q_rmse', label: 'All-Q error' },
            { value: 'watch_pnl', label: 'Watch gain' },
            { value: 'watch_prec', label: 'Watch precision' },
            { value: 'ultra_win', label: 'Top-pick win %' },
          ]}
        />
      </div>

      <div className="mt-4 w-full overflow-hidden rounded-xl border border-hair bg-ink-950/60 p-3">
        <svg viewBox={`0 0 ${W} ${H}`} className="h-auto w-full" role="img" aria-label="Weekly model progress chart">
          <defs>
            <linearGradient id="apolloAreaGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0%" stopColor="#19c37d" stopOpacity="0.28" />
              <stop offset="100%" stopColor="#19c37d" stopOpacity="0.0" />
            </linearGradient>
          </defs>

          {yTicks.map((t, idx) => {
            const y = yAt(t)
            return (
              <g key={idx}>
                <line x1={padL} y1={y} x2={W - padR} y2={y} stroke="rgba(255,255,255,0.07)" strokeDasharray="3 4" />
                <text x={padL - 8} y={y + 4} textAnchor="end" fill="#6f7179" fontSize="10" className="num">
                  {metric === 'watch_pnl'
                    ? `${Math.round(t)}`
                    : metric === 'watch_prec' || metric === 'ultra_win'
                      ? `${t.toFixed(1)}%`
                      : t.toFixed(2)}
                </text>
              </g>
            )
          })}

          {areaPath && <path d={areaPath} fill="url(#apolloAreaGrad)" />}
          {linePath && (
            <path d={linePath} fill="none" stroke={APOLLO_COLOR} strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" />
          )}

          {pts.map((p, i) => {
            const cx = xAt(i)
            const cy = yAt(p.val)
            const isLast = i === pts.length - 1
            const isBase = p.run.is_baseline
            return (
              <g key={p.run.id}>
                {isLast && <circle cx={cx} cy={cy} r="10" fill="rgba(25,195,125,0.18)" />}
                <circle
                  cx={cx}
                  cy={cy}
                  r={isLast ? 5.5 : 4.5}
                  fill={isBase ? '#64748b' : APOLLO_COLOR}
                  stroke="#0b0c0f"
                  strokeWidth="2"
                />
                <text
                  x={cx}
                  y={cy - 12}
                  textAnchor="middle"
                  fill={isLast ? '#19c37d' : '#e2e8f0'}
                  fontSize="11"
                  fontWeight={isLast ? 700 : 500}
                  className="num"
                >
                  {cfg.format(p.val)}
                </text>
                <text x={cx} y={H - 18} textAnchor="middle" fill="#cbd5e1" fontSize="11" fontWeight="500">
                  {p.run.version}
                </text>
                <text x={cx} y={H - 4} textAnchor="middle" fill="#6f7179" fontSize="10">
                  {p.run.week_label}
                </text>
              </g>
            )
          })}
        </svg>
      </div>

      {/* Release log */}
      <div className="mt-4 divide-y divide-hair rounded-xl border border-hair">
        {[...runs].reverse().map((r) => (
          <div key={r.id} className="flex flex-col gap-1.5 px-4 py-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-2">
                <span className="text-[13px] font-semibold text-white">{r.version}</span>
                <Badge tone={r.is_baseline ? 'slate' : 'mint'}>{r.week_label}</Badge>
                <span className="text-xs text-dim">{r.date}</span>
              </div>
              <p className="mt-0.5 text-xs text-mute">{r.notes}</p>
            </div>
            <div className="flex shrink-0 flex-wrap items-center gap-3 text-xs">
              {r.q4_rmse != null && (
                <span className="num text-slate-200">
                  Q4 <strong className="text-white">{r.q4_rmse.toFixed(2)}</strong>
                </span>
              )}
              {r.watch_pnl_gain_cents != null && !r.is_baseline && (
                <span className="num text-mint">
                  Watch +{Math.round(r.watch_pnl_gain_cents).toLocaleString()}¢
                </span>
              )}
            </div>
          </div>
        ))}
      </div>
    </Card>
  )
}

/* ───────────────────────── 3. Speed vs. Accuracy Pareto Plot ───────────────────────── */

function FrontierScatter({ models }: { models: FrontierModelResult[] }) {
  const pts = useMemo(
    () => models.filter((m) => m.kind !== 'baseline' && m.total_mae != null && m.avg_ms > 0),
    [models],
  )
  const apollo = pts.find((m) => m.kind === 'apollo')

  const W = 580
  const H = 260
  const padL = 52
  const padR = 28
  const padT = 26
  const padB = 40
  const innerW = W - padL - padR
  const innerH = H - padT - padB

  const logMin = Math.log10(1) // 1 ms
  const logMax = Math.log10(100000) // 100 s
  const maeMin = 5.7 // top (best)
  const maeMax = 7.3 // bottom (worst)

  const xAt = (ms: number) => padL + ((Math.log10(Math.max(1, ms)) - logMin) / (logMax - logMin)) * innerW
  const yAt = (mae: number) => padT + ((mae - maeMin) / (maeMax - maeMin)) * innerH

  const xTicks = [
    { ms: 1, label: '1ms' },
    { ms: 10, label: '10ms' },
    { ms: 100, label: '100ms' },
    { ms: 1000, label: '1s' },
    { ms: 10000, label: '10s' },
    { ms: 60000, label: '60s' },
  ]
  const yTicks = [5.8, 6.2, 6.6, 7.0]

  // Small vertical label offsets so closely spaced LLMs stay crystal clear
  const labelOffset = (name: string): { dx: number; dy: number; anchor: 'start' | 'end' } => {
    const n = name.toLowerCase()
    if (n.includes('apollo')) return { dx: 12, dy: 4, anchor: 'start' }
    if (n.includes('grok')) return { dx: -10, dy: 4, anchor: 'end' }
    if (n.includes('neon')) return { dx: 10, dy: -4, anchor: 'start' }
    if (n.includes('sol')) return { dx: -10, dy: -6, anchor: 'end' }
    if (n.includes('fable')) return { dx: -10, dy: 12, anchor: 'end' }
    if (n.includes('carbon')) return { dx: 10, dy: 10, anchor: 'start' }
    if (n.includes('opus')) return { dx: 10, dy: 4, anchor: 'start' }
    return { dx: 10, dy: 4, anchor: 'start' }
  }

  return (
    <Card className="p-5 sm:p-6">
      <div className="flex items-start justify-between gap-2">
        <div>
          <h2 className="text-[17px] font-semibold tracking-tight text-white">Speed vs. accuracy frontier</h2>
          <p className="hint mt-1">Top-left is ideal: lowest score error and fastest live inference.</p>
        </div>
        <Badge tone="mint">↖ Better</Badge>
      </div>

      <div className="mt-4 w-full overflow-hidden rounded-xl border border-hair bg-ink-950/60 p-3">
        <svg viewBox={`0 0 ${W} ${H}`} className="h-auto w-full" role="img" aria-label="Speed versus accuracy scatter plot">
          {/* Grid */}
          {xTicks.map((t) => {
            const x = xAt(t.ms)
            return (
              <g key={t.label}>
                <line x1={x} y1={padT} x2={x} y2={padT + innerH} stroke="rgba(255,255,255,0.06)" />
                <text x={x} y={H - 14} textAnchor="middle" fill="#6f7179" fontSize="10" className="num">
                  {t.label}
                </text>
              </g>
            )
          })}
          {yTicks.map((t) => {
            const y = yAt(t)
            return (
              <g key={t}>
                <line x1={padL} y1={y} x2={W - padR} y2={y} stroke="rgba(255,255,255,0.06)" />
                <text x={padL - 8} y={y + 4} textAnchor="end" fill="#6f7179" fontSize="10" className="num">
                  {t.toFixed(1)}
                </text>
              </g>
            )
          })}

          {/* Frontier crosshair on Apollo */}
          {apollo && apollo.total_mae != null && (
            <g>
              <line
                x1={padL}
                y1={yAt(apollo.total_mae)}
                x2={W - padR}
                y2={yAt(apollo.total_mae)}
                stroke="rgba(25,195,125,0.28)"
                strokeDasharray="4 4"
              />
              <line
                x1={xAt(apollo.avg_ms)}
                y1={padT}
                x2={xAt(apollo.avg_ms)}
                y2={padT + innerH}
                stroke="rgba(25,195,125,0.28)"
                strokeDasharray="4 4"
              />
            </g>
          )}

          {/* Points */}
          {pts.map((m) => {
            const cx = xAt(m.avg_ms)
            const cy = yAt(m.total_mae ?? 6.5)
            const isApollo = m.kind === 'apollo'
            const color = PROVIDER_COLOR[m.provider] ?? '#7c8aff'
            const off = labelOffset(m.name)
            return (
              <g key={m.id}>
                {isApollo && <circle cx={cx} cy={cy} r="13" fill="rgba(25,195,125,0.18)" />}
                <circle
                  cx={cx}
                  cy={cy}
                  r={isApollo ? 6.5 : 5}
                  fill={color}
                  stroke="#0b0c0f"
                  strokeWidth="2"
                />
                <text
                  x={cx + off.dx}
                  y={cy + off.dy}
                  textAnchor={off.anchor}
                  fill={isApollo ? '#19c37d' : '#cbd5e1'}
                  fontSize={isApollo ? '11.5' : '10.5'}
                  fontWeight={isApollo ? '700' : '500'}
                >
                  {m.name}
                </text>
              </g>
            )
          })}

          <text x={W / 2} y={H - 1} textAnchor="middle" fill="#6f7179" fontSize="10">
            Latency per game (log scale)
          </text>
          <text
            x={14}
            y={H / 2}
            textAnchor="middle"
            fill="#6f7179"
            fontSize="10"
            transform={`rotate(-90 14 ${H / 2})`}
          >
            Score MAE (pts · lower = better)
          </text>
        </svg>
      </div>
    </Card>
  )
}

/* ───────────────────────── 4. Full Season Holdout + Trap Filter ───────────────────────── */

function HoldoutBreakdown({ data }: { data: BenchmarksPayload }) {
  const rep = data.eval_report
  const watch = data.watch_test
  const trap = rep.show_favs_trap_filter

  const marketRows = [
    {
      label: 'All-quarter totals',
      base: rep.totals?.all_quarters?.baseline_rmse,
      apollo: rep.totals?.all_quarters?.ensemble_rmse,
      unit: 'RMSE',
    },
    {
      label: 'Q4 totals (closing)',
      base: rep.totals?.q4_only?.baseline_rmse,
      apollo: rep.totals?.q4_only?.ensemble_rmse,
      unit: 'RMSE',
    },
    {
      label: 'Quarter totals',
      base: rep.other_markets?.quarter_totals?.baseline_rmse,
      apollo: rep.other_markets?.quarter_totals?.ensemble_rmse,
      unit: 'RMSE',
    },
    {
      label: 'Quarter spreads',
      base: rep.other_markets?.quarter_spreads?.baseline_rmse,
      apollo: rep.other_markets?.quarter_spreads?.ensemble_rmse,
      unit: 'RMSE',
    },
    {
      label: 'Full-game spreads',
      base: rep.other_markets?.game_spreads?.baseline_rmse,
      apollo: rep.other_markets?.game_spreads?.ensemble_rmse,
      unit: 'RMSE',
    },
    {
      label: 'Q4 overtime prob.',
      base: rep.totals?.overtime?.q4_baseline_logloss,
      apollo: rep.totals?.overtime?.q4_ensemble_logloss,
      unit: 'LL',
    },
  ].filter((r) => r.base != null && r.apollo != null)

  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Card className="p-5 sm:p-6">
        <SectionTitle
          right={
            <Badge tone="slate">
              {rep.test_games ?? 818} games · {(rep.test_snapshots ?? 61792).toLocaleString()} ticks
            </Badge>
          }
        >
          Every NBA market (unseen holdout)
        </SectionTitle>
        <p className="hint mt-1">Apollo v2 beats the old league formula across every single market type.</p>
        <div className="mt-4 divide-y divide-hair">
          {marketRows.map((r) => {
            const base = r.base!
            const apollo = r.apollo!
            const pctGain = ((base - apollo) / base) * 100
            const decimals = r.unit === 'LL' ? 4 : 2
            return (
              <div key={r.label} className="flex items-center justify-between gap-3 py-2.5 text-[13px]">
                <span className="text-slate-200">{r.label}</span>
                <div className="flex items-center gap-3">
                  <span className="num text-xs text-dim line-through">{base.toFixed(decimals)}</span>
                  <span className="num font-semibold text-white">{apollo.toFixed(decimals)}</span>
                  <Badge tone="mint" className="num">
                    -{pctGain.toFixed(1)}%
                  </Badge>
                </div>
              </div>
            )
          })}
        </div>
      </Card>

      <Card className="p-5 sm:p-6">
        <SectionTitle right={<Badge tone="mint">Trap Filter + Watch</Badge>}>
          Where the real edge comes from
        </SectionTitle>
        <p className="hint mt-1">Separating clean 85–90¢ favorites from hidden traps, and bailing early on losers.</p>

        {trap && (
          <div className="mt-4 space-y-2.5">
            {[
              {
                label: 'Apollo ≥93% ultra-clean spots',
                val: (trap.ensemble_ultra_conf_93plus?.actual_win_rate ?? 0) * 100,
                n: trap.ensemble_ultra_conf_93plus?.n ?? 0,
                color: '#19c37d',
              },
              {
                label: 'All 85–90% baseline spots',
                val: (trap.baseline_85_90_all?.actual_win_rate ?? 0) * 100,
                n: trap.baseline_85_90_all?.n ?? 0,
                color: '#64748b',
              },
              {
                label: 'Traps Apollo flagged to skip',
                val: (trap.ensemble_flagged_traps_minus3pct?.actual_win_rate ?? 0) * 100,
                n: trap.ensemble_flagged_traps_minus3pct?.n ?? 0,
                color: '#f2594b',
              },
            ].map((row) => (
              <div key={row.label}>
                <div className="mb-1 flex items-center justify-between text-xs">
                  <span className="text-slate-200">
                    {row.label} <span className="text-dim">({row.n.toLocaleString()})</span>
                  </span>
                  <span className="num font-semibold text-white">{row.val.toFixed(2)}%</span>
                </div>
                <div className="h-2 w-full overflow-hidden rounded-full bg-white/[0.06]">
                  <div
                    className="h-full rounded-full"
                    style={{ width: `${Math.max(10, ((row.val - 70) / 30) * 100)}%`, background: row.color }}
                  />
                </div>
              </div>
            ))}
          </div>
        )}

        <div className="mt-5 grid grid-cols-3 gap-2.5 border-t border-hair pt-4">
          <div>
            <div className="text-[11px] text-dim">Watch precision</div>
            <div className="num mt-0.5 text-base font-semibold text-white">
              {watch.sell_precision != null ? `${(watch.sell_precision * 100).toFixed(1)}%` : '—'}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-dim">Losers saved</div>
            <div className="num mt-0.5 text-base font-semibold text-white">
              {watch.loser_save_rate != null ? `${(watch.loser_save_rate * 100).toFixed(1)}%` : '—'}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-dim">Watch net gain</div>
            <div className="num mt-0.5 text-base font-semibold text-mint">
              {watch.pnl_gain_cents != null ? `+${Math.round(watch.pnl_gain_cents).toLocaleString()}¢` : '—'}
            </div>
          </div>
        </div>
      </Card>
    </div>
  )
}

/* ───────────────────────── 5. Full Comparison Table ───────────────────────── */

function ComparisonTable({ models }: { models: FrontierModelResult[] }) {
  const sorted = useMemo(
    () => [...models].sort((a, b) => (a.total_mae ?? 99) - (b.total_mae ?? 99)),
    [models],
  )
  return (
    <Card className="overflow-hidden">
      <div className="border-b border-hair px-5 py-4">
        <h2 className="text-[15px] font-semibold text-white">All models head-to-head</h2>
        <p className="hint mt-0.5">Identical 50 unseen 2026 Q4 games (88.0% actual under rate).</p>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[680px] text-left text-[13px]">
          <thead>
            <tr className="border-b border-hair text-[11px] uppercase tracking-wider text-dim">
              <th className="px-5 py-3 font-medium">Model</th>
              <th className="px-3 py-3 text-right font-medium">MAE</th>
              <th className="px-3 py-3 text-right font-medium">RMSE</th>
              <th className="px-3 py-3 text-right font-medium">Log-Loss</th>
              <th className="px-3 py-3 text-right font-medium">Bets</th>
              <th className="px-3 py-3 text-right font-medium">Win %</th>
              <th className="px-3 py-3 text-right font-medium">Edge P&L</th>
              <th className="px-5 py-3 text-right font-medium">Latency</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-hair">
            {sorted.map((m) => {
              const isApollo = m.kind === 'apollo'
              return (
                <tr key={m.id} className={clsx(isApollo ? 'bg-mint/[0.06]' : 'hover:bg-white/[0.02]')}>
                  <td className="px-5 py-3">
                    <div className="flex items-center gap-2">
                      <span
                        className="h-2 w-2 shrink-0 rounded-full"
                        style={{ background: PROVIDER_COLOR[m.provider] ?? '#7c8aff' }}
                      />
                      <span className={clsx('font-medium', isApollo ? 'text-white' : 'text-slate-200')}>
                        {m.name}
                      </span>
                      <span className="text-xs text-dim">{m.provider}</span>
                    </div>
                  </td>
                  <td className={clsx('num px-3 py-3 text-right font-medium', isApollo ? 'text-mint' : 'text-slate-200')}>
                    {m.total_mae != null ? m.total_mae.toFixed(2) : '—'}
                  </td>
                  <td className="num px-3 py-3 text-right text-slate-300">
                    {m.total_rmse != null ? m.total_rmse.toFixed(2) : '—'}
                  </td>
                  <td className="num px-3 py-3 text-right text-slate-300">
                    {m.strike_logloss != null ? m.strike_logloss.toFixed(4) : '—'}
                  </td>
                  <td className="num px-3 py-3 text-right text-slate-300">{m.edge_bets}</td>
                  <td className={clsx('num px-3 py-3 text-right font-medium', isApollo ? 'text-mint' : 'text-slate-200')}>
                    {m.edge_win_rate != null ? `${(m.edge_win_rate * 100).toFixed(1)}%` : '—'}
                  </td>
                  <td
                    className={clsx(
                      'num px-3 py-3 text-right font-semibold',
                      m.edge_pnl_cents > 0 ? 'text-mint' : m.edge_pnl_cents < 0 ? 'text-coral' : 'text-dim',
                    )}
                  >
                    {fmtCents(m.edge_pnl_cents)}
                  </td>
                  <td className={clsx('num px-5 py-3 text-right', isApollo ? 'text-mint' : 'text-mute')}>
                    {m.kind === 'baseline' ? '<1 ms' : fmtMs(m.avg_ms)}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
    </Card>
  )
}

/* ───────────────────────── 6. Live Show Favs Audit Log ───────────────────────── */

function ShowFavsAuditLog({ log }: { log: FavsLogPayload | null }) {
  if (!log) return null
  const s = log.summary
  return (
    <Card className="overflow-hidden">
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-hair px-5 py-4">
        <div>
          <h2 className="text-[15px] font-semibold text-white">Live Show favs audit log</h2>
          <p className="hint mt-0.5">
            Every Show favs pick saved with exact clock, score, ask, and Apollo reason — auto-graded when each quarter/game ends.
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <Badge tone="slate" className="num">
            {s.total} logged
          </Badge>
          {s.graded > 0 && (
            <>
              <Badge tone={s.win_rate != null && s.win_rate >= 0.88 ? 'mint' : 'gold'} className="num">
                {s.won}W–{s.lost}L ({((s.win_rate ?? 0) * 100).toFixed(1)}%)
              </Badge>
              <Badge tone={s.sim_pnl_cents >= 0 ? 'mint' : 'coral'} className="num">
                {fmtCents(s.sim_pnl_cents)}
              </Badge>
            </>
          )}
        </div>
      </div>

      {log.items.length === 0 ? (
        <div className="px-5 py-6 text-xs text-dim">
          No live Show favs picks logged yet. Every time you press Show favs on a real game, each pick will appear here and auto-grade once finished.
        </div>
      ) : (
        <div className="divide-y divide-hair">
          {log.items.slice(0, 40).map((item) => {
            const qLabel =
              item.period != null && item.clock
                ? item.period <= 4
                  ? `Q${item.period} ${item.clock}`
                  : `OT ${item.clock}`
                : item.clock || ''
            const edgeCents = Math.round(item.edge * 100)
            return (
              <div key={item.id} className="flex flex-col gap-1.5 px-5 py-3.5 sm:flex-row sm:items-start sm:justify-between">
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-2 text-[13px]">
                    <span className="font-semibold text-white">{item.label}</span>
                    <Badge tone="slate">{item.where_label}</Badge>
                    <span className="num font-medium text-slate-200">{item.ask}¢</span>
                    <span className="num text-xs text-mint">
                      model {Math.round(item.model_p * 100)}% ({edgeCents >= 0 ? '+' : ''}
                      {edgeCents}¢)
                    </span>
                    <Badge tone={item.outcome === 'won' ? 'mint' : item.outcome === 'lost' ? 'coral' : 'slate'}>
                      {item.outcome === 'won'
                        ? `Won${item.final_value != null ? ` (${item.final_value})` : ''}`
                        : item.outcome === 'lost'
                          ? `Lost${item.final_value != null ? ` (${item.final_value})` : ''}`
                          : 'Pending'}
                    </Badge>
                  </div>
                  <p className="mt-1 text-xs text-mute">{item.reason}</p>
                </div>
                <div className="shrink-0 text-left text-[11px] text-dim sm:text-right">
                  <div className="font-medium text-slate-300">
                    {item.score || item.game_label} {qLabel ? `· ${qLabel}` : ''}
                  </div>
                  <div className="num mt-0.5">
                    {item.source === 'apollo_v2' ? 'Apollo v2' : 'Claude'} · {item.ts.slice(0, 16).replace('T', ' ')}Z
                  </div>
                </div>
              </div>
            )
          })}
        </div>
      )}
    </Card>
  )
}

/* ───────────────────────── Main Benchmarks Tab ───────────────────────── */

export default function BenchmarksTab() {
  const [data, setData] = useState<BenchmarksPayload | null>(null)
  const [favsLog, setFavsLog] = useState<FavsLogPayload | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let alive = true
    api
      .benchmarks()
      .then((res) => {
        if (alive) setData(res)
      })
      .catch((e) => {
        if (alive) setError(e instanceof ApiError ? e.message : 'Could not load benchmarks')
      })
    api
      .favsLog(100)
      .then((res) => {
        if (alive) setFavsLog(res)
      })
      .catch(() => {
        /* non-fatal */
      })
    return () => {
      alive = false
    }
  }, [])

  if (error) return <Empty title="Benchmarks unavailable" body={error} />
  if (!data) {
    return (
      <div className="space-y-4">
        <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
          <Skeleton className="h-28" />
          <Skeleton className="h-28" />
          <Skeleton className="h-28" />
          <Skeleton className="h-28" />
        </div>
        <Skeleton className="h-96" />
      </div>
    )
  }

  const apollo = data.frontier_models.find((m) => m.kind === 'apollo')
  const latestRun = data.weekly_runs[data.weekly_runs.length - 1]
  const runnerUpPnl = data.frontier_models
    .filter((m) => m.kind === 'llm')
    .sort((a, b) => b.edge_pnl_cents - a.edge_pnl_cents)[0]

  return (
    <div className="space-y-5">
      {/* Header strip */}
      <div className="flex flex-wrap items-center justify-between gap-3 rounded-2xl border border-mint/25 bg-mint/[0.05] px-5 py-4">
        <div className="flex items-center gap-3">
          <span className="flex h-9 w-9 items-center justify-center rounded-xl bg-mint/15 text-mint">
            <Sparkles size={18} />
          </span>
          <div>
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-[15px] font-semibold text-white">{data.current_version}</span>
              <Badge tone="mint">Active live model</Badge>
              <span className="text-xs text-dim">Updated {data.updated_at}</span>
            </div>
            <p className="mt-0.5 text-xs text-mute">
              Weekly benchmark tracker — updated after each retrain to verify real out-of-sample gains.
            </p>
          </div>
        </div>
      </div>

      {/* Headline KPIs */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <Card className="p-5">
          <Stat
            label="Head-to-head win rate"
            sub={apollo ? `24–1 on ${apollo.edge_bets} edge spots (50 games)` : 'unseen Q4 games'}
          >
            <span className="inline-flex items-center gap-1.5 text-mint">
              <ShieldCheck size={18} />
              {apollo?.edge_win_rate != null ? `${(apollo.edge_win_rate * 100).toFixed(1)}%` : '—'}
            </span>
          </Stat>
        </Card>
        <Card className="p-5">
          <Stat
            label="Score error (MAE)"
            sub={latestRun?.q4_rmse != null ? `${latestRun.q4_rmse.toFixed(2)} Q4 RMSE on 818 games` : 'unseen Q4 games'}
          >
            <span className="inline-flex items-center gap-1.5">
              <TrendingUp size={18} className="text-mint" />
              {apollo?.total_mae != null ? `${apollo.total_mae.toFixed(2)} pts` : '—'}
            </span>
          </Stat>
        </Card>
        <Card className="p-5">
          <Stat
            label="Betting P&L vs #2"
            sub={runnerUpPnl ? `Next best: ${runnerUpPnl.name} (${fmtCents(runnerUpPnl.edge_pnl_cents)})` : '50 unseen games'}
          >
            <span className="text-mint">{apollo ? fmtCents(apollo.edge_pnl_cents) : '—'}</span>
          </Stat>
        </Card>
        <Card className="p-5">
          <Stat label="Live speed & cost" sub="$0 API cost · runs locally on CPU">
            <span className="inline-flex items-center gap-1.5">
              <Zap size={18} className="text-mint" />
              {apollo ? fmtMs(apollo.avg_ms) : '—'}
            </span>
          </Stat>
        </Card>
      </div>

      {/* Cursor-style Frontier Leaderboard + Speed/Accuracy Frontier */}
      <div className="grid gap-5 xl:grid-cols-[minmax(0,1.25fr)_minmax(0,1fr)]">
        <FrontierLeaderboard models={data.frontier_models} currentVersion={data.current_version} />
        <FrontierScatter models={data.frontier_models} />
      </div>

      {/* Weekly Progress Tracker */}
      <WeeklyProgressChart runs={data.weekly_runs} />

      {/* Live Show favs permanent audit log */}
      <ShowFavsAuditLog log={favsLog} />

      {/* Full season 818-game breakdown */}
      <HoldoutBreakdown data={data} />

      {/* Detailed side-by-side table */}
      <ComparisonTable models={data.frontier_models} />

      {/* Footer note on weekly update cadence */}
      <div className="flex items-center gap-2 px-1 text-xs text-dim">
        <Gauge size={13} className="shrink-0" />
        <span>
          Run <code className="rounded bg-white/[0.06] px-1.5 py-0.5 text-slate-300">python -m courtside.ml.record_benchmark --week &quot;W2&quot;</code> after weekly retraining to append a new checkpoint here.
        </span>
      </div>
    </div>
  )
}
