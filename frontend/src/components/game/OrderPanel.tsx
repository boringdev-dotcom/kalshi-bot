import { api } from '../../api'
import { segmentLabel, sideLabel, winsIf } from '../../format'
import { askOf, bidOf, modelChance, type Pick } from '../../lib'
import { useStore } from '../../store'
import type { Game, LadderRung, Side } from '../../types'
import OrderTicket from '../OrderTicket'

export default function OrderPanel({
  game,
  rungs,
  pick,
  onPick,
  closedSegments,
  bare,
}: {
  game: Game
  rungs: LadderRung[]
  pick: Pick
  onPick: (p: Pick | null) => void
  closedSegments: Set<string>
  bare: boolean
}) {
  const app = useStore((s) => s.app)!
  const upsert = useStore((s) => s.upsertPosition)
  const rung = rungs.find((r) => r.ticker === pick.ticker)
  if (!rung) return null
  const { side, ticker } = pick
  const where = rung.segment && rung.segment !== 'game' ? segmentLabel(rung.segment) : 'Full game'
  const live = app.settings.trading_mode === 'live'
  return (
    <OrderTicket<Side>
      key={app.settings.trading_mode}
      title={sideLabel(rung, side)}
      subtitle={`${game.label} · ${where} ${rung.kind === 'spread' ? 'spread' : 'total'}`}
      outcome={winsIf(rung, side) + '.'}
      ticker={ticker}
      side={side}
      choices={(['under', 'over'] as const).map((s) => ({ side: s, label: sideLabel(rung, s), ask: askOf(rung, s) }))}
      bid={bidOf(rung, side)}
      probability={modelChance(rung, side)}
      cash={app.account.cash}
      live={live}
      closed={closedSegments.has(rung.segment ?? 'game')}
      sheet={bare}
      simulated={game.simulated}
      editableLimit
      onSide={(s) => onPick({ ticker, side: s })}
      onClose={() => onPick(null)}
      submit={async (terms) => {
        const position = await api.placeOrder({ ticker, side, ...terms })
        upsert(position)
        return position
      }}
    />
  )
}
