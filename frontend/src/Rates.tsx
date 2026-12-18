import { useEffect, useState } from 'react'
import { Button, Checkbox, Loader, Menu, NumberInput, TextInput } from '@mantine/core'
import { IconDotsVertical, IconPlus } from '@tabler/icons-react'
import AppModal, { ModalFooter } from './AppModal'
import { NewRateModal, ratePrice } from './RateSelect'
import type { BookingLink, ContactPagedResponse, Enrollment, Rate } from './types'
import { extractError } from './utils'
import { dateIn, startOfDayIn, useBusinessTimezone } from './useBusinessTimezone'
import Toast from './Toast'
import { useToast } from './useToast'

const API = import.meta.env.VITE_API_URL

const send = async (url: string, method: string, body?: unknown) => {
    const res = await fetch(`${API}${url}`, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
    })
    if (!res.ok) throw new Error(extractError(await res.json(), 'Request failed'))
    return res.json()
}

// The rate catalog. Amounts never change: a price hike is archive the old rate, create the new one
// with the same name, then move clients onto it from a date. Archived = not offered for new
// sign-ups or links; anyone already on it keeps it.
const Rates = () => {
    const [rates, setRates] = useState<Rate[]>([])
    const [loading, setLoading] = useState(true)
    const [loadError, setLoadError] = useState<string | null>(null)
    const [showArchived, setShowArchived] = useState(false)
    const [creating, setCreating] = useState(false)
    const [renaming, setRenaming] = useState<Rate | null>(null)
    const [hiking, setHiking] = useState<Rate | null>(null)
    const [actionError, setActionError] = useState<string | null>(null)
    const { toast, showToast } = useToast()

    const load = async () => {
        try {
            setRates(await send('/rates/?include_archived=true', 'GET'))
            setLoadError(null)
        } catch (e) {
            setLoadError(e instanceof Error ? e.message : 'Failed to load rates')
        } finally {
            setLoading(false)
        }
    }

    useEffect(() => { load() }, [])

    const setArchived = async (rate: Rate, archived: boolean) => {
        setActionError(null)
        try {
            await send(`/rates/${rate.id}/${archived ? 'archive' : 'unarchive'}`, 'POST')
            await load()
            showToast(archived ? 'Archived.' : 'Unarchived.')
        } catch (e) {
            setActionError(e instanceof Error ? e.message : 'Failed')
        }
    }

    const shown = rates.filter(r => showArchived || r.archived_at === null)

    return (
        <div className="p-6 max-w-3xl">
            <div className="flex items-start justify-between mb-5">
                <div>
                    <h1 className="text-xl font-semibold text-gray-800">Rates</h1>
                    <p className="text-sm text-gray-400 mt-0.5">
                        What clients and links are charged. A rate's amounts never change; a new price is a new rate.
                    </p>
                </div>
                <Button size="sm" leftSection={<IconPlus size={16} />} onClick={() => setCreating(true)}>New rate</Button>
            </div>

            <Checkbox label="Show archived" size="xs" mb="md" checked={showArchived}
                onChange={e => setShowArchived(e.currentTarget.checked)} />

            {loadError && <p className="text-sm text-red-500 mb-3">{loadError}</p>}
            {actionError && <p className="text-sm text-red-500 mb-3">{actionError}</p>}

            <div className="bg-white rounded-lg border border-gray-100 overflow-hidden">
                <table className="w-full text-sm">
                    <thead className="text-left text-xs text-gray-400 border-b border-gray-100">
                        <tr>
                            <th className="px-5 py-3 font-medium">Name</th>
                            <th className="px-5 py-3 font-medium">Price</th>
                            <th className="w-10" />
                        </tr>
                    </thead>
                    <tbody>
                        {loading ? (
                            <tr><td colSpan={3} className="px-5 py-8 text-center"><Loader size="sm" /></td></tr>
                        ) : shown.length === 0 ? (
                            <tr><td colSpan={3} className="px-5 py-8 text-center text-gray-400">No rates yet.</td></tr>
                        ) : shown.map(rate => (
                            <tr key={rate.id} className="border-b border-gray-50 last:border-0 group">
                                <td className={`px-5 py-3 ${rate.archived_at ? 'text-gray-400' : 'text-gray-800'}`}>
                                    {rate.name}
                                    {rate.archived_at && <span className="ml-2 text-xs">archived</span>}
                                </td>
                                <td className="px-5 py-3 text-gray-600">{ratePrice(rate)}</td>
                                <td className="px-2 py-3">
                                    <Menu position="bottom-end" withinPortal>
                                        <Menu.Target>
                                            <button className="p-1 rounded text-gray-300 hover:text-gray-600 hover:bg-gray-100 opacity-0 group-hover:opacity-100">
                                                <IconDotsVertical size={15} />
                                            </button>
                                        </Menu.Target>
                                        <Menu.Dropdown>
                                            <Menu.Item onClick={() => setRenaming(rate)}>Rename</Menu.Item>
                                            {rate.archived_at === null && (
                                                <Menu.Item onClick={() => setHiking(rate)}>Change price…</Menu.Item>
                                            )}
                                            {rate.archived_at === null
                                                ? <Menu.Item onClick={() => setArchived(rate, true)}>Archive</Menu.Item>
                                                : <Menu.Item onClick={() => setArchived(rate, false)}>Unarchive</Menu.Item>}
                                        </Menu.Dropdown>
                                    </Menu>
                                </td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </div>

            {creating && (
                <NewRateModal
                    units={['per_session', 'per_hour', 'per_month']}
                    onClose={() => setCreating(false)}
                    onCreated={() => { setCreating(false); load(); showToast('Rate created.') }}
                />
            )}
            {renaming && (
                <RenameModal rate={renaming} onClose={() => setRenaming(null)}
                    onDone={() => { setRenaming(null); load(); showToast('Renamed.') }} />
            )}
            {hiking && (
                <HikeModal rate={hiking} onClose={() => setHiking(null)}
                    onDone={msg => { setHiking(null); load(); showToast(msg) }} />
            )}
            <Toast toast={toast} />
        </div>
    )
}

const RenameModal = ({ rate, onClose, onDone }: { rate: Rate; onClose: () => void; onDone: () => void }) => {
    const [name, setName] = useState(rate.name)
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        setSaving(true)
        setError(null)
        try {
            await send(`/rates/${rate.id}`, 'PUT', { name: name.trim() })
            onDone()
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to rename')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="Rename rate" caption="A correction: everyone on it sees the new name.">
            <TextInput label="Name" value={name} onChange={e => setName(e.target.value)} />
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving} disabled={!name.trim()}>Save</Button>
            </ModalFooter>
        </AppModal>
    )
}

// A price hike: archive the old rate, create the new one under the same name, move the ticked
// clients onto it from a date (subscriptions switch at their next renewal on or after it).
// Links on the old rate are listed: they're changed on the link itself.
const HikeModal = ({ rate, onClose, onDone }: { rate: Rate; onClose: () => void; onDone: (msg: string) => void }) => {
    const tz = useBusinessTimezone()
    const monthly = rate.unit === 'per_month'
    const [amount, setAmount] = useState<number | string>(rate.amount)
    const [includedHours, setIncludedHours] = useState<number | string>((rate.included_minutes ?? 0) / 60)
    const [overage, setOverage] = useState<number | string>(rate.overage_amount ?? '')
    const [effective, setEffective] = useState(dateIn(new Date().toISOString(), tz))
    const [clients, setClients] = useState<{ enrollmentId: number; name: string }[] | null>(null)
    const [ticked, setTicked] = useState<number[]>([])
    const [links, setLinks] = useState<BookingLink[]>([])
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    useEffect(() => {
        (async () => {
            try {
                const [enrollments, contacts, allLinks]: [Enrollment[], ContactPagedResponse, BookingLink[]] = await Promise.all([
                    send('/enrollments/', 'GET'),
                    send('/contacts/?enrolled=true&page_size=200', 'GET'),
                    send('/booking_links/', 'GET'),
                ])
                const names = new Map(contacts.items.map(c => [c.id, `${c.first_name} ${c.last_name}`]))
                const onRate = enrollments
                    .filter(e => e.current_rate.id === rate.id && (e.ended_at === null || new Date(e.ended_at) > new Date()))
                    .map(e => ({ enrollmentId: e.id, name: names.get(e.contact_id) ?? `Client #${e.contact_id}` }))
                setClients(onRate)
                setTicked(onRate.map(c => c.enrollmentId))
                setLinks(allLinks.filter(l => l.rate_id === rate.id && l.status !== 'archived'))
            } catch (e) {
                setError(e instanceof Error ? e.message : 'Failed to load who is on this rate')
            }
        })()
    }, [rate.id])

    const submit = async () => {
        if (amount === '' || (monthly && (includedHours === '' || overage === ''))) { setError('Fill in the new amounts'); return }
        setSaving(true)
        setError(null)
        try {
            // Archive first: a live rate's name must be unique, and the new one takes it
            await send(`/rates/${rate.id}/archive`, 'POST')
            let created: Rate
            try {
                created = await send('/rates/', 'POST', {
                    name: rate.name,
                    amount: Number(amount),
                    unit: rate.unit,
                    included_minutes: monthly ? Math.round(Number(includedHours) * 60) : null,
                    overage_amount: monthly ? Number(overage) : null,
                })
            } catch (e) {
                await send(`/rates/${rate.id}/unarchive`, 'POST')  // put the old one back
                throw e
            }
            if (ticked.length > 0) {
                await send('/enrollments/rates', 'POST', {
                    enrollment_ids: ticked, rate_id: created.id, effective_at: startOfDayIn(effective, tz),
                })
            }
            onDone(`New price created${ticked.length ? `; ${ticked.length} client${ticked.length === 1 ? '' : 's'} move to it` : ''}.`)
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title={`Change the price of ${rate.name}`} size="lg"
            caption="The old rate is archived and a new one takes its name. Ticked clients move to it from the date; anyone unticked stays on the old price.">
            <div className="grid grid-cols-3 gap-3">
                <NumberInput label={`New amount (was $${rate.amount.toFixed(2)})`} min={0} decimalScale={2} value={amount} onChange={setAmount} />
                {monthly && <NumberInput label="Hours included" min={0} decimalScale={2} value={includedHours} onChange={setIncludedHours} />}
                {monthly && <NumberInput label="Overage ($/hr)" min={0} decimalScale={2} value={overage} onChange={setOverage} />}
            </div>
            <TextInput type="date" label="From" mt="md" value={effective} onChange={e => setEffective(e.target.value)}
                description={monthly ? 'Subscriptions switch at their first renewal on or after this date' : undefined} />

            <p className="text-xs font-medium text-gray-400 uppercase tracking-wide mt-5 mb-2">Clients on it</p>
            {clients === null ? <Loader size="sm" /> : clients.length === 0 ? (
                <p className="text-sm text-gray-400">Nobody is on this rate.</p>
            ) : (
                <div className="space-y-1.5 max-h-48 overflow-y-auto">
                    {clients.map(c => (
                        <Checkbox key={c.enrollmentId} size="xs" label={c.name} checked={ticked.includes(c.enrollmentId)}
                            onChange={() => setTicked(t => t.includes(c.enrollmentId) ? t.filter(x => x !== c.enrollmentId) : [...t, c.enrollmentId])} />
                    ))}
                </div>
            )}

            {links.length > 0 && (
                <p className="text-xs text-gray-500 mt-4">
                    Links still on the old rate (change them on the link): {links.map(l => l.slug).join(', ')}
                </p>
            )}

            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving}>Change price</Button>
            </ModalFooter>
        </AppModal>
    )
}

export default Rates
