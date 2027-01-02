import clsx from 'clsx'
import { Minus, Plus, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { asksFor, bookSide, count, planBuy, useBook } from '../book'
import { cents, money, pct } from '../format'
import { fee, sizeOrder } from '../lib'
import { useStore } from '../store'
import { Button, Dialog, Disclosure } from './ui'
import { useWatchNewBets, WatchSwitch } from './Watch'

type Terms = { contracts: number; price: number; watch: boolean }
type Fill = { contracts: number; asked?: number; label: string; entry_price: number; cost: number }
type Choice<S> = { side: S; label: string; ask: number | null }

interface TicketProps<S extends string> {
  title: string
  subtitle: string
  outcome: string
  ticker: string
  side: S
  choices: Choice<S>[]
  bid: number | null
  probability: number | null
  cash: number
  live: boolean
  closed: boolean
  sheet: boolean
  editableLimit?: boolean
  simulated?: boolean
  stakeLimit?: number
  onSide: (side: S) => void
  onClose: () => void
  submit: (terms: Terms) => Promise<Fill>
}

const SLIPPAGE = 2
const MAX_CONTRACTS = 100_000

function Detail({ label, value, tone = 'text-white' }: { label: string; value: string; tone?: string }) {
  return (
    <div className="flex items-baseline justify-between gap-2 text-[13px]">
      <dt className="text-mute">{label}</dt>
      <dd className={clsx('num text-right font-medium', tone)}>{value}</dd>
    </div>
  )
}

/** Both sports use the same quote, order review and confirmation flow. Each keeps its own order API. */
export default function OrderTicket<S extends string>(props: TicketProps<S>) {
  const { title, subtitle, side, choices, outcome, sheet, onSide, onClose } = props
  const [amount, setAmount] = useState('100')
  const [busy, setBusy] = useState(false)
  const content = (
    <fieldset className="min-w-0" disabled={busy}>
      <div className="grid grid-cols-2 gap-2">
        {choices.map((option) => (
          <button
            key={option.side}
            type="button"
            disabled={option.ask == null}
            aria-pressed={side === option.side}
            onClick={() => {
              if (side === option.side) return
              onSide(option.side)
            }}
            className={clsx(
              'flex min-h-11 items-center justify-between gap-1 rounded-lg border px-3 text-[13px] font-medium transition-colors disabled:opacity-50',
              side === option.side
                ? 'border-accent bg-accent/10 text-accent'
                : 'border-hair bg-ink-800 text-slate-200 hover:border-hair2',
            )}
          >
            <span className="min-w-0 break-words">{option.label}</span>
            <span className="num font-semibold">{cents(option.ask)}</span>
          </button>
        ))}
      </div>
      <p className="hint mt-2">{outcome}</p>

      <OrderForm
        key={`${props.ticker}:${side}`}
        {...props}
        amount={amount}
        setAmount={setAmount}
        busy={busy}
        setBusy={setBusy}
      />
    </fieldset>
  )
  if (sheet)
    return (
      <Dialog open title={`Buy ${title}`} subtitle={subtitle} onClose={() => !busy && onClose()} width={440}>
        {content}
      </Dialog>
    )
  return (
    <div className="surface max-h-[calc(100dvh-104px)] overflow-y-auto p-5">
      <div className="mb-4 flex items-start justify-between gap-2">
        <div>
          <h2 className="h-section break-words">Buy {title}</h2>
          <p className="mt-1 text-xs text-mute">{subtitle}</p>
        </div>
        <button onClick={onClose} disabled={busy} className="icon-button -mr-2 -mt-2" aria-label="Close order">
          <X size={17} />
        </button>
      </div>
      {content}
    </div>
  )
}

// Keep the typed budget across comparisons. Each selection gets its own book, limit and live review.
function OrderForm<S extends string>(
  props: TicketProps<S> & {
    amount: string
    setAmount: (amount: string) => void
    busy: boolean
    setBusy: (busy: boolean) => void
  },
) {
  const {
    title,
    ticker,
    side,
    choices,
    bid,
    probability,
    cash,
    live,
    closed,
    editableLimit,
    onClose,
    submit,
    amount,
    setAmount,
    busy,
    setBusy,
  } = props
  const [fixedLimit, setFixedLimit] = useState<number | null>(null)
  const [watch, setWatch] = useWatchNewBets()
  const confirmation = useRef<HTMLDivElement>(null)
  const [review, setReview] = useState<string | null>(null)
  const fields = useRef<HTMLDivElement>(null)
  const [error, setError] = useState('')
  const toast = useStore((s) => s.toast)
  const book = useBook(props.simulated ? null : ticker)
  const ask = choices.find((c) => c.side === side)?.ask ?? null
  const asks = book ? asksFor(book, bookSide(side)) : []
  const dollars = Number(amount) || 0
  const plan = asks.length ? planBuy(dollars, asks, fixedLimit ?? 99) : null
  // Bound the fallback calculation for invalid amounts before computing whole contracts.
  const order = plan ?? sizeOrder(Math.min(dollars, MAX_CONTRACTS + 1), ask ?? 0)
  const avg = plan?.avg ?? ask
  const worst = plan?.worst ?? ask
  const limit = fixedLimit ?? (worst == null ? null : Math.min(99, Math.ceil(worst) + SLIPPAGE))
  const { contracts, cost, fees } = order
  const profit = contracts - cost
  const problem = closed
    ? 'This market has closed.'
    : ask == null
      ? 'No sellers at the moment.'
      : dollars <= 0
        ? 'Enter an amount.'
        : fixedLimit != null && fixedLimit < ask
          ? `Your limit is below the current price of ${cents(ask)}.`
          : !contracts
            ? `Enter enough for one contract at ${cents(ask)} plus fees.`
            : contracts > MAX_CONTRACTS
              ? 'An order can contain up to 100,000 contracts.'
              : props.stakeLimit != null && limit != null && (contracts * limit) / 100 > props.stakeLimit + 1e-6
                ? `At the ${cents(limit)} limit this exceeds your ${money(props.stakeLimit)} per-trade cap. Reduce the amount or adjust the cap in Settings.`
                : !live && cost > cash + 0.005
                  ? `Only ${money(cash)} is available.`
                  : null

  // A new quote or edited order needs another review before it can be sent live.
  const terms = JSON.stringify([ticker, side, ask, contracts, cost, limit, watch])
  const reviewed = live && review === terms && !problem
  useEffect(() => {
    if (reviewed) confirmation.current?.scrollIntoView({ block: 'nearest' })
    // Once invalidated, a review cannot become valid just because the price returns.
    else if (review && review !== 'changed') setReview('changed')
  }, [reviewed, review])
  const change = () => {
    setReview(null)
    setError('')
  }
  const place = async () => {
    if (busy || problem || limit == null || (live && !reviewed)) return
    setBusy(true)
    setError('')
    try {
      const position = await submit({ contracts, price: limit, watch })
      const partial = position.asked != null && position.contracts < position.asked - 0.005
      const filled = partial ? `${count(position.contracts)} of ${count(position.asked!)}` : count(position.contracts)
      toast({
        level: partial ? 'warn' : 'success',
        title: partial ? 'Order partially filled' : live ? 'Live order placed' : 'Paper order placed',
        body: `${position.label} · ${filled} contracts at ${cents(position.entry_price)} · Paid ${money(position.cost)}`,
      })
      // A response for a previous line must not dismiss the new order form.
      if (fields.current) onClose()
    } catch (e) {
      const message = e instanceof Error ? e.message : 'The order did not go through.'
      if (!fields.current) toast({ level: 'error', title: 'Order failed', body: message })
      else setError(message)
      setReview(null)
    } finally {
      setBusy(false)
    }
  }

  return (
    <div ref={fields}>
      <div className="mb-2 mt-4 flex items-center justify-between gap-2 text-[13px]">
        <label htmlFor="amount" className="font-medium text-white">
          Order amount
        </label>
        <span className="text-dim">{money(cash)} available</span>
      </div>
      <div className="flex items-center gap-1.5 rounded-xl border border-hair2 bg-ink-950 px-4 focus-within:border-accent focus-within:ring-2 focus-within:ring-accent/20">
        <span className="text-xl text-mute">$</span>
        <input
          id="amount"
          inputMode="decimal"
          value={amount}
          placeholder="0"
          onChange={(e) => {
            const value = e.target.value.replace(/[^0-9.]/g, '')
            if (/^\d{0,8}(\.\d{0,2})?$/.test(value)) {
              setAmount(value)
              change()
            }
          }}
          className="num h-12 w-full min-w-0 bg-transparent text-xl font-semibold text-white outline-none"
        />
      </div>
      <dl className="mt-4 space-y-2">
        <Detail
          label={contracts ? `${count(contracts)} contracts + ${money(fees)} fee` : 'Estimated cost'}
          value={money(cost)}
        />
        <Detail label="Profit if you win" value={contracts ? money(profit, { sign: true }) : '—'} tone="text-mint" />
        <Detail label="Amount at risk" value={contracts ? money(-cost, { sign: true }) : '—'} tone="text-coral" />
      </dl>
      {plan && contracts > 0 && (plan.levels > 1 || plan.short) && (
        <p className="mt-2 text-xs leading-relaxed text-gold">
          {plan.short
            ? `Only ${contracts} contracts available within your limit.`
            : `This order uses several prices, averaging ${avg?.toFixed(1)}¢ up to ${cents(plan.worst)}.`}
        </p>
      )}

      <div className="mt-4 divide-y divide-hair border-y border-hair">
        <Disclosure
          title={
            <>
              Price details <span className="ml-auto text-xs font-normal text-mute">{cents(limit)} limit</span>
            </>
          }
        >
          <dl className="mb-3 space-y-2">
            <Detail label="Model win chance" value={pct(probability)} />
            <Detail label="Bid / asking price" value={`${cents(bid)} / ${cents(ask)}`} />
            <Detail label="Payout if you win" value={money(contracts)} />
          </dl>
          {editableLimit && (
            <div className="mb-2 flex items-center justify-between gap-2 text-[13px]">
              Limit per contract
              <div className="flex items-center gap-1">
                <button
                  className="icon-button !size-8"
                  onClick={() => {
                    setFixedLimit(Math.max(1, (limit ?? 50) - 1))
                    change()
                  }}
                  aria-label="Lower limit"
                >
                  <Minus size={14} />
                </button>
                <span className="num w-10 text-center font-semibold text-white">{cents(limit)}</span>
                <button
                  className="icon-button !size-8"
                  onClick={() => {
                    setFixedLimit(Math.min(99, (limit ?? 50) + 1))
                    change()
                  }}
                  aria-label="Raise limit"
                >
                  <Plus size={14} />
                </button>
              </div>
            </div>
          )}
          <p className="mb-3 text-xs leading-relaxed text-mute">
            {fixedLimit == null ? (
              `The limit follows the highest price needed, allowing up to ${SLIPPAGE}¢ more per contract if prices move.`
            ) : (
              <>
                Fixed at {cents(fixedLimit)}.{' '}
                <button
                  className="underline"
                  onClick={() => {
                    setFixedLimit(null)
                    change()
                  }}
                >
                  Follow the price
                </button>
              </>
            )}
          </p>
        </Disclosure>
        <WatchSwitch
          on={watch}
          onChange={(v) => {
            setWatch(v)
            change()
          }}
        />
      </div>

      {(problem || error) && (
        <p role="alert" className="mt-3 text-[13px] text-coral">
          {error || problem}
        </p>
      )}
      {reviewed ? (
        <div ref={confirmation} className="mt-4 scroll-mb-5 rounded-xl border border-coral/40 bg-coral/[0.06] p-3">
          <div className="text-sm font-semibold text-coral">Confirm live order</div>
          <p className="hint mt-1">
            {count(contracts)} × {title} at up to {cents(limit)} each. Estimated cost {money(cost)}, up to{' '}
            {money((contracts * limit!) / 100 + fee(contracts, limit!))} with fees. Fewer contracts may fill.
          </p>
          <div className="mt-3 flex gap-2">
            <Button variant="outline" className="flex-1" onClick={change}>
              Cancel
            </Button>
            <Button variant="coral" className="flex-1" loading={busy} onClick={place}>
              Send order
            </Button>
          </div>
        </div>
      ) : (
        <>
          {live && review && !problem && <p className="mt-2 text-xs text-gold">The quote changed. Review the new order.</p>}
          <Button
            variant="primary"
            size="md"
            className="mt-4 w-full"
            disabled={!!problem}
            loading={busy}
            onClick={() => (live ? setReview(terms) : void place())}
          >
            {live ? 'Review live order' : 'Place paper order'}
            {!problem && ` · ${money(cost)}`}
          </Button>
        </>
      )}
      <p className={clsx('mt-2 text-center text-xs', live ? 'text-coral' : 'text-dim')}>
        {live ? 'Live orders go to Kalshi.' : 'Paper order · No real money'}
      </p>
    </div>
  )
}
