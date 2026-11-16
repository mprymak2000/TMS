"""Turning bookings and charges into invoices.

A booking or item is billed when a line points at it. Bookings and items know nothing about
invoicing; unique indexes on the lines stop anything being billed twice. Lines are snapshots, made
once and never re-derived; a source changing afterwards doesn't touch them.

One question routes every past booking: was the attendee on a subscription stint when it started?

    yes  -> that stint's subscription invoice, one per cycle (anniversary of started_at): the fee,
            plus each booking priced against the included minutes, then overage
    no   -> the payer's calendar invoice for that month (all attendees), or ad hoc,
            priced charge ?? (covering stint ? its rate : link price)

Items with an attendee route the same way, dated at `created`; payer-level items go on the payer's
first invoice of either kind. Billing is past-only. Periods are worked out in business time and
stored as UTC.
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from models import Booking, Enrollment, Invoice, InvoiceItem, InvoiceLine, Price


def money(value) -> Decimal:
    """Money columns are Decimal; quantities (hours, a form amount) arrive as float. Via str(), so
    1.5 doesn't arrive as 1.4999..."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def _sqlite_utc(dt: datetime) -> datetime:
    """SQLite (tests) hands back naive datetimes; everything here is stored UTC. Same guard as
    booking_utils. A no-op on Postgres."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _minutes(start: datetime, end: datetime) -> int:
    return round((_sqlite_utc(end) - _sqlite_utc(start)).total_seconds() / 60)


def resolve_price(db: Session, amount: float, unit: str) -> Price:
    """The live Price row for this amount+unit, created if it doesn't exist yet. Dedup is what lets
    clients on the same price share a row, so one UPDATE can move them all."""
    amount = money(amount)
    price = db.query(Price).filter(
        Price.amount == amount, Price.unit == unit, Price.archived_at.is_(None),
    ).first()
    if price is None:
        price = Price(amount=amount, unit=unit)
        db.add(price)
        db.flush()
    return price


def _by_unit(price: Price, start: datetime, end: datetime) -> Decimal:
    if price.unit == "per_hour":
        return round(price.amount * _minutes(start, end) / 60, 2)
    return price.amount


def booking_amount(booking: Booking) -> Decimal | None:
    """charge ?? (covering stint ? its rate : link price). None means unpriced."""
    if booking.charge is not None:
        return booking.charge
    if booking.covering_stint is not None:
        return _by_unit(booking.covering_stint.rate, booking.start, booking.end)
    return None if booking.price is None else _by_unit(booking.price, booking.start, booking.end)


def line_charged_amount(line: InvoiceLine) -> Decimal:
    """What a line actually costs — amount plus whichever adjustment is set, never both."""
    if line.adjustment_amount is not None:
        return line.amount + line.adjustment_amount
    if line.adjustment_percent is not None:
        return line.amount * (1 - line.adjustment_percent / 100)
    return line.amount


def allocate_subscription_minutes(sessions: list[Booking], included_minutes: int | None, overage_rate: Price | None):
    """Sessions in date order -> (session, amount, overage_minutes) for each.

    Each session uses up allowance until it runs out; the one crossing the limit splits into a
    covered part and an overage part. A charged session bills its charge and uses none of it.
    No rollover: callers pass one month at a time.
    """
    if included_minutes is None:
        raise ValueError("This subscription has no included time set")
    left = included_minutes
    result = []
    for session in sessions:
        if session.charge is not None:
            result.append((session, session.charge, 0))
            continue
        minutes = _minutes(session.start, session.end)
        covered = min(minutes, left)
        left -= covered
        over = minutes - covered
        if over and overage_rate is None:
            raise ValueError("This subscription is over its included time but has no overage rate")
        amount = round(overage_rate.amount * over / 60, 2) if over else Decimal("0.00")
        result.append((session, amount, over))
    return result


def billable():
    """SQL: what the per-session path can bill. No line yet, already happened, attendee not on a
    subscription at the time, and it either went ahead or carries a charge (a late-cancel fee)."""
    return and_(
        ~Booking.invoice_line.has(),
        Booking.start < datetime.now(UTC),
        ~Booking.covering_stint.has(Enrollment.rate.has(Price.unit == "per_month")),
        or_(Booking.status == "confirmed", Booking.charge.isnot(None)),
    )


def billable_item():
    """SQL: what the non-subscription path can bill. No line yet, and not for an attendee who was on
    a subscription when it was recorded (those go on the subscription invoice)."""
    return and_(
        ~InvoiceItem.invoice_line.has(),
        ~InvoiceItem.covering_stint.has(Enrollment.rate.has(Price.unit == "per_month")),
    )


def _month_bounds(at: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The calendar month around `at`: local midnight on the 1st up to the next 1st, as UTC."""
    local = at.astimezone(tz)
    month_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_end = month_start + relativedelta(months=1)
    return month_start.astimezone(UTC), month_end.astimezone(UTC)


def _cycle_bounds(stint: Enrollment, at: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The subscription cycle around `at`, counted in whole months from started_at, as UTC. The
    31st falls on the last day of shorter months."""
    anchor = _sqlite_utc(stint.started_at).astimezone(tz)
    local = at.astimezone(tz)
    months = (local.year - anchor.year) * 12 + (local.month - anchor.month)
    if anchor + relativedelta(months=months) > local:
        months -= 1  # the anchor's day hasn't come round yet this month
    cycle_start = anchor + relativedelta(months=months)
    cycle_end = anchor + relativedelta(months=months + 1)
    return cycle_start.astimezone(UTC), cycle_end.astimezone(UTC)


def calendar_payers(db: Session, at: datetime, settings) -> set[int]:
    """Payers with something for the calendar invoice of the month around `at`: a billable booking
    that month, or a billable item. Returns set of payer IDs"""
    tz = ZoneInfo(settings.business_timezone)
    start, end = _month_bounds(at, tz)

    booking_query = select(Booking.payer_id).where(
        billable(),
        Booking.start >= start,
        Booking.start < end,
    ).distinct()
    item_query = select(InvoiceItem.payer_id).where(billable_item()).distinct()

    return set(db.scalars(booking_query)) | set(db.scalars(item_query))


def due_subscription_cycles(db: Session, settings) -> list[tuple[int, datetime]]:
    """(stint id, cycle start) for each subscription whose last full cycle has no invoice yet.
    Voided invoices count, so a void isn't silently redrafted. Counterpart to calendar_payers() for the per-month path."""
    tz = ZoneInfo(settings.business_timezone)
    now = datetime.now(UTC)
    stint_query = select(Enrollment).join(Price, Enrollment.rate_id == Price.id).where(Price.unit == "per_month")

    due = []
    for stint in db.scalars(stint_query):
        # The cycle before the current one.
        current_start, _ = _cycle_bounds(stint, now, tz)
        start, end = _cycle_bounds(stint, current_start - timedelta(microseconds=1), tz)
        ended_at = stint.ended_at and _sqlite_utc(stint.ended_at)
        if start < _sqlite_utc(stint.started_at) or (ended_at is not None and end > ended_at):
            continue  # not inside the stint
        invoiced = db.scalar(select(Invoice.id).where(
            Invoice.subscription_enrollment_id == stint.id,
            Invoice.period_start == start,
        ).limit(1))
        if invoiced is None:
            due.append((stint.id, start))
    return due


def _booking_line(booking: Booking, amount: Decimal, tz: ZoneInfo) -> InvoiceLine:
    """A line for one session, snapshotting its times. The caller prices it."""
    start = _sqlite_utc(booking.start)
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
    invoice.total = round(sum(line_charged_amount(l) for l in invoice.lines), 2)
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
    that month (all attendees), plus any pending items. None if there's nothing to bill."""
    tz = ZoneInfo(settings.business_timezone)
    start, end = _month_bounds(at, tz)

    booking_query = select(Booking).where(
        billable(),
        Booking.payer_id == payer_id,
        Booking.start >= start,
        Booking.start < end,
    ).order_by(Booking.start)
    bookings = db.scalars(booking_query).all()

    item_query = select(InvoiceItem).where(billable_item(), InvoiceItem.payer_id == payer_id)
    items = db.scalars(item_query).all()

    lines = []
    for booking in bookings:
        amount = booking_amount(booking)
        if amount is None:
            continue  # unpriced; stays billable
        lines.append(_booking_line(booking, amount, tz))
    for item in items:
        lines.append(_item_line(item))

    if not lines:
        return None
    invoice = Invoice(payer_id=payer_id, period_start=start, period_end=end, lines=lines)
    return _save(db, invoice)


def draft_subscription_invoice(db: Session, stint: Enrollment, at: datetime, settings) -> Invoice:
    """The stint's invoice for the cycle around `at`: the fee, one line per session in the cycle
    (priced against the allowance), plus the payer's pending items.

    Raises:
        ValueError: the cycle isn't inside the stint, hasn't ended yet, or is already invoiced.
    """
    tz = ZoneInfo(settings.business_timezone)
    start, end = _cycle_bounds(stint, at, tz)

    started_at = _sqlite_utc(stint.started_at)
    ended_at = stint.ended_at and _sqlite_utc(stint.ended_at)
    if start < started_at or (ended_at is not None and end > ended_at):
        raise ValueError("That date isn't inside this subscription")
    if end > datetime.now(UTC):
        raise ValueError("This cycle hasn't ended yet")

    # Confirmed and cancelled both use the allowance; rescheduled-away rows don't.
    session_query = select(Booking).where(
        ~Booking.invoice_line.has(),
        Booking.attendee_id == stint.contact_id,
        Booking.start >= start,
        Booking.start < end,
        Booking.status.in_(("confirmed", "cancelled")),
    ).order_by(Booking.start)
    sessions = db.scalars(session_query).all()

    payer_id = stint.payer_id or stint.contact_id
    # This stint's items, plus payer-level ones.
    item_query = select(InvoiceItem).where(
        ~InvoiceItem.invoice_line.has(),
        InvoiceItem.payer_id == payer_id,
        or_(InvoiceItem.covering_stint.has(Enrollment.id == stint.id), InvoiceItem.attendee_id.is_(None)),
    )
    items = db.scalars(item_query).all()

    client = stint.contact
    lines = [InvoiceLine(
        enrollment_id=stint.id,
        description=f"{client.first_name} {client.last_name} — subscription",
        amount=stint.rate.amount,
    )]
    allocated = allocate_subscription_minutes(sessions, stint.included_minutes, stint.overage_rate)
    for session, amount, _overage_minutes in allocated:
        lines.append(_booking_line(session, amount, tz))
    for item in items:
        lines.append(_item_line(item))

    invoice = Invoice(
        payer_id=payer_id,
        subscription_enrollment_id=stint.id,
        period_start=start,
        period_end=end,
        lines=lines,
    )
    return _save(db, invoice)


def retotal(db: Session, invoice: Invoice) -> None:
    """Sum the lines onto the invoice. Expires the collection first: deleting a child doesn't remove
    it from the parent's loaded list, so summing straight after a release counts rows that are
    already gone — which silently left the total at its pre-release figure."""
    db.flush()
    db.expire(invoice, ["lines"])
    invoice.total = round(sum(line_charged_amount(l) for l in invoice.lines), 2)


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
        raise ValueError("A subscription invoice's sessions can't be changed. Add a charge or credit instead.")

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
            billable(),
            Booking.payer_id == invoice.payer_id,
            Booking.id.in_(new_booking_ids),
        )
        bookings = db.scalars(booking_query).all()
        if len(bookings) != len(new_booking_ids):
            raise ValueError("One or more sessions aren't this payer's, or can't be billed")
        for booking in bookings:
            amount = booking_amount(booking)
            if amount is None:
                raise ValueError("One or more sessions have no price")
            invoice.lines.append(_booking_line(booking, amount, tz))

    # Add new items.
    new_item_ids = set(item_ids) - current_items
    if new_item_ids:
        item_query = select(InvoiceItem).where(
            billable_item(),
            InvoiceItem.payer_id == invoice.payer_id,
            InvoiceItem.id.in_(new_item_ids),
        )
        items = db.scalars(item_query).all()
        if len(items) != len(new_item_ids):
            raise ValueError("One or more charges aren't this payer's, or can't be billed")
        for item in items:
            invoice.lines.append(_item_line(item))

    retotal(db, invoice)
