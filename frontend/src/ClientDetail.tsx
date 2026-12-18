import { useState, useEffect } from 'react'
import { TextInput, NumberInput, Button, Menu } from '@mantine/core'
import { IconDotsVertical, IconTrash, IconPlus, IconReceipt } from '@tabler/icons-react'
import type { Contact, ContactListRow, ContactRelationships, Enrollment, RateUnit } from './types'
import { extractError } from './utils'
import ContactPicker from './ContactPicker'
import AppModal, { ModalFooter } from './AppModal'
import { RateFields, RateSelect, emptyRateDraft, rateBody, ratePrice, type RateDraft } from './RateSelect'
import { dateIn, formatBillingDate, startOfDayIn, useBusinessTimezone } from './useBusinessTimezone'

const API = import.meta.env.VITE_API_URL

interface Props {
    client: ContactListRow
    // The row after a change, and what to say about it
    onSaved: (updated: ContactListRow, message: string) => void
    // Hop to a related person (a payer's dependent, a dependent's payer)
    onSelect: (id: number) => void
    // Destructive, so the parent confirms and performs it
    onDelete: () => void
}

const send = async (url: string, method: string, body?: unknown) => {
    const res = await fetch(`${API}${url}`, {
        method,
        headers: body ? { 'Content-Type': 'application/json' } : undefined,
        body: body ? JSON.stringify(body) : undefined,
    })
    if (!res.ok) throw new Error(extractError(await res.json(), 'Request failed'))
    return res.json()
}

const PersonLink = ({ c, onClick }: { c: Contact; onClick: () => void }) => (
    <button onClick={onClick} className="block text-sm text-indigo-600 hover:underline py-0.5">
        {c.first_name} {c.last_name}
    </button>
)

const Row = ({ label, children }: { label: string; children: React.ReactNode }) => (
    <div className="flex items-baseline gap-3 text-sm py-1.5">
        <span className="w-24 shrink-0 text-gray-400">{label}</span>
        <span className="text-gray-800 min-w-0">{children}</span>
    </div>
)

const Section = ({ title, action, children }: { title: string; action?: React.ReactNode; children: React.ReactNode }) => (
    <div className="mb-6">
        <div className="flex items-center justify-between mb-2">
            <h3 className="text-xs font-semibold text-gray-400 uppercase tracking-wide">{title}</h3>
            {action}
        </div>
        {children}
    </div>
)

const isSubscription = (e: Enrollment) => e.current_rate.unit === 'per_month'

// Contact details and enrollments are separate forms with separate saves
const ClientDetail = ({ client, onSaved, onSelect, onDelete }: Props) => {
    const tz = useBusinessTimezone()
    const [editingContact, setEditingContact] = useState(false)
    const [enrollments, setEnrollments] = useState<Enrollment[]>([])
    const [relationships, setRelationships] = useState<ContactRelationships | null>(null)
    const [modal, setModal] = useState<
        | { kind: 'enroll' }
        | { kind: 'dates' | 'rate' | 'delete' | 'cancel'; enrollment: Enrollment }
        | { kind: 'item' }
        | null
    >(null)
    const [actionError, setActionError] = useState<string | null>(null)

    const loadEnrollments = () =>
        send(`/enrollments/?contact_ids=${client.id}`, 'GET').then(setEnrollments).catch(() => setEnrollments([]))

    useEffect(() => {
        loadEnrollments()
        send(`/contacts/${client.id}/relationships`, 'GET').then(setRelationships).catch(() => setRelationships(null))
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [client.id])

    // After an enrollment change: reload the list, and hand the roster the fresh row
    const changed = async (message: string) => {
        setModal(null)
        await loadEnrollments()
        onSaved(await send(`/contacts/${client.id}`, 'GET'), message)
    }

    const run = async (fn: () => Promise<unknown>, message: string) => {
        setActionError(null)
        try {
            await fn()
            await changed(message)
        } catch (e) {
            setActionError(e instanceof Error ? e.message : 'Failed')
        }
    }

    const now = new Date()
    const current = enrollments.find(e => new Date(e.started_at) <= now && (e.ended_at === null || new Date(e.ended_at) > now))
    const upcoming = enrollments.filter(e => new Date(e.started_at) > now)
    const past = enrollments.filter(e => e.ended_at !== null && new Date(e.ended_at) <= now)

    if (editingContact) {
        return <ContactForm client={client} onCancel={() => setEditingContact(false)}
            onSaved={row => { setEditingContact(false); onSaved(row, 'Client updated') }} />
    }

    const EnrollmentCard = ({ e }: { e: Enrollment }) => {
        const subscription = isSubscription(e)
        const started = new Date(e.started_at) <= now
        const scheduled = e.rates.filter(r => new Date(r.effective_from) > now && r.id !== e.rates[0].id)
        return (
            <div className="border border-gray-100 rounded-lg p-3 mb-3">
                <Row label="Rate">{e.current_rate.name} · {ratePrice(e.current_rate)}</Row>
                {scheduled.map(row => (
                    <Row key={row.id} label="">
                        <span className="text-xs text-indigo-600">
                            Changes to {row.rate.name} ({ratePrice(row.rate)}) on {formatBillingDate(row.effective_from, tz)}
                        </span>
                        <button className="ml-2 text-xs text-gray-400 hover:text-gray-700 underline"
                            onClick={() => run(() => send(`/enrollments/${e.id}/rates/${row.id}`, 'DELETE'), 'Scheduled change undone')}>
                            Undo
                        </button>
                    </Row>
                ))}
                <Row label={started ? 'Started' : 'Starts'}>{formatBillingDate(e.started_at, tz)}</Row>
                {e.ended_at && <Row label="Ends">{formatBillingDate(e.ended_at, tz)}{subscription && ' (cancelled)'}</Row>}
                {e.payer_id !== null && e.payer_id !== client.id && (
                    <Row label="Billed to">
                        <button onClick={() => onSelect(e.payer_id!)} className="text-indigo-600 hover:underline">View payer</button>
                    </Row>
                )}
                <div className="flex flex-wrap gap-2 mt-2">
                    <Button size="compact-xs" variant="light" onClick={() => setModal({ kind: 'rate', enrollment: e })}>Change rate</Button>
                    {subscription ? (
                        e.ended_at === null
                            ? <Button size="compact-xs" variant="light" color="gray" onClick={() => setModal({ kind: 'cancel', enrollment: e })}>Cancel subscription</Button>
                            : <Button size="compact-xs" variant="light" color="gray"
                                onClick={() => run(() => send(`/enrollments/${e.id}/uncancel`, 'POST'), 'Cancellation undone')}>Undo cancel</Button>
                    ) : (
                        <Button size="compact-xs" variant="light" color="gray" onClick={() => setModal({ kind: 'dates', enrollment: e })}>
                            {e.ended_at === null ? 'End or edit dates' : 'Edit dates'}
                        </Button>
                    )}
                    {subscription && !started && (
                        <Button size="compact-xs" variant="light" color="gray" onClick={() => setModal({ kind: 'dates', enrollment: e })}>Move start</Button>
                    )}
                    <Button size="compact-xs" variant="subtle" color="red" onClick={() => setModal({ kind: 'delete', enrollment: e })}>Delete</Button>
                </div>
            </div>
        )
    }

    return (
        <>
            <Section title="Contact">
                <Row label="Email">{client.email ?? <span className="text-gray-300">—</span>}</Row>
                <Row label="Phone">{client.phone ?? <span className="text-gray-300">—</span>}</Row>
                {client.grade !== null && <Row label="Grade">{client.grade}</Row>}
                {client.birthday && <Row label="Birthday">{client.birthday}</Row>}
                <Row label="Added">{formatBillingDate(client.created, tz)}</Row>
                {client.verified_at && <Row label="Verified">✓</Row>}
            </Section>

            <Section title="Enrollment" action={!current && upcoming.length === 0 && (
                <Button size="compact-xs" variant="subtle" leftSection={<IconPlus size={12} />} onClick={() => setModal({ kind: 'enroll' })}>Enroll</Button>
            )}>
                {current && <EnrollmentCard e={current} />}
                {upcoming.length > 0 && (
                    <>
                        <p className="text-xs text-gray-400 mb-1">Next</p>
                        {upcoming.map(e => <EnrollmentCard key={e.id} e={e} />)}
                    </>
                )}
                {!current && upcoming.length === 0 && (
                    <p className="text-sm text-gray-400">Not enrolled: sessions are charged at their link's rate.</p>
                )}
                {current && current.ended_at !== null && upcoming.length === 0 && (
                    <Button size="compact-xs" variant="subtle" leftSection={<IconPlus size={12} />} onClick={() => setModal({ kind: 'enroll' })}>
                        Enroll again after this ends
                    </Button>
                )}
                {actionError && <p className="text-sm text-red-500 mt-2">{actionError}</p>}
            </Section>

            {past.length > 0 && (
                <Section title="History">
                    {past.map(e => (
                        <div key={e.id} className="flex items-baseline justify-between text-sm py-0.5 text-gray-400">
                            <span>{formatBillingDate(e.started_at, tz)} → {formatBillingDate(e.ended_at!, tz)}</span>
                            <span>{e.current_rate.name} · {ratePrice(e.current_rate)}</span>
                        </div>
                    ))}
                </Section>
            )}

            {relationships && relationships.manages.length > 0 && (
                <Section title="Pays for">
                    {relationships.manages.map(c => <PersonLink key={c.id} c={c} onClick={() => onSelect(c.id)} />)}
                </Section>
            )}
            {relationships && relationships.managed_by.length > 0 && (
                <Section title="Payer">
                    {relationships.managed_by.map(c => <PersonLink key={c.id} c={c} onClick={() => onSelect(c.id)} />)}
                </Section>
            )}

            <div className="flex items-center gap-2 mt-8">
                <Button onClick={() => setEditingContact(true)}>Edit contact</Button>
                <Menu shadow="md" width={220} position="bottom-start">
                    <Menu.Target>
                        <button className="p-2 rounded-md text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors">
                            <IconDotsVertical size={16} />
                        </button>
                    </Menu.Target>
                    <Menu.Dropdown>
                        <Menu.Item leftSection={<IconReceipt size={14} />} onClick={() => setModal({ kind: 'item' })}>
                            Add an invoice item
                        </Menu.Item>
                        <Menu.Item leftSection={<IconTrash size={14} />} color="red" onClick={onDelete}>
                            Delete client
                        </Menu.Item>
                    </Menu.Dropdown>
                </Menu>
            </div>

            {modal?.kind === 'enroll' && (
                <EnrollModal clientId={client.id} tz={tz} onClose={() => setModal(null)} onDone={() => changed('Enrolled')} />
            )}
            {modal?.kind === 'dates' && (
                <DatesModal enrollment={modal.enrollment} tz={tz} onClose={() => setModal(null)} onDone={() => changed('Dates saved')} />
            )}
            {modal?.kind === 'rate' && (
                <ChangeRateModal enrollment={modal.enrollment} tz={tz} onClose={() => setModal(null)} onDone={() => changed('Rate change saved')} />
            )}
            {modal?.kind === 'cancel' && (
                <Confirm title="Cancel this subscription?"
                    caption="It ends at the next renewal; that cycle's fee is still billed. You can undo this until then."
                    confirmLabel="Cancel subscription"
                    onClose={() => setModal(null)}
                    onConfirm={() => send(`/enrollments/${modal.enrollment.id}/cancel`, 'POST').then(() => changed('Subscription cancelled'))} />
            )}
            {modal?.kind === 'delete' && (
                <Confirm title="Delete this enrollment?"
                    caption="For mistakes only. Someone who left gets an end date instead. Refused if any of it is on a finalized invoice; its subscription drafts are deleted with it."
                    confirmLabel="Delete"
                    onClose={() => setModal(null)}
                    onConfirm={() => send(`/enrollments/${modal.enrollment.id}`, 'DELETE').then(() => changed('Enrollment deleted'))} />
            )}
            {modal?.kind === 'item' && (
                <InvoiceItemModal payer={client} tz={tz} onClose={() => setModal(null)} />
            )}
        </>
    )
}

const ContactForm = ({ client, onCancel, onSaved }: {
    client: ContactListRow
    onCancel: () => void
    onSaved: (row: ContactListRow) => void
}) => {
    const [first, setFirst] = useState(client.first_name)
    const [last, setLast] = useState(client.last_name)
    const [email, setEmail] = useState(client.email ?? '')
    const [phone, setPhone] = useState(client.phone ?? '')
    const [grade, setGrade] = useState<number | string>(client.grade ?? '')
    const [birthday, setBirthday] = useState(client.birthday ?? '')
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const save = async () => {
        if (!first.trim() || !last.trim()) { setError('First and last name are required.'); return }
        setSaving(true)
        setError(null)
        try {
            onSaved(await send(`/contacts/${client.id}`, 'PUT', {
                first_name: first.trim(),
                last_name: last.trim(),
                email: email.trim() || null,
                phone: phone.trim() || null,
                grade: grade === '' ? null : Number(grade),
                birthday: birthday || null,
            }))
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to save')
        } finally {
            setSaving(false)
        }
    }

    return (
        <Section title="Contact">
            <div className="grid grid-cols-2 gap-3">
                <TextInput label="First name" value={first} onChange={e => setFirst(e.target.value)} />
                <TextInput label="Last name" value={last} onChange={e => setLast(e.target.value)} />
                <TextInput label="Email" value={email} onChange={e => setEmail(e.target.value)} />
                <TextInput label="Phone" value={phone} onChange={e => setPhone(e.target.value)} />
                <NumberInput label="Grade" value={grade} onChange={setGrade} min={0} />
                <TextInput label="Birthday" type="date" value={birthday} onChange={e => setBirthday(e.target.value)} />
            </div>
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <div className="flex justify-end gap-2 mt-6">
                <Button variant="subtle" color="gray" onClick={onCancel}>Cancel</Button>
                <Button loading={saving} onClick={save}>Save</Button>
            </div>
        </Section>
    )
}

const Confirm = ({ title, caption, confirmLabel, onClose, onConfirm }: {
    title: string
    caption: string
    confirmLabel: string
    onClose: () => void
    onConfirm: () => Promise<unknown>
}) => {
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)
    return (
        <AppModal opened onClose={onClose} title={title} caption={caption}>
            {error && <p className="text-sm text-red-500 mb-3">{error}</p>}
            <ModalFooter>
                <Button variant="subtle" color="gray" onClick={onClose}>Keep</Button>
                <Button color="red" loading={saving} onClick={async () => {
                    setSaving(true)
                    try { await onConfirm() } catch (e) { setError(e instanceof Error ? e.message : 'Failed') } finally { setSaving(false) }
                }}>{confirmLabel}</Button>
            </ModalFooter>
        </AppModal>
    )
}

// A rate from the list, or a one-off custom one (born archived, never offered again)
const useRatePick = (units: RateUnit[]) => {
    const [rateId, setRateId] = useState<number | null>(null)
    const [custom, setCustom] = useState(false)
    const [draft, setDraft] = useState<RateDraft>(emptyRateDraft(units[0]))
    const select = (
        <>
            <RateSelect
                units={units}
                value={rateId}
                custom={custom}
                allowCustom
                onChange={id => { setRateId(id); setCustom(false) }}
                onCustom={() => { setCustom(true); setRateId(null) }}
            />
            {custom && (
                <div className="mt-3 p-3 rounded-lg bg-gray-50">
                    <RateFields draft={draft} onChange={setDraft} units={units} withName={false} />
                </div>
            )}
        </>
    )
    // The request fields for the pick, or an error
    const fields = (): { fields?: object; error?: string } => {
        if (custom) {
            const { body, error } = rateBody(draft, false)
            return body ? { fields: { custom_rate: body } } : { error }
        }
        return rateId === null ? { error: 'Pick a rate' } : { fields: { rate_id: rateId } }
    }
    return { select, fields }
}

const EnrollModal = ({ clientId, tz, onClose, onDone }: {
    clientId: number
    tz: string
    onClose: () => void
    onDone: () => void
}) => {
    const { select, fields } = useRatePick(['per_session', 'per_hour', 'per_month'])
    const [start, setStart] = useState(dateIn(new Date().toISOString(), tz))
    const [end, setEnd] = useState('')
    const [payerId, setPayerId] = useState<number | null>(null)
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        const pick = fields()
        if (!pick.fields) { setError(pick.error ?? null); return }
        setSaving(true)
        setError(null)
        try {
            const today = dateIn(new Date().toISOString(), tz)
            await send('/enrollments/', 'POST', {
                contact_id: clientId,
                ...pick.fields,
                // Today means now (a subscription starting now), any other day its midnight
                started_at: start === today ? new Date().toISOString() : startOfDayIn(start, tz),
                ended_at: end ? startOfDayIn(end, tz) : null,
                payer_id: payerId,
            })
            onDone()
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to enroll')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="Enroll"
            caption="A negotiated rate for this client. A monthly rate makes it a subscription: billed each cycle from the start date, ended only by cancelling.">
            <div className="space-y-3">
                {select}
                <div className="grid grid-cols-2 gap-3">
                    <TextInput type="date" label="Starts" value={start} onChange={e => setStart(e.target.value)}
                        description="This month or later" />
                    <TextInput type="date" label="Ends (optional)" value={end} onChange={e => setEnd(e.target.value)}
                        description="Not for subscriptions" />
                </div>
                <ContactPicker value={payerId} onChange={setPayerId} label="Billed to" placeholder="They pay for themselves" />
            </div>
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving}>Enroll</Button>
            </ModalFooter>
        </AppModal>
    )
}

// Hourly / per session: start and end. A subscription: the start only, until it begins.
const DatesModal = ({ enrollment, tz, onClose, onDone }: {
    enrollment: Enrollment
    tz: string
    onClose: () => void
    onDone: () => void
}) => {
    const subscription = isSubscription(enrollment)
    const [start, setStart] = useState(dateIn(enrollment.started_at, tz))
    const [end, setEnd] = useState(enrollment.ended_at ? dateIn(enrollment.ended_at, tz) : '')
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        setSaving(true)
        setError(null)
        try {
            const startChanged = start !== dateIn(enrollment.started_at, tz)
            await send(`/enrollments/${enrollment.id}`, 'PUT', {
                started_at: startChanged ? startOfDayIn(start, tz) : enrollment.started_at,
                ...(subscription ? {} : { ended_at: end ? startOfDayIn(end, tz) : null }),
            })
            onDone()
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to save')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title={subscription ? 'Move the start' : 'Dates'}
            caption="Closed months can't change, and neither can anything on a finalized invoice.">
            <div className="grid grid-cols-2 gap-3">
                <TextInput type="date" label="Starts" value={start} onChange={e => setStart(e.target.value)} />
                {!subscription && (
                    <TextInput type="date" label="Ends" value={end} onChange={e => setEnd(e.target.value)}
                        description="Blank: still enrolled" />
                )}
            </div>
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving}>Save</Button>
            </ModalFooter>
        </AppModal>
    )
}

// A new dated rate row. Same unit only: hourly to monthly is a new enrollment.
const ChangeRateModal = ({ enrollment, tz, onClose, onDone }: {
    enrollment: Enrollment
    tz: string
    onClose: () => void
    onDone: () => void
}) => {
    const unit = enrollment.current_rate.unit
    const { select, fields } = useRatePick([unit])
    const [effective, setEffective] = useState(dateIn(new Date().toISOString(), tz))
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)

    const submit = async () => {
        const pick = fields()
        if (!pick.fields) { setError(pick.error ?? null); return }
        setSaving(true)
        setError(null)
        try {
            await send('/enrollments/rates', 'POST', {
                enrollment_ids: [enrollment.id], ...pick.fields, effective_at: startOfDayIn(effective, tz),
            })
            onDone()
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to change rate')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="Change rate"
            caption={unit === 'per_month'
                ? 'Takes effect at the first renewal on or after the date. Sessions before it keep the old rate.'
                : 'Takes effect on the date. Sessions before it keep the old rate.'}>
            <div className="space-y-3">
                {select}
                <TextInput type="date" label="From" value={effective} onChange={e => setEffective(e.target.value)} />
            </div>
            {error && <p className="text-sm text-red-500 mt-3">{error}</p>}
            <ModalFooter>
                <Button variant="default" onClick={onClose}>Cancel</Button>
                <Button onClick={submit} loading={saving}>Save</Button>
            </ModalFooter>
        </AppModal>
    )
}

// An amount with no session behind it (materials, a credit). Billed by the period its date falls
// in: the attendee's subscription invoice if they're on one then, otherwise the calendar invoice.
const InvoiceItemModal = ({ payer, tz, onClose }: { payer: ContactListRow; tz: string; onClose: () => void }) => {
    const [description, setDescription] = useState('')
    const [amount, setAmount] = useState<number | string>('')
    const [attendeeId, setAttendeeId] = useState<number | null>(null)
    const [issued, setIssued] = useState(dateIn(new Date().toISOString(), tz))
    const [error, setError] = useState<string | null>(null)
    const [saving, setSaving] = useState(false)
    const [saved, setSaved] = useState(false)

    const submit = async () => {
        if (!description.trim()) { setError('Say what it is for.'); return }
        if (amount === '') { setError('An amount is required.'); return }
        setSaving(true)
        setError(null)
        try {
            const today = dateIn(new Date().toISOString(), tz)
            await send('/invoice-items/', 'POST', {
                payer_id: payer.id,
                attendee_id: attendeeId,
                description: description.trim(),
                amount: Number(amount),
                issued_at: issued === today ? new Date().toISOString() : startOfDayIn(issued, tz),
            })
            setSaved(true)
        } catch (e) {
            setError(e instanceof Error ? e.message : 'Failed to add')
        } finally {
            setSaving(false)
        }
    }

    return (
        <AppModal opened onClose={onClose} title="Add an invoice item"
            caption={`Billed to ${payer.first_name} ${payer.last_name}. Negative for a credit.`}>
            {saved ? (
                <>
                    <p className="text-sm text-gray-600">Added. It goes on the invoice for the period its date falls in.</p>
                    <ModalFooter><Button onClick={onClose}>Done</Button></ModalFooter>
                </>
            ) : (
                <div className="space-y-3">
                    <TextInput label="What for" placeholder="Workbook" value={description} onChange={e => setDescription(e.target.value)} />
                    <div className="grid grid-cols-2 gap-3">
                        <NumberInput label="Amount ($)" value={amount} onChange={setAmount} decimalScale={2} />
                        <TextInput type="date" label="Date" value={issued} onChange={e => setIssued(e.target.value)} />
                    </div>
                    <ContactPicker value={attendeeId} onChange={setAttendeeId} label="For (optional)"
                        placeholder="Nobody in particular" />
                    <p className="text-xs text-gray-400">
                        For a client on a subscription it rides their subscription invoice. Left blank, it goes on the monthly invoice.
                    </p>
                    {error && <p className="text-sm text-red-500">{error}</p>}
                    <ModalFooter>
                        <Button variant="default" onClick={onClose}>Cancel</Button>
                        <Button onClick={submit} loading={saving}>Add</Button>
                    </ModalFooter>
                </div>
            )}
        </AppModal>
    )
}

export default ClientDetail
