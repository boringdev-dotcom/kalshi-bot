import clsx from 'clsx'
import { Bot, Pause, Play, SlidersHorizontal } from 'lucide-react'
import { lazy, Suspense, useState } from 'react'
import { Link, Navigate, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import { ActivityFeed } from '../components/Activity'
import AgentChat from '../components/AgentChat'
import { agentStatus, atDailyLimit } from '../components/Layout'
import { Button, Card, Dialog, Select, Skeleton, Tabs } from '../components/ui'
import { money } from '../format'
import { useStore } from '../store'

const Analytics = lazy(() => import('./brain/AnalyticsTab'))
const Benchmarks = lazy(() => import('./brain/BenchmarksTab'))
const Learning = lazy(() => import('./brain/LearningTab'))
const Memory = lazy(() => import('./brain/MemoryTab'))

const tools = {
  analytics: { title: 'Analytics', Page: Analytics },
  memory: { title: 'Memory', Page: Memory },
  learning: { title: 'Learning', Page: Learning },
  benchmarks: { title: 'Benchmarks', Page: Benchmarks },
}

function Status() {
  const app = useStore((s) => s.app)!
  const setApp = useStore((s) => s.setApp)
  const toast = useStore((s) => s.toast)
  const [busy, setBusy] = useState(false)
  const [confirm, setConfirm] = useState(false)
  const [error, setError] = useState('')
  const { settings, agent } = app
  const enabled = settings.agent_enabled
  const live = settings.trading_mode === 'live'
  const tone = agentStatus(app)
  const toggle = async () => {
    setBusy(true)
    setError('')
    try {
      setApp(enabled ? await api.pauseAgent() : await api.startAgent())
      setConfirm(false)
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Please try again.'
      if (confirm) setError(message)
      else toast({ level: 'error', title: 'Could not reach the agent', body: message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <Card className="flex flex-wrap items-center justify-between gap-4 p-4 sm:p-6">
      <div className="flex min-w-0 flex-1 items-start gap-4">
        <span className="hidden size-12 shrink-0 items-center justify-center rounded-xl bg-accent/10 text-accent sm:flex">
          <Bot size={25} />
        </span>
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
            <h2 className="h-section flex items-center gap-2">
              <span className="size-2 shrink-0 rounded-full" style={{ background: tone.color }} /> {tone.label}
            </h2>
            <span className="text-xs text-dim">{settings.data_source === 'sim' ? 'Practice games' : 'Real games'}</span>
          </div>
          <p className="hint mt-1 break-words">
            {!enabled
              ? 'No new agent trades. Positions with auto-sell on can still be sold.'
              : atDailyLimit(app)
                ? `Daily loss limit of ${money(settings.max_daily_loss, { decimals: 0 })} reached. No new buys today.`
                : agent.focus || 'Looking for games that fit your rules.'}
          </p>
        </div>
      </div>
      <Button
        variant={enabled ? 'outline' : 'primary'}
        onClick={() => {
          if (!enabled && live) {
            setError('')
            setConfirm(true)
          } else void toggle()
        }}
        loading={busy}
        className="shrink-0"
      >
        {!busy && (enabled ? <Pause size={14} /> : <Play size={14} />)}
        {enabled ? 'Pause' : 'Start'}
      </Button>
      <Dialog open={confirm && !enabled && live} onClose={() => !busy && setConfirm(false)} title="Start the live agent?">
        <p className="hint">
          The agent can place orders on your {app.health.kalshi_env === 'demo' ? 'demo' : 'real'} Kalshi account using your
          current limits.
        </p>
        {error && (
          <p role="alert" className="mt-3 text-sm text-coral">
            {error}
          </p>
        )}
        <div className="mt-5 flex justify-end gap-2">
          <Button variant="ghost" onClick={() => setConfirm(false)} disabled={busy}>
            Cancel
          </Button>
          <Button variant="coral" onClick={toggle} loading={busy}>
            Start live agent
          </Button>
        </div>
      </Dialog>
    </Card>
  )
}

export default function Agent() {
  const [params, setParams] = useSearchParams()
  const raw = params.get('tab') ?? 'activity'
  if (raw === 'playbook' || raw === 'rules') return <Navigate replace to="/settings?section=agent" />
  const tool = Object.hasOwnProperty.call(tools, raw) ? tools[raw as keyof typeof tools] : null
  const tab = tool || raw === 'chat' ? raw : 'activity'
  const go = (next: string) => setParams(next === 'activity' ? {} : { tab: next }, { replace: true })

  return (
    <div className="page">
      <div className="page-head">
        <h1 className="h-page">NBA agent</h1>
        <Link className="text-link" to="/settings?section=agent">
          <SlidersHorizontal size={16} /> Configure
        </Link>
      </div>
      <Status />
      <div className="mb-5 mt-5 flex items-center justify-between gap-2 border-b border-hair">
        <Tabs<string>
          id="agent-page"
          value={tab}
          className="!border-0"
          onChange={go}
          tabs={[
            { value: 'activity', label: 'Activity' },
            { value: 'chat', label: 'Chat' },
          ]}
        />
        <Select
          className={clsx('mb-1.5', tool && '[&>select]:!border-accent/60')}
          aria-label="More agent tools"
          value={tool ? tab : ''}
          onChange={(e) => go(e.target.value)}
        >
          <option value="" disabled>
            More tools
          </option>
          {Object.entries(tools).map(([value, t]) => (
            <option key={value} value={value}>
              {t.title}
            </option>
          ))}
        </Select>
      </div>
      {tab === 'activity' && (
        <Card className="inset py-3 sm:py-4">
          <ActivityFeed />
        </Card>
      )}
      {/* Keep the conversation mounted while looking at decisions or reports. */}
      <Card className={clsx('h-[min(660px,calc(100dvh-350px))] min-h-[380px] overflow-hidden', tab !== 'chat' && 'hidden')}>
        <AgentChat />
      </Card>
      {tool && (
        <Suspense fallback={<Skeleton className="h-48 w-full" />}>
          <tool.Page />
        </Suspense>
      )}
    </div>
  )
}
