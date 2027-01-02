import { ChevronRight } from 'lucide-react'
import { useState } from 'react'
import { Button, Card, Empty, Select, Skeleton, Toggle } from '../../components/ui'
import { propsApi, usePropsBoard, type PropsExecMode, type PropsSettings } from '../../props'
import { useStore } from '../../store'
import { formatLimit, NumberEditor, SettingRow } from './controls'

const execution = {
  hybrid: 'Post a bid when there’s time. Near tip-off, buy at the asking price if it still fits your limits.',
  maker: 'Post a bid and wait for someone to accept it.',
  taker: 'Buy immediately at an available price within your limits. Cancel any unfilled amount.',
}

const limits = [
  { key: 'stake_usd', label: 'Amount per order', unit: '$', min: 1, max: 500 },
  { key: 'max_per_player_usd', label: 'Maximum per player', unit: '$', min: 1, max: 1000 },
  { key: 'max_per_slate_usd', label: 'Daily spending limit', unit: '$', min: 1, max: 5000 },
  { key: 'max_orders_per_slate', label: 'Orders per day', unit: '', min: 1, max: 50 },
  { key: 'min_cash_buffer_usd', label: 'Cash to keep available', unit: '$', min: 0, max: 100000 },
] as const
const prices = [
  { key: 'min_ask', label: 'Lowest price', unit: '¢', min: 10, max: 90 },
  { key: 'max_ask', label: 'Highest price', unit: '¢', min: 10, max: 95 },
  {
    key: 'max_spread',
    label: 'Maximum spread',
    help: 'Largest gap between the bid and asking price.',
    unit: '¢',
    min: 1,
    max: 15,
  },
] as const

export default function PropsConfig() {
  const { board, error, update, reload } = usePropsBoard()
  const toast = useStore((s) => s.toast)
  const [editing, setEditing] = useState<'limits' | 'prices' | null>(null)
  const [busy, setBusy] = useState(false)

  if (!board)
    return error ? (
      <Empty
        className="surface"
        title="Could not load player props"
        body={error}
        action={<Button onClick={reload}>Retry</Button>}
      />
    ) : (
      <Skeleton className="h-56 w-full" />
    )
  const settings = board.settings
  const save = async (patch: Partial<PropsSettings>) => {
    setBusy(true)
    try {
      update(await propsApi.updateSettings(patch))
    } catch (e) {
      toast({ level: 'error', title: 'Setting not saved', body: e instanceof Error ? e.message : '' })
    } finally {
      setBusy(false)
    }
  }
  return (
    <div className="space-y-5">
      <Card className="inset">
        <div className="border-b border-hair py-5">
          <h2 className="h-section">Order limits</h2>
          <p className="hint mt-1">The props bot has its own budget, separate from the NBA agent.</p>
        </div>
        <button type="button" onClick={() => setEditing('limits')} className="setting-row w-full text-left" disabled={busy}>
          <span>
            <span className="block font-medium text-white">Spending</span>
            <span className="hint mt-0.5 block">
              {formatLimit(settings.stake_usd)} per order · {formatLimit(settings.max_per_player_usd)} per player ·{' '}
              {formatLimit(settings.max_per_slate_usd)} per day
            </span>
          </span>
          <ChevronRight size={16} className="shrink-0 text-mute" />
        </button>
        <button type="button" onClick={() => setEditing('prices')} className="setting-row w-full text-left" disabled={busy}>
          <span>
            <span className="block font-medium text-white">Contract prices</span>
            <span className="hint mt-0.5 block">
              {settings.min_ask}–{settings.max_ask}¢ · Up to {settings.max_spread}¢ spread
            </span>
          </span>
          <ChevronRight size={16} className="shrink-0 text-mute" />
        </button>
      </Card>
      <Card className="inset">
        <SettingRow title="Order type" help={execution[settings.exec_mode]}>
          <Select
            className="w-[134px] shrink-0"
            aria-label="Order type"
            value={settings.exec_mode}
            disabled={busy}
            onChange={(e) => void save({ exec_mode: e.target.value as PropsExecMode })}
          >
            <option value="hybrid">Hybrid</option>
            <option value="maker">Maker only</option>
            <option value="taker">Taker only</option>
          </Select>
        </SettingRow>
        <SettingRow title="Include rebounds" help="The bot already checks points and three-pointers.">
          <Toggle
            checked={settings.include_reb}
            label="Include rebounds"
            disabled={busy}
            onChange={(v) => void save({ include_reb: v })}
          />
        </SettingRow>
      </Card>
      {error && (
        <p role="alert" className="text-sm text-gold">
          Could not refresh settings. {error}
        </p>
      )}
      {editing && (
        <NumberEditor
          title={editing === 'limits' ? 'Spending limits' : 'Contract prices'}
          fields={(editing === 'limits' ? limits : prices).map((spec) => ({ ...spec, value: settings[spec.key] }))}
          pairs={[{ title: 'Price per contract', keys: ['min_ask', 'max_ask'], labels: ['Lowest price', 'Highest price'] }]}
          validate={(draft) => (draft.min_ask > draft.max_ask ? 'The lowest price cannot exceed the highest.' : undefined)}
          onClose={() => setEditing(null)}
          onSave={async (changes) => update(await propsApi.updateSettings(changes))}
        />
      )}
    </div>
  )
}
