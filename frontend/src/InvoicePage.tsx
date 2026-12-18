import { useState, useEffect } from 'react'
import { useParams, useNavigate, useSearchParams } from 'react-router-dom'
import { Button, NumberInput, SegmentedControl, Loader, Menu, Checkbox } from '@mantine/core'
import { IconArrowLeft, IconDotsVertical, IconTrash, IconPencil, IconCurrencyDollar, IconRefresh } from '@tabler/icons-react'
import AppModal, { ModalFooter } from './AppModal'
import type { Booking, Invoice, InvoiceItem, InvoiceLine, InvoiceRefreshResponse } from './types'
import { extractError } from './utils'
import { formatBillingDate, formatBillingPeriod, useBusinessTimezone } from './useBusinessTimezone'
import Toast from './Toast'
import { useToast } from './useToast'

const API = import.meta.env.VITE_API_URL

const money = (n: number) => `$${n.toFixed(2)}`

const Section = ({ title, action, children }: { title: string; action?: React.ReactNode; children: React.ReactNode }) => (
    <div className="bg-white rounded-lg border border-gray-100 mb-4">
        <div className="flex items-center justify-between px-5 py-3 border-b border-gray-50">
            <h2 className="text-sm font-medium text-gray-700">{title}</h2>
            {action}
        </div>
        {children}
    </div>
)

// A session line added late to a subscription invoice: the only subscription line with its own price
const isLateLine = (line: InvoiceLine) => line.description.endsWith('(late)')

// Was/now reads straight off the line: `amount` is what it was made at, `charged_amount` after the adjustment
const LineRow = ({ line, flag, canPrice, canAdjust, canRemove, onPrice, onAdjust, onRemove }: {
    line: InvoiceLine
    flag: string | null
    canPrice: boolean
    canAdjust: boolean
    canRemove: boolean
    onPrice: () => void
    onAdjust: () => void
    onRemove: () => void
}) => {
    const unpriced = line.amount === null
    const adjusted = line.adjustment_amount !== null || line.adjustment_percent !== null
    const hasMenu = canPrice || canAdjust || canRemove
    return (
        <tr className="border-b border-gray-50 last:border-0 group">
            <td className="px-5 py-3 text-gray-800">
                {line.description}
                {/* Every source pointer null: void released it, or the source was deleted */}
                {line.booking_id === null && line.enrollment_id === null && line.invoice_item_id === null && (
                    <span className="ml-2 text-xs text-gray-400">· source gone</span>
                )}
                {flag && <span className="ml-2 text-xs text-amber-600">· {flag}</span>}
            </td>
            <td className="px-5 py-3 text-right whitespace-nowrap">
                {unpriced ? (
                    <span className="px-2 py-0.5 rounded text-xs font-medium bg-amber-50 text-amber-700">Needs a price</span>
                ) : adjusted ? (
                    <>
                        <span className="text-gray-300 line-through mr-2">{money(line.amount!)}</span>
                        <span className="text-gray-800">{money(line.charged_amount!)}</span>
                    </>
                ) : (
                    <span className="text-gray-800">{money(line.amount!)}</span>
                )}
            </td>
            <td className="px-2 py-3 w-10">
                {hasMenu && (
                    <Menu position="bottom-end" withinPortal>
                        <Menu.Target>
                            <button className="p-1 rounded text-gray-300 hover:text-gray-600 hover:bg-gray-100 opacity-0 group-hover:opacity-100 transition-opacity">
                                <IconDotsVertical size={15} />
                            </button>
                        </Menu.Target>
                        <Menu.Dropdown>
                            {canPrice && (
                                <Menu.Item leftSection={<IconCurrencyDollar size={14} />} onClick={onPrice}>
                                    {unpriced ? 'Set price' : 'Change price'}
                                </Menu.Item>
                            )}
                            {canAdjust && (
                                <Menu.Item leftSection={<IconPencil size={14} />} onClick={onAdjust}>
                                    {adjusted ? 'Change adjustment' : 'Adjust (this invoice only)'}
                                </Menu.Item>
                            )}
                            {canRemove && (
                                <Menu.Item leftSection={<IconTrash size={14} />} color="red" onClick={onRemove}>
                                    Remove line
                                </Menu.Item>
                            )}
                        </Menu.Dropdown>
                    </Menu>
                )}
            </td>
        </tr>
    )
}

const InvoicePage = () => {
    const { id } = useParams<{ id: string }>()
    const navigate = useNavigate()
    const [searchParams, setSearchParams] = useSearchParams()
    const tz = useBusinessTimezone()
    const [invoice, setInvoice] = useState<Invoice | null>(null)
    const [loading, setLoading] = useState(true)
    const [loadError, setLoadError] = useState<string | null>(null)
    const { toast, showToast } = useToast()

    const [adjusting, setAdjusting] = useState<InvoiceLine | null>(null)
    const [pricing, setPricing] = useState<InvoiceLine | null>(null)
    const [picking, setPicking] = useState(false)
    const [confirming, setConfirming] = useState<'void' | 'delete' | 'finalize' | null>(null)
    const [removingLine, setRemovingLine] = useState<InvoiceLine | null>(null)
    const [actionError, setActionError] = useState<string | null>(null)
    const [refreshing, setRefreshing] = useState(false)

    // GET carries the diff for a draft; writes don't, so every write reloads through here
    const load = async () => {
        try {
            const res = await fetch(`${API}/invoices/${id}`)
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to load invoice'))
            setInvoice(await res.json())
        } catch (e) {
            setLoadError(e instanceof Error ? e.message : 'Failed to load invoice')
        } finally {
            setLoading(false)
        }
    }

    useEffect(() => {
        setLoading(true)
        load()
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [id])

    // A new ad hoc invoice opens straight into the picker
    useEffect(() => {
        if (searchParams.get('pick') && invoice?.status === 'draft') {
            setPicking(true)
            setSearchParams({}, { replace: true })
        }
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [invoice?.id])

    const request = async (path: string, method: string, body?: unknown) => {
        setActionError(null)
        const res = await fetch(`${API}/invoices/${id}${path}`, {
            method,
            headers: body ? { 'Content-Type': 'application/json' } : undefined,
            body: body ? JSON.stringify(body) : undefined,
        })
        if (!res.ok) throw new Error(extractError(await res.json(), 'Request failed'))
        return res.json()
    }

    const runWrite = async (path: string, method: string, body: unknown, success: string) => {
        try {
            await request(path, method, body)
            await load()
            showToast(success)
            return true
        } catch (e) {
            setActionError(e instanceof Error ? e.message : 'Failed')
            return false
        }
    }

    const refresh = async () => {
        setRefreshing(true)
        try {
            const result: InvoiceRefreshResponse = await request('/refresh', 'POST')
            const dropped = result.applied.changed.filter(c => c.drops_adjustment).length
            await load()
            showToast(dropped ? `Refreshed. ${dropped} adjustment${dropped === 1 ? '' : 's'} dropped.` : 'Refreshed.')
        } catch (e) {
            setActionError(e instanceof Error ? e.message : 'Failed to refresh')
        } finally {
            setRefreshing(false)
        }
    }

    // A voided period invoice: draft the same period again (the jobs never do)
    const redraft = async () => {
        if (!invoice?.period_start) return
        try {
            const subscription = invoice.subscription_enrollment_id !== null
            const res = await fetch(`${API}/invoices/${subscription ? 'subscription' : 'calendar'}`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(subscription
                    ? { enrollment_id: invoice.subscription_enrollment_id, cycle: invoice.period_start }
                    : { cycle: invoice.period_start, payer_ids: [invoice.payer_id] }),
            })
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to draft'))
            const made = await res.json()
            const next: Invoice | undefined = Array.isArray(made) ? made[0] : made
            if (!next) throw new Error('Nothing to bill in that period any more')
            navigate(`/invoices/${next.id}`)
        } catch (e) {
            setActionError(e instanceof Error ? e.message : 'Failed to draft')
        }
    }

    if (loading) return <div className="p-6 flex justify-center"><Loader size="sm" /></div>
    if (loadError || !invoice) return <div className="p-6 text-sm text-red-500">{loadError ?? 'Not found'}</div>

    const isDraft = invoice.status === 'draft'
    const isSubscription = invoice.subscription_enrollment_id !== null
    const isAdHoc = invoice.period_start === null
    const diff = invoice.diff
    const stale = isDraft && diff !== null && !diff.is_clean

    // Why finalize is held back, if it is
    const finalizeBlock =
        stale ? 'Out of date: refresh first'
            : invoice.unpriced_count > 0 ? `${invoice.unpriced_count} line${invoice.unpriced_count === 1 ? '' : 's'} need a price`
                : isAdHoc && invoice.lines.length === 0 ? 'Add something first'
                    : null

    // Lines the diff would change or remove
    const flags = new Map<number, string>()
    for (const change of diff?.changed ?? []) flags.set(change.line_id, 'changed since drafted')
    for (const gone of diff?.gone ?? []) if (gone.line_id !== null) flags.set(gone.line_id, 'would be removed')

    const priceable = (line: InvoiceLine) =>
        isDraft && line.booking_id !== null && (!isSubscription || isLateLine(line))
    const removable = (line: InvoiceLine) =>
        isDraft && (!isSubscription || line.invoice_item_id !== null)

    return (
        <div className="p-6 max-w-3xl">
            <button onClick={() => navigate('/invoices')} className="flex items-center gap-1.5 text-sm text-gray-400 hover:text-gray-600 mb-4">
                <IconArrowLeft size={15} /> Invoices
            </button>

            <div className="flex items-start justify-between mb-5">
                <div>
                    <h1 className="text-xl font-semibold text-gray-800">
                        {invoice.number ?? 'Draft invoice'}
                        {invoice.status === 'void' && <span className="ml-2 text-sm font-normal text-gray-400">void</span>}
                    </h1>
                    <p className="text-sm text-gray-400 mt-0.5">
                        {invoice.payer_name}
                        {' · '}
                        {invoice.period_start && invoice.period_end
                            ? `${isSubscription ? 'Subscription' : 'Month'} ${formatBillingPeriod(invoice.period_start, invoice.period_end, tz)}`
                            : 'Ad hoc'}
                        {invoice.sent_at && ` · finalized ${formatBillingDate(invoice.sent_at, tz)}`}
                    </p>
                </div>
                <div className="flex items-center gap-2">
                    {isDraft && (
                        <Button size="sm" disabled={finalizeBlock !== null} title={finalizeBlock ?? undefined}
                            onClick={() => setConfirming('finalize')}>Finalize</Button>
                    )}
                    {invoice.status === 'void' && invoice.period_start && (
                        <Button size="sm" variant="default" onClick={redraft}>Draft this period again</Button>
                    )}
                    {/* Payment is its own axis, shown once there's something to be paid */}
                    {!isDraft && (
                        <SegmentedControl
                            size="xs"
                            value={invoice.payment_status}
                            data={[{ value: 'unpaid', label: 'Unpaid' }, { value: 'paid', label: 'Paid' }]}
                            onChange={val => runWrite('/payment', 'PUT', { payment_status: val }, `Marked ${val}.`)}
                        />
                    )}
                    {(isDraft || invoice.status === 'finalized') && (
                        <Menu position="bottom-end" withinPortal>
                            <Menu.Target>
                                <button className="p-1.5 rounded text-gray-400 hover:text-gray-600 hover:bg-gray-100">
                                    <IconDotsVertical size={16} />
                                </button>
                            </Menu.Target>
                            <Menu.Dropdown>
                                {invoice.status === 'finalized' && (
                                    <Menu.Item color="red" onClick={() => setConfirming('void')}>Void invoice</Menu.Item>
                                )}
                                {isDraft && (
                                    <Menu.Item color="red" leftSection={<IconTrash size={14} />} onClick={() => setConfirming('delete')}>
                                        Delete draft
                                    </Menu.Item>
                                )}
                            </Menu.Dropdown>
                        </Menu>
                    )}
                </div>
            </div>

            {actionError && <p className="text-sm text-red-500 mb-3">{actionError}</p>}

            {stale && diff && (
                <div className="flex items-center justify-between rounded-lg border border-amber-200 bg-amber-50 px-4 py-3 mb-4">
                    <p className="text-sm text-amber-800">
                        Its sessions changed since it was drafted. Refresh will
                        {[
                            diff.new.length && ` add ${diff.new.length}`,
                            diff.gone.length && ` remove ${diff.gone.length}`,
                            diff.changed.length && ` update ${diff.changed.length}`,
                        ].filter(Boolean).join(',')}.
                    </p>
                    <Button size="compact-sm" variant="white" color="orange" leftSection={<IconRefresh size={14} />}
                        loading={refreshing} onClick={refresh}>Refresh</Button>
                </div>
            )}

            {invoice.status === 'void' && (
                <p className="text-xs text-gray-400 mb-4">
                    Voided: kept as the record. Its sessions and invoice items were released and can be billed again.
                </p>
            )}

            <Section
                title="Lines"
                action={isDraft && !isSubscription && (
                    <Button variant="subtle" size="compact-xs" onClick={() => setPicking(true)}>
                        Change what's included
                    </Button>
                )}
            >
                <table className="w-full text-sm">
                    <tbody>
                        {invoice.lines.length === 0 ? (
                            <tr><td className="px-5 py-8 text-center text-gray-400">Nothing on it yet.</td></tr>
                        ) : invoice.lines.map(line => (
                            <LineRow
                                key={line.id}
                                line={line}
                                flag={flags.get(line.id) ?? null}
                                canPrice={priceable(line)}
                                canAdjust={isDraft && line.amount !== null}
                                canRemove={removable(line)}
                                onPrice={() => setPricing(line)}
                                onAdjust={() => setAdjusting(line)}
                                onRemove={() => setRemovingLine(line)}
                            />
                        ))}
                    </tbody>
                    <tfoot className="border-t border-gray-100">
                        <tr>
                            <td className="px-5 py-3 text-sm font-medium text-gray-700">
                                Total
                                {invoice.unpriced_count > 0 && (
                                    <span className="ml-2 text-xs font-normal text-amber-600">
                                        not counting {invoice.unpriced_count} unpriced
                                    </span>
                                )}
                            </td>
                            <td className="px-5 py-3 text-right text-sm font-semibold text-gray-900">{money(invoice.total)}</td>
                            <td />
                        </tr>
                    </tfoot>
                </table>
            </Section>

            {diff && diff.new.length > 0 && (
                <Section title="Would be added by Refresh">
                    <ul className="px-5 py-3 space-y-1">
                        {diff.new.map((line, i) => (
                            <li key={i} className="text-sm text-gray-500 flex justify-between">
                                <span>{line.description}</span>
                                <span>{line.amount === null ? 'unpriced' : money(line.amount)}</span>
                            </li>
                        ))}
                    </ul>
                </Section>
            )}

            {picking && (
                <PickModal
                    invoice={invoice}
                    tz={tz}
                    onClose={() => setPicking(false)}
                    onSaved={async () => { setPicking(false); await load(); showToast('Invoice updated.') }}
                />
            )}

            {pricing && (
                <PriceModal
                    line={pricing}
                    onClose={() => setPricing(null)}
                    onSave={async price => {
                        const ok = await runWrite(`/lines/${pricing.id}/price`, 'PUT', { price }, 'Price set.')
                        if (ok) setPricing(null)
                    }}
                />
            )}

            {adjusting && (
                <AdjustModal
                    line={adjusting}
                    onClose={() => setAdjusting(null)}
                    onSave={async body => {
                        const ok = await runWrite(`/lines/${adjusting.id}`, 'PUT', body, 'Line updated.')
                        if (ok) setAdjusting(null)
                    }}
                />
            )}

            {removingLine && (
                <AppModal opened onClose={() => setRemovingLine(null)} title="Remove this line?"
                    caption="Whatever it bills goes back to unbilled, so a later invoice can pick it up.">
                    <p className="text-sm text-gray-600">{removingLine.description}</p>
                    <ModalFooter>
                        <Button variant="default" onClick={() => setRemovingLine(null)}>Cancel</Button>
                        <Button color="red" onClick={async () => {
                            const ok = await runWrite(`/lines/${removingLine.id}`, 'DELETE', undefined, 'Line removed.')
                            if (ok) setRemovingLine(null)
                        }}>Remove</Button>
                    </ModalFooter>
                </AppModal>
            )}

            {confirming && (
                <AppModal opened onClose={() => setConfirming(null)}
                    title={{
                        finalize: 'Finalize this invoice?',
                        void: 'Void this invoice?',
                        delete: 'Delete this draft?',
                    }[confirming]}
                    caption={{
                        finalize: "It gets a number and becomes a record, and its sessions lock. There's no going back to draft.",
                        void: 'It stays in the list with its number. Its sessions and invoice items are released and can be billed again.',
                        delete: 'Its sessions and invoice items go back to unbilled. Nothing is kept.',
                    }[confirming]}
                >
                    <ModalFooter>
                        <Button variant="default" onClick={() => setConfirming(null)}>Cancel</Button>
                        <Button
                            color={confirming === 'finalize' ? undefined : 'red'}
                            onClick={async () => {
                                if (confirming === 'delete') {
                                    try {
                                        await request('', 'DELETE')
                                        navigate('/invoices')
                                    } catch (e) {
                                        setActionError(e instanceof Error ? e.message : 'Failed')
                                        setConfirming(null)
                                    }
                                    return
                                }
                                const status = confirming === 'finalize' ? 'finalized' : 'void'
                                await runWrite('/status', 'PUT', { status }, confirming === 'finalize' ? 'Finalized.' : 'Voided.')
                                setConfirming(null)
                            }}
                        >
                            {{ finalize: 'Finalize', void: 'Void', delete: 'Delete' }[confirming]}
                        </Button>
                    </ModalFooter>
                </AppModal>
            )}

            <Toast toast={toast} />
        </div>
    )
}

// The complete set to keep on the invoice, not a delta: the server drops what's unticked and adds
// what's new. Calendar and ad hoc invoices only (a subscription invoice's sessions are fixed).
// The lists are past, billable sessions and invoice items, as rows: the draft made any past
// virtual sessions into rows when it was created.
const PickModal = ({ invoice, tz, onClose, onSaved }: {
    invoice: Invoice
    tz: string
    onClose: () => void
    onSaved: () => void
}) => {
    const [sessions, setSessions] = useState<Booking[] | null>(null)
    const [items, setItems] = useState<InvoiceItem[] | null>(null)
    const [bookingIds, setBookingIds] = useState<string[]>(
        invoice.lines.filter(l => l.booking_id !== null).map(l => l.booking_id!))
    const [itemIds, setItemIds] = useState<number[]>(
        invoice.lines.filter(l => l.invoice_item_id !== null).map(l => l.invoice_item_id!))
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    useEffect(() => {
        (async () => {
            try {
                const query = new URLSearchParams({
                    billable: 'true',
                    payer_ids: String(invoice.payer_id),
                    page_size: '200',
                    order: 'desc',
                })
                const [bookingsRes, itemsRes] = await Promise.all([
                    fetch(`${API}/bookings/?${query}`),
                    fetch(`${API}/invoice-items/?payer_id=${invoice.payer_id}&billable=true`),
                ])
                if (!bookingsRes.ok) throw new Error(extractError(await bookingsRes.json(), 'Failed to load sessions'))
                if (!itemsRes.ok) throw new Error(extractError(await itemsRes.json(), 'Failed to load invoice items'))
                setSessions((await bookingsRes.json()).items)
                setItems(await itemsRes.json())
            } catch (e) {
                setError(e instanceof Error ? e.message : 'Failed to load')
            }
        })()
    }, [invoice.id, invoice.payer_id])

    const loading = sessions === null || items === null

    // The billable lists hold only what isn't billed yet, so what's already on this invoice is merged back in
    const sessionRows = [
        ...invoice.lines
            .filter(l => l.booking_id !== null)
            .map(l => ({ id: l.booking_id!, label: l.description, amount: l.amount })),
        ...(sessions ?? [])
            .filter(b => !invoice.lines.some(l => l.booking_id === b.id))
            .map(b => ({
                id: b.id,
                label: `${b.attendee.first_name} ${b.attendee.last_name} · ${formatBillingDate(b.start, tz)}${b.status === 'cancelled' ? ' · late cancel' : b.status === 'no_show' ? ' · no-show' : ''}`,
                amount: b.billable_amount,
            })),
    ]

    const itemRows = [
        ...invoice.lines
            .filter(l => l.invoice_item_id !== null)
            .map(l => ({ id: l.invoice_item_id!, label: l.description, amount: l.amount })),
        ...(items ?? [])
            .filter(i => !invoice.lines.some(l => l.invoice_item_id === i.id))
            .map(i => ({ id: i.id, label: `${i.description} · ${formatBillingDate(i.issued_at, tz)}`, amount: i.amount })),
    ]

    const toggle = <T,>(list: T[], set: (v: T[]) => void, key: T) =>
        set(list.includes(key) ? list.filter(x => x !== key) : [...list, key])

    const submit = async () => {
        setSaving(true)
        setError(null)
        try {
            const res = await fetch(`${API}/invoices/${invoice.id}/lines`, {
                method: 'PUT',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ booking_ids: bookingIds, item_ids: itemIds }),
            })
            if (!res.ok) throw new Error(extractError(await res.json(), 'Failed to save'))
            onSaved()
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to save')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="What's on this invoice" size="lg"
            caption="Past sessions and invoice items not billed yet. Untick to take one off; it becomes billable again.">
            {loading ? (
                <div className="py-6 flex justify-center"><Loader size="sm" /></div>
            ) : (
                <>
                    {sessionRows.length > 0 && (
                        <div className="mb-4">
                            <p className="text-xs font-medium text-gray-400 uppercase tracking-wide mb-2">Sessions</p>
                            <div className="space-y-1.5 max-h-72 overflow-y-auto">
                                {sessionRows.map(row => (
                                    <label key={row.id} className="flex items-center gap-2.5 text-sm cursor-pointer">
                                        <Checkbox size="xs" checked={bookingIds.includes(row.id)}
                                            onChange={() => toggle(bookingIds, setBookingIds, row.id)} />
                                        <span className="text-gray-700 flex-1">{row.label}</span>
                                        <span className={`text-xs ${row.amount === null ? 'text-amber-600' : 'text-gray-500'}`}>
                                            {row.amount === null ? 'needs a price' : money(row.amount)}
                                        </span>
                                    </label>
                                ))}
                            </div>
                        </div>
                    )}
                    {itemRows.length > 0 && (
                        <div className="mb-4">
                            <p className="text-xs font-medium text-gray-400 uppercase tracking-wide mb-2">Invoice items</p>
                            <div className="space-y-1.5">
                                {itemRows.map(row => (
                                    <label key={row.id} className="flex items-center gap-2.5 text-sm cursor-pointer">
                                        <Checkbox size="xs" checked={itemIds.includes(row.id)}
                                            onChange={() => toggle(itemIds, setItemIds, row.id)} />
                                        <span className="text-gray-700 flex-1">{row.label}</span>
                                        <span className="text-gray-500 text-xs">{row.amount === null ? '' : money(row.amount)}</span>
                                    </label>
                                ))}
                            </div>
                        </div>
                    )}
                    {sessionRows.length === 0 && itemRows.length === 0 && (
                        <p className="text-sm text-gray-400 py-4">
                            Nothing to bill for this payer. Sessions for clients on a subscription are billed
                            on their subscription invoice.
                        </p>
                    )}
                </>
            )}
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving} disabled={loading}>Save</Button>
            </ModalFooter>
        </AppModal>
    )
}

// The session's own price: written to the session too, so it sticks through a void and a redraft.
// Different from Adjust, which only changes this invoice.
const PriceModal = ({ line, onClose, onSave }: {
    line: InvoiceLine
    onClose: () => void
    onSave: (price: number) => void
}) => {
    const [price, setPrice] = useState<number | string>(line.amount ?? '')
    return (
        <AppModal opened onClose={onClose} title={line.amount === null ? 'Set price' : 'Change price'}
            caption="Sets the session's own price, so it sticks if this invoice is voided and drafted again. Clears any adjustment.">
            <p className="text-sm text-gray-500 mb-4">{line.description}</p>
            <NumberInput label="Price ($)" value={price} onChange={setPrice} min={0} decimalScale={2} />
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button disabled={price === ''} onClick={() => onSave(Number(price))}>Save</Button>
            </ModalFooter>
        </AppModal>
    )
}

// Flat or percent, never both (the backend refuses the pair). Clearing both reverts to the line's amount.
const AdjustModal = ({ line, onClose, onSave }: {
    line: InvoiceLine
    onClose: () => void
    onSave: (body: Record<string, number | null>) => void
}) => {
    const amount = line.amount ?? 0
    const initialMode = line.adjustment_percent !== null ? 'percent' : 'flat'
    const [mode, setMode] = useState<'flat' | 'percent'>(initialMode)
    const [flat, setFlat] = useState<number | string>(line.adjustment_amount ?? '')
    const [percent, setPercent] = useState<number | string>(line.adjustment_percent ?? '')
    const [clear, setClear] = useState(false)

    const preview = clear
        ? amount
        : mode === 'flat'
            ? amount + (flat === '' ? 0 : Number(flat))
            : amount * (1 - (percent === '' ? 0 : Number(percent)) / 100)

    return (
        <AppModal opened onClose={onClose} title="Adjust this line"
            caption="This invoice only: the session keeps its price. The line's amount stays; the adjustment sits on top.">
            <p className="text-sm text-gray-500 mb-4">{line.description} · {money(amount)}</p>

            <Checkbox
                label="No adjustment"
                description="Bill the line's amount"
                checked={clear}
                onChange={e => setClear(e.currentTarget.checked)}
                mb="md"
            />

            {!clear && (
                <>
                    <SegmentedControl
                        fullWidth size="xs" mb="md"
                        value={mode}
                        onChange={val => setMode(val as 'flat' | 'percent')}
                        data={[{ value: 'flat', label: 'Amount off / on' }, { value: 'percent', label: 'Percent off' }]}
                    />
                    {mode === 'flat' ? (
                        <NumberInput
                            label="Adjustment ($)"
                            description="Negative discounts, positive adds"
                            value={flat} onChange={setFlat} decimalScale={2}
                        />
                    ) : (
                        <NumberInput
                            label="Discount (%)"
                            value={percent} onChange={setPercent} min={0} max={100} decimalScale={2}
                        />
                    )}
                    <p className="text-sm text-gray-500 mt-3">Charged: <span className="font-medium text-gray-800">{money(preview)}</span></p>
                </>
            )}

            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={() => onSave(
                    clear ? {}
                        : mode === 'flat' ? { adjustment_amount: flat === '' ? null : Number(flat) }
                            : { adjustment_percent: percent === '' ? null : Number(percent) }
                )}>Save</Button>
            </ModalFooter>
        </AppModal>
    )
}

export default InvoicePage
