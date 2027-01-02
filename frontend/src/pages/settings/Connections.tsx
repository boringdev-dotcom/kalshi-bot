import { Cable, CheckCircle2, MinusCircle } from 'lucide-react'
import { Card, Disclosure } from '../../components/ui'
import { dayAndTime, relTime } from '../../format'
import type { Health } from '../../types'

function Connection({ ok, name, detail, updated }: { ok: boolean; name: string; detail: string; updated?: string | null }) {
  return (
    <div className="flex items-center gap-3 border-t border-hair py-3">
      {ok ? (
        <CheckCircle2 size={16} className="shrink-0 text-mint" />
      ) : (
        <MinusCircle size={16} className="shrink-0 text-dim" />
      )}
      <div className="min-w-0 flex-1">
        <div className="text-sm font-medium text-white">{name}</div>
        <div className="hint break-words">{detail}</div>
      </div>
      {updated && <span className="shrink-0 text-xs text-dim">{relTime(updated)}</span>}
    </div>
  )
}

export default function Connections({ health }: { health: Health }) {
  const { location, feeds } = health
  return (
    <Card className="inset">
      <Disclosure
        title={
          <>
            <Cable size={18} className="text-mute" /> Connections
          </>
        }
        summary="Kalshi, AI chat, scores and prices"
      >
        <Connection
          ok={health.kalshi_keys}
          name="Kalshi account"
          detail={
            health.kalshi_keys
              ? `API keys configured for your ${health.kalshi_env === 'demo' ? 'demo' : 'real'} account.`
              : 'Live trading requires Kalshi API keys on the server.'
          }
        />
        {location && (
          <Connection
            ok={location.state !== 'expired'}
            name="Kalshi location check"
            detail={
              location.state === 'expired' || !location.expires_at
                ? 'Expired. Verify your location under API keys on Kalshi.'
                : `Valid until ${dayAndTime(location.expires_at)}.`
            }
          />
        )}
        <Connection
          ok={health.anthropic}
          name="Claude"
          detail={
            health.anthropic ? 'Connected for chat and analysis.' : 'To use chat, add ANTHROPIC_API_KEY to the server.'
          }
        />
        <Connection
          ok={health.odds_api}
          name="FanDuel lines"
          detail={
            health.odds_api ? 'Connected through The Odds API.' : 'To use FanDuel lines, add ODDS_API_KEY to the server.'
          }
        />
        {(
          [
            ['Scores', feeds.scores],
            ['Kalshi prices', feeds.kalshi],
            ['FanDuel feed', feeds.fanduel],
          ] as const
        ).map(([name, feed]) => (
          <Connection
            key={name}
            ok={feed.ok}
            name={name}
            detail={feed.detail || (feed.ok ? 'Working' : 'Not responding')}
            updated={feed.updated_at}
          />
        ))}
      </Disclosure>
    </Card>
  )
}
