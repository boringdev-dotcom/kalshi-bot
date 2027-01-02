import { animate, motion } from 'framer-motion'
import clsx from 'clsx'
import { ChevronDown, X } from 'lucide-react'
import { createPortal } from 'react-dom'
import {
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type ButtonHTMLAttributes,
  type CSSProperties,
  type HTMLAttributes,
  type ReactNode,
  type SelectHTMLAttributes,
} from 'react'
import { riskTone } from '../format'
import type { RiskLevel } from '../types'

/* ───────────────────────── Surfaces ───────────────────────── */

export function Card({
  className,
  children,
  ...rest
}: HTMLAttributes<HTMLDivElement> & { children?: ReactNode }) {
  return (
    <div className={clsx('surface', className)} {...rest}>
      {children}
    </div>
  )
}

export function SectionTitle({
  children,
  right,
  className,
}: {
  children: ReactNode
  right?: ReactNode
  className?: string
}) {
  return (
    <div className={clsx('flex items-center justify-between gap-3', className)}>
      <h3 className="label">{children}</h3>
      {right}
    </div>
  )
}

/* ───────────────────────── Badges ───────────────────────── */

export type Tone = 'mint' | 'coral' | 'gold' | 'peri' | 'slate'

const toneClass: Record<Tone, string> = {
  mint: 'bg-mint/[0.12] text-mint border-transparent',
  coral: 'bg-coral/[0.12] text-coral border-transparent',
  gold: 'bg-gold/[0.12] text-gold border-transparent',
  peri: 'bg-peri/[0.12] text-peri border-transparent',
  slate: 'bg-white/[0.06] text-mute border-transparent',
}

export function Badge({
  tone = 'slate',
  children,
  className,
  title,
}: {
  tone?: Tone
  children: ReactNode
  className?: string
  title?: string
}) {
  return (
    <span
      title={title}
      className={clsx(
        'inline-flex items-center gap-1 whitespace-nowrap rounded-full border px-2 py-[2px] text-[11px] font-medium',
        toneClass[tone],
        className,
      )}
    >
      {children}
    </span>
  )
}

export function SimTag({ className }: { className?: string }) {
  return (
    <Badge tone="gold" className={className} title="Practice data: not a real game or market">
      Practice
    </Badge>
  )
}

export function LiveDot({ color = '#19c37d', size = 7, pulse = true }: { color?: string; size?: number; pulse?: boolean }) {
  return (
    <span className="relative inline-flex shrink-0" style={{ width: size, height: size }}>
      {pulse && (
        <span className="absolute inset-0 animate-ping2 rounded-full" style={{ background: color }} />
      )}
      <span className="relative inline-block rounded-full" style={{ width: size, height: size, background: color }} />
    </span>
  )
}

export function RiskDot({ level, flags = [] }: { level: RiskLevel; flags?: string[] }) {
  const t = riskTone[level]
  return (
    <span title={[t.label, ...flags].join(' · ')} className="inline-flex items-center">
      <LiveDot color={t.dot} pulse={level === 'high'} />
    </span>
  )
}

/* ───────────────────────── Buttons ───────────────────────── */

type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & {
  variant?: 'primary' | 'ghost' | 'outline' | 'mint' | 'coral' | 'peri'
  size?: 'xs' | 'sm' | 'md'
  loading?: boolean
}

const variantClass: Record<NonNullable<ButtonProps['variant']>, string> = {
  primary: 'bg-accent text-ink-950 hover:brightness-110',
  ghost: 'text-mute hover:text-white hover:bg-white/[0.06]',
  outline: 'border border-hair2 text-slate-100 hover:bg-white/[0.06]',
  mint: 'bg-mint text-ink-950 hover:brightness-110',
  coral: 'bg-coral text-ink-950 hover:brightness-110',
  peri: 'bg-peri text-ink-950 hover:brightness-110',
}

const sizeClass = {
  xs: 'min-h-10 sm:min-h-8 px-2.5 py-1 text-xs rounded-lg gap-1',
  sm: 'min-h-11 sm:min-h-9 px-3.5 py-2 text-[13px] rounded-lg gap-1.5',
  md: 'min-h-11 px-4 py-2.5 text-sm rounded-xl gap-2',
}

export function Button({
  type = 'button',
  variant = 'outline',
  size = 'sm',
  loading,
  className,
  children,
  disabled,
  ...rest
}: ButtonProps) {
  return (
    <button
      className={clsx(
        'inline-flex select-none items-center justify-center font-semibold transition-all duration-150 active:scale-[0.97] disabled:pointer-events-none disabled:opacity-40',
        variantClass[variant],
        sizeClass[size],
        className,
      )}
      type={type}
      aria-busy={loading || undefined}
      disabled={disabled || loading}
      {...rest}
    >
      {loading && <Spinner size={size === 'md' ? 14 : 12} />}
      {children}
    </button>
  )
}

export function Spinner({ size = 14, className }: { size?: number; className?: string }) {
  return (
    <svg className={clsx('animate-spin', className)} width={size} height={size} viewBox="0 0 24 24" fill="none">
      <circle cx="12" cy="12" r="9" stroke="currentColor" strokeOpacity="0.2" strokeWidth="3" />
      <path d="M21 12a9 9 0 0 0-9-9" stroke="currentColor" strokeWidth="3" strokeLinecap="round" />
    </svg>
  )
}

/* ───────────────────────── Inputs ───────────────────────── */

export function Toggle({
  checked,
  onChange,
  tone = '#ff9559',
  disabled,
  label,
}: {
  checked: boolean
  onChange: (v: boolean) => void
  tone?: string
  disabled?: boolean
  label?: string
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      onClick={() => onChange(!checked)}
      className="relative h-6 w-[42px] shrink-0 rounded-full before:absolute before:-inset-y-2 before:inset-x-0 transition-colors duration-200 disabled:opacity-40"
      style={{ background: checked ? tone : 'rgba(255,255,255,0.1)' }}
    >
      <motion.span
        layout
        transition={{ type: 'spring', stiffness: 600, damping: 34 }}
        className="absolute top-[3px] h-[18px] w-[18px] rounded-full bg-white shadow"
        style={{ left: checked ? 21 : 3 }}
      />
    </button>
  )
}

export function Slider({
  value,
  min,
  max,
  step = 1,
  onChange,
  tone = '#8b9cff',
  disabled,
  ariaLabel,
}: {
  value: number
  min: number
  max: number
  step?: number
  onChange: (v: number) => void
  tone?: string
  disabled?: boolean
  ariaLabel?: string
}) {
  const span = max - min || 1
  const pct = Math.min(100, Math.max(0, ((value - min) / span) * 100))
  return (
    <input
      type="range"
      className="range"
      aria-label={ariaLabel}
      min={min}
      max={max}
      step={step}
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(Number(e.target.value))}
      style={{ '--pct': `${pct}%`, '--tone': tone } as CSSProperties}
    />
  )
}

/** A compact native picker for longer sets of options. */
export function Select({ children, className, ...props }: SelectHTMLAttributes<HTMLSelectElement>) {
  return (
    <span className={clsx('relative inline-flex min-w-0 max-w-full', className)}>
      <select className="field min-h-11 cursor-pointer appearance-none sm:min-h-0 truncate !py-2 !pr-9 !text-[13px] font-medium" {...props}>
        {children}
      </select>
      <ChevronDown className="pointer-events-none absolute right-3 top-1/2 -translate-y-1/2 text-mute" size={15} />
    </span>
  )
}

/** Keep optional detail out of the way without unmounting drafts and in-flight work. */
export function Disclosure({ title, summary, children, className, defaultOpen = false }: {
  title: ReactNode
  summary?: ReactNode
  children: ReactNode
  className?: string
  defaultOpen?: boolean
}) {
  return (
    <details className={clsx('group/disclosure', className)} open={defaultOpen}>
      <summary className="flex min-h-12 cursor-pointer list-none items-center gap-3 py-3.5 text-left [&::-webkit-details-marker]:hidden">
        <span className="min-w-0 flex-1">
          <span className="flex items-center gap-2 text-sm font-medium text-white">{title}</span>
          {summary && <span className="mt-1 block text-[13px] leading-snug text-mute group-open/disclosure:hidden">{summary}</span>}
        </span>
        <ChevronDown size={16} className="shrink-0 text-mute transition-transform group-open/disclosure:rotate-180" />
      </summary>
      {children}
    </details>
  )
}

export function Segmented<T extends string>({
  options,
  value,
  onChange,
  id,
  size = 'sm',
}: {
  options: { value: T; label: ReactNode; tone?: string }[]
  value: T
  onChange: (v: T) => void
  id: string
  size?: 'sm' | 'md'
}) {
  return (
    <div className="inline-flex max-w-full rounded-xl border border-hair bg-ink-950/60 p-1">
      {options.map((o) => {
        const active = o.value === value
        return (
          <button
            key={o.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(o.value)}
            className={clsx(
              'relative whitespace-nowrap rounded-lg font-medium transition-colors',
              size === 'sm' ? 'min-h-9 px-2 py-1.5 text-[13px] sm:min-h-0 sm:px-3' : 'px-3.5 py-2 text-sm',
              active ? 'text-white' : 'text-mute hover:text-white',
            )}
          >
            {active && (
              <motion.span
                layoutId={`seg-${id}`}
                className="absolute inset-0 rounded-lg bg-ink-700 shadow-sm"
                style={o.tone ? { background: `${o.tone}26`, boxShadow: `inset 0 0 0 1px ${o.tone}55` } : undefined}
                transition={{ type: 'spring', stiffness: 500, damping: 36 }}
              />
            )}
            <span className="relative">{o.label}</span>
          </button>
        )
      })}
    </div>
  )
}

export function Tabs<T extends string>({
  tabs,
  value,
  onChange,
  id,
  className,
}: {
  tabs: { value: T; label: ReactNode; count?: number }[]
  value: T
  onChange: (v: T) => void
  id: string
  className?: string
}) {
  return (
    <div className={clsx('no-scrollbar flex items-center gap-1 overflow-x-auto border-b border-hair', className)}>
      {tabs.map((t) => {
        const active = t.value === value
        return (
          <button
            key={t.value}
            type="button"
            aria-pressed={active}
            onClick={() => onChange(t.value)}
            className={clsx(
              'relative flex shrink-0 items-center gap-1.5 px-2.5 py-3 text-[13px] font-medium transition-colors sm:px-3.5 sm:text-sm',
              active ? 'text-white' : 'text-mute hover:text-white',
            )}
          >
            {t.label}
            {t.count != null && t.count > 0 && (
              <span className="num rounded bg-white/[0.06] px-1 text-[10px] text-mute">{t.count}</span>
            )}
            {active && (
              <motion.span
                layoutId={`tab-${id}`}
                className="absolute inset-x-2 bottom-0 h-[2px] rounded-full bg-accent"
                transition={{ type: 'spring', stiffness: 500, damping: 38 }}
              />
            )}
          </button>
        )
      })}
    </div>
  )
}

/* ───────────────────────── Numbers ───────────────────────── */

/** Animates between numeric values and flashes green/red on change. */
export function Ticker({
  value,
  format = (n: number) => Math.round(n).toString(),
  className,
  flash = true,
  duration = 0.45,
}: {
  value: number
  format?: (n: number) => string
  className?: string
  flash?: boolean
  duration?: number
}) {
  const [display, setDisplay] = useState(value)
  const [dir, setDir] = useState<'up' | 'down' | null>(null)
  const prev = useRef(value)

  useEffect(() => {
    const from = prev.current
    if (from === value || Number.isNaN(value)) {
      setDisplay(value)
      return
    }
    prev.current = value
    setDir(value > from ? 'up' : 'down')
    const controls = animate(from, value, {
      duration,
      ease: 'easeOut',
      onUpdate: (v) => setDisplay(v),
    })
    const t = window.setTimeout(() => setDir(null), 900)
    return () => {
      controls.stop()
      window.clearTimeout(t)
      setDisplay(value)
    }
  }, [value, duration])

  const color = flash && dir ? (dir === 'up' ? '#3ddc97' : '#ff6b6b') : undefined
  return (
    <span className={clsx('num', className)} style={{ color, transition: 'color 600ms ease' }}>
      {format(display)}
    </span>
  )
}

export function Meter({
  value,
  tone = '#8b9cff',
  height = 4,
  className,
  marker,
}: {
  /** 0-1 */
  value: number
  tone?: string
  height?: number
  className?: string
  /** Optional 0-1 tick drawn on the track (e.g. break-even). */
  marker?: number
}) {
  const v = Math.min(1, Math.max(0, value || 0))
  return (
    <div className={clsx('relative w-full overflow-hidden rounded-full bg-white/[0.07]', className)} style={{ height }}>
      <motion.div
        className="absolute inset-y-0 left-0 rounded-full"
        style={{ background: tone }}
        initial={false}
        animate={{ width: `${v * 100}%` }}
        transition={{ type: 'spring', stiffness: 160, damping: 26 }}
      />
      {marker != null && (
        <span
          className="absolute inset-y-0 w-[2px] bg-white/70"
          style={{ left: `${Math.min(1, Math.max(0, marker)) * 100}%` }}
        />
      )}
    </div>
  )
}

/* ───────────────────────── States ───────────────────────── */

export function Skeleton({ className }: { className?: string }) {
  return <div className={clsx('skeleton', className)} />
}

export function Empty({
  icon,
  title,
  body,
  action,
  className,
}: {
  icon?: ReactNode
  title: string
  body?: ReactNode
  action?: ReactNode
  className?: string
}) {
  return (
    <div className={clsx('flex flex-col items-center justify-center px-6 py-10 text-center', className)}>
      {icon && (
        <div className="mb-3 flex h-11 w-11 items-center justify-center rounded-2xl border border-hair bg-white/[0.03] text-dim">
          {icon}
        </div>
      )}
      <div className="text-[15px] font-semibold text-white">{title}</div>
      {body && <div className="mt-1.5 max-w-sm text-[13px] leading-relaxed text-mute">{body}</div>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  )
}

/* ───────────────────────── Dialog ───────────────────────── */

export function Dialog({
  open,
  onClose,
  title,
  subtitle,
  children,
  width = 440,
  accent,
}: {
  open: boolean
  onClose: () => void
  title: ReactNode
  subtitle?: ReactNode
  children: ReactNode
  width?: number
  accent?: string
}) {
  const heading = useId()
  const ref = useRef<HTMLDialogElement>(null)
  useLayoutEffect(() => {
    const dialog = ref.current
    if (!open || !dialog) return
    const prev = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    dialog.showModal()
    return () => {
      dialog.close()
      document.body.style.overflow = prev
    }
  }, [open])

  if (!open) return null
  return createPortal(
    <dialog
      aria-labelledby={heading}
      ref={ref}
      className="fixed inset-x-0 bottom-0 top-auto m-auto max-h-[92dvh] w-full max-w-none overflow-y-auto overscroll-contain rounded-t-3xl border border-hair2 bg-ink-900 text-slate-200 shadow-lift backdrop:bg-black/70 sm:top-0 sm:max-h-[88dvh] sm:rounded-2xl"
      style={{ maxWidth: width }}
      onCancel={(e) => {
        e.preventDefault()
        onClose()
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose()
      }}
    >
      <motion.div initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.14 }} className="safe-bottom">
        {accent && <div className="absolute inset-x-0 top-0 h-[2px]" style={{ background: accent }} />}
        <div className="flex items-start justify-between gap-4 px-5 pb-3 pt-5 sm:px-6 sm:pt-6">
          <div className="min-w-0">
            <h2 id={heading} className="text-lg font-semibold tracking-tight text-white">{title}</h2>
            {subtitle && <div className="hint mt-1">{subtitle}</div>}
          </div>
          <button type="button" onClick={onClose} aria-label="Close" className="icon-button -mr-2 -mt-1.5">
            <X size={18} />
          </button>
        </div>
        <div className="px-5 pb-5 sm:px-6 sm:pb-6">{children}</div>
      </motion.div>
    </dialog>,
    document.body,
  )
}

/* ───────────────────────── Misc ───────────────────────── */

export function Stat({
  label,
  children,
  sub,
  className,
}: {
  label: ReactNode
  children: ReactNode
  sub?: ReactNode
  className?: string
}) {
  return (
    <div className={clsx('min-w-0', className)}>
      <div className="label">{label}</div>
      <div className="num mt-1 break-words text-xl font-semibold text-white">{children}</div>
      {sub && <div className="mt-0.5 break-words text-xs text-dim">{sub}</div>}
    </div>
  )
}

export function Chip({ k, v }: { k: string; v: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1 rounded-md border border-hair bg-white/[0.03] px-1.5 py-[2px] text-[10.5px]">
      <span className="text-dim">{k}</span>
      <span className="num font-medium text-slate-200">{v}</span>
    </span>
  )
}
