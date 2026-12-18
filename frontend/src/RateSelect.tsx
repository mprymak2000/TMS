import { useEffect, useState } from 'react'
import { Button, NumberInput, Select, TextInput } from '@mantine/core'
import AppModal, { ModalFooter } from './AppModal'
import type { Rate, RateUnit } from './types'
import { extractError } from './utils'

const API = import.meta.env.VITE_API_URL

const UNIT_SUFFIX: Record<RateUnit, string> = { per_session: '/session', per_hour: '/hr', per_month: '/mo' }

export const UNIT_OPTIONS = [
    { value: 'per_session', label: 'Per session' },
    { value: 'per_hour', label: 'Per hour' },
    { value: 'per_month', label: 'Monthly (subscription)' },
]

// "$70/hr", or "$400/mo · 4 hr included, $60/hr over"
export const ratePrice = (r: Pick<Rate, 'amount' | 'unit' | 'included_minutes' | 'overage_amount'>) => {
    const base = `$${r.amount.toFixed(2)}${UNIT_SUFFIX[r.unit]}`
    if (r.unit !== 'per_month' || r.included_minutes === null || r.overage_amount === null) return base
    return `${base} · ${r.included_minutes / 60} hr included, $${r.overage_amount.toFixed(2)}/hr over`
}

export const rateLabel = (r: Rate) => `${r.name} · ${ratePrice(r)}`

// A new rate's fields; a custom one-off uses the same shape
export interface RateDraft {
    name: string
    amount: number | string
    unit: RateUnit
    includedHours: number | string
    overage: number | string
}

export const emptyRateDraft = (unit: RateUnit = 'per_hour'): RateDraft =>
    ({ name: '', amount: '', unit, includedHours: '', overage: '' })

// The request body for a rate (RateCreate / CustomRateCreate), or an error to show
export const rateBody = (d: RateDraft, needsName: boolean): { body?: object; error?: string } => {
    if (needsName && !d.name.trim()) return { error: 'Give the rate a name' }
    if (d.amount === '') return { error: 'Enter an amount' }
    const monthly = d.unit === 'per_month'
    if (monthly && (d.includedHours === '' || d.overage === '')) return { error: 'A monthly rate needs included hours and an overage rate' }
    return {
        body: {
            ...(d.name.trim() ? { name: d.name.trim() } : {}),
            amount: Number(d.amount),
            unit: d.unit,
            included_minutes: monthly ? Math.round(Number(d.includedHours) * 60) : null,
            overage_amount: monthly ? Number(d.overage) : null,
        },
    }
}

export const RateFields = ({ draft, onChange, units, withName }: {
    draft: RateDraft
    onChange: (d: RateDraft) => void
    units: RateUnit[]
    withName: boolean
}) => (
    <div className="space-y-3">
        {withName && (
            <TextInput label="Name" placeholder="e.g. Standard hourly" value={draft.name}
                onChange={e => onChange({ ...draft, name: e.target.value })} />
        )}
        <div className="grid grid-cols-2 gap-3">
            <NumberInput label="Amount ($)" min={0} decimalScale={2} value={draft.amount}
                onChange={v => onChange({ ...draft, amount: v })} />
            <Select label="Unit" allowDeselect={false} value={draft.unit}
                data={UNIT_OPTIONS.filter(o => units.includes(o.value as RateUnit))}
                onChange={v => v && onChange({ ...draft, unit: v as RateUnit })} />
        </div>
        {draft.unit === 'per_month' && (
            <div className="grid grid-cols-2 gap-3">
                <NumberInput label="Hours included" min={0} decimalScale={2} value={draft.includedHours}
                    onChange={v => onChange({ ...draft, includedHours: v })} />
                <NumberInput label="Overage ($/hr)" min={0} decimalScale={2} value={draft.overage}
                    onChange={v => onChange({ ...draft, overage: v })} />
            </div>
        )}
    </div>
)

// Create a rate; the new one comes back to the caller
export const NewRateModal = ({ units, onClose, onCreated }: {
    units: RateUnit[]
    onClose: () => void
    onCreated: (rate: Rate) => void
}) => {
    const [draft, setDraft] = useState<RateDraft>(emptyRateDraft(units[0]))
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        const { body, error: invalid } = rateBody(draft, true)
        if (!body) { setError(invalid ?? null); return }
        setSaving(true)
        setError(null)
        try {
            const res = await fetch(`${API}/rates/`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            })
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to create rate'))
            onCreated(await res.json())
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to create rate')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="New rate"
            caption="A rate's amounts never change; a new price is a new rate.">
            <RateFields draft={draft} onChange={setDraft} units={units} withName />
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving}>Create</Button>
            </ModalFooter>
        </AppModal>
    )
}

const NEW = '__new__'
export const CUSTOM = '__custom__'

// Live rates of the given units, plus the selected one even if it's archived. "+ New rate" opens
// the create modal and selects what it makes; `allowCustom` adds a one-off "Custom" choice.
export const RateSelect = ({ value, onChange, units, label = 'Rate', allowCustom = false, custom = false, onCustom, error }: {
    value: number | null
    onChange: (id: number | null) => void
    units: RateUnit[]
    label?: string
    allowCustom?: boolean
    custom?: boolean
    onCustom?: () => void
    error?: string
}) => {
    const [rates, setRates] = useState<Rate[]>([])
    const [creating, setCreating] = useState(false)

    useEffect(() => {
        fetch(`${API}/rates/?include_archived=true`)
            .then(res => (res.ok ? res.json() : []))
            .then(setRates)
            .catch(() => setRates([]))
    }, [])

    const options = rates
        .filter(r => units.includes(r.unit) && (r.archived_at === null || r.id === value))
        .map(r => ({ value: String(r.id), label: rateLabel(r) + (r.archived_at ? ' (archived)' : '') }))

    return (
        <>
            <Select
                label={label}
                placeholder="Pick a rate"
                searchable
                value={custom ? CUSTOM : value === null ? null : String(value)}
                error={error}
                data={[
                    ...options,
                    ...(allowCustom ? [{ value: CUSTOM, label: 'Custom (just for this client)' }] : []),
                    { value: NEW, label: '+ New rate' },
                ]}
                onChange={v => {
                    if (v === NEW) setCreating(true)
                    else if (v === CUSTOM) onCustom?.()
                    else onChange(v === null ? null : Number(v))
                }}
            />
            {creating && (
                <NewRateModal
                    units={units}
                    onClose={() => setCreating(false)}
                    onCreated={rate => { setRates(prev => [...prev, rate]); setCreating(false); onChange(rate.id) }}
                />
            )}
        </>
    )
}
