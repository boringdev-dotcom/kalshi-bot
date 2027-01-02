import clsx from 'clsx'
import { ChevronDown, Pause, Play, SlidersHorizontal, Users } from 'lucide-react'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import MarketHeader from '../components/MarketHeader'
import { Badge, Button, Card, Dialog, Disclosure, Empty, Segmented, Skeleton, Stat, type Tone } from '../components/ui'
import { money, pnlColor, relTime } from '../format'
import { propsApi, usePropsBoard, type PropsBoard, type PropsOrderRow } from '../props'
import { useStore } from '../store'
import { formatLimit } from './settings/controls'

const stats: Record<string, string> = { pts: 'points', tpm: 'threes', reb: 'rebounds' }
const statusTone: Record<string, Tone> = {
  filled: 'mint',
  resting: 'peri',
  pending: 'gold',
  failed: 'coral',
  rejected: 'coral',
}
const propName = (stat: string, strike: number) => `${Math.ceil(strike)}+ ${stats[stat] ?? stat}`
const date = (ymd: string) => ymd.replace(/^(\d{4})(\d{2})(\d{2})$/, '$2/$3/$1')

const explanations: Record<string, string> = {
  dry_run: 'Preview',
  skipped_book_depth: 'Price or available quantity outside limits',
  skipped_already_ordered: 'Already ordered',
  skipped_existing_kalshi_pos: 'Already held on Kalshi',
  skipped_max_slate_orders: 'Daily order limit reached',
  skipped_max_slate_cap: 'Daily spending limit reached',
  skipped_max_player_cap: 'Player spending limit reached',
  skipped_cash_buffer: 'Would use reserved cash',
  skipped_size_zero: 'Amount too small for one contract',
  skipped_db_lock: 'Order already reserved',
  location_expired: 'Location verification expired',
  canceled_on_shutdown: 'Canceled when the scanner stopped',
  maker_complete: 'Bid completed',
  maker_canceled_pretip: 'Bid canceled before tip-off',
  maker_posted: 'Bid posted',
  hybrid_taker_fallback: 'Switched from a bid to an immediate order',
  post_only_crossed_took_ioc: 'Price moved, so the bot sent an immediate order',
  taker_ioc: 'Immediate order',
}

function describe(code: string) {
  if (Object.hasOwnProperty.call(explanations, code)) return explanations[code]
  if (!code.startsWith('LIVE_')) return code
  return code
    .replace(/^LIVE_MAKER_RESTING@/, 'Bid placed at ')
    .replace(/^LIVE_MAKER_FILLED@/, 'Bid filled at ')
    .replace(/^LIVE_TAKER(?:_FALLBACK)?@/, 'Immediate order at ')
    .replace(/(\d)c(?=\(|$)/, '$1¢')
    .replace(/\(([\d.]+)cts\)/, ' · $1 contracts')
    .replaceAll('_', ' ')
}

function Orders({ orders }: { orders: PropsOrderRow[] }) {
  if (!orders.length) return <p className="hint pb-5 pt-2">No orders for this period.</p>
  return (
    <ul className="divide-y divide-hair">
      {orders.map((o) => (
        <li key={o.id}>
          <details className="group">
            <summary className="flex cursor-pointer list-none items-center gap-2 py-4 sm:gap-6 [&::-webkit-details-marker]:hidden">
              <span className="min-w-0 flex-1 break-words">
                <span className="block font-medium text-white">{o.player_name}</span>
                <span className="mt-1 block text-xs text-mute">
                  {propName(o.stat_kind, o.strike)} · {o.game_key}
                </span>
              </span>
              <span className="hidden text-[13px] text-mute sm:block">{date(o.slate_ymd)}</span>
              <span className="num hidden text-[13px] text-mute md:block">
                {o.filled_contracts}/{o.target_contracts} filled · {money(o.cost_usd)}
              </span>
              <span className="flex shrink-0 flex-col items-end gap-1.5 sm:flex-row sm:items-center sm:gap-5">
                <Badge tone={statusTone[o.status]} className="capitalize">
                  {o.status === 'canceled_empty' ? 'Canceled' : o.status.replaceAll('_', ' ')}
                </Badge>
                <span
                  className={clsx(
                    'num text-right text-[13px] font-semibold sm:w-24',
                    o.realized_pnl_usd == null && 'hidden sm:block',
                    pnlColor(o.realized_pnl_usd),
                  )}
                >
                  {o.realized_pnl_usd == null ? '—' : money(o.realized_pnl_usd, { sign: true })}
                </span>
              </span>
              <ChevronDown size={15} className="shrink-0 text-dim group-open:rotate-180" />
            </summary>
            <div className="mb-4 space-y-1 rounded-xl bg-ink-800 px-4 py-3 text-[13px] leading-relaxed text-mute">
              <p>
                {date(o.slate_ymd)} · {o.team} · {o.starts_10} {o.starts_10 === 1 ? 'start' : 'starts'} in 10 games{' '}
                {o.star_out_pts >= 15 && `· Star out (${Math.round(o.star_out_pts)} points per game)`}
              </p>
              <p>
                <span className="capitalize">{o.exec_mode.replaceAll('_', ' ')}</span> · {o.initial_bid_cents}¢ bid /{' '}
                {o.initial_ask_cents}¢ ask · {o.limit_cents}¢ limit
              </p>
              <p>
                {o.filled_contracts} of {o.target_contracts} filled
                {o.filled_contracts > 0 && ` at ${o.avg_fill_cents.toFixed(1)}¢`} · Cost {money(o.cost_usd)}
                {o.filled_contracts > 0 && (
                  <>
                    {' '}
                    ·{' '}
                    {o.market_result === 'yes'
                      ? 'Won'
                      : o.market_result === 'no'
                        ? 'Lost'
                        : o.market_result
                          ? 'Voided'
                          : 'Awaiting result'}
                  </>
                )}
              </p>
              {o.note && <p className="break-words">{describe(o.note)}</p>}
            </div>
          </details>
        </li>
      ))}
    </ul>
  )
}

function Lineups({ board }: { board: PropsBoard }) {
  const confirmed = board.games.filter((g) => g.lineups_confirmed).length
  return (
    <Card className="inset">
      <Disclosure
        title="Game lineups"
        summary={board.games.length ? `${confirmed} of ${board.games.length} confirmed` : 'No games listed yet'}
      >
        {board.games.length === 0 && <p className="hint pb-4">No games on the schedule for {date(board.slate_ymd)}.</p>}
        {board.games.map((g) => (
          <div key={g.espn_id} className="flex items-center justify-between gap-2 border-t border-hair py-3 text-[13px]">
            <span className="flex-1 font-medium text-white">{g.game_key}</span>
            <span className="text-mute">
              {g.state === 'post'
                ? 'Final'
                : g.state === 'in'
                  ? 'Live'
                  : new Date(g.start_ts * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}
            </span>
            <span className={clsx('w-28 text-right', g.lineups_confirmed ? 'text-mint' : 'text-mute')}>
              {g.lineups_confirmed ? 'Confirmed' : `${g.away_confirmed + g.home_confirmed}/10 starters`}
            </span>
          </div>
        ))}
      </Disclosure>
    </Card>
  )
}

function Starters({ board }: { board: PropsBoard }) {
  return (
    <section>
      <h2 className="h-section mb-3">Surprise starters</h2>
      {board.triggers.length === 0 ? (
        <Empty
          className="surface !py-7"
          title="No surprise starters yet"
          body="Players who rarely start appear here once their team confirms the lineup."
        />
      ) : (
        <div className="grid gap-4 md:grid-cols-2">
          {board.triggers.map((t) => {
            const matched = board.candidates.filter((c) => c.player === t.player_name && c.team === t.team)
            return (
              <Card key={t.espn_id + t.norm_name} className="p-4">
                <div className="flex flex-wrap items-center gap-2">
                  <h3 className="min-w-0 break-words text-[15px] font-semibold text-white">{t.player_name}</h3>
                  <Badge>
                    {t.team} · {t.position}
                  </Badge>
                  {t.star_out_pts >= 20 && <Badge tone="gold">Star out ({Math.round(t.star_out_pts)} PPG)</Badge>}
                </div>
                <p className="hint mt-1">
                  {t.game_key} · {t.mins_to_tip > 0 ? `${Math.ceil(t.mins_to_tip)} min to tip` : 'Tipping off'} ·{' '}
                  {t.starts_10}/{t.window_n} starts · {t.ppg_10.toFixed(1)} PPG
                </p>
                <div className="mt-3 border-t border-hair pt-3 text-[13px] text-mute">
                  {matched.length
                    ? matched.map((c) => (
                        <div key={c.ticker} className="flex flex-wrap items-center justify-between gap-2 py-1">
                          <span className="flex flex-wrap items-center gap-x-2 gap-y-1">
                            <strong className="font-medium text-white">{propName(c.stat, c.strike)}</strong>
                            <span>
                              {c.bid}¢ bid · {c.ask}¢ ask · {c.ask_size.toFixed(0)} available
                            </span>
                          </span>
                          <span
                            title={c.action}
                            className={clsx(
                              'min-w-0 break-words text-xs',
                              c.action.startsWith('LIVE_')
                                ? 'text-mint'
                                : c.action.startsWith('ERROR')
                                  ? 'text-coral'
                                  : c.book_ok
                                    ? 'text-peri'
                                    : 'text-mute',
                            )}
                          >
                            {describe(c.action)}
                          </span>
                        </div>
                      ))
                    : t.mins_to_tip > 35
                      ? 'Price checks begin 35 minutes before tip-off.'
                      : 'No matching contracts within your limits.'}
                </div>
              </Card>
            )
          })}
        </div>
      )}
    </section>
  )
}

type Action = 'start' | 'pause' | 'scan' | 'settle' | 'cancel'
const labels = {
  start: 'Start bot',
  pause: 'Pause bot',
  scan: 'Scan now',
  settle: 'Check settlements',
  cancel: 'Cancel resting orders',
}
const titles = {
  start: 'Props bot enabled',
  pause: 'Props bot paused',
  scan: 'Scan complete',
  settle: 'Settlements checked',
  cancel: 'Resting orders canceled',
}

export default function Props() {
  const { board, error, update, reload } = usePropsBoard()
  const toast = useStore((s) => s.toast)
  const live = useStore((s) => s.app?.settings.trading_mode === 'live')
  const [period, setPeriod] = useState<'today' | 'recent'>('today')
  const [busy, setBusy] = useState<Action | null>(null)
  const [confirm, setConfirm] = useState<Action | null>(null)
  const [failure, setFailure] = useState('')

  async function run(action: Action) {
    if (busy || !board) return
    setBusy(action)
    setFailure('')
    try {
      const next =
        action === 'scan'
          ? await propsApi.scanNow()
          : action === 'settle'
            ? await propsApi.settleNow()
            : action === 'cancel'
              ? await propsApi.cancelResting()
              : await propsApi.updateSettings({ enabled: action === 'start' })
      update(next)
      setConfirm(null)
      if (action !== 'scan' || !next.last_error) toast({ level: 'success', title: titles[action], body: '' })
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Please try again.'
      if (confirm) setFailure(message)
      else toast({ level: 'error', title: 'Could not complete action', body: message })
    } finally {
      setBusy(null)
    }
  }

  function actionButton(action: Action) {
    const primary = action === 'start' || action === 'pause'
    const needsConfirm =
      action === 'cancel' ||
      (action === 'start' && (live || board?.trading_mode === 'live')) ||
      (action === 'pause' && board?.resting.length) ||
      (action === 'scan' && (board?.armed || (live && board?.settings.enabled)))
    return (
      <Button
        variant={action === 'start' ? 'primary' : 'outline'}
        loading={busy === action}
        disabled={!!busy}
        onClick={() => {
          setFailure('')
          if (needsConfirm) setConfirm(action)
          else void run(action)
        }}
      >
        {primary && (action === 'start' ? <Play size={14} /> : <Pause size={14} />)}
        {labels[action]}
        {action === 'cancel' ? ` (${board?.resting.length})` : ''}
      </Button>
    )
  }

  if (!board)
    return (
      <div className="page">
        <MarketHeader />
        {error ? (
          <Empty
            className="surface"
            title="Could not load player props"
            body={error}
            action={<Button onClick={reload}>Retry</Button>}
          />
        ) : (
          <Skeleton className="h-48 w-full" />
        )}
      </div>
    )
  const { settings, exposure, all_time_summary: all } = board
  return (
    <div className="page">
      <MarketHeader />
      <div className="space-y-5">
        <Card className="panel">
          <div className="flex flex-wrap items-center gap-4">
            <span className="hidden size-12 shrink-0 items-center justify-center rounded-xl bg-accent/10 text-accent sm:flex">
              <Users size={23} />
            </span>
            <div className="min-w-[190px] flex-1">
              <div className="flex flex-wrap items-center gap-2">
                <h2 className="h-section">Player props bot</h2>
                <Badge tone={board.armed ? 'coral' : settings.enabled ? 'gold' : 'slate'}>
                  {board.armed ? 'Live orders on' : settings.enabled ? 'Waiting for live mode' : 'Paused'}
                </Badge>
              </div>
              <p className="hint mt-1">
                Checks {settings.include_reb ? 'points, threes and rebounds' : 'points and threes'} for unexpected NBA
                starters before tip-off.
              </p>
            </div>
            <div className="flex w-full flex-wrap items-center justify-between gap-4 sm:w-auto">
              <Link className="text-link" to="/settings?section=props">
                <SlidersHorizontal size={15} /> Configure
              </Link>
              {actionButton(settings.enabled ? 'pause' : 'start')}
            </div>
          </div>
          {settings.enabled && !board.armed && (
            <p className="mt-3 text-[13px] text-gold">
              Scanning only. Switching to live trading lets this bot place orders, even if the NBA agent is paused.
            </p>
          )}
          <div className="mt-5 grid grid-cols-2 gap-5 border-t border-hair pt-5 md:grid-cols-4">
            <Stat label="Spent today" sub={`of ${formatLimit(exposure.slate_cap_usd)} daily limit`}>
              {money(exposure.slate_spent_usd)}
            </Stat>
            <Stat label="Orders today" sub={`${board.resting.length} resting`}>
              {exposure.slate_orders} <span className="text-sm font-normal text-mute">/ {exposure.max_orders}</span>
            </Stat>
            <Stat label="Realized P&L" sub={`All time · ${all.roi_pct.toFixed(1)}% return`}>
              <span className={pnlColor(all.realized_pnl_usd)}>{money(all.realized_pnl_usd, { sign: true })}</span>
            </Stat>
            <Stat label="Wins / losses" sub={all.voids ? `${all.voids} voided` : 'All time'}>
              {all.wins} / {all.losses}
            </Stat>
          </div>
        </Card>

        {(error || board.last_error) && (
          <div role="alert" className="break-words rounded-xl bg-coral/10 px-4 py-3 text-[13px] text-coral">
            {error || board.last_error}
          </div>
        )}
        <Lineups board={board} />
        <Starters board={board} />

        <Card className="inset">
          <div className="flex flex-wrap items-center justify-between gap-3 py-4">
            <h2 className="h-section">Orders</h2>
            <div className="flex flex-wrap items-center gap-3">
              {board.resting.length > 0 && actionButton('cancel')}
              <Segmented
                id="props-orders"
                value={period}
                onChange={setPeriod}
                options={[
                  { value: 'today', label: 'Today' },
                  { value: 'recent', label: 'Recent' },
                ]}
              />
            </div>
          </div>
          <Orders orders={period === 'today' ? board.today_orders : board.recent_orders} />
        </Card>

        <Card className="inset">
          <Disclosure
            title="Scanner tools"
            summary={board.last_tick ? `Last check ${relTime(board.last_tick)}` : 'Waiting for the first scan'}
          >
            <p className="hint">
              {date(board.slate_ymd)} · {board.tracked_players} players tracked. The bot checks for orders from 35 minutes
              to 1 minute before tip-off.
            </p>
            <div className="flex flex-wrap gap-2 pb-4 pt-3">
              {actionButton('scan')}
              {actionButton('settle')}
            </div>
          </Disclosure>
        </Card>
      </div>

      <Dialog open={!!confirm} title={confirm ? labels[confirm] + '?' : ''} onClose={() => !busy && setConfirm(null)}>
        <p className="hint">
          {confirm === 'cancel' || confirm === 'pause'
            ? `This will cancel ${board.resting.length} resting player props order${board.resting.length === 1 ? '' : 's'}. Filled orders stay open.`
            : `The props bot can place live Kalshi orders up to ${formatLimit(settings.stake_usd)} each, with a daily limit of ${formatLimit(settings.max_per_slate_usd)}.`}
        </p>
        {failure && (
          <p role="alert" className="mt-3 text-sm text-coral">
            {failure}
          </p>
        )}
        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <Button variant="ghost" disabled={!!busy} onClick={() => setConfirm(null)}>
            Go back
          </Button>
          <Button variant="coral" loading={!!busy} onClick={() => confirm && void run(confirm)}>
            {confirm && labels[confirm]}
          </Button>
        </div>
      </Dialog>
    </div>
  )
}
