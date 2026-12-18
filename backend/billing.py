"""Turning bookings and charges into invoices.

A booking or item is billed when a line points at it. Bookings and items know nothing about
invoicing; unique indexes on the lines stop anything being billed twice. Lines are snapshots, made
once and never re-derived; a source changing afterwards doesn't touch them.

One question routes every past booking: was the attendee on a subscription when it started?

    yes  -> that enrollment's subscription invoice, one per cycle (anniversary of started_at): the fee,
            plus each booking priced against the included minutes, then overage
    no   -> the payer's calendar invoice for that month (all attendees), or ad hoc,
            priced charge ?? (covering enrollment ? its rate on that date : the booking's rate)

Items route the same way, by their attendee, dated at `issued_at`, and only the draft for the period
that date falls in takes them. Payer-level items (no attendee) always go on the calendar invoice; to
put one on a subscription invoice instead, attach it to the subscribed client. Billing is past-only.
Periods are worked out in business time and stored as UTC.
"""
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booking_utils import materialize_past
from models import Booking, BookingSeries, Enrollment, EnrollmentRate, Invoice, InvoiceItem, InvoiceLine, Rate


def money(value) -> Decimal:
    """Money columns are Decimal; quantities (hours, a form amount) arrive as float. Via str(), so
    1.5 doesn't arrive as 1.4999..."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _minutes(start: datetime, end: datetime) -> int:
    return round((end - start).total_seconds() / 60)


def _by_unit(rate: Rate, start: datetime, end: datetime) -> Decimal:
    if rate.unit == "per_hour":
        return round(rate.amount * _minutes(start, end) / 60, 2)
    return rate.amount


def booking_amount(booking: Booking) -> Decimal | None:
    """charge ?? (covering enrollment ? its rate on that date : the booking's rate). None means unpriced."""
    if booking.charge is not None:
        return booking.charge
    if booking.covering_enrollment is not None:
        rate = booking.covering_enrollment.rate_on(booking.start)
        return _by_unit(rate, booking.start, booking.end)
    return None if booking.rate is None else _by_unit(booking.rate, booking.start, booking.end)


def lines_total(lines: list[InvoiceLine]) -> Decimal:
    """What the lines cost together. Unpriced lines add nothing until priced."""
    priced = [line.charged_amount for line in lines if line.amount is not None]
    return round(sum(priced, Decimal(0)), 2)


def allocate_subscription_minutes(sessions: list[Booking], rate: Rate):
    """Sessions in date order -> (session, amount, overage_minutes) for each.

    Each session uses up the rate's included minutes until they run out; the one crossing the limit
    splits into a covered part and an overage part. No rollover: callers pass one cycle at a time.
    `charge` is ignored: it's calendar-only. The fee covers everything, cancellations included.
    """
    left = rate.included_minutes
    result = []
    for session in sessions:
        # Use up what's left, then bill the rest as overage.
        minutes = _minutes(session.start, session.end)
        covered = min(minutes, left)
        left -= covered
        over = minutes - covered
        amount = round(rate.overage_amount * over / 60, 2) if over else Decimal("0.00")
        result.append((session, amount, over))
    return result


def is_subscription():
    """SQL: the enrollment is on a monthly rate. Every row has the same unit, so any will do."""
    return Enrollment.rates.any(EnrollmentRate.rate.has(Rate.unit == "per_month"))


def _booking_unbilled_or_on(invoice_id: int | None):
    """SQL: the session isn't billed, or it's on this draft. With no invoice, just "isn't billed".
    The diff needs the second form: a draft's own sessions must still count as available to it."""
    if invoice_id is None:
        return ~Booking.invoice_line.has()
    return or_(~Booking.invoice_line.has(), Booking.invoice_line.has(InvoiceLine.invoice_id == invoice_id))


def _item_unbilled_or_on(invoice_id: int | None):
    """SQL: same as _booking_unbilled_or_on, for invoice items."""
    if invoice_id is None:
        return ~InvoiceItem.invoice_line.has()
    return or_(~InvoiceItem.invoice_line.has(), InvoiceItem.invoice_line.has(InvoiceLine.invoice_id == invoice_id))


def billable_filter(invoice_id: int | None = None):
    """SQL: what the per-session path can bill. No line yet, already happened, attendee not on a
    subscription at the time, and it either went ahead or carries a charge (a late-cancel fee).

    `invoice_id`: also count sessions already on that draft, so the diff can ask "would this draft
    still take it?"."""
    return and_(
        _booking_unbilled_or_on(invoice_id),
        Booking.start < datetime.now(UTC),
        ~Booking.covering_enrollment.has(is_subscription()),
        or_(Booking.status.in_(("confirmed", "no_show")), Booking.charge.isnot(None)),  # a no-show bills like confirmed
    )


def billable_item_filter(invoice_id: int | None = None):
    """SQL: what the non-subscription path can bill. No line yet, and not for an attendee who was on
    a subscription when it was issued (those go on the subscription invoice). `invoice_id` as in
    billable_filter()."""
    return and_(
        _item_unbilled_or_on(invoice_id),
        ~InvoiceItem.covering_enrollment.has(is_subscription()),
    )


def _month_bounds(at: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The calendar month around `at`: local midnight on the 1st up to the next 1st, as UTC."""
    local = at.astimezone(tz)
    month_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_end = month_start + relativedelta(months=1)
    return month_start.astimezone(UTC), month_end.astimezone(UTC)


def _cycle_bounds(enrollment: Enrollment, at: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The subscription cycle around `at`, counted in whole months from started_at, as UTC. The
    31st falls on the last day of shorter months."""
    anchor = enrollment.started_at.astimezone(tz)
    local = at.astimezone(tz)
    months = (local.year - anchor.year) * 12 + (local.month - anchor.month)
    if anchor + relativedelta(months=months) > local:
        months -= 1  # the anchor's day hasn't come round yet this month
    cycle_start = anchor + relativedelta(months=months)
    cycle_end = anchor + relativedelta(months=months + 1)
    return cycle_start.astimezone(UTC), cycle_end.astimezone(UTC)


def switch_date(enrollment: Enrollment, effective_at: datetime, tz: ZoneInfo) -> datetime:
    """When a price hike reaches this enrollment. A subscription keeps the cycle it paid for and
    switches at its first renewal on or after the effective date; hourly / per session switches on
    the date itself. Never before the enrollment starts."""
    started_at = enrollment.started_at
    if effective_at <= started_at:
        return started_at
    if enrollment.unit != "per_month":
        return effective_at
    cycle_start, cycle_end = _cycle_bounds(enrollment, effective_at, tz)
    if cycle_start == effective_at:
        return effective_at
    return cycle_end


def calendar_payers(db: Session, at: datetime, settings, skip_invoiced: bool = False) -> set[int]:
    """Payers with something for the calendar invoice of the month around `at`: a billable booking
    that month, or a billable item. Returns set of payer IDs.

    `skip_invoiced`:
    - True (the automation job): leave out payers who already have a calendar invoice for that month, voided
      included, so a voided month is never redrafted on its own.
    - False (`POST /invoices/calendar`, by hand): keep them, so a voided month can be drafted again.
      Payers with a live invoice that month are stopped by `InvoiceExists` instead."""
    # The month around `at`, in business time
    tz = ZoneInfo(settings.business_timezone)
    start, end = _month_bounds(at, tz)

    # Payers with an unbilled session that started this month
    booking_query = select(Booking.payer_id).where(
        billable_filter(),
        Booking.start >= start,
        Booking.start < end,
    ).distinct()
    # Payers with an unbilled invoice item issued this month
    item_query = select(InvoiceItem.payer_id).where(
        billable_item_filter(),
        InvoiceItem.issued_at >= start,
        InvoiceItem.issued_at < end,
    ).distinct()
    payer_ids = set(db.scalars(booking_query)) | set(db.scalars(item_query))

    # Job only: drop payers whose month already has any kind of invoice (final, void, etc.). This is what
    # enforced BUSINESS RULE: the automation job drafts each billing period once.
    if skip_invoiced:
        invoiced_query = select(Invoice.payer_id).where(
            Invoice.subscription_enrollment_id.is_(None),  # calendar, not subscription
            Invoice.period_start == start,                 # this month (ad hoc has none)
        )
        payer_ids -= set(db.scalars(invoiced_query))
    return payer_ids


def _usage_sessions(enrollment: Enrollment, usage_start: datetime, usage_end: datetime, invoice_id: int | None = None):
    """SQL: the enrollment's unbilled sessions in one cycle (or on this draft, see
    _booking_unbilled_or_on). Confirmed, no-show and cancelled all use the allowance; rescheduled-away
    rows don't."""
    return select(Booking).where(
        _booking_unbilled_or_on(invoice_id),               # not billed yet, or on this draft
        Booking.attendee_id == enrollment.contact_id,      # this client's
        Booking.start >= usage_start,                      # inside the cycle
        Booking.start < usage_end,
        Booking.status != "rescheduled",                   # not rescheduled away
    )


def due_subscription_cycles(db: Session, settings) -> list[tuple[int, datetime]]:
    """(enrollment id, cycle start) for every cycle that has started and has no invoice yet, not just
    the latest. Includes the final usage-only cycle (starting at ended_at) once it has come.
    Voided invoices count, so a void isn't silently redrafted. Counterpart to calendar_payers() for
    the per-month path.

    An ended subscription is done once its final invoice exists. It's always drafted, $0 included,
    so that one row is what says so. Two queries, however many subscriptions or cycles."""
    tz = ZoneInfo(settings.business_timezone)
    now = datetime.now(UTC)
    final_invoiced = select(Invoice.id).where(
        Invoice.subscription_enrollment_id == Enrollment.id,  # this subscription's
        Invoice.period_start == Enrollment.ended_at,          # final invoice (voided counts)
    ).exists()
    enrollment_query = select(Enrollment).where(
        is_subscription(),                  # subscriptions only
        or_(
            Enrollment.ended_at.is_(None),  # still open
            ~final_invoiced,                # or ended, final invoice not drafted yet
        ),
    )
    enrollments = db.scalars(enrollment_query).all()

    # Every cycle these subscriptions already have an invoice for, in one query.
    enrollment_ids = [enrollment.id for enrollment in enrollments]
    invoice_query = select(Invoice.subscription_enrollment_id, Invoice.period_start).where(
        Invoice.subscription_enrollment_id.in_(enrollment_ids),  # these subscriptions' (voided counts)
    )
    invoiced = set(db.execute(invoice_query).tuples())

    due = []
    for enrollment in enrollments:
        ended_at = enrollment.ended_at
        cycle_start = enrollment.started_at
        # Walk the cycles from the start. Stop at now, or after the final one (starting at ended_at).
        while cycle_start <= now and (ended_at is None or cycle_start <= ended_at):
            if (enrollment.id, cycle_start) not in invoiced:
                due.append((enrollment.id, cycle_start))
            # The next cycle starts where this one ends.
            _, this_cycle_end = _cycle_bounds(enrollment, cycle_start, tz)
            cycle_start = this_cycle_end
    return due


def _booking_line(booking: Booking, amount: Decimal | None, tz: ZoneInfo) -> InvoiceLine:
    """A line for one session, snapshotting its times. The caller prices it (None: unpriced)."""
    start = booking.start
    attendee = booking.attendee
    return InvoiceLine(
        booking_id=booking.id,
        booking_start=booking.start,
        booking_end=booking.end,
        description=f"{attendee.first_name} {attendee.last_name} — session {start.astimezone(tz):%b %-d}",
        amount=amount,
    )


def _item_line(item: InvoiceItem) -> InvoiceLine:
    return InvoiceLine(invoice_item_id=item.id, description=item.description, amount=item.amount)


class InvoiceExists(ValueError):
    """An invoice for this period already exists. Automation skips it; a person asking gets a 409."""


def _save(db: Session, invoice: Invoice) -> Invoice:
    """Total a new invoice's lines and commit it. Shared by the draft functions.

    Raises:
        InvoiceExists: rejected by the invoice unique indexes.
    """
    invoice.total = lines_total(invoice.lines)
    db.add(invoice)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise InvoiceExists("An invoice for this period already exists")
    db.refresh(invoice)
    return invoice


def draft_calendar_invoice(db: Session, payer_id: int, at: datetime, settings) -> Invoice | None:
    """The payer's invoice for the calendar month around `at`: their billable sessions that started
    that month (all attendees), plus their billable invoice items issued that month. None if there's
    nothing to bill.

    Both are bounded by the month, so nothing from another month is swept in. An item released by a
    void stays in its own month and waits for that month to be drafted again."""
    tz = ZoneInfo(settings.business_timezone)
    start, end = _month_bounds(at, tz)
    materialize_past(db, settings, BookingSeries.payer_id == payer_id)  # billing reads rows only
    lines = _calendar_lines(db, payer_id, start, end, tz)
    if not lines:
        return None
    invoice = Invoice(payer_id=payer_id, period_start=start, period_end=end, lines=lines)
    return _save(db, invoice)


def _calendar_lines(db: Session, payer_id: int, start: datetime, end: datetime, tz: ZoneInfo,
                    invoice_id: int | None = None) -> list[InvoiceLine]:
    """The lines a calendar invoice for [start, end) gets, unsaved. Shared by the draft and the diff,
    so the two can't disagree. `invoice_id`: count what's already on that draft as available."""
    # Unbilled sessions that started this month
    booking_query = select(Booking).where(
        billable_filter(invoice_id),
        Booking.payer_id == payer_id,
        Booking.start >= start,
        Booking.start < end,
    ).order_by(Booking.start)
    bookings = db.scalars(booking_query).all()

    # Unbilled invoice items issued this month
    item_query = select(InvoiceItem).where(
        billable_item_filter(invoice_id),
        InvoiceItem.payer_id == payer_id,
        InvoiceItem.issued_at >= start,
        InvoiceItem.issued_at < end,
    ).order_by(InvoiceItem.issued_at)
    items = db.scalars(item_query).all()

    # One line per session (unpriced: amount None) and per invoice item
    session_lines = [
        _booking_line(booking, booking_amount(booking), tz)
        for booking in bookings
    ]
    item_lines = [_item_line(item) for item in items]
    return session_lines + item_lines


def draft_subscription_invoice(db: Session, enrollment: Enrollment, at: datetime, settings) -> Invoice:
    """The enrollment's invoice for the cycle around `at`. Fee ahead, usage behind:
    - this cycle's fee
    - the previous cycle's sessions, priced against its allowance
    - invoice items for this client issued in the previous cycle (payer-level ones go on the calendar invoice)

    Usage is bounded by the previous cycle, so nothing older is swept in. The first cycle has no
    previous one, so it's the fee alone.

    The cycle starting at `ended_at` is the final invoice: no fee, just the last cycle's usage.
    Always drafted, even with nothing on it: it's what marks the subscription done.

    Raises:
        ValueError: the cycle isn't inside the enrollment (or its final one), or hasn't started yet.
        InvoiceExists: this cycle is already invoiced.
    """
    tz = ZoneInfo(settings.business_timezone)
    start, end = _cycle_bounds(enrollment, at, tz)

    started_at = enrollment.started_at
    ended_at = enrollment.ended_at
    if start < started_at or (ended_at is not None and start > ended_at):
        raise ValueError("That date isn't inside this subscription")
    if start > datetime.now(UTC):
        raise ValueError("This cycle hasn't started yet")

    materialize_past(db, settings, BookingSeries.attendee_id == enrollment.contact_id)  # billing reads materialized sessions (db rows) only
    invoice = Invoice(
        payer_id=enrollment.payer_id or enrollment.contact_id,
        subscription_enrollment_id=enrollment.id,
        period_start=start,
        period_end=end,
        lines=_subscription_lines(db, enrollment, start, end, tz),
    )
    return _save(db, invoice)


def _subscription_lines(db: Session, enrollment: Enrollment, start: datetime, end: datetime, tz: ZoneInfo,
                        invoice_id: int | None = None) -> list[InvoiceLine]:
    """The lines the cycle [start, end)'s invoice gets, unsaved: this cycle's fee (none on the final
    invoice), then the previous cycle's sessions and invoice items. Shared by the draft and the diff.
    `invoice_id`: count what's already on that draft as available."""
    started_at = enrollment.started_at
    ended_at = enrollment.ended_at
    is_final = ended_at is not None and start == ended_at

    # The previous cycle's usage, priced on the rate that cycle ran on. None on the first cycle.
    payer_id = enrollment.payer_id or enrollment.contact_id
    allocated = []
    items = []
    late = []
    if start != started_at:
        usage_start, usage_end = _cycle_bounds(enrollment, start - timedelta(microseconds=1), tz)
        session_query = _usage_sessions(enrollment, usage_start, usage_end, invoice_id).order_by(Booking.start)
        sessions = db.scalars(session_query).all()
        allocated = allocate_subscription_minutes(sessions, enrollment.rate_on(usage_start))
        late = _late_sessions(db, enrollment, usage_start, tz, invoice_id)

        # Invoice items issued in the previous cycle
        item_query = select(InvoiceItem).where(
            _item_unbilled_or_on(invoice_id),      # not billed yet, or on this draft
            InvoiceItem.payer_id == payer_id,      # this payer's
            InvoiceItem.issued_at >= usage_start,  # inside the previous cycle
            InvoiceItem.issued_at < usage_end,
            InvoiceItem.covering_enrollment.has(Enrollment.id == enrollment.id),  # for this client, issued during this enrollment
        ).order_by(InvoiceItem.issued_at)
        items = db.scalars(item_query).all()

    # Fee for this cycle, on the rate it starts on. None on the final invoice.
    lines = []
    if not is_final:
        client = enrollment.contact
        fee_dates = f"{start.astimezone(tz):%b %-d} – {end.astimezone(tz):%b %-d}"
        lines.append(InvoiceLine(
            enrollment_id=enrollment.id,
            description=f"{client.first_name} {client.last_name} — subscription {fee_dates}",
            amount=enrollment.rate_on(start).amount,
        ))
    # Then the previous cycle's sessions and any pending items.
    for session, amount, _ in allocated:
        lines.append(_booking_line(session, amount, tz))
    for item in items:
        lines.append(_item_line(item))
    # Late sessions: an extra line each, outside the allowance, at their charge (unpriced until set)
    for session in late:
        line = _booking_line(session, session.charge, tz)
        line.description += " (late)"
        lines.append(line)
    return lines


def _late_sessions(db: Session, enrollment: Enrollment, before: datetime, tz: ZoneInfo,
                   invoice_id: int | None = None) -> list[Booking]:
    """The enrollment's unbilled sessions from cycles before `before` whose invoice is already
    finalized, so their own invoice can't take them any more. Oldest first."""
    # Cycles whose invoice is finalized (a draft would take its own; a voided one is redrafted by hand)
    finalized_query = select(Invoice.period_start).where(
        Invoice.subscription_enrollment_id == enrollment.id,
        Invoice.status == "finalized",
    )
    finalized = set(db.scalars(finalized_query))

    candidates = _usage_sessions(enrollment, enrollment.started_at, before, invoice_id).order_by(Booking.start)
    late = []
    for session in db.scalars(candidates):
        _, billed_by = _cycle_bounds(enrollment, session.start, tz)  # the cycle whose invoice bills its usage
        if billed_by in finalized:
            late.append(session)
    return late


def is_late_line(db: Session, invoice: Invoice, line: InvoiceLine, settings) -> bool:
    """A session line on a subscription invoice from before the cycle it bills: added late."""
    if invoice.subscription_enrollment_id is None or line.booking_start is None:
        return False
    enrollment = db.get(Enrollment, invoice.subscription_enrollment_id)
    tz = ZoneInfo(settings.business_timezone)
    usage_start, _ = _cycle_bounds(enrollment, invoice.period_start - timedelta(microseconds=1), tz)
    return line.booking_start < usage_start


def retotal(db: Session, invoice: Invoice) -> None:
    """Sum the lines onto the invoice. Expires the collection first: deleting a child doesn't remove
    it from the parent's loaded list, so summing straight after a release counts rows that are
    already gone — which silently left the total at its pre-release figure."""
    db.flush()
    db.expire(invoice, ["lines"])
    invoice.total = lines_total(invoice.lines)


def set_invoice_lines(
        db: Session, invoice: Invoice, settings, booking_ids: list[int], item_ids: list[int],
    ) -> None:
    """Make the invoice's booking and item lines exactly these. Dropped ones are deleted, so their
    sources are billable again; new ones get a line; unchanged ones keep their adjustments. The fee
    line is never touched.

    Raises:
        ValueError: the bookings on a subscription invoice changed, or a new pick isn't this
            payer's, can't be billed here, or has no price.
    """
    tz = ZoneInfo(settings.business_timezone)
    current_bookings = {l.booking_id for l in invoice.lines if l.booking_id is not None}
    current_items = {l.invoice_item_id for l in invoice.lines if l.invoice_item_id is not None}

    # Subscription bookings are priced against each other, so they can't be picked by hand.
    # Corrections go in as a charge or credit.
    if invoice.subscription_enrollment_id is not None and set(booking_ids) != current_bookings:
        raise ValueError("A subscription invoice's sessions can't be changed. Add an invoice item instead.")

    # Drop lines no longer wanted.
    for line in list(invoice.lines):
        dropped_booking = line.booking_id is not None and line.booking_id not in booking_ids
        dropped_item = line.invoice_item_id is not None and line.invoice_item_id not in item_ids
        if dropped_booking or dropped_item:
            invoice.lines.remove(line)

    # Add new bookings.
    new_booking_ids = set(booking_ids) - current_bookings
    if new_booking_ids:
        booking_query = select(Booking).where(
            billable_filter(),
            Booking.payer_id == invoice.payer_id,
            Booking.id.in_(new_booking_ids),
        )
        bookings = db.scalars(booking_query).all()
        if len(bookings) != len(new_booking_ids):
            raise ValueError("One or more sessions aren't this payer's, or can't be billed")
        for booking in bookings:
            amount = booking_amount(booking)  # None: unpriced, still added
            invoice.lines.append(_booking_line(booking, amount, tz))

    # Add new items.
    new_item_ids = set(item_ids) - current_items
    if new_item_ids:
        item_query = select(InvoiceItem).where(
            billable_item_filter(),
            InvoiceItem.payer_id == invoice.payer_id,
            InvoiceItem.id.in_(new_item_ids),
        )
        items = db.scalars(item_query).all()
        if len(items) != len(new_item_ids):
            raise ValueError("One or more invoice items aren't this payer's, or can't be billed")
        for item in items:
            invoice.lines.append(_item_line(item))

    retotal(db, invoice)


# ── drift: a draft against its sources ──────────────────────────────────────

@dataclass
class DraftDiff:
    """How a draft differs from what drafting it fresh would give now.
    - changed: (line on the draft, the line it would be now), same source
    - gone: lines whose source the draft wouldn't take any more (or that has been deleted)
    - new: unsaved lines a fresh draft would add. Period invoices only."""
    changed: list[tuple[InvoiceLine, InvoiceLine]] = field(default_factory=list)
    gone: list[InvoiceLine] = field(default_factory=list)
    new: list[InvoiceLine] = field(default_factory=list)

    @property
    def is_clean(self) -> bool:
        return not (self.changed or self.gone or self.new)


def _source_key(line: InvoiceLine) -> tuple[str, int] | None:
    """What a line bills, as a key to match on. None once its source is gone."""
    if line.booking_id is not None:
        return ("booking", line.booking_id)
    if line.invoice_item_id is not None:
        return ("item", line.invoice_item_id)
    if line.enrollment_id is not None:
        return ("fee", line.enrollment_id)
    return None


def _snapshot(line: InvoiceLine) -> tuple:
    """The parts of a line that come from its source. Losing or gaining a price counts as changed."""
    amount = None if line.amount is None else money(line.amount)
    return (amount, line.description, line.booking_start, line.booking_end)


def _expected_lines(db: Session, invoice: Invoice, tz: ZoneInfo) -> list[InvoiceLine]:
    """What drafting this invoice fresh would give now, unsaved."""
    if invoice.subscription_enrollment_id is not None:
        enrollment = db.get(Enrollment, invoice.subscription_enrollment_id)
        return _subscription_lines(db, enrollment, invoice.period_start, invoice.period_end, tz, invoice.id)
    if invoice.period_start is not None:
        return _calendar_lines(db, invoice.payer_id, invoice.period_start, invoice.period_end, tz, invoice.id)

    # Ad hoc: no period, so nothing new. Just what's on it, if it's still billable here.
    booking_ids = [l.booking_id for l in invoice.lines if l.booking_id is not None]
    item_ids = [l.invoice_item_id for l in invoice.lines if l.invoice_item_id is not None]
    bookings = db.scalars(select(Booking).where(
        billable_filter(invoice.id), Booking.payer_id == invoice.payer_id, Booking.id.in_(booking_ids),
    )).all()
    items = db.scalars(select(InvoiceItem).where(
        billable_item_filter(invoice.id), InvoiceItem.payer_id == invoice.payer_id, InvoiceItem.id.in_(item_ids),
    )).all()
    # One line per session still on it (unpriced: amount None) and per invoice item
    session_lines = [
        _booking_line(booking, booking_amount(booking), tz)
        for booking in bookings
    ]
    item_lines = [_item_line(item) for item in items]
    return session_lines + item_lines


def draft_diff(db: Session, invoice: Invoice, settings) -> DraftDiff:
    """Compare a draft with what drafting it fresh would give now. Built from the same line builders
    as the drafts, so the check and the draft can't disagree. Read-only."""
    tz = ZoneInfo(settings.business_timezone)
    expected = {_source_key(line): line for line in _expected_lines(db, invoice, tz)}

    diff = DraftDiff()
    for line in invoice.lines:
        key = _source_key(line)
        if key is None or key not in expected:
            diff.gone.append(line)  # source deleted, or the draft wouldn't take it any more
            continue
        now = expected.pop(key)
        if _snapshot(line) != _snapshot(now):
            diff.changed.append((line, now))
    diff.new = list(expected.values())  # ad hoc never has any left over
    return diff


def apply_diff(db: Session, invoice: Invoice, diff: DraftDiff) -> None:
    """Make a draft match its sources: drop gone lines, re-snapshot changed ones (their adjustment
    goes too: it was a correction to the old numbers), add new ones. Unchanged lines are untouched."""
    # Drop what the draft wouldn't take any more
    for line in diff.gone:
        invoice.lines.remove(line)
    # Re-snapshot what changed
    for line, now in diff.changed:
        line.amount, line.description = now.amount, now.description
        line.booking_start, line.booking_end = now.booking_start, now.booking_end
        line.adjustment_amount = line.adjustment_percent = None
    # Add what's new
    invoice.lines.extend(diff.new)
    retotal(db, invoice)


# ── missed: unbilled things whose period is already invoiced ────────────────

@dataclass
class Missed:
    """Past unbilled sessions and invoice items whose period already has an invoice (any status),
    plus started cycles with no invoice. Everything a void released lands here."""
    calendar_sessions: list[Booking]
    calendar_items: list[InvoiceItem]
    subscription_sessions: list[Booking]
    subscription_items: list[InvoiceItem]
    cycles: list[tuple[int, datetime]]

    @property
    def count(self) -> int:
        return (len(self.calendar_sessions) + len(self.calendar_items) + len(self.subscription_sessions)
                + len(self.subscription_items) + len(self.cycles))


def _month_start(column, tz_name: str):
    """SQL: the 1st of the business-time month a timestamp falls in, as UTC."""
    local = func.timezone(tz_name, column)          # UTC -> business wall clock
    first = func.date_trunc("month", local)         # back to the 1st, midnight
    return func.timezone(tz_name, first)            # wall clock -> UTC


def _calendar_invoiced(payer_id, period_start):
    """SQL: the payer has a calendar invoice (any status) for the period starting here."""
    return select(Invoice.id).where(
        Invoice.payer_id == payer_id,                  # this payer's
        Invoice.subscription_enrollment_id.is_(None),  # calendar, not subscription
        Invoice.period_start == period_start,          # this month (ad hoc's is null, never matches)
    ).exists()


def missed(db: Session, settings) -> Missed:
    """Everything that should have been billed and wasn't. Read-only."""
    tz_name = settings.business_timezone
    tz = ZoneInfo(tz_name)
    now = datetime.now(UTC)

    # Calendar sessions whose month is already invoiced
    calendar_sessions = db.scalars(select(Booking).where(
        billable_filter(),                                    # unbilled, past, not subscription, billable status
        _calendar_invoiced(                            # the payer's invoice for that month exists
            Booking.payer_id,
            _month_start(Booking.start, tz_name),
        ),
    ).order_by(Booking.start)).all()

    # Calendar invoice items whose month is already invoiced
    calendar_items = db.scalars(select(InvoiceItem).where(
        billable_item_filter(),                               # unbilled, not subscription
        InvoiceItem.issued_at < now,                   # already issued
        _calendar_invoiced(                            # the payer's invoice for that month exists
            InvoiceItem.payer_id,
            _month_start(InvoiceItem.issued_at, tz_name),
        ),
    ).order_by(InvoiceItem.issued_at)).all()

    # Subscription sessions, filtered by cycle below
    sessions = db.scalars(select(Booking).where(
        ~Booking.invoice_line.has(),                         # unbilled
        Booking.start < now,                                 # already happened
        Booking.covering_enrollment.has(is_subscription()),  # on a subscription at the time
        Booking.status != "rescheduled",                     # not rescheduled away
    ).order_by(Booking.start)).all()

    # Subscription invoice items, filtered by cycle below
    items = db.scalars(select(InvoiceItem).where(
        ~InvoiceItem.invoice_line.has(),                         # unbilled
        InvoiceItem.issued_at < now,                             # already issued
        InvoiceItem.covering_enrollment.has(is_subscription()),  # on a subscription when issued
    ).order_by(InvoiceItem.issued_at)).all()

    # Every subscription cycle already invoiced, as (enrollment, cycle start)
    invoiced = set(db.execute(select(Invoice.subscription_enrollment_id, Invoice.period_start).where(
        Invoice.subscription_enrollment_id.isnot(None),  # subscription invoices (voided included)
    )).tuples())

    def usage_invoiced(enrollment: Enrollment, at: datetime) -> bool:
        # A cycle's usage is billed on the next cycle's invoice
        _, next_cycle_start = _cycle_bounds(enrollment, at, tz)
        return (enrollment.id, next_cycle_start) in invoiced

# Keep the subscription sessions whose billing cycle was already invoiced (means it was missed)
    subscription_sessions = [s for s in sessions if usage_invoiced(s.covering_enrollment, s.start)]

    # Same for invoice items, by issued_at
    subscription_items = [i for i in items if usage_invoiced(i.covering_enrollment, i.issued_at)]

    # Started cycles with no invoice at all
    cycles = due_subscription_cycles(db, settings)

    return Missed(
        calendar_sessions=list(calendar_sessions),
        calendar_items=list(calendar_items),
        subscription_sessions=subscription_sessions,
        subscription_items=subscription_items,
        cycles=cycles,
    )
