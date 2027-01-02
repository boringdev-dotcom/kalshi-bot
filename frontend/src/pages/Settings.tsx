import { ArrowLeft, ArrowRight, Bot, Pencil, RefreshCw, Users } from 'lucide-react'
import { useEffect, useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { api } from '../api'
import { Button, Card, Dialog, Disclosure, Select, Toggle } from '../components/ui'
import { usePropsBoard, type PropsBoard } from '../props'
import { useStore } from '../store'
import type { AppState, Settings as Config } from '../types'
import Rules from './brain/Playbook'
import Connections from './settings/Connections'
import PropsConfig from './settings/PropsConfig'
import { formatLimit, NumberEditor, SettingRow, SettingsLink } from './settings/controls'

const limits = [
  {
    key: 'max_stake_per_trade',
    label: 'Per trade',
    help: 'Applies to NBA agent orders and manual soccer orders.',
    min: 1,
    max: 100000,
    unit: '$',
  },
  {
    key: 'max_total_exposure',
    label: 'Total at risk',
    help: 'Total cost across open NBA positions.',
    min: 1,
    max: 1000000,
    unit: '$',
  },
  {
    key: 'max_daily_loss',
    label: 'Daily loss',
    help: 'The NBA agent counts closed trades and open gains or losses. The daily limit resets at midnight Pacific time.',
    min: 1,
    max: 100000,
    unit: '$',
  },
  { key: 'max_open_positions', label: 'Open positions', help: 'Maximum number open at once.', min: 1, max: 50, unit: '' },
] as const

function Limits({ settings, onEdit }: { settings: Config; onEdit?: () => void }) {
  return (
    <div>
      {onEdit && (
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2 className="h-section">NBA agent limits</h2>
          <Button variant="ghost" onClick={onEdit} className="shrink-0 !px-1">
            <Pencil size={14} /> Edit limits
          </Button>
        </div>
      )}
      <dl className={`grid grid-cols-2 gap-x-4 gap-y-5 ${onEdit ? 'sm:grid-cols-4' : ''}`}>
        {limits.map(({ key, label, unit }) => (
          <div key={key}>
            <dt className="label">{label}</dt>
            <dd className="num mt-1 text-lg font-semibold tracking-tight text-white">
              {unit === '$' ? formatLimit(settings[key]) : settings[key]}
            </dd>
          </div>
        ))}
      </dl>
    </div>
  )
}

function LiveConfirmation({
  app,
  board,
  busy,
  error,
  onConfirm,
  onClose,
}: {
  app: AppState
  board: PropsBoard | null
  busy: boolean
  error: string
  onConfirm: () => void
  onClose: () => void
}) {
  const { settings, health } = app
  const [typed, setTyped] = useState('')
  const blocked = !health.kalshi_keys || settings.data_source === 'sim'
  const demo = health.kalshi_env === 'demo'
  const confirmed = typed.trim() === 'LIVE'
  return (
    <Dialog
      open
      onClose={() => !busy && onClose()}
      title={blocked ? 'Before you go live' : 'Switch to live trading?'}
      width={460}
    >
      {blocked ? (
        <>
          <ul className="list-disc space-y-2 pl-4 text-sm text-mute">
            {!health.kalshi_keys && <li>Add your Kalshi API keys to the server.</li>}
            {settings.data_source === 'sim' && <li>Choose “Real games” for NBA data.</li>}
          </ul>
          <Button variant="primary" className="mt-5 w-full" onClick={onClose}>
            Stay on paper
          </Button>
        </>
      ) : (
        <form
          onSubmit={(event) => {
            event.preventDefault()
            if (confirmed && !busy) onConfirm()
          }}
        >
          <div className="space-y-3 text-sm leading-relaxed">
            <p>
              Orders will go to your{' '}
              <strong className="text-coral">{demo ? 'Kalshi demo account' : 'real Kalshi account'}</strong>. The NBA agent
              will pause until you restart it.
            </p>
            {board?.settings.enabled ? (
              <p className="rounded-xl bg-coral/10 p-3 text-coral">
                The player props bot is on. It can immediately place live orders with its own daily limit of{' '}
                {formatLimit(board.settings.max_per_slate_usd)}.
              </p>
            ) : (
              !board && (
                <p className="text-gold">
                  If the player props bot is enabled, it can immediately place live orders using its separate limits.
                </p>
              )
            )}
            <div className="rounded-xl border border-hair p-4">
              <h3 className="mb-3 font-semibold text-white">NBA agent limits</h3>
              <Limits settings={settings} />
            </div>
          </div>
          <label className="mt-4 block text-[13px] text-mute" htmlFor="live-confirm">
            Type <strong className="text-coral">LIVE</strong> to confirm
          </label>
          <input
            id="live-confirm"
            autoComplete="off"
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            disabled={busy}
            className="field mt-1.5"
          />
          {error && (
            <p role="alert" className="mt-3 text-sm text-coral">
              {error}
            </p>
          )}
          <div className="mt-5 flex flex-wrap justify-end gap-2">
            <Button variant="ghost" disabled={busy} onClick={onClose}>
              Stay on paper
            </Button>
            <Button type="submit" variant="coral" disabled={!confirmed} loading={busy}>
              Turn on live trading
            </Button>
          </div>
        </form>
      )}
    </Dialog>
  )
}

function ConfigPage({ title, link, to, children }: { title: string; link: string; to: string; children: ReactNode }) {
  return (
    <>
      <Link to="/settings" className="text-link mb-4">
        <ArrowLeft size={15} /> Settings
      </Link>
      <div className="page-head">
        <h1 className="h-page">{title}</h1>
        <Link to={to} className="text-link">
          {link} <ArrowRight size={15} />
        </Link>
      </div>
      {children}
    </>
  )
}

function Trading({ app }: { app: AppState }) {
  const { settings, health } = app
  const { board, error: propsError, reload } = usePropsBoard()
  const setApp = useStore((s) => s.setApp)
  const toast = useStore((s) => s.toast)
  const hydrate = useStore((s) => s.hydrate)
  const [dialog, setDialog] = useState<'live' | 'limits' | 'speed' | 'reset' | 'real' | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sim = settings.data_source === 'sim'
  const live = settings.trading_mode === 'live'
  const close = () => {
    setDialog(null)
    setError('')
  }
  const save = async (patch: Partial<Config>) => setApp(await api.updateSettings(patch))

  const change = async (patch: Partial<Config> | 'reset') => {
    setBusy(true)
    setError('')
    try {
      if (patch === 'reset') {
        setApp(await api.resetSim())
        toast({ level: 'success', title: 'New practice games started', body: '' })
      } else {
        await save(patch)
      }
      close()
      // Positions, history and games belong to the selected account and data source.
      void hydrate()
      if (patch !== 'reset' && patch.trading_mode) void reload()
    } catch (e) {
      const message = e instanceof Error ? e.message : 'Try again.'
      if (dialog) setError(message)
      else toast({ level: 'error', title: 'Setting not saved', body: message })
    } finally {
      setBusy(false)
    }
  }

  return (
    <>
      <h1 className="h-page mb-6">Settings</h1>
      <div className="space-y-5">
        <Card className="inset">
          <SettingRow
            title="Trading mode"
            help={
              live
                ? `Orders go to your ${health.kalshi_env === 'demo' ? 'demo' : 'real'} Kalshi account.`
                : 'Paper trading uses simulated money.'
            }
          >
            <Select
              className="w-[146px] shrink-0 sm:w-[166px]"
              aria-label="Trading mode"
              value={settings.trading_mode}
              disabled={busy}
              onChange={(e) => {
                if (e.target.value === 'live') {
                  void reload()
                  setDialog('live')
                } else void change({ trading_mode: 'paper' })
              }}
            >
              <option value="paper">Paper trading</option>
              <option value="live">Live trading</option>
            </Select>
          </SettingRow>
          <SettingRow
            title="NBA data"
            help={
              live
                ? 'Live trading requires real games.'
                : sim
                  ? 'Scores and prices are simulated.'
                  : 'Actual scores and market prices.'
            }
          >
            <Select
              className="w-[146px] shrink-0 sm:w-[166px]"
              aria-label="NBA data"
              value={settings.data_source}
              disabled={busy || live}
              onChange={(e) =>
                e.target.value === 'live' && app.account.open_positions
                  ? setDialog('real')
                  : void change({ data_source: e.target.value as Config['data_source'] })
              }
            >
              <option value="sim">Practice games</option>
              <option value="live">Real games</option>
            </Select>
          </SettingRow>
          {sim && (
            <Disclosure
              title={
                <>
                  Practice controls <span className="num text-xs font-normal text-mute">{settings.sim_speed}× speed</span>
                </>
              }
            >
              <div className="flex flex-wrap items-center gap-2 pb-4">
                <Button disabled={busy} onClick={() => setDialog('speed')}>
                  Change speed
                </Button>
                <Button disabled={busy} onClick={() => setDialog('reset')}>
                  <RefreshCw size={14} /> New games
                </Button>
              </div>
            </Disclosure>
          )}
        </Card>
        <Card className="panel !pt-4">
          <Limits settings={settings} onEdit={() => setDialog('limits')} />
        </Card>
        <Card className="inset">
          <h2 className="h-section pt-5">Automation</h2>
          <SettingsLink
            to="/settings?section=agent"
            icon={Bot}
            title="NBA agent"
            help="AI decisions and trading rules"
            status={<span className="text-xs text-mute">{settings.agent_enabled ? 'On' : 'Paused'}</span>}
          />
          <SettingsLink
            to="/settings?section=props"
            icon={Users}
            title="Player props"
            help="Separate spending limits and order type"
            status={
              board && (
                <span className={board.armed ? 'text-xs text-coral' : 'text-xs text-mute'}>
                  {board.armed ? 'Live' : board.settings.enabled ? 'Enabled' : 'Paused'}
                </span>
              )
            }
          />
        </Card>
        <Connections health={health} />
      </div>

      {dialog === 'limits' && (
        <NumberEditor
          title="NBA agent limits"
          fields={limits.map((field) => ({ ...field, value: settings[field.key] }))}
          onSave={save}
          onClose={close}
        />
      )}
      {dialog === 'speed' && (
        <NumberEditor
          title="Practice speed"
          fields={[
            {
              key: 'sim_speed',
              min: 1,
              max: 60,
              unit: '×',
              label: 'Clock speed',
              value: settings.sim_speed,
              help: 'Choose 1× for real time or up to 60× to speed up games.',
            },
          ]}
          onSave={save}
          onClose={close}
        />
      )}
      {dialog === 'live' && !live && (
        <LiveConfirmation
          app={app}
          board={propsError ? null : board}
          error={error}
          busy={busy}
          onConfirm={() => void change({ trading_mode: 'live' })}
          onClose={close}
        />
      )}
      {(dialog === 'reset' || dialog === 'real') && (
        <Dialog
          open
          onClose={() => !busy && close()}
          title={dialog === 'reset' ? 'Start new practice games?' : 'Switch to real games?'}
        >
          <p className="hint">
            This ends the current practice games and closes any open practice positions at their entry price. Fees still
            apply.
          </p>
          {error && (
            <p role="alert" className="mt-2 text-sm text-coral">
              {error}
            </p>
          )}
          <div className="mt-5 flex flex-wrap justify-end gap-2">
            <Button variant="ghost" disabled={busy} onClick={close}>
              Cancel
            </Button>
            <Button
              variant="primary"
              loading={busy}
              onClick={() => void change(dialog === 'reset' ? 'reset' : { data_source: 'live' })}
            >
              {dialog === 'reset' ? 'Start new games' : 'Switch games'}
            </Button>
          </div>
        </Dialog>
      )}
    </>
  )
}

function AgentConfig({ settings }: { settings: Config }) {
  const setApp = useStore((s) => s.setApp)
  const toast = useStore((s) => s.toast)
  const [busy, setBusy] = useState(false)
  const save = async (enabled: boolean) => {
    setBusy(true)
    try {
      setApp(await api.updateSettings({ claude_review: enabled }))
    } catch (e) {
      toast({ level: 'error', title: 'Setting not saved', body: e instanceof Error ? e.message : '' })
    } finally {
      setBusy(false)
    }
  }
  return (
    <ConfigPage title="NBA agent" link="View agent" to="/agent">
      <Card className="inset mb-5">
        <SettingRow
          title="AI trade decisions"
          help="On real games, let the AI choose entries and size orders within your limits when available. Otherwise the agent uses its model rules."
        >
          <Toggle label="AI trade decisions" checked={settings.claude_review} onChange={save} disabled={busy} />
        </SettingRow>
      </Card>
      <Rules />
    </ConfigPage>
  )
}

export default function Settings() {
  const app = useStore((s) => s.app)
  const [params] = useSearchParams()
  const section = params.get('section')
  useEffect(() => {
    window.scrollTo({ top: 0 })
  }, [section])
  if (!app) return null
  return (
    <div className="page !max-w-[856px]">
      {section === 'agent' ? (
        <AgentConfig settings={app.settings} />
      ) : section === 'props' ? (
        <ConfigPage title="Player props" link="View props" to="/props">
          <PropsConfig />
        </ConfigPage>
      ) : (
        <Trading app={app} />
      )}
    </div>
  )
}
