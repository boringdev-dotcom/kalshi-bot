import { ChevronRight, type LucideIcon } from 'lucide-react'
import { useState, type FormEvent, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button, Dialog } from '../../components/ui'
import { useStore } from '../../store'

export function SettingRow({ title, help, children }: { title: string; help?: ReactNode; children: ReactNode }) {
  return (
    <div className="setting-row">
      <div className="min-w-0">
        <div className="font-medium text-white">{title}</div>
        {help && <div className="hint mt-0.5">{help}</div>}
      </div>
      {children}
    </div>
  )
}

export function SettingsLink({
  title,
  help,
  to,
  icon: Icon,
  status,
}: {
  title: string
  help: string
  to: string
  icon: LucideIcon
  status?: ReactNode
}) {
  return (
    <Link to={to} className="group flex items-center gap-3 border-b border-hair py-4 last:border-0">
      <Icon size={19} className="shrink-0 text-mute group-hover:text-accent" />
      <div className="min-w-0 flex-1">
        <div className="font-medium text-white">{title}</div>
        <p className="hint mt-0.5">{help}</p>
      </div>
      {status}
      <ChevronRight size={16} className="shrink-0 text-dim group-hover:text-white" />
    </Link>
  )
}

export type NumberSpec = {
  key: string
  label: string
  help?: string
  min: number
  max: number
  step?: number
  unit: string
  value: number
}

export interface NumberPair {
  title: string
  detail?: string
  keys: [string, string]
  labels: [string, string]
}

type Patch = Record<string, number>

function NumberInput({ field }: { field: NumberSpec }) {
  return (
    <span className="flex min-w-0 items-center gap-1 rounded-lg border border-hair2 bg-ink-950 px-2.5 text-[13px] text-mute focus-within:border-accent focus-within:ring-2 focus-within:ring-accent/20">
      {field.unit === '$' && '$'}
      <input
        className="num h-11 min-w-0 flex-1 bg-transparent text-right text-sm font-medium text-white outline-none"
        type="number"
        required
        name={field.key}
        aria-label={field.label}
        min={field.min}
        max={field.max}
        step={field.step ?? (field.unit === '$' ? 0.01 : 1)}
        defaultValue={field.value}
      />
      {field.unit !== '$' && field.unit}
    </span>
  )
}

/** A form is created only while editing. Background updates never overwrite partially typed numbers. */
export function NumberEditor({
  title,
  fields,
  pairs = [],
  onSave,
  onClose,
  validate,
}: {
  title: string
  fields: NumberSpec[]
  pairs?: NumberPair[]
  onSave: (changes: Patch) => Promise<void>
  onClose: () => void
  validate?: (values: Patch) => string | undefined
}) {
  const toast = useStore((s) => s.toast)
  const [initial] = useState(fields)
  const ranges = pairs.filter((pair) => pair.keys.every((key) => initial.some((field) => field.key === key)))
  const paired = new Set(ranges.flatMap((pair) => pair.keys))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (busy) return
    const form = new FormData(event.currentTarget)
    const changes: Patch = {}
    const values: Patch = {}
    for (const { key, value } of initial) {
      const n = Number(form.get(key))
      values[key] = n
      if (value !== n) changes[key] = n
    }
    const warning = validate?.(values)
    if (warning) return setError(warning)
    if (!Object.keys(changes).length) return onClose()
    setBusy(true)
    setError('')
    try {
      await onSave(changes)
      toast({ level: 'success', title: 'Changes saved', body: '' })
      onClose()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not save changes. Try again.')
      setBusy(false)
    }
  }
  return (
    <Dialog open title={title} onClose={() => !busy && onClose()} width={520}>
      <form onSubmit={submit} onChange={() => setError('')}>
        <fieldset disabled={busy} className="min-w-0">
          {ranges.map((pair) => (
            <div
              role="group"
              aria-label={pair.title}
              key={pair.title}
              className="border-b border-hair py-3 last:border-b-0"
            >
              <h3 className="font-medium text-white">{pair.title}</h3>
              {pair.detail && <p className="hint mt-0.5">{pair.detail}</p>}
              <div className="mt-2 grid grid-cols-2 gap-3">
                {pair.keys.map((key, index) => (
                  <label key={key}>
                    <span className="mb-1 block text-xs text-mute">{pair.labels[index]}</span>
                    <NumberInput field={initial.find((field) => field.key === key)!} />
                  </label>
                ))}
              </div>
            </div>
          ))}
          {initial
            .filter((field) => !paired.has(field.key))
            .map((field) => (
              <label className="setting-row" key={field.key}>
                <span className="min-w-0">
                  <span className="block font-medium text-white">{field.label}</span>
                  {field.help && <span className="hint mt-0.5 block">{field.help}</span>}
                </span>
                <span className="w-[110px] shrink-0 sm:w-[126px]">
                  <NumberInput field={field} />
                </span>
              </label>
            ))}
        </fieldset>
        <div className="sticky bottom-0 flex flex-col gap-3 border-t border-hair bg-ink-900 pb-1 pt-4">
          {error && (
            <p role="alert" className="text-[13px] text-coral">
              {error}
            </p>
          )}
          <div className="flex justify-end gap-2">
            <Button variant="ghost" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" loading={busy}>
              Save changes
            </Button>
          </div>
        </div>
      </form>
    </Dialog>
  )
}

export function formatLimit(value: number) {
  return value.toLocaleString('en-US', {
    style: 'currency',
    currency: 'USD',
    minimumFractionDigits: Number.isInteger(value) ? 0 : 2,
  })
}
