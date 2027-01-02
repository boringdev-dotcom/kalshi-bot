import { askOf, bidOf, chanceOf, labelOf, soccerApi, type SAccount, type SMarket, type SSide } from '../../soccer'
import { useStore } from '../../store'
import OrderTicket from '../OrderTicket'

export interface SPick {
  ticker: string
  side: SSide
}

export default function SoccerOrderPanel({
  label,
  markets,
  pick,
  onPick,
  account,
  live,
  closed,
  onPlaced,
  bare,
}: {
  label: string
  markets: SMarket[]
  pick: SPick | null
  onPick: (p: SPick | null) => void
  account: SAccount
  live: boolean
  closed: (m: SMarket) => boolean
  onPlaced: () => void
  bare: boolean
}) {
  const cap = useStore((s) => s.app?.settings.max_stake_per_trade)
  const market = markets.find((m) => m.ticker === pick?.ticker)
  if (!market || !pick) return null
  const { ticker, side } = pick
  const segment = market.segment === '1h' ? 'First half' : 'Full match'
  const kind = market.kind === 'winner' ? 'result' : market.kind === 'total' ? 'goals' : 'spread'
  return (
    <OrderTicket<SSide>
      key={live ? 'live' : 'paper'}
      title={labelOf(market, side)}
      subtitle={`${label} · ${segment} ${kind}`}
      outcome={`You chose ${side === 'yes' ? 'Yes' : 'No'} on “${labelOf(market, 'yes')}”.`}
      ticker={ticker}
      side={side}
      choices={(['yes', 'no'] as const).map((s) => ({ side: s, label: s === 'yes' ? 'Yes' : 'No', ask: askOf(market, s) }))}
      bid={bidOf(market, side)}
      probability={chanceOf(market, side)}
      cash={account.cash}
      stakeLimit={cap}
      live={live}
      closed={closed(market)}
      sheet={bare}
      onSide={(s) => onPick({ ticker, side: s })}
      onClose={() => onPick(null)}
      submit={async (terms) => {
        const position = await soccerApi.order({ ticker, side, ...terms })
        onPlaced()
        return position
      }}
    />
  )
}
