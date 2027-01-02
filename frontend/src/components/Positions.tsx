import clsx from 'clsx'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { api, ApiError } from '../api'
import { count } from '../book'
import { cents, money, pct, pnlColor, relTime, tradeLabel } from '../format'
import { bidOf, fee } from '../lib'
import { soccerApi, type SPosition } from '../soccer'
import { useStore } from '../store'
import type { LadderRung, Position } from '../types'
import { SellPreview, soldToast } from './SellPreview'
import { WatchPill } from './Watch'
import { Badge, Button, Dialog, SimTag } from './ui'

type Holding = Position | SPosition
type Group = { title?: string; summary?: string; readOnly?: boolean } & (
  | { positions: Position[]; rungs?: LadderRung[]; reload?: never }
  | { positions: SPosition[]; rungs?: never; reload: () => Promise<void> }
)

function describe(p: Holding) {
  return 'match_id' in p
    ? { label: p.label, event: p.match_label, route: `/soccer/${p.match_id}` }
    : { label: tradeLabel(p), event: p.game_label, route: `/game/${p.game_id}` }
}

/** Use the same sale preview on the NBA, soccer and portfolio screens. */
function SellDialog({
  position: p,
  rungs,
  reload,
  onClose,
}: {
  position: Holding
  reload?: () => Promise<void>
  rungs?: LadderRung[]
  onClose: () => void
}) {
  const [busy, setBusy] = useState(false)
  const toast = useStore((s) => s.toast)
  const addTrade = useStore((s) => s.addTrade)
  const [error, setError] = useState('')
  const { label, event } = describe(p)
  const rung = rungs?.find((x) => x.ticker === p.ticker)
  // The portfolio only has a last known NBA mark, so proceeds are an estimate.
  const bid =
    'match_id' in p ? (p.can_sell ? p.mark_price : null) : rung ? bidOf(rung, p.side) : rungs ? null : p.mark_price
  const proceeds = bid != null ? (p.contracts * bid) / 100 - fee(p.contracts, bid) : null
  const live = p.mode === 'live'

  const sell = async () => {
    if (busy) return
    setBusy(true)
    setError('')
    try {
      const soccer = 'match_id' in p
      const trade = soccer ? await soccerApi.close(p.id) : await api.closePosition(p.id)
      if ('game_id' in trade) addTrade(trade, trade.left ? undefined : p.id)
      else await reload?.()
      const note = soldToast(trade, label)
      if (note) toast({ ...note, body: `${note.body} · ${event}` })
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not sell this position.')
    } finally {
      setBusy(false)
    }
  }

  return (
    <Dialog open onClose={() => !busy && onClose()} title={`Sell ${label}?`} subtitle={event} width={420}>
      <p className="hint">
        {count(p.contracts)} contracts at {cents(p.entry_price)} · Paid {money(p.cost)}
      </p>
      <dl className="mt-4 divide-y divide-hair rounded-xl bg-ink-800 px-4 text-[13px]">
        <div className="flex items-baseline justify-between gap-2 py-3">
          <dt className="text-mute">Estimated sale{rung && bid != null ? ` at ${cents(bid)}` : ''}</dt>
          <dd className="num text-right font-medium text-white">
            {proceeds != null ? (
              <>
                {money(proceeds)}
                <div className={clsx('text-xs', pnlColor(proceeds - p.cost))}>
                  {money(proceeds - p.cost, { sign: true })}
                </div>
              </>
            ) : (
              'No current bid'
            )}
          </dd>
        </div>
        <div className="flex items-baseline justify-between gap-2 py-3">
          <dt className="text-mute">Hold and win</dt>
          <dd className="num text-right font-medium text-white">
            {money(p.contracts)}
            <div className="text-xs text-mint">{money(p.max_profit, { sign: true })}</div>
          </dd>
        </div>
        <div className="flex items-baseline justify-between gap-2 py-3">
          <dt className="text-mute">Hold and lose</dt>
          <dd className="num font-medium text-coral">{money(-p.cost, { sign: true })}</dd>
        </div>
      </dl>
      {live && <SellPreview ticker={p.ticker} side={p.side} contracts={p.contracts} />}
      <p className={clsx('hint mt-3', live && 'text-coral')}>
        {live ? 'This sends a live sell order to Kalshi.' : 'Paper sale · No real money'}
      </p>
      {error && (
        <p role="alert" className="mt-3 text-[13px] text-coral">
          {error}
        </p>
      )}
      <div className="mt-5 flex gap-2">
        <Button variant="outline" size="md" className="flex-1" onClick={onClose} disabled={busy}>
          Keep it
        </Button>
        <Button
          variant={live ? 'coral' : 'primary'}
          size="md"
          className="flex-1"
          loading={busy}
          disabled={bid == null}
          onClick={sell}
        >
          Sell now
        </Button>
      </div>
    </Dialog>
  )
}

export default function Positions({ positions, rungs, title, summary, reload, readOnly = false }: Group) {
  const [sellingId, setSellingId] = useState<number | null>(null)
  const upsert = useStore((s) => s.upsertPosition)
  const toast = useStore((s) => s.toast)
  const games = useStore((s) => s.games)
  const liveAccount = useStore((s) => s.app?.settings.trading_mode === 'live')
  if (!positions.length) return null
  const selling = positions.find((p) => p.id === sellingId)
  const portfolio = !!title

  const watch = async (p: Holding, on: boolean) => {
    try {
      if ('match_id' in p) {
        await soccerApi.watch(p.id, on)
        await reload?.()
      } else upsert(await api.watchPosition(p.id, on))
    } catch (e) {
      toast({ level: 'error', title: 'Could not update automatic selling', body: e instanceof ApiError ? e.message : '' })
    }
  }

  return (
    <section className="surface inset pb-1 pt-4 sm:pt-5">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <h2 className="h-section">{title ?? 'Your positions'}</h2>
        {summary && <p className="hint">{summary}</p>}
      </div>
      <ul>
        {positions.map((p) => {
          const { label, event, route } = describe(p)
          const nba = 'game_id' in p
          const linked = !nba || games.some((g) => g.id === p.game_id)
          return (
            <li key={p.id} className="row !items-start !gap-2 !px-0">
              <div className="min-w-0 flex-1">
                <div className="break-words text-sm font-semibold text-white">
                  {label}{' '}
                  {portfolio &&
                    (linked && !readOnly ? (
                      <Link to={route} className="inline-block font-normal text-mute hover:text-accent">
                        · {event} ↗
                      </Link>
                    ) : (
                      <span className="font-normal text-mute">· {event}</span>
                    ))}
                </div>
                <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-mute">
                  <span>
                    {count(p.contracts)} at {cents(p.entry_price)}
                  </span>
                  {!nba && <span>· Now {cents(p.mark_price)}</span>}
                  {p.p_win != null && (
                    <span title={`Model estimate at purchase: ${pct(nba ? p.p_win_entry : p.p_entry)}`}>
                      · Model {pct(p.p_win)}
                    </span>
                  )}
                  {nba && <span>· {p.opened_by === 'agent' ? 'Agent' : 'You'}</span>}
                  {portfolio && <span>· {relTime(p.opened_at)}</span>}
                  {portfolio && nba && p.simulated && <SimTag />}
                  {p.mode === 'live' ? <Badge tone="coral">Live</Badge> : liveAccount && <Badge>Paper</Badge>}
                </div>
                {nba && p.risk?.level && p.risk.level !== 'low' && (
                  <div
                    className={clsx('mt-1 break-words text-xs', p.risk.level === 'high' ? 'text-coral' : 'text-gold')}
                    title={p.risk.flags.join(' · ')}
                  >
                    {p.risk.flags[0] ?? (p.risk.level === 'high' ? 'High risk' : 'Caution')}
                  </div>
                )}
                {!readOnly && (!nba || p.opened_by === 'user') && (
                  <div className="mt-2">
                    <WatchPill on={p.watch} note={p.watch_note} onChange={(on) => watch(p, on)} />
                  </div>
                )}
              </div>
              <div
                className={clsx(
                  'flex shrink-0 flex-col items-end gap-2',
                  portfolio && 'sm:flex-row sm:items-center sm:gap-5',
                )}
              >
                <div className="num text-right">
                  <div className="text-sm font-semibold text-white">{money(p.value)}</div>
                  <div className={clsx('text-xs', pnlColor(p.pnl))}>{money(p.pnl, { sign: true })}</div>
                </div>
                {!readOnly && (
                  <Button
                    size="xs"
                    variant="outline"
                    disabled={!nba && !p.can_sell}
                    title={!nba && !p.can_sell ? 'No current bid' : undefined}
                    onClick={() => setSellingId(p.id)}
                  >
                    Sell
                  </Button>
                )}
              </div>
            </li>
          )
        })}
      </ul>
      {!readOnly && selling && (
        <SellDialog position={selling} rungs={rungs} reload={reload} onClose={() => setSellingId(null)} />
      )}
    </section>
  )
}
