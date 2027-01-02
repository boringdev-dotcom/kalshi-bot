import clsx from 'clsx'
import { AnimatePresence, motion } from 'framer-motion'
import { ChevronDown, History } from 'lucide-react'
import { useRef, useState } from 'react'
import { api, type HistoryEntry, type PortfolioScope } from '../../api'
import { count } from '../../book'
import { Button, Empty, Select, Skeleton } from '../../components/ui'
import { cents, money, pnlColor, segmentLabel, shortDate, tradeLabel } from '../../format'
import { propName } from '../../props'
import { useStore } from '../../store'
import { usePoll } from '../../usePoll'

const who = (by: 'agent' | 'user') => (by === 'agent' ? 'Agent' : 'You')

function outcome(t: HistoryEntry): { text: string; className: string } {
  if ('player_name' in t) {
    if (t.market_result === 'yes') return { text: 'Won', className: 'text-mint' }
    if (t.market_result === 'no') return { text: 'Lost', className: 'text-coral' }
    return { text: 'Voided', className: 'text-mute' }
  }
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

function TradeRow({ t }: { t: HistoryEntry }) {
  const [open, setOpen] = useState(false)
  const o = outcome(t)
  const nba = 'game_label' in t
  const prop = 'player_name' in t
  const title = prop ? `${t.player_name} · ${propName(t.stat_kind, t.strike)}` : nba ? tradeLabel(t) : t.label
  const matchup = prop ? t.game_key : nba ? t.game_label : t.match_label
  const pnl = prop ? t.realized_pnl_usd : t.pnl
  const closed = prop ? new Date(t.updated_ts * 1000).toISOString() : t.closed_at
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
        className="flex w-full items-center gap-2 rounded-xl px-1 py-3.5 sm:gap-4 text-left transition-colors hover:bg-white/[0.035]"
      >
        <span className="min-w-0 flex-1">
          <span className="block break-words text-sm font-semibold text-white">
            {title} <span className="font-normal text-mute">· {matchup}</span>
          </span>
          <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs text-dim">
            <span className={o.className}>{o.text}</span>
            <span>·</span>
            <span>{prop ? 'Player prop' : nba ? `NBA game · ${who(t.opened_by)}` : 'Soccer'}</span>
            <span>·</span>
            <time dateTime={closed} title={new Date(closed).toLocaleString()}>
              {shortDate(closed)}
            </time>
          </span>
        </span>
        <span className={clsx('num shrink-0 text-sm font-semibold', pnlColor(pnl))}>{money(pnl, { sign: true })}</span>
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
              {prop ? (
                <>
                  <Fact label="Contracts">
                    {count(t.filled_contracts)} at {count(t.avg_fill_cents)}¢
                  </Fact>
                  <Fact label="Cost with fees">{money(t.cost_usd)}</Fact>
                  <Fact label="Fees">{money(t.fees_usd)}</Fact>
                  <Fact label="Payout">{t.realized_pnl_usd == null ? '—' : money(t.cost_usd + t.realized_pnl_usd)}</Fact>
                </>
              ) : (
                <>
                  <Fact label="Bought at → sold at">
                    {cents(t.entry_price)} → {cents(t.exit_price)}
                  </Fact>
                  <Fact label="Cost">
                    {money(t.cost)} for {count(t.contracts)}
                  </Fact>
                </>
              )}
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
                !prop && (
                  <>
                    <Fact label="League">{t.league.toUpperCase()}</Fact>
                    <Fact label="Period">{t.segment === '1h' ? 'First half' : 'Full match'}</Fact>
                  </>
                )
              )}
            </div>
          </motion.div>
        )}
      </AnimatePresence>
    </li>
  )
}

const PAGE_SIZE = 25

export default function TradeHistory({ scope, liveOnly }: { scope: PortfolioScope; liveOnly: boolean }) {
  const [page, setPage] = useState(0)
  const [by, setBy] = useState<'games' | 'agent' | 'user'>('games')
  const top = useRef<HTMLElement>(null)
  const tick = useStore((s) => s.tradeTick)
  const filter = scope === 'games' ? by : scope
  const { data, error, reload } = usePoll(
    () => api.portfolioHistory(filter, page * PAGE_SIZE, PAGE_SIZE, liveOnly),
    10_000,
    `${filter}:${page}:${scope === 'all' || scope === 'games' ? tick : 0}`,
  )
  const jump = (next: number) => {
    setPage(next)
    top.current?.scrollIntoView({ block: 'start' })
  }
  return (
    <section ref={top} className="surface inset scroll-mt-24 pb-1 pt-4 sm:pt-5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="h-section">Closed trades</h2>
        {scope === 'games' && (
          <Select
            aria-label="Filter trades"
            value={by}
            onChange={(e) => {
              setBy(e.target.value as typeof by)
              setPage(0)
            }}
          >
            <option value="games">All trades</option>
            <option value="agent">Agent</option>
            <option value="user">You</option>
          </Select>
        )}
      </div>
      {error && (
        <p className="hint my-3 text-gold" role="alert">
          {data ? 'Showing the last available history.' : 'Trade history is unavailable.'}{' '}
          <button type="button" className="underline" onClick={reload}>
            Retry
          </button>
        </p>
      )}
      {data ? (
        data.items.length > 0 ? (
          <ul className="mt-2">
            {data.items.map((t) => (
              <TradeRow key={('player_name' in t ? 'prop-' : 'game_label' in t ? 'game-' : 'soccer-') + t.id} t={t} />
            ))}
          </ul>
        ) : (
          <Empty
            icon={<History size={18} />}
            title="No finished trades here yet"
            body="Closed and settled positions will appear here."
          />
        )
      ) : (
        !error && <Skeleton className="my-4 h-20" />
      )}
      {(page > 0 || data?.has_more) && (
        <div className="flex items-center justify-between border-t border-hair py-3">
          <Button variant="ghost" size="xs" onClick={() => jump(page - 1)} disabled={page === 0}>
            Newer
          </Button>
          <span className="hint">Page {page + 1}</span>
          <Button variant="ghost" size="xs" onClick={() => jump(page + 1)} disabled={!data?.has_more}>
            Older
          </Button>
        </div>
      )}
    </section>
  )
}
