import type {
  Account,
  AnalyticsPayload,
  AppState,
  BenchmarksPayload,
  ChatEvent,
  ChatMessage,
  Decision,
  FavsLogPayload,
  Game,
  GameDetail,
  LearningState,
  Memory,
  MemoryKind,
  OrderRequest,
  Position,
  Settings,
  Strategy,
  Trade,
  TrainResult,
} from './types'
import type { Book } from './book'
import type { PropFill, PropPortfolio } from './props'
import type { STrade } from './soccer'

export type PortfolioScope = 'all' | 'games' | 'props' | 'soccer'
export type HistoryEntry = Trade | PropFill | STrade
export type PortfolioResults = Pick<Account, 'wins' | 'losses' | 'pnl_total' | 'exposure'>

/** The agent's favourite bets on one game or match (85-90% confidence, priced below it). */
export interface FavPick {
  ticker: string
  side: string // 'under' | 'over' for NBA, 'yes' | 'no' for soccer
  label: string
  where: string
  ask: number
  confidence: number
  model_p: number
  edge: number
  reason: string
}

export interface PnlHistory {
  points: { ts: string; value: number }[]
  change: number
  count: number
}

export interface AccountHistory {
  points: { ts: string; value: number }[]
  start: number | null
  end: number
  change: number
  change_pct: number
  /** Deposits minus withdrawals in the range: left out of `change`. */
  net_deposits: number
  simulated: boolean
}

export interface FavsResult {
  game: string
  generated_at: string
  summary: string
  picks: FavPick[]
  candidates: number
  dropped: number
}

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

async function req<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response
  try {
    res = await fetch(`/api${path}`, {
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
      else if (body && Array.isArray(body.detail) && body.detail[0]?.msg) detail = body.detail[0].msg
    } catch {
      if (res.status >= 500) detail = 'Backend unreachable'
    }
    throw new ApiError(detail, res.status)
  }
  try {
    return (await res.json()) as T
  } catch {
    throw new ApiError('Unexpected response from backend', res.status)
  }
}

const json = (method: string, body?: unknown): RequestInit => ({
  method,
  body: body === undefined ? undefined : JSON.stringify(body),
})

function qs(params: Record<string, string | number | undefined | null>) {
  const p = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null && v !== '') p.set(k, String(v))
  const s = p.toString()
  return s ? `?${s}` : ''
}

export const api = {
  state: () => req<AppState>('/state'),
  updateSettings: (patch: Partial<Settings>) => req<AppState>('/settings', json('PUT', patch)),
  startAgent: () => req<AppState>('/agent/start', json('POST')),
  pauseAgent: () => req<AppState>('/agent/pause', json('POST')),

  games: () => req<Game[]>('/games'),
  game: (id: string) => req<GameDetail>(`/games/${encodeURIComponent(id)}`),

  positions: () => req<Position[]>('/positions'),
  closePosition: (id: number) => req<Trade>(`/positions/${id}/close`, json('POST')),
  watchPosition: (id: number, on: boolean) => req<Position>(`/positions/${id}/watch`, json('POST', { on })),
  /** Kalshi's order book for one market (any sport). */
  book: (ticker: string) => req<Book>(`/book/${encodeURIComponent(ticker)}`),
  trades: (limit = 100) => req<Trade[]>(`/trades${qs({ limit })}`),
  portfolio: () => req<{ props: PropPortfolio; live_games: PortfolioResults | null }>('/portfolio'),
  portfolioHistory: (scope: PortfolioScope | 'agent' | 'user', offset: number, limit: number, liveOnly: boolean) =>
    req<{ items: HistoryEntry[]; has_more: boolean }>(
      `/portfolio/history${qs({ scope, offset, limit, live_only: liveOnly ? 1 : undefined })}`,
    ),
  portfolioPnl: (scope: PortfolioScope, since: string | undefined, liveOnly: boolean) =>
    req<PnlHistory>(`/portfolio/pnl${qs({ scope, since, live_only: liveOnly ? 1 : undefined })}`),
  decisions: (limit = 100, gameId?: string) => req<Decision[]>(`/decisions${qs({ limit, game_id: gameId })}`),
  placeOrder: (order: OrderRequest) => req<Position>('/orders', json('POST', order)),

  playbook: () => req<Strategy[]>('/playbook'),
  updateStrategy: (id: string, patch: { enabled?: boolean; params?: Record<string, number> }) =>
    req<Strategy>(`/playbook/${encodeURIComponent(id)}`, json('PUT', patch)),

  memory: (kind?: MemoryKind | '', q?: string) => req<Memory[]>(`/memory${qs({ kind, q })}`),
  addGuidance: (text: string) => req<Memory>('/memory', json('POST', { text })),
  patchMemory: (id: number, patch: { pinned?: boolean; text?: string; importance?: number }) =>
    req<Memory>(`/memory/${id}`, json('PATCH', patch)),
  deleteMemory: (id: number) => req<{ ok: true }>(`/memory/${id}`, json('DELETE')),

  learning: () => req<LearningState>('/learning'),
  /** Account value from `since` (ISO; omit for all of it), with deposits and withdrawals taken out. */
  accountHistory: (since?: string) =>
    req<AccountHistory>(`/account/history${since ? `?since=${encodeURIComponent(since)}` : ''}`),
  train: (episodes: number) => req<TrainResult>('/sim/train', json('POST', { episodes })),
  resetSim: () => req<AppState>('/sim/reset', json('POST')),

  favs: (gameId: string) => req<FavsResult>('/favs', json('POST', { game_id: gameId })),
  /** The last favs the server kept for a game, and whether a pick is running there now. */
  favsState: (gameId: string) => req<{ result: FavsResult | null; picking: boolean }>(`/favs/${encodeURIComponent(gameId)}`),

  chatHistory: () => req<ChatMessage[]>('/chat/history'),
  clearChat: () => req<{ ok: true }>('/chat/history', json('DELETE')),
  benchmarks: () => req<BenchmarksPayload>('/benchmarks'),
  analytics: (days = 7, postWs = false) =>
    req<AnalyticsPayload>(`/analytics${qs({ days, post_ws: postWs ? 'true' : undefined })}`),
  favsLog: (limit = 100) => req<FavsLogPayload>(`/favs/log${qs({ limit })}`),
}

/** POST /api/chat and feed each server-sent `ChatEvent` to `onEvent`. */
export async function streamChat(
  message: string,
  onEvent: (e: ChatEvent) => void,
  signal?: AbortSignal,
  /** Talk about one game (a fresh briefing on it goes with the message); `analysis` asks for a full read. */
  about?: { gameId: string; analysis?: boolean },
) {
  let res: Response
  try {
    res = await fetch('/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', Accept: 'text/event-stream' },
      body: JSON.stringify({ message, game_id: about?.gameId, analysis: about?.analysis ?? false }),
      signal,
    })
  } catch (err) {
    if ((err as Error)?.name === 'AbortError') return
    throw new ApiError('Backend unreachable', 0)
  }
  if (!res.ok || !res.body) {
    let detail = 'The agent could not answer right now.'
    try {
      const body = await res.json()
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* keep default */
    }
    throw new ApiError(detail, res.status)
  }
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  const flush = (chunk: string) => {
    for (const line of chunk.split('\n')) {
      if (!line.startsWith('data:')) continue
      const payload = line.slice(5).trim()
      if (!payload) continue
      try {
        onEvent(JSON.parse(payload) as ChatEvent)
      } catch {
        /* ignore malformed frames */
      }
    }
  }
  try {
    for (;;) {
      const { done, value } = await reader.read()
      if (done) break
      buf += decoder.decode(value, { stream: true }).replace(/\r\n/g, '\n')
      let idx: number
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        flush(buf.slice(0, idx))
        buf = buf.slice(idx + 2)
      }
    }
    if (buf.trim()) flush(buf)
  } catch (err) {
    if ((err as Error)?.name === 'AbortError') return
    throw new ApiError('Connection to the agent dropped mid-answer.', 0)
  }
}
