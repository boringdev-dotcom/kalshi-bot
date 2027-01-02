import clsx from 'clsx'
import { Dribbble, Goal, Users } from 'lucide-react'
import { Link, useLocation } from 'react-router-dom'

const markets = [
  { to: '/', label: 'NBA games', icon: Dribbble },
  { to: '/props', label: 'Player props', icon: Users },
  { to: '/soccer', label: 'Soccer', icon: Goal },
]

export default function MarketHeader() {
  const { pathname } = useLocation()
  return (
    <div className="page-head">
      <h1 className="h-page">Markets</h1>
      <nav
        aria-label="Markets"
        className="flex w-full items-center gap-1 rounded-xl border border-hair bg-ink-900 p-1 sm:w-auto"
      >
        {markets.map(({ to, label, icon: Icon }) => {
          const active = to === pathname
          return (
            <Link
              key={to}
              to={to}
              aria-current={active ? 'page' : undefined}
              className={clsx(
                'flex min-h-10 flex-auto items-center sm:min-h-9 justify-center gap-1.5 whitespace-nowrap rounded-lg px-1.5 py-2 text-[13px] font-medium transition-colors sm:gap-2 sm:px-4',
                active ? 'bg-ink-700 text-white shadow-sm' : 'text-mute hover:text-white',
              )}
            >
              <Icon size={16} className={clsx('hidden min-[360px]:block', active && 'text-accent')} />
              {label}
            </Link>
          )
        })}
      </nav>
    </div>
  )
}
