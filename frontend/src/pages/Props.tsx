import clsx from 'clsx'
import { AlertTriangle, CheckCircle2, Pause, Play, RefreshCw, SlidersHorizontal, XOctagon, Zap } from 'lucide-react'
import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Page } from '../components/Layout'
import { Badge, Button, Card, Empty, LiveDot, SectionTitle, Segmented, Skeleton, Toggle } from '../components/ui'
import { money, pnlColor, relTime } from '../format'
import { propsApi, type PropsBoard, type PropsExecMode, type PropsOrderRow, type PropsSettings } from '../props'
import { useStore } from '../store'

const STAT_LABEL: Record<string, string> = {
  pts: 'PTS',
  tpm: '3PT',
  reb: 'REB',
}

function fmtMins(m: number, state: string) {
  if (state === 'post') return 'Final'
  if (state === 'in') return 'Live'
  if (m <= 0) return 'Tip-off'
  if (m < 60) return `T-${Math.round(m)}m`
  const h = Math.floor(m / 60)
  const rm = Math.round(m % 60)
  return `T-${h}h ${rm}m`
}

function statusTone(status: string): 'mint' | 'coral' | 'gold' | 'peri' | 'slate' {
  if (status === 'filled') return 'mint'
  if (status === 'resting') return 'peri'
  if (status === 'pending') return 'gold'
  if (status === 'failed' || status === 'rejected') return 'coral'
  return 'slate'
}

function OrdersTable({ orders }: { orders: PropsOrderRow[] }) {
  if (!orders.length) {
    return (
      <Empty
        title="No Surprise Starter orders yet"
        body="Confirmed bench-to-starter triggers appear automatically 35 minutes to 1 minute before NBA tip-off."
      />
    )
  }
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-left text-[13px]">
        <thead>
          <tr className="border-b border-hair text-[11px] uppercase tracking-wider text-dim">
            <th className="py-2.5 pr-3">Slate / Game</th>
            <th className="py-2.5 pr-3">Player</th>
            <th className="py-2.5 pr-3">Prop</th>
            <th className="py-2.5 pr-3">Status</th>
            <th className="py-2.5 pr-3 text-right">Fills @ Avg</th>
            <th className="py-2.5 pr-3 text-right">Cost</th>
            <th className="py-2.5 pr-3 text-right">Result</th>
            <th className="py-2.5 text-right">PnL</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-hair">
          {orders.map((o) => {
            const res = o.market_result ? o.market_result.toUpperCase() : 'OPEN'
            return (
              <tr key={o.id} className="hover:bg-white/[0.02]">
                <td className="py-2.5 pr-3 whitespace-nowrap">
                  <div className="font-medium text-white">{o.game_key}</div>
                  <div className="num text-[11px] text-dim">{o.slate_ymd}</div>
                </td>
                <td className="py-2.5 pr-3">
                  <div className="font-medium text-white">{o.player_name}</div>
                  <div className="text-[11px] text-dim">
                    {o.team} · {o.starts_10}/10 starts
                    {o.star_out_pts >= 15 ? ` · Star out (${Math.round(o.star_out_pts)} PPG)` : ''}
                  </div>
                </td>
                <td className="py-2.5 pr-3 whitespace-nowrap">
                  <span className="font-semibold text-white">
                    {STAT_LABEL[o.stat_kind] ?? o.stat_kind.toUpperCase()} {(o.strike + 0.5).toFixed(0)}+
                  </span>
                  <div className="num text-[11px] text-dim">
                    {o.initial_bid_cents}/{o.initial_ask_cents}¢ · {o.exec_mode}
                  </div>
                </td>
                <td className="py-2.5 pr-3 whitespace-nowrap">
                  <Badge tone={statusTone(o.status)}>{o.status}</Badge>
                  {o.note && <div className="mt-0.5 max-w-[160px] truncate text-[11px] text-dim" title={o.note}>{o.note}</div>}
                </td>
                <td className="num py-2.5 pr-3 text-right whitespace-nowrap text-white">
                  {o.filled_contracts > 0 ? (
                    <>
                      {o.filled_contracts.toFixed(o.filled_contracts % 1 ? 1 : 0)}/{o.target_contracts} @ {o.avg_fill_cents.toFixed(1)}¢
                    </>
                  ) : (
                    <span className="text-dim">0/{o.target_contracts} @ {o.limit_cents}¢</span>
                  )}
                </td>
                <td className="num py-2.5 pr-3 text-right whitespace-nowrap text-mute">
                  {o.cost_usd > 0 ? money(o.cost_usd) : '—'}
                </td>
                <td className="py-2.5 pr-3 text-right whitespace-nowrap">
                  <Badge tone={res === 'YES' ? 'mint' : res === 'NO' ? 'coral' : 'slate'}>{res}</Badge>
                </td>
                <td className={clsx('num py-2.5 text-right font-semibold whitespace-nowrap', o.realized_pnl_usd != null ? pnlColor(o.realized_pnl_usd) : 'text-dim')}>
                  {o.realized_pnl_usd != null ? money(o.realized_pnl_usd, { sign: true }) : '—'}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

export default function Props() {
  const toast = useStore((s) => s.toast)
  const [board, setBoard] = useState<PropsBoard | null>(null)
  const [draft, setDraft] = useState<PropsSettings | null>(null)
  const [showSettings, setShowSettings] = useState(false)
  const [tab, setTab] = useState<'today' | 'all'>('today')
  const [busy, setBusy] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      const b = await propsApi.board()
      setBoard(b)
      setDraft((prev) => prev ?? b.settings)
    } catch {
      /* keep last good board */
    }
  }, [])

  useEffect(() => {
    load()
    const id = window.setInterval(load, 10_000)
    return () => window.clearInterval(id)
  }, [load])

  async function toggleEnabled() {
    if (!board) return
    setBusy('toggle')
    try {
      const next = !board.settings.enabled
      const b = await propsApi.updateSettings({ enabled: next })
      setBoard(b)
      setDraft(b.settings)
      toast({
        level: next ? (b.armed ? 'success' : 'warn') : 'info',
        title: next ? (b.armed ? 'Props Bot armed for live trading' : 'Props Bot enabled (Paper mode active)') : 'Props Bot paused',
        body: next && !b.armed ? 'Switch to Live money in Settings to send real Kalshi orders.' : '',
      })
    } catch (e) {
      toast({ level: 'error', title: 'Could not update Props Bot', body: (e as Error).message })
    } finally {
      setBusy(null)
    }
  }

  async function saveDraft() {
    if (!draft) return
    setBusy('save')
    try {
      const b = await propsApi.updateSettings(draft)
      setBoard(b)
      setDraft(b.settings)
      toast({ level: 'success', title: 'Props settings saved', body: '' })
    } catch (e) {
      toast({ level: 'error', title: 'Save failed', body: (e as Error).message })
    } finally {
      setBusy(null)
    }
  }

  async function runAction(kind: 'scan' | 'settle' | 'cancel') {
    setBusy(kind)
    try {
      const b =
        kind === 'scan'
          ? await propsApi.scanNow()
          : kind === 'settle'
            ? await propsApi.settleNow()
            : await propsApi.cancelResting()
      setBoard(b)
      toast({
        level: 'success',
        title: kind === 'scan' ? 'Live scan complete' : kind === 'settle' ? 'Settlements checked' : 'Resting Maker orders canceled',
        body: '',
      })
    } catch (e) {
      toast({ level: 'error', title: 'Action failed', body: (e as Error).message })
    } finally {
      setBusy(null)
    }
  }

  if (!board || !draft) {
    return (
      <Page title="Surprise Starters" subtitle="Zero-LLM pre-game NBA player props edge">
        <div className="space-y-4">
          <Skeleton className="h-32 w-full" />
          <Skeleton className="h-56 w-full" />
        </div>
      </Page>
    )
  }

  const confirmedGames = board.games.filter((g) => g.lineups_confirmed).length
  const preGames = board.games.filter((g) => g.state === 'pre').length
  const allSum = board.all_time_summary
  const todaySum = board.today_summary
  const ordersToShow = tab === 'today' ? board.today_orders : board.recent_orders

  return (
    <Page
      title="Surprise Starters"
      subtitle="Zero-LLM pre-game NBA props · Confirmed ≤2/10 bench starters · PTS + 3PT · 35–74¢"
      right={
        <div className="flex flex-wrap items-center gap-2">
          <Button variant="outline" size="sm" loading={busy === 'scan'} onClick={() => runAction('scan')}>
            <RefreshCw size={14} />
            Scan now
          </Button>
          <Button variant="outline" size="sm" loading={busy === 'settle'} onClick={() => runAction('settle')}>
            <CheckCircle2 size={14} />
            Settle
          </Button>
          {board.resting.length > 0 && (
            <Button variant="coral" size="sm" loading={busy === 'cancel'} onClick={() => runAction('cancel')}>
              <XOctagon size={14} />
              Cancel resting ({board.resting.length})
            </Button>
          )}
          <Button
            variant={board.settings.enabled ? 'coral' : 'mint'}
            size="sm"
            loading={busy === 'toggle'}
            onClick={toggleEnabled}
          >
            {board.settings.enabled ? <Pause size={14} /> : <Play size={14} />}
            {board.settings.enabled ? 'Pause Props Bot' : 'Start Props Bot'}
          </Button>
        </div>
      }
    >
      {/* Status & warning banners */}
      {board.settings.enabled && !board.armed && (
        <div className="mb-4 flex items-center gap-2.5 rounded-2xl border border-gold/30 bg-gold/[0.08] px-4 py-3 text-[13px] text-gold">
          <AlertTriangle size={16} className="shrink-0" />
          <span>
            Props Bot is enabled, but global trading mode is <strong>Paper</strong>. Flip to{' '}
            <Link to="/settings" className="underline underline-offset-2">
              Live money in Settings
            </Link>{' '}
            to send real Kalshi orders (you can keep the main NBA LLM Agent paused).
          </span>
        </div>
      )}

      {board.last_error && (
        <div className="mb-4 flex items-center gap-2.5 rounded-2xl border border-coral/30 bg-coral/[0.08] px-4 py-3 text-[13px] text-coral">
          <AlertTriangle size={16} className="shrink-0" />
          <span className="break-words">{board.last_error}</span>
        </div>
      )}

      {/* Hero KPI summary */}
      <Card className="mb-6 p-4 sm:p-5">
        <div className="mb-4 flex flex-wrap items-center gap-2">
          {board.armed ? (
            <Badge tone="mint">
              <LiveDot color="#19c37d" size={6} />
              LIVE ARMED
            </Badge>
          ) : board.settings.enabled ? (
            <Badge tone="gold">ENABLED · WAITING FOR LIVE MODE</Badge>
          ) : (
            <Badge tone="slate">SCANNING ONLY (PAUSED)</Badge>
          )}
          <Badge tone="peri">
            <Zap size={11} />
            $0 LLM
          </Badge>
          <Badge tone="slate">
            {board.settings.include_reb ? 'PTS + 3PT + REB' : 'PTS + 3PT'} · {board.settings.min_ask}–{board.settings.max_ask}¢ · sp ≤{board.settings.max_spread}¢
          </Badge>
          <Badge tone="slate">{board.settings.exec_mode.toUpperCase()}</Badge>
          <span className="ml-auto text-xs text-dim">
            Slate <span className="num text-mute">{board.slate_ymd}</span>
            {board.last_tick ? ` · updated ${relTime(board.last_tick)}` : ''}
          </span>
        </div>

        <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          <div>
            <div className="text-xs text-dim">All-time realized PnL</div>
            <div className={clsx('num mt-0.5 text-xl font-semibold', pnlColor(allSum.realized_pnl_usd))}>
              {money(allSum.realized_pnl_usd, { sign: true })}
            </div>
            <div className="num text-xs text-dim">
              {allSum.wins}W–{allSum.losses}L{allSum.voids ? `–${allSum.voids}V` : ''} · {allSum.roi_pct >= 0 ? '+' : ''}{allSum.roi_pct.toFixed(1)}% ROI
            </div>
          </div>

          <div>
            <div className="text-xs text-dim">Today&apos;s exposure</div>
            <div className="num mt-0.5 text-xl font-semibold text-white">
              {money(board.exposure.slate_spent_usd)}{' '}
              <span className="text-sm font-normal text-dim">/ {money(board.exposure.slate_cap_usd)}</span>
            </div>
            <div className="num text-xs text-dim">
              {board.exposure.slate_orders}/{board.exposure.max_orders} orders · {todaySum.resting_orders} resting
            </div>
          </div>

          <div>
            <div className="text-xs text-dim">Tonight&apos;s lineups</div>
            <div className="num mt-0.5 text-xl font-semibold text-white">
              {confirmedGames}{' '}
              <span className="text-sm font-normal text-dim">/ {board.games.length} confirmed</span>
            </div>
            <div className="num text-xs text-dim">
              {preGames} pre-tip · {board.triggers.length} surprise starters
            </div>
          </div>

          <div>
            <div className="text-xs text-dim">ESPN starter history</div>
            <div className="num mt-0.5 text-xl font-semibold text-white">{board.tracked_players}</div>
            <div className="text-xs text-dim">players tracked (rolling 40d)</div>
          </div>
        </div>
      </Card>

      {/* Collapsible Risk & Execution Settings */}
      <Card className="mb-6 p-4 sm:p-5">
        <button
          type="button"
          onClick={() => setShowSettings((v) => !v)}
          className="flex w-full items-center justify-between text-left"
        >
          <div className="flex items-center gap-2">
            <SlidersHorizontal size={15} className="text-mute" />
            <span className="text-sm font-semibold text-white">Risk Caps & Execution Settings</span>
            <span className="num text-xs text-dim">
              (${board.settings.stake_usd}/bet · ${board.settings.max_per_player_usd}/player · ${board.settings.max_per_slate_usd}/slate)
            </span>
          </div>
          <span className="text-xs font-medium text-mute">{showSettings ? 'Hide' : 'Edit'}</span>
        </button>

        {showSettings && (
          <div className="mt-4 space-y-4 border-t border-hair pt-4">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="text-[13px] font-medium text-white">Execution style</div>
                <div className="text-xs text-dim">Hybrid posts Maker bid+1¢ until T-5m, then crosses if ask stays within +2¢</div>
              </div>
              <Segmented<PropsExecMode>
                id="props-exec-mode"
                value={draft.exec_mode}
                onChange={(v) => setDraft({ ...draft, exec_mode: v })}
                options={[
                  { value: 'hybrid', label: 'Hybrid Maker→Taker' },
                  { value: 'taker', label: 'Taker IOC' },
                  { value: 'maker', label: 'Maker Only' },
                ]}
              />
            </div>

            <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
              {(
                [
                  ['stake_usd', 'Stake / bet ($)', 1, 500],
                  ['max_per_player_usd', 'Max / player ($)', 1, 1000],
                  ['max_per_slate_usd', 'Max / slate ($)', 1, 5000],
                  ['min_cash_buffer_usd', 'Cash buffer ($)', 0, 10000],
                  ['min_ask', 'Min ask (¢)', 10, 90],
                  ['max_ask', 'Max ask (¢)', 10, 95],
                  ['max_spread', 'Max spread (¢)', 1, 15],
                  ['max_orders_per_slate', 'Max orders / slate', 1, 50],
                ] as const
              ).map(([key, label, min, max]) => (
                <label key={key} className="block">
                  <span className="text-xs text-dim">{label}</span>
                  <input
                    type="number"
                    min={min}
                    max={max}
                    value={draft[key]}
                    onChange={(e) => setDraft({ ...draft, [key]: Number(e.target.value) })}
                    className="num mt-1 w-full rounded-xl border border-hair bg-ink-800 px-3 py-2 text-sm text-white focus:border-hair2 focus:outline-none"
                  />
                </label>
              ))}
            </div>

            <div className="flex flex-wrap items-center justify-between gap-3 pt-1">
              <div className="flex items-center gap-3">
                <Toggle
                  checked={draft.include_reb}
                  onChange={(v) => setDraft({ ...draft, include_reb: v })}
                  label="Include rebounds"
                />
                <div>
                  <div className="text-[13px] font-medium text-white">Include Rebounds (KXNBAREB)</div>
                  <div className="text-xs text-dim">Off by default (PTS + 3PT had +10.2% ROI; REB adds +4.9% ROI)</div>
                </div>
              </div>
              <Button variant="primary" size="sm" loading={busy === 'save'} onClick={saveDraft}>
                Save settings
              </Button>
            </div>
          </div>
        )}
      </Card>

      {/* Tonight's NBA Slate Lineup Status */}
      <div className="mb-6">
        <SectionTitle className="mb-3">Tonight&apos;s NBA Slate ({board.games.length} games)</SectionTitle>
        {board.games.length === 0 ? (
          <Card className="p-4 text-sm text-dim">No NBA games found on ESPN for slate {board.slate_ymd}.</Card>
        ) : (
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-3 md:grid-cols-5">
            {board.games.map((g) => (
              <div key={g.espn_id} className="surface px-3 py-2.5">
                <div className="flex items-center justify-between gap-1">
                  <span className="text-[13px] font-semibold text-white">{g.game_key}</span>
                  <span className={clsx('num text-[11px]', g.state === 'pre' && g.mins_to_tip <= 35 && g.mins_to_tip >= 1 ? 'text-mint font-semibold' : 'text-dim')}>
                    {fmtMins(g.mins_to_tip, g.state)}
                  </span>
                </div>
                <div className="mt-1 flex items-center justify-between text-[11px]">
                  <span className={g.lineups_confirmed ? 'text-mint' : 'text-dim'}>
                    {g.lineups_confirmed
                      ? 'Lineups confirmed'
                      : g.away_confirmed + g.home_confirmed > 0
                        ? `${g.away_confirmed + g.home_confirmed}/10 confirmed`
                        : 'Waiting (~T-30m)'}
                  </span>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>

      {/* Live Surprise Starters & Kalshi Opportunities */}
      <div className="mb-6">
        <SectionTitle className="mb-3" right={<span className="text-xs text-dim">Triggers enter strictly at T-35m..T-1m</span>}>
          Confirmed Surprise Starters ({board.triggers.length})
        </SectionTitle>
        {board.triggers.length === 0 ? (
          <Card className="p-4 text-[13px] text-dim">
            No confirmed ≤2/10 bench starters detected yet on pre-tip games. Official NBA lineups usually confirm ~25–30 minutes before each tip-off.
          </Card>
        ) : (
          <div className="grid gap-3 md:grid-cols-2">
            {board.triggers.map((t) => {
              const matched = board.candidates.filter((c) => c.player === t.player_name && c.team === t.team)
              return (
                <Card key={`${t.espn_id}-${t.norm_name}`} className="p-4">
                  <div className="flex items-start justify-between gap-2">
                    <div>
                      <div className="flex items-center gap-2">
                        <span className="text-[15px] font-semibold text-white">{t.player_name}</span>
                        <Badge tone="mint">{t.starts_10}/{t.window_n} starts</Badge>
                        {t.star_out_pts >= 20 && <Badge tone="gold">Star out ({Math.round(t.star_out_pts)} PPG)</Badge>}
                      </div>
                      <div className="mt-0.5 text-xs text-dim">
                        {t.team} ({t.position}) · {t.game_key} · {t.mins_to_tip > 0 ? `T-${t.mins_to_tip}m` : 'Tipping'} · {t.ppg_10.toFixed(1)} PPG (L10)
                      </div>
                    </div>
                  </div>

                  {matched.length > 0 ? (
                    <div className="mt-3 space-y-1.5 border-t border-hair pt-2.5">
                      {matched.map((c) => (
                        <div key={c.ticker} className="flex flex-wrap items-center justify-between gap-2 rounded-xl bg-ink-800 px-3 py-2 text-xs">
                          <div>
                            <span className="font-semibold text-white">
                              {STAT_LABEL[c.stat] ?? c.stat.toUpperCase()} {(c.strike + 0.5).toFixed(0)}+
                            </span>
                            <span className="num ml-2 text-mute">
                              {c.bid}/{c.ask}¢ (sp {c.spread}¢ · sz {c.ask_size.toFixed(0)})
                            </span>
                          </div>
                          <Badge tone={c.action.startsWith('LIVE_') ? 'mint' : c.book_ok ? 'peri' : 'slate'}>
                            {c.action}
                          </Badge>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="mt-2.5 text-xs text-dim">
                      {t.mins_to_tip > 35
                        ? 'Queued — will inspect Kalshi book inside T-35m window.'
                        : 'No matching Kalshi rung inside 35–74¢ & spread ≤ max.'}
                    </div>
                  )}
                </Card>
              )
            })}
          </div>
        )}
      </div>

      {/* Order Ledger */}
      <Card className="p-4 sm:p-5">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <SectionTitle>Order Ledger</SectionTitle>
          <Segmented<'today' | 'all'>
            id="props-ledger-tab"
            value={tab}
            onChange={setTab}
            options={[
              { value: 'today', label: `Today (${board.today_orders.length})` },
              { value: 'all', label: `All Time (${board.recent_orders.length})` },
            ]}
          />
        </div>
        <OrdersTable orders={ordersToShow} />
      </Card>
    </Page>
  )
}
