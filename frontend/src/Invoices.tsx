import { useState, useEffect } from 'react'
import { useSearchParams, useNavigate } from 'react-router-dom'
import { Button, Select, SegmentedControl } from '@mantine/core'
import { IconAlertTriangle, IconChevronLeft, IconChevronRight, IconPlus } from '@tabler/icons-react'
import AppModal, { ModalFooter } from './AppModal'
import ContactPicker from './ContactPicker'
import type { Invoice, InvoicePagedResponse, Missed } from './types'
import { extractError } from './utils'
import { formatBillingDate, formatBillingPeriod, useBusinessTimezone } from './useBusinessTimezone'
import Toast from './Toast'
import { useToast } from './useToast'

const API = import.meta.env.VITE_API_URL
const PAGE_SIZE = 50

const STATUS_STYLE = {
    draft: 'bg-gray-100 text-gray-600',
    finalized: 'bg-indigo-50 text-indigo-700',
    void: 'bg-gray-50 text-gray-400 line-through',
} as const

const PAYMENT_STYLE = {
    unpaid: 'bg-amber-50 text-amber-700',
    paid: 'bg-emerald-50 text-emerald-700',
} as const

const Pill = ({ label, className }: { label: string; className: string }) => (
    <span className={`px-2 py-0.5 rounded text-xs font-medium ${className}`}>{label}</span>
)

export const money = (n: number) => `$${n.toFixed(2)}`

// Ad hoc invoices have no period, so say what they are rather than leave the cell empty
const periodLabel = (inv: Invoice, tz: string) => {
    if (!inv.period_start || !inv.period_end) return 'Ad hoc'
    const kind = inv.subscription_enrollment_id ? 'Subscription' : 'Month'
    return `${kind} · ${formatBillingPeriod(inv.period_start, inv.period_end, tz)}`
}

// Mid-month of each of the last 12 months: the API works the month out in business time, and
// mid-month can't fall into a neighbouring month whatever the zone
const recentMonths = () => {
    const now = new Date()
    return Array.from({ length: 12 }, (_, i) => {
        const mid = new Date(Date.UTC(now.getFullYear(), now.getMonth() - 1 - i, 15, 12))
        return { value: mid.toISOString(), label: mid.toLocaleDateString('en-US', { month: 'long', year: 'numeric', timeZone: 'UTC' }) }
    })
}

const Invoices = () => {
    const navigate = useNavigate()
    const tz = useBusinessTimezone()
    const [invoices, setInvoices] = useState<Invoice[]>([])
    const [total, setTotal] = useState(0)
    const [loading, setLoading] = useState(true)
    const [loadError, setLoadError] = useState<string | null>(null)
    const [missed, setMissed] = useState<Missed | null>(null)
    const { toast, showToast } = useToast()

    // The query string is what's being viewed, so a filtered list can be linked and reached with back
    const [params, setParams] = useSearchParams()
    const status = params.get('status') ?? ''
    const page = Number(params.get('page') ?? 1)

    const updateParams = (changes: Record<string, string | null>) => {
        setParams(prev => {
            const next = new URLSearchParams(prev)
            for (const [key, value] of Object.entries(changes)) {
                if (!value) next.delete(key)
                else next.set(key, value)
            }
            return next
        })
    }

    const [generating, setGenerating] = useState(false)
    const [creating, setCreating] = useState(false)
    const [showingMissed, setShowingMissed] = useState(false)

    const loadInvoices = async () => {
        setLoading(true)
        setLoadError(null)
        try {
            const query = new URLSearchParams({ page: String(page), page_size: String(PAGE_SIZE) })
            if (status) query.set('status', status)
            const res = await fetch(`${API}/invoices/?${query}`)
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to load invoices'))
            const data: InvoicePagedResponse = await res.json()
            setInvoices(data.items)
            setTotal(data.total)
        } catch (e) {
            setLoadError(e instanceof Error ? e.message : 'Failed to load invoices')
        } finally {
            setLoading(false)
        }
    }

    const loadMissed = async () => {
        try {
            const res = await fetch(`${API}/invoices/missed`)
            if (res.ok) setMissed(await res.json())
        } catch {
            // The badge is a hint; the list still works without it
        }
    }

    const reload = () => { loadInvoices(); loadMissed() }

    useEffect(() => {
        loadInvoices()
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [status, page])

    useEffect(() => { loadMissed() }, [])

    const pages = Math.max(1, Math.ceil(total / PAGE_SIZE))

    return (
        <div className="p-6">
            <div className="flex items-center justify-between mb-5">
                <div>
                    <h1 className="text-xl font-semibold text-gray-800">Invoices</h1>
                    <p className="text-sm text-gray-400 mt-0.5">
                        {total} invoice{total === 1 ? '' : 's'}
                    </p>
                </div>
                <div className="flex gap-2">
                    {missed && missed.count > 0 && (
                        <Button variant="light" color="orange" size="sm" leftSection={<IconAlertTriangle size={16} />}
                            onClick={() => setShowingMissed(true)}>
                            {missed.count} missed
                        </Button>
                    )}
                    <Button variant="default" size="sm" onClick={() => setGenerating(true)}>
                        Draft a month
                    </Button>
                    <Button size="sm" leftSection={<IconPlus size={16} />} onClick={() => setCreating(true)}>
                        New invoice
                    </Button>
                </div>
            </div>

            <div className="flex gap-3 mb-4">
                <Select
                    size="sm" placeholder="Any status" clearable className="w-44"
                    data={[
                        { value: 'draft', label: 'Draft' },
                        { value: 'finalized', label: 'Finalized' },
                        { value: 'void', label: 'Void' },
                    ]}
                    value={status || null}
                    onChange={val => updateParams({ status: val, page: null })}
                />
            </div>

            {loadError && <p className="text-sm text-red-500 mb-3">{loadError}</p>}

            <div className="bg-white rounded-lg border border-gray-100 overflow-hidden">
                <table className="w-full text-sm">
                    <thead className="text-left text-xs text-gray-400 border-b border-gray-100">
                        <tr>
                            <th className="px-5 py-3 font-medium">Number</th>
                            <th className="px-5 py-3 font-medium">Payer</th>
                            <th className="px-5 py-3 font-medium">Period</th>
                            <th className="px-5 py-3 font-medium">Status</th>
                            <th className="px-5 py-3 font-medium">Payment</th>
                            <th className="px-5 py-3 font-medium text-right">Total</th>
                        </tr>
                    </thead>
                    <tbody>
                        {loading ? (
                            <tr><td colSpan={6} className="px-5 py-8 text-center text-gray-300">Loading…</td></tr>
                        ) : invoices.length === 0 ? (
                            <tr><td colSpan={6} className="px-5 py-8 text-center text-gray-400">
                                No invoices yet. Draft a month, or bill one client.
                            </td></tr>
                        ) : invoices.map(inv => (
                            <tr
                                key={inv.id}
                                onClick={() => navigate(`/invoices/${inv.id}`)}
                                className="border-b border-gray-50 last:border-0 hover:bg-gray-50 cursor-pointer"
                            >
                                <td className="px-5 py-3 text-gray-500 font-mono text-xs">
                                    {inv.number ?? <span className="text-gray-300">—</span>}
                                </td>
                                <td className="px-5 py-3 text-gray-800">{inv.payer_name}</td>
                                <td className="px-5 py-3 text-gray-500 text-xs">{periodLabel(inv, tz)}</td>
                                <td className="px-5 py-3">
                                    <Pill label={inv.status} className={STATUS_STYLE[inv.status]} />
                                    {inv.unpriced_count > 0 && inv.status === 'draft' && (
                                        <span className="ml-2 text-xs text-amber-600">{inv.unpriced_count} need a price</span>
                                    )}
                                </td>
                                <td className="px-5 py-3">
                                    {/* A draft has nothing to be paid, so don't imply it's owed */}
                                    {inv.status === 'draft'
                                        ? <span className="text-xs text-gray-300">—</span>
                                        : <Pill label={inv.payment_status} className={PAYMENT_STYLE[inv.payment_status]} />}
                                </td>
                                <td className="px-5 py-3 text-right text-gray-800">{money(inv.total)}</td>
                            </tr>
                        ))}
                    </tbody>
                </table>
            </div>

            {pages > 1 && (
                <div className="flex items-center justify-end gap-2 mt-4 text-sm">
                    <button
                        disabled={page <= 1}
                        onClick={() => updateParams({ page: String(page - 1) })}
                        className="p-1.5 rounded hover:bg-gray-100 disabled:opacity-30 disabled:hover:bg-transparent"
                    ><IconChevronLeft size={16} /></button>
                    <span className="text-gray-400 text-xs">Page {page} of {pages}</span>
                    <button
                        disabled={page >= pages}
                        onClick={() => updateParams({ page: String(page + 1) })}
                        className="p-1.5 rounded hover:bg-gray-100 disabled:opacity-30 disabled:hover:bg-transparent"
                    ><IconChevronRight size={16} /></button>
                </div>
            )}

            {generating && (
                <GenerateModal
                    onClose={() => setGenerating(false)}
                    onDone={msg => { setGenerating(false); showToast(msg); reload() }}
                />
            )}
            {creating && (
                <CreateModal
                    onClose={() => setCreating(false)}
                    onCreated={inv => { setCreating(false); navigate(`/invoices/${inv.id}?pick=1`) }}
                />
            )}
            {showingMissed && missed && (
                <MissedModal
                    missed={missed}
                    tz={tz}
                    onClose={() => setShowingMissed(false)}
                    onOpenInvoice={id => navigate(`/invoices/${id}`)}
                    onChanged={msg => { showToast(msg); reload() }}
                />
            )}
            <Toast toast={toast} />
        </div>
    )
}

// Same as the monthly job, by hand. Payers who already have a live invoice that month are skipped;
// a voided month is drafted again. So report how many came back, or a run that skipped everyone
// looks like a failure.
const GenerateModal = ({ onClose, onDone }: { onClose: () => void; onDone: (msg: string) => void }) => {
    const months = recentMonths()
    const [cycle, setCycle] = useState(months[0].value)
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        setSaving(true)
        setError(null)
        try {
            const res = await fetch(`${API}/invoices/calendar`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ cycle }),
            })
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to draft'))
            const made: Invoice[] = await res.json()
            onDone(made.length === 0
                ? 'Nothing to draft: everyone with activity already has an invoice for that month.'
                : `Drafted ${made.length} invoice${made.length === 1 ? '' : 's'}.`)
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to draft')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="Draft a month"
            caption="One draft per payer: their sessions and invoice items from that month. Subscriptions bill on their own. Nothing is sent.">
            <Select label="Month" data={months} value={cycle} onChange={v => v && setCycle(v)} allowDeselect={false} />
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving}>Draft</Button>
            </ModalFooter>
        </AppModal>
    )
}

// Ad hoc: an empty draft for one payer; what goes on it is picked on the invoice page. Creating the
// draft first is what makes past sessions that were still virtual into rows the picker can list.
const CreateModal = ({ onClose, onCreated }: { onClose: () => void; onCreated: (inv: Invoice) => void }) => {
    const [payerId, setPayerId] = useState<number | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        if (!payerId) { setError('Pick who pays.'); return }
        setSaving(true)
        setError(null)
        try {
            const res = await fetch(`${API}/invoices/`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ payer_id: payerId }),
            })
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to create'))
            onCreated(await res.json())
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to create')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="New invoice"
            caption="An invoice for one payer, outside the monthly run. You pick what goes on it next.">
            <ContactPicker value={payerId} onChange={setPayerId} label="Payer" placeholder="Who pays?" />
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving} disabled={!payerId}>Create and pick</Button>
            </ModalFooter>
        </AppModal>
    )
}

// What should have been billed and wasn't. Calendar: the payer's month already has an invoice, so
// bill it ad hoc (or add it to that month's draft from the invoice page). Subscriptions: a started
// cycle with no invoice is drafted here; a late session goes on the client's next subscription draft.
const MissedModal = ({ missed, tz, onClose, onOpenInvoice, onChanged }: {
    missed: Missed
    tz: string
    onClose: () => void
    onOpenInvoice: (id: string) => void
    onChanged: (msg: string) => void
}) => {
    const calendarCount = missed.calendar_sessions.length + missed.calendar_items.length
    const subscriptionCount = missed.subscription_sessions.length + missed.subscription_items.length + missed.cycles.length
    const [tab, setTab] = useState(calendarCount > 0 ? 'calendar' : 'subscriptions')
    const [busy, setBusy] = useState<string | null>(null)
    const [error, setError] = useState<string | null>(null)

    const post = async (key: string, url: string, body: object, fallback: string) => {
        setBusy(key)
        setError(null)
        try {
            const res = await fetch(`${API}${url}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            })
            if (!res.ok) throw new Error(extractError(await res.json(), fallback))
            return await res.json()
        } catch (e) {
            setError(e instanceof Error ? e.message : fallback)
            return null
        } finally {
            setBusy(null)
        }
    }

    const billAdHoc = async (payerId: number) => {
        const invoice: Invoice | null = await post(`payer-${payerId}`, '/invoices/', { payer_id: payerId }, 'Failed to create')
        if (invoice) onOpenInvoice(`${invoice.id}?pick=1`)
    }

    const draftCycle = async (enrollmentId: number, cycleStart: string) => {
        const invoice: Invoice | null = await post(
            `cycle-${enrollmentId}-${cycleStart}`, '/invoices/subscription',
            { enrollment_id: enrollmentId, cycle: cycleStart }, 'Failed to draft',
        )
        if (invoice) onChanged('Drafted the subscription invoice.')
    }

    // Calendar sessions grouped by payer, so each payer gets one "Bill ad hoc"
    const byPayer = new Map<number, { name: string; sessions: typeof missed.calendar_sessions }>()
    for (const s of missed.calendar_sessions) {
        const entry = byPayer.get(s.payer.id) ?? { name: `${s.payer.first_name} ${s.payer.last_name}`, sessions: [] }
        entry.sessions.push(s)
        byPayer.set(s.payer.id, entry)
    }
    const itemPayers = [...new Set(missed.calendar_items.map(i => i.payer_id))]

    return (
        <AppModal opened onClose={onClose} title="Missed" size="lg"
            caption="Past sessions and invoice items that should have been billed and weren't.">
            <SegmentedControl
                fullWidth size="xs" value={tab} onChange={setTab}
                data={[
                    { value: 'calendar', label: `Calendar (${calendarCount})` },
                    { value: 'subscriptions', label: `Subscriptions (${subscriptionCount})` },
                ]}
            />

            <div className="mt-4 space-y-4 max-h-96 overflow-y-auto">
                {tab === 'calendar' && (
                    <>
                        {calendarCount === 0 && <p className="text-sm text-gray-400">Nothing missed.</p>}
                        {[...byPayer.entries()].map(([payerId, { name, sessions }]) => (
                            <div key={payerId} className="border border-gray-100 rounded-lg p-3">
                                <div className="flex items-center justify-between mb-2">
                                    <p className="text-sm font-medium text-gray-800">{name}</p>
                                    <Button size="compact-xs" variant="light" loading={busy === `payer-${payerId}`}
                                        onClick={() => billAdHoc(payerId)}>Bill ad hoc</Button>
                                </div>
                                {sessions.map(s => (
                                    <p key={s.id} className="text-xs text-gray-500">
                                        {s.attendee.first_name} {s.attendee.last_name} · {formatBillingDate(s.start, tz)}
                                        {s.status === 'cancelled' && ' · late cancel'}
                                    </p>
                                ))}
                            </div>
                        ))}
                        {missed.calendar_items.length > 0 && (
                            <div className="border border-gray-100 rounded-lg p-3">
                                <p className="text-sm font-medium text-gray-800 mb-2">Invoice items</p>
                                {missed.calendar_items.map(i => (
                                    <p key={i.id} className="text-xs text-gray-500">
                                        {i.description} · {money(i.amount)} · {formatBillingDate(i.issued_at, tz)}
                                    </p>
                                ))}
                                <div className="flex gap-2 mt-2">
                                    {itemPayers.filter(id => !byPayer.has(id)).map(id => (
                                        <Button key={id} size="compact-xs" variant="light" loading={busy === `payer-${id}`}
                                            onClick={() => billAdHoc(id)}>Bill ad hoc</Button>
                                    ))}
                                </div>
                            </div>
                        )}
                    </>
                )}

                {tab === 'subscriptions' && (
                    <>
                        {subscriptionCount === 0 && <p className="text-sm text-gray-400">Nothing missed.</p>}
                        {missed.cycles.length > 0 && (
                            <div className="border border-gray-100 rounded-lg p-3">
                                <p className="text-sm font-medium text-gray-800 mb-2">Cycles with no invoice</p>
                                {missed.cycles.map(c => (
                                    <div key={`${c.enrollment_id}-${c.cycle_start}`} className="flex items-center justify-between py-1">
                                        <p className="text-xs text-gray-500">
                                            Enrollment #{c.enrollment_id} · cycle from {formatBillingDate(c.cycle_start, tz)}
                                        </p>
                                        <Button size="compact-xs" variant="light"
                                            loading={busy === `cycle-${c.enrollment_id}-${c.cycle_start}`}
                                            onClick={() => draftCycle(c.enrollment_id, c.cycle_start)}>Draft</Button>
                                    </div>
                                ))}
                            </div>
                        )}
                        {(missed.subscription_sessions.length > 0 || missed.subscription_items.length > 0) && (
                            <div className="border border-gray-100 rounded-lg p-3">
                                <p className="text-sm font-medium text-gray-800">Recorded after their cycle was billed</p>
                                <p className="text-xs text-gray-400 mb-2">
                                    They go on the client's next subscription invoice as late lines, priced by hand.
                                </p>
                                {missed.subscription_sessions.map(s => (
                                    <p key={s.id} className="text-xs text-gray-500">
                                        {s.attendee.first_name} {s.attendee.last_name} · {formatBillingDate(s.start, tz)}
                                    </p>
                                ))}
                                {missed.subscription_items.map(i => (
                                    <p key={i.id} className="text-xs text-gray-500">
                                        {i.description} · {money(i.amount)} · {formatBillingDate(i.issued_at, tz)}
                                    </p>
                                ))}
                            </div>
                        )}
                    </>
                )}
            </div>

            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Close</Button>
            </ModalFooter>
        </AppModal>
    )
}

export default Invoices
