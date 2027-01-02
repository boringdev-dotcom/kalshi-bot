import { AnimatePresence, motion } from 'framer-motion'
import clsx from 'clsx'
import {
  AlertTriangle,
  Bot,
  ChartNoAxesColumn,
  CheckCircle2,
  ChevronRight,
  CircleHelp,
  FlaskConical,
  Info,
  Settings,
  Wallet,
  X,
  XCircle,
} from 'lucide-react'
import { Suspense, useEffect, useRef, useState } from 'react'
import { Link, Outlet, useLocation, useNavigate } from 'react-router-dom'
import { dayAndTime } from '../format'
import { useStore, type Toast } from '../store'
import type { AgentStatus, AppState } from '../types'
import { Dialog, LiveDot, Skeleton, Spinner } from './ui'

const NAV = [
  { to: '/', label: 'Markets', key: 'm', icon: ChartNoAxesColumn },
  { to: '/portfolio', label: 'Portfolio', key: 'p', icon: Wallet },
  { to: '/agent', label: 'Agent', key: 'a', icon: Bot },
  { to: '/settings', label: 'Settings', key: 's', icon: Settings },
]

const SHORTCUTS = [
  ...NAV,
  { to: '/props', label: 'Player props', key: 'r' },
  { to: '/timing', label: 'Timing', key: 't' },
  { to: '/soccer', label: 'Soccer', key: 'f' },
]

const agentTone: Record<AgentStatus['state'], { color: string; label: string }> = {
  paused: { color: '#939aa8', label: 'Paused' },
  idle: { color: '#f1bf65', label: 'Waiting' },
  watching: { color: '#51d8a2', label: 'Watching' },
  acting: { color: '#51d8a2', label: 'Trading' },
}

export const atDailyLimit = (app: AppState) =>
  app.settings.agent_enabled && app.account.pnl_today <= -Math.abs(app.settings.max_daily_loss)

export function agentStatus(app: AppState) {
  if (!app.settings.agent_enabled) return agentTone.paused
  if (atDailyLimit(app)) return { color: '#f1bf65', label: 'Limit reached' }
  return agentTone[app.agent.state]
}

function Logo() {
  return (
    <Link to="/" className="flex shrink-0 items-center gap-2.5" aria-label="Courtside home">
      <img src="/courtside.svg" width="34" height="34" alt="" className="size-8 sm:size-[35px]" />
      <span className="text-[20px] font-bold tracking-[-0.045em] text-white sm:text-[22px]">Courtside</span>
    </Link>
  )
}

function Mode() {
  const settings = useStore((s) => s.app?.settings)
  const demo = useStore((s) => s.app?.health.kalshi_env === 'demo')
  if (!settings) return null
  const live = settings.trading_mode === 'live'
  return (
    <Link
      to="/settings"
      title={live ? 'Orders go to your Kalshi account' : 'Paper orders use simulated money'}
      className={clsx(
        'flex min-h-9 items-center gap-1.5 whitespace-nowrap sm:gap-2 rounded-lg border px-2.5 text-[13px] font-medium transition-colors sm:px-3',
        live ? 'border-coral/30 bg-coral/10 text-coral hover:bg-coral/20' : 'border-hair2 text-slate-200 hover:bg-ink-800',
      )}
    >
      {live ? <LiveDot color="#ff7b7e" /> : <FlaskConical size={15} className="text-mute" />}
      {live ? (
        demo ? (
          'Live · Demo'
        ) : (
          'Live money'
        )
      ) : (
        <span>
          Paper<span className="max-[369px]:sr-only"> trading</span>
        </span>
      )}
      <ChevronRight size={14} className="hidden text-mute lg:block" />
    </Link>
  )
}

function Help() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-label="How Courtside works"
        title="How Courtside works"
        className="icon-button"
      >
        <CircleHelp size={19} />
      </button>
      <Dialog open={open} onClose={() => setOpen(false)} title="How Courtside works" width={480}>
        <div className="space-y-4 text-[13px] leading-relaxed text-mute">
          <div>
            <h3 className="mb-1 text-sm font-semibold text-white">Trading mode and games</h3>
            Paper trading uses simulated money with real or practice games. Practice games simulate scores and prices too.
            Live trading sends orders to the connected Kalshi account.
          </div>
          <div>
            <h3 className="mb-1 text-sm font-semibold text-white">Read the board</h3>
            The line is the market’s expected total for both teams. Projected is the model’s estimate. Open a game to
            compare full-game and quarter prices.
          </div>
          <div>
            <h3 className="mb-1 text-sm font-semibold text-white">Choose a price</h3>
            Under means you expect fewer points than the number you choose. Over means more. A winning contract pays $1. A
            losing contract pays $0. Check the cost and fees before placing an order.
          </div>
          <div>
            <h3 className="mb-1 text-sm font-semibold text-white">Manage your orders</h3>
            Today’s P&amp;L includes NBA games and player props settled since midnight Pacific time. Select the Markets
            summary to see the same period in Portfolio. Expand the balance row for account value, including open positions.
          </div>
          <div className="hidden border-t border-hair pt-4 md:block">
            <h3 className="mb-3 text-sm font-semibold text-white">Keyboard shortcuts</h3>
            <div className="grid grid-cols-2 gap-x-8 gap-y-2">
              {SHORTCUTS.map((item) => (
                <div key={item.key} className="flex items-center justify-between gap-2">
                  {item.label}
                  <kbd className="rounded border border-hair2 bg-ink-800 px-1.5 text-xs uppercase text-slate-200">
                    G {item.key}
                  </kbd>
                </div>
              ))}
            </div>
          </div>
        </div>
      </Dialog>
    </>
  )
}

function Navigation({ mobile = false }: { mobile?: boolean }) {
  const { pathname } = useLocation()
  const current = NAV.find((item) => item.to === pathname) ?? NAV[0]
  return (
    <nav
      aria-label="Main"
      className={
        mobile
          ? 'safe-bottom fixed inset-x-0 bottom-0 z-40 grid grid-cols-4 border-t border-hair2 bg-ink-950/95 backdrop-blur-lg md:hidden'
          : 'ml-2 hidden h-full items-center gap-5 md:flex lg:ml-12 lg:gap-8'
      }
    >
      {NAV.map(({ to, label, icon: Icon }) => {
        const active = current.to === to
        return (
          <Link
            key={to}
            to={to}
            aria-current={active ? 'page' : undefined}
            className={clsx(
              'relative flex items-center justify-center font-medium transition-colors hover:text-white',
              mobile ? 'h-16 flex-col gap-1 text-[11px]' : 'h-full gap-2 text-sm',
              active ? (mobile ? 'text-accent' : 'text-white') : 'text-mute',
            )}
          >
            <Icon
              size={mobile ? 20 : 17}
              strokeWidth={active ? 2.2 : 1.8}
              className={clsx(!mobile && 'hidden lg:block', active && 'text-accent')}
            />
            {label}
            {!mobile && active && <span className="absolute inset-x-0 bottom-0 h-[2px] bg-accent" />}
          </Link>
        )
      })}
    </nav>
  )
}

function TopNav() {
  return (
    <header className="sticky top-0 z-40 border-b border-hair bg-ink-950/95 backdrop-blur-lg">
      <div className="frame flex h-[60px] items-center gap-3 md:h-[72px]">
        <Logo />
        <Navigation />
        <div className="-mr-2 ml-auto flex items-center gap-1 lg:gap-3">
          <Mode />
          <Help />
        </div>
      </div>
    </header>
  )
}

const toastIcon = {
  info: <Info size={16} className="text-slate-200" />,
  success: <CheckCircle2 size={16} className="text-mint" />,
  warn: <AlertTriangle size={16} className="text-gold" />,
  error: <XCircle size={16} className="text-coral" />,
}

function ToastItem({ t, compact }: { t: Toast; compact: boolean }) {
  const dismiss = useStore((s) => s.dismissToast)
  return (
    <motion.div
      layout
      initial={{ opacity: 0, y: 16 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: 8 }}
      transition={{ duration: 0.18 }}
      role={t.level === 'error' ? 'alert' : 'status'}
      className={clsx(
        'pointer-events-auto w-full items-start gap-2.5 rounded-xl border border-hair2 bg-ink-800 p-3 shadow-lift md:w-[340px] md:p-3.5',
        compact ? 'hidden md:flex' : 'flex',
      )}
    >
      <div className="mt-0.5">{toastIcon[t.level]}</div>
      <div className="min-w-0 flex-1">
        <div className="text-[13px] font-semibold text-white">{t.title}</div>
        {t.body && <div className="mt-0.5 break-words text-[13px] leading-snug text-mute">{t.body}</div>}
      </div>
      <button onClick={() => dismiss(t.id)} className="icon-button -mr-2 -mt-2" aria-label="Dismiss">
        <X size={14} />
      </button>
    </motion.div>
  )
}

function Toasts() {
  const toasts = useStore((s) => s.toasts)
  // Keep the newest notice on small screens, prioritizing errors over routine updates.
  const priority = [...toasts].reverse().find((t) => t.level === 'error') ?? toasts[toasts.length - 1]
  const recent = priority ? [...toasts.filter((t) => t !== priority).slice(-2), priority] : []
  return (
    <div className="pointer-events-none fixed inset-x-3 top-[68px] z-[60] flex flex-col items-stretch gap-2 md:inset-x-auto md:top-[84px] md:right-5 md:items-end">
      <AnimatePresence initial={false}>
        {recent.map((t) => (
          <ToastItem key={t.id} t={t} compact={priority?.id !== t.id} />
        ))}
      </AnimatePresence>
    </div>
  )
}

/** Shown until the first data arrives, and again if the connection drops for good. */
function ConnectionNotice() {
  const app = useStore((s) => s.app)
  const backendUp = useStore((s) => s.backendUp)
  const connected = useStore((s) => s.connected)
  if (app && connected) return null
  if (app && !connected) {
    return (
      <div className="border-b border-hair bg-gold/[0.08] py-2 text-center text-[13px] text-gold">
        Reconnecting… prices on screen may be a few seconds old.
      </div>
    )
  }
  return (
    <div className="flex items-center justify-center gap-2.5 py-24 text-sm text-mute">
      <Spinner size={16} />
      {backendUp === false ? 'Waiting for the Courtside server to answer…' : 'Loading your desk…'}
    </div>
  )
}

/** Live buys need Kalshi's location check, which runs out about weekly and only you can renew. */
function LocationNotice() {
  const here = useStore((s) => s.app?.health.location)
  if (!here || here.state === 'ok') return null
  const expired = here.state === 'expired'
  return (
    <div
      className={clsx(
        'border-b border-hair px-4 py-2 text-center text-[13px]',
        expired ? 'bg-coral/[0.08] text-coral' : 'bg-gold/[0.08] text-gold',
      )}
    >
      {expired || !here.expires_at
        ? 'Kalshi is refusing live buys until you verify your location again.'
        : `Kalshi's location check runs out ${dayAndTime(here.expires_at)}. Live buys stop then.`}{' '}
      <a
        href="https://kalshi.com/account/profile"
        target="_blank"
        rel="noreferrer"
        className="whitespace-nowrap font-medium underline underline-offset-2"
      >
        Verify on kalshi.com
      </a>
      , under API keys.
    </div>
  )
}

/** `g` then m/p/a/s jumps between pages. */
function useNavKeys() {
  const navigate = useNavigate()
  const armed = useRef(0)
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const el = e.target as HTMLElement | null
      if (
        el?.closest('input, textarea, select, [role="dialog"], dialog') ||
        el?.isContentEditable ||
        document.querySelector('dialog[open]')
      )
        return
      if (e.metaKey || e.ctrlKey || e.altKey) return
      const k = e.key.toLowerCase()
      if (k === 'g') {
        armed.current = Date.now()
        return
      }
      if (Date.now() - armed.current < 900) {
        const hit = SHORTCUTS.find((n) => n.key === k)
        if (hit) navigate(hit.to)
        armed.current = 0
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [navigate])
}

export default function Layout() {
  useNavKeys()
  const app = useStore((s) => s.app)
  const { pathname } = useLocation()
  useEffect(() => {
    window.scrollTo({ top: 0 })
    const current = SHORTCUTS.find((item) => item.to === pathname)
    document.title = (current?.label ?? (pathname.startsWith('/soccer/') ? 'Soccer' : 'NBA game')) + ' · Courtside'
  }, [pathname])
  return (
    <div className="min-h-full">
      <TopNav />
      <ConnectionNotice />
      <LocationNotice />
      <main className="pb-tabbar md:pb-0">
        {app && (
          <Suspense
            fallback={
              <div role="status" aria-label="Loading page" className="page">
                <Skeleton className="h-48 w-full" />
              </div>
            }
          >
            <Outlet />
          </Suspense>
        )}
      </main>
      <Navigation mobile />
      <Toasts />
    </div>
  )
}
