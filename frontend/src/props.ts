import { usePoll } from './usePoll'
import { ApiError } from './api'

export type PropsExecMode = 'hybrid' | 'taker' | 'maker'

const stats: Record<string, string> = { pts: 'points', tpm: 'threes', reb: 'rebounds' }
export const propName = (stat: string, strike: number) => `${Math.ceil(strike)}+ ${stats[stat] ?? stat}`

export interface PropsSettings {
  enabled: boolean
  exec_mode: PropsExecMode
  include_reb: boolean
  stake_usd: number
  max_per_player_usd: number
  max_per_slate_usd: number
  max_orders_per_slate: number
  min_cash_buffer_usd: number
  min_ask: number
  max_ask: number
  max_spread: number
}

export interface PropsGameCard {
  espn_id: string
  game_key: string
  away: string
  home: string
  start_ts: number
  mins_to_tip: number
  state: string
  nba_status: number
  away_confirmed: number
  home_confirmed: number
  lineups_confirmed: boolean
}

export interface PropsTrigger {
  game_key: string
  espn_id: string
  slate_ymd: string
  start_ts: number
  mins_to_tip: number
  team: string
  opp: string
  player_name: string
  norm_name: string
  position: string
  lineup_ts: string
  prior_games: number
  starts_10: number
  window_n: number
  starter_promo: number
  ppg_10: number
  star_out_pts: number
}

export interface PropsCandidate {
  game: string
  mins_to_tip: number
  player: string
  team: string
  starts_10: string
  promo: number
  star_out_pts: number
  stat: string
  ticker: string
  strike: number
  bid: number
  ask: number
  spread: number
  ask_size: number
  walk_avg: number | null
  book_ok: boolean
  planned_mode: string
  contracts: number
  action: string
}

export interface PropFill {
  id: number
  game_key: string
  player_name: string
  stat_kind: string
  strike: number
  target_contracts: number
  filled_contracts: number
  avg_fill_cents: number
  fees_usd: number
  cost_usd: number
  created_ts: number
  updated_ts: number
  market_result: string | null
  realized_pnl_usd: number | null
}

export interface PropPortfolio {
  positions: PropFill[]
  wins: number
  losses: number
  voids: number
  pnl_total: number
  exposure: number
}

export interface PropsOrderRow extends PropFill {
  slate_ymd: string
  team: string
  opp: string
  ticker: string
  starter_promo: number
  starts_10: number
  prior_games: number
  star_out_pts: number
  exec_mode: string
  status: string
  limit_cents: number
  initial_ask_cents: number
  initial_bid_cents: number
  order_id: string | null
  fallback_order_id: string | null
  note: string
}

export interface PropsSummary {
  total_rows: number
  filled_orders: number
  resting_orders: number
  settled_orders: number
  wins: number
  losses: number
  voids: number
  settled_cost_usd: number
  realized_pnl_usd: number
  roi_pct: number
}

export interface PropsBoard {
  slate_ymd: string
  armed: boolean
  trading_mode: 'paper' | 'live'
  can_sign: boolean
  bootstrapped: boolean
  tracked_players: number
  last_tick: string | null
  last_error: string | null
  settings: PropsSettings
  exposure: {
    slate_spent_usd: number
    slate_cap_usd: number
    slate_orders: number
    max_orders: number
    per_player: Record<string, number>
  }
  games: PropsGameCard[]
  triggers: PropsTrigger[]
  candidates: PropsCandidate[]
  resting: PropsOrderRow[]
  today_summary: PropsSummary
  all_time_summary: PropsSummary
  today_orders: PropsOrderRow[]
  recent_orders: PropsOrderRow[]
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(`/api/props${path}`, {
      ...init,
      headers: { 'Content-Type': 'application/json', ...(init?.headers ?? {}) },
    })
  } catch {
    throw new ApiError('Backend unreachable', 0)
  }
  if (res.status === 401) window.dispatchEvent(new Event('courtside:unauthorized'))
  if (!res.ok) {
    let detail = res.statusText || `Request failed (${res.status})`
    try {
      const body = await res.json()
      if (body && typeof body.detail === 'string') detail = body.detail
    } catch {
      /* keep default */
    }
    throw new ApiError(detail, res.status)
  }
  return (await res.json()) as T
}

export const propsApi = {
  board: () => req<PropsBoard>(''),
  updateSettings: (patch: Partial<PropsSettings>) =>
    req<PropsBoard>('/settings', { method: 'PUT', body: JSON.stringify(patch) }),
  scanNow: () => req<PropsBoard>('/scan', { method: 'POST' }),
  settleNow: () => req<PropsBoard>('/settle', { method: 'POST' }),
  cancelResting: () => req<PropsBoard>('/cancel-resting', { method: 'POST' }),
}

export function usePropsBoard() {
  const { data, ...actions } = usePoll(propsApi.board, 10_000, 'props')
  return { board: data, ...actions }
}
