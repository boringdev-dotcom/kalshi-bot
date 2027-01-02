import { ChevronRight } from 'lucide-react'
import { Link } from 'react-router-dom'
import { count } from '../../book'
import { Badge } from '../../components/ui'
import { money, relTime } from '../../format'
import { propName, type PropFill } from '../../props'

export default function PropPositions({ positions }: { positions: PropFill[] }) {
  if (!positions.length) return null
  return (
    <section className="surface inset pb-1 pt-4 sm:pt-5">
      <div className="flex flex-wrap items-center justify-between gap-1">
        <h2 className="h-section">Player props</h2>
        <Link to="/props" className="text-link">
          View orders <ChevronRight size={14} />
        </Link>
      </div>
      <ul>
        {positions.map((p) => (
          <li key={p.id} className="row !gap-3 !px-0">
            <div className="min-w-0 flex-1">
              <div className="break-words font-semibold text-white">
                {p.player_name} · {propName(p.stat_kind, p.strike)}{' '}
                <span className="font-normal text-mute">· {p.game_key}</span>
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-1 text-xs text-mute">
                <span>
                  {count(p.filled_contracts)}
                  {p.filled_contracts < p.target_contracts && ` of ${count(p.target_contracts)} filled`} at{' '}
                  {count(p.avg_fill_cents)}¢
                </span>
                <span>· {relTime(new Date(p.created_ts * 1000).toISOString())}</span>
                <Badge tone="coral">Live</Badge>
              </div>
            </div>
            <div className="num shrink-0 text-right">
              <div className="font-semibold text-white">
                {money(p.cost_usd)} <span className="text-xs font-normal text-mute">paid</span>
              </div>
              <div className="mt-0.5 text-xs text-mute">
                If won <span className="text-mint">{money(p.filled_contracts - p.cost_usd, { sign: true })}</span>
              </div>
            </div>
          </li>
        ))}
      </ul>
    </section>
  )
}
