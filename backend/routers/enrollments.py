from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_
from sqlalchemy.orm import Session

from billing import _cycle_bounds, _month_bounds, switch_date
from database import get_db, get_settings
from models import Booking, Contact, Enrollment, EnrollmentRate, Invoice, InvoiceItem, InvoiceLine, Rate, Settings
from schemas import CustomRateCreate, EnrollmentCreate, EnrollmentRateCreate, EnrollmentResponse, EnrollmentUpdate

router = APIRouter(prefix="/enrollments", tags=["enrollments"])


def _pick_rate(db: Session, rate_id: int | None, custom_rate: CustomRateCreate | None) -> Rate:
    """A rate from the list (not archived), or a custom one made now, born archived."""
    if custom_rate is not None:
        rate = Rate(**custom_rate.model_dump(), archived_at=datetime.now(UTC))
        db.add(rate)
        db.flush()  # gives it an id
        return rate
    rate = db.get(Rate, rate_id)
    if rate is None:
        raise HTTPException(status_code=404, detail="Rate not found")
    # Archived means not offered for new sign-ups. Anyone already on it keeps it.
    if rate.archived_at is not None:
        raise HTTPException(status_code=409, detail="This rate is archived")
    return rate


def _utc(dt: datetime) -> datetime:
    """Naive means UTC (SQLite drops tzinfo on read; a body may omit it)."""
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _open_period_start(settings: Settings) -> datetime:
    """Midnight on the 1st of this month, business time, as UTC.
    Earlier months are closed: no enrollment date may be set, moved or deleted before this."""
    this_month, _ = _month_bounds(datetime.now(UTC), ZoneInfo(settings.business_timezone))
    return this_month


def _overlaps(db: Session, contact_id: int, start: datetime, end: datetime | None, exclude_id: int | None = None) -> bool:
    """True if another of this client's enrollments covers any time in [start, end). No end means open."""
    others = (
        db.query(Enrollment)
        .filter(Enrollment.contact_id == contact_id)  # this client's
        .filter(Enrollment.id != exclude_id)          # other than the one being edited
        .filter(or_(Enrollment.ended_at.is_(None), Enrollment.ended_at > start))  # still running after we start
    )
    if end is not None:
        others = others.filter(Enrollment.started_at < end)  # and started before we end
    return db.query(others.exists()).scalar()



def _billed_between(db: Session, contact_id: int, start: datetime, end: datetime | None) -> bool:
    """Checks if any billing activity exists inside [start, end), no end meaning no upper bound. 
    
    True iff billable sessions/items exist on a FINALIZED invoice, due to...
    BUSINESS RULE: only finalized invoices count as real billing activity. A draft shows any changes in its diff; a voided invoice
    is as if the invoice was never made, so its invoice lines are released, and can't block."""
    on_invoice = InvoiceLine.invoice.has(Invoice.status == "finalized")

    bookings = (
        db.query(Booking)
        .filter(Booking.attendee_id == contact_id)     # this client's bookings
        .filter(Booking.start >= start)                # inside the stretch
        .filter(Booking.invoice_line.has(on_invoice))  # on a finalized invoice
    )
    if end is not None:
        bookings = bookings.filter(Booking.start < end)
    if db.query(bookings.exists()).scalar():
        return True

    items = (
        db.query(InvoiceItem)
        .filter(InvoiceItem.attendee_id == contact_id)     # this client's invoice items
        .filter(InvoiceItem.issued_at >= start)            # issued inside the stretch
        .filter(InvoiceItem.invoice_line.has(on_invoice))  # on a finalized invoice
    )
    if end is not None:
        items = items.filter(InvoiceItem.issued_at < end)
    return db.query(items.exists()).scalar()


def _has_subscription_invoice(db: Session, enrollment_id: int) -> bool:
    """True if a finalized subscription invoice bills this enrollment. Catches a fee-only cycle."""
    invoices = db.query(Invoice).filter(
        Invoice.subscription_enrollment_id == enrollment_id,
        Invoice.status == "finalized",
    )
    return db.query(invoices.exists()).scalar()


@router.get("/", response_model=list[EnrollmentResponse])
def get_enrollments(contact_ids: list[int] = Query(default=[]), db: Session = Depends(get_db)):
    """Newest first. No contact_ids means everyone."""
    query = db.query(Enrollment)
    if contact_ids:
        query = query.filter(Enrollment.contact_id.in_(contact_ids))  # just these clients
    return query.order_by(Enrollment.started_at.desc()).all()


@router.post("/", response_model=EnrollmentResponse, status_code=201)
def create_enrollment(
    enrollment_in: EnrollmentCreate, db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
):
    """Enroll a client on a rate. Writes the first rate row, dated at the start."""
    if not db.get(Contact, enrollment_in.contact_id):
        raise HTTPException(status_code=404, detail="Contact not found")
    rate = _pick_rate(db, enrollment_in.rate_id, enrollment_in.custom_rate)
    is_subscription = rate.unit == "per_month"

    # Dates: a subscription starts on the date sent, or now, and only cancel sets its end.
    # Hourly / per session types both.
    if is_subscription:
        if enrollment_in.ended_at is not None:
            raise HTTPException(status_code=422, detail="A subscription's end date is set by cancelling it")
        start = _utc(enrollment_in.started_at) if enrollment_in.started_at else datetime.now(UTC)
        end = None
    else:
        if enrollment_in.started_at is None:
            raise HTTPException(status_code=422, detail="A start date is required")
        start = _utc(enrollment_in.started_at)
        end = _utc(enrollment_in.ended_at) if enrollment_in.ended_at else None

    if start < _open_period_start(settings):
        raise HTTPException(status_code=409, detail="Cannot start an enrollment in a closed billing period")
    # Backup for this month: every session in the new range would now be priced by this enrollment.
    if _billed_between(db, enrollment_in.contact_id, start, end):
        raise HTTPException(status_code=409, detail="Cannot create an enrollment over finalized sessions. Void the invoice first")
    if _overlaps(db, enrollment_in.contact_id, start, end):
        raise HTTPException(status_code=409, detail="Cannot create an enrollment that overlaps another enrollment for this client")
    db_enrollment = Enrollment(
        contact_id=enrollment_in.contact_id,
        started_at=start,
        ended_at=end,
        payer_id=enrollment_in.payer_id,
        rates=[EnrollmentRate(effective_from=start, rate_id=rate.id)],
    )
    db.add(db_enrollment)
    db.commit()
    db.refresh(db_enrollment)
    return db_enrollment


@router.post("/rates", response_model=list[EnrollmentResponse], status_code=201)
def change_rate(
    change_in: EnrollmentRateCreate, db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
):
    """Move one client or many to a rate from a date. Each gets a row at its switch date (monthly:
    the first renewal on or after the date). Never archives anything. One refusal stops the lot."""
    effective_at = _utc(change_in.effective_at)
    tz = ZoneInfo(settings.business_timezone)
    if effective_at < _open_period_start(settings):
        raise HTTPException(status_code=409, detail="Cannot change a rate in a closed billing period")
    rate = _pick_rate(db, change_in.rate_id, change_in.custom_rate)

    # Load the enrollments
    enrollments = db.query(Enrollment).filter(Enrollment.id.in_(change_in.enrollment_ids)).all()
    if len(enrollments) != len(set(change_in.enrollment_ids)):
        raise HTTPException(status_code=404, detail="One or more enrollments were not found")

    for enrollment in enrollments:
        name = f"{enrollment.contact.first_name} {enrollment.contact.last_name}"
        switch = switch_date(enrollment, effective_at, tz)
        end = _utc(enrollment.ended_at) if enrollment.ended_at else None

        # Refuse what the new row would get wrong
        if rate.unit != enrollment.unit:
            raise HTTPException(status_code=422, detail=f"{name} is on a different unit. That needs a new enrollment")
        if end is not None and end <= switch:
            raise HTTPException(status_code=409, detail=f"{name}'s enrollment ends before the change would start")
        if enrollment.rate_on(switch).id == rate.id:
            raise HTTPException(status_code=409, detail=f"{name} is already on this rate then")
        if any(_utc(row.effective_from) > switch for row in enrollment.rates):
            raise HTTPException(status_code=409, detail=f"{name} already has a later rate change. Undo it first")
        if _billed_between(db, enrollment.contact_id, switch, end):
            raise HTTPException(status_code=409, detail=f"{name} has finalized sessions after the switch date. Void the invoice first")
        fee_billed = db.query(Invoice).filter(
            Invoice.subscription_enrollment_id == enrollment.id,  # this subscription's
            Invoice.status == "finalized",                        # drafts just show the new price
            Invoice.period_start >= switch,                       # a cycle on the new rate
        )
        if db.query(fee_billed.exists()).scalar():
            raise HTTPException(status_code=409, detail=f"{name} has a finalized invoice past the switch date. Void it first")

        # Add the row
        first = enrollment.rates[0]
        if switch == _utc(first.effective_from):
            first.rate_id = rate.id  # switches at its start: replace the first rate
        else:
            enrollment.rates.append(EnrollmentRate(effective_from=switch, rate_id=rate.id))

    db.commit()
    for enrollment in enrollments:
        db.refresh(enrollment)
    return enrollments


@router.delete("/{enrollment_id:int}/rates/{row_id:int}", response_model=EnrollmentResponse)
def undo_rate_change(enrollment_id: int, row_id: int, db: Session = Depends(get_db)):
    """Undo a scheduled rate change for one client. Only one that hasn't started."""
    db_enrollment = db.get(Enrollment, enrollment_id)
    if not db_enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    row = next((r for r in db_enrollment.rates if r.id == row_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Rate change not found")
    if row is db_enrollment.rates[0]:
        raise HTTPException(status_code=409, detail="The starting rate can't be removed")
    if _utc(row.effective_from) <= datetime.now(UTC):
        raise HTTPException(status_code=409, detail="This rate change has already started")
    db_enrollment.rates.remove(row)  # delete-orphan removes the row
    db.commit()
    db.refresh(db_enrollment)
    return db_enrollment


@router.put("/{enrollment_id:int}", response_model=EnrollmentResponse)
def update_enrollment(
    enrollment_id: int, enrollment_in: EnrollmentUpdate,
    db: Session = Depends(get_db), settings: Settings = Depends(get_settings),
):
    """Changes the dates only. Moving the start moves the first rate row with it."""
    db_enrollment = db.get(Enrollment, enrollment_id)
    if not db_enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    contact_id = db_enrollment.contact_id
    old_start = _utc(db_enrollment.started_at)
    old_end = _utc(db_enrollment.ended_at) if db_enrollment.ended_at else None

    if db_enrollment.unit == "per_month":
        # Its end is only set by cancel. Its start can change only until it begins. Left out means unchanged.
        if enrollment_in.ended_at is not None:
            raise HTTPException(status_code=422, detail="A subscription's end date is set by cancelling it")
        new_start = _utc(enrollment_in.started_at) if enrollment_in.started_at else old_start
        new_end = old_end
        if new_start != old_start and old_start <= datetime.now(UTC):
            raise HTTPException(status_code=409, detail="Cannot change a subscription's start after it begins")
    else:
        if enrollment_in.started_at is None:
            raise HTTPException(status_code=422, detail="A start date is required")
        new_start = _utc(enrollment_in.started_at)
        new_end = _utc(enrollment_in.ended_at) if enrollment_in.ended_at else None

    # Moving a date hands the time between old and new to a different enrollment (or none).
    # Only those stretches are checked. A None end means no upper bound.
    stretches = []
    if new_start != old_start:
        stretches.append((min(old_start, new_start), max(old_start, new_start)))
    if new_end != old_end:
        if old_end is None:
            stretches.append((new_end, None))  # was open, now ends: from the new end onward
        elif new_end is None:
            stretches.append((old_end, None))  # had an end, now open: from the old end onward
        else:
            stretches.append((min(old_end, new_end), max(old_end, new_end)))  # both set: between them

    for stretch_start, stretch_end in stretches:
        # Closed months are never rewritten.
        if stretch_start < _open_period_start(settings):
            raise HTTPException(status_code=409, detail="Cannot change enrollment dates in a closed billing period")
        # Backup for this month.
        if _billed_between(db, contact_id, stretch_start, stretch_end):
            raise HTTPException(status_code=409, detail="Cannot move enrollment dates over finalized sessions. Void the invoice first")

    if _overlaps(db, contact_id, new_start, new_end, exclude_id=enrollment_id):
        raise HTTPException(status_code=409, detail="Cannot edit enrollment range that overlaps another enrollment for this client")

    # Moving the start while a rate change is scheduled
    if new_start != old_start and len(db_enrollment.rates) > 1:
        next_change = _utc(db_enrollment.rates[1].effective_from)
        # Monthly: renewals count from the start, so the change would land mid-month
        # Hourly: starting on or after the change would put the old rate after the new one
        if db_enrollment.unit == "per_month" or new_start >= next_change:
            raise HTTPException(status_code=409, detail="Undo the scheduled rate change before moving the start")

    db_enrollment.started_at = new_start
    db_enrollment.rates[0].effective_from = new_start  # first rate starts with the enrollment
    db_enrollment.ended_at = new_end
    db.commit()
    db.refresh(db_enrollment)
    return db_enrollment


@router.post("/{enrollment_id:int}/cancel", response_model=EnrollmentResponse)
def cancel_enrollment(enrollment_id: int, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    """Ends a subscription at its next renewal date. One that hasn't started is deleted instead.
    Hourly ends by editing the end date."""
    db_enrollment = db.get(Enrollment, enrollment_id)
    if not db_enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    if db_enrollment.unit != "per_month":
        raise HTTPException(status_code=409, detail="Only a subscription can be cancelled")
    now = datetime.now(UTC)
    # Not started: it covers no time and can't have invoices, so it just never happens.
    if _utc(db_enrollment.started_at) > now:
        response = EnrollmentResponse.model_validate(db_enrollment)  # read before the row is gone
        db.delete(db_enrollment)
        db.commit()
        return response
    # Covers already cancelled and already ended.
    if db_enrollment.ended_at is not None:
        raise HTTPException(status_code=409, detail="This subscription already has an end date")
    _, renewal = _cycle_bounds(db_enrollment, now, ZoneInfo(settings.business_timezone))
    db_enrollment.ended_at = renewal
    db.commit()
    db.refresh(db_enrollment)
    return db_enrollment


@router.post("/{enrollment_id:int}/uncancel", response_model=EnrollmentResponse)
def uncancel_enrollment(enrollment_id: int, db: Session = Depends(get_db)):
    """Clears a subscription's end while it's still ahead. Scheduled price changes past the old end
    apply again. Hourly clears its end by editing it."""
    db_enrollment = db.get(Enrollment, enrollment_id)
    if not db_enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    if db_enrollment.unit != "per_month":
        raise HTTPException(status_code=409, detail="Only a subscription can be uncancelled")
    if db_enrollment.ended_at is None:
        raise HTTPException(status_code=409, detail="This subscription isn't cancelled")
    if _utc(db_enrollment.ended_at) <= datetime.now(UTC):
        raise HTTPException(status_code=409, detail="This subscription has already ended")

    # Uncancelling gives back everything from the end date onward. Nothing else may sit there.
    old_end = _utc(db_enrollment.ended_at)
    if _overlaps(db, db_enrollment.contact_id, old_end, None, exclude_id=enrollment_id):
        raise HTTPException(status_code=409, detail="Cannot uncancel: another enrollment for this client starts after it")
    # Backup: that stretch is in the future, so nothing there should be invoiced.
    if _billed_between(db, db_enrollment.contact_id, old_end, None):
        raise HTTPException(status_code=409, detail="Cannot uncancel over finalized sessions")

    db_enrollment.ended_at = None
    db.commit()
    db.refresh(db_enrollment)
    return db_enrollment


@router.delete("/{enrollment_id:int}", response_model=EnrollmentResponse)
def delete_enrollment(enrollment_id: int, db: Session = Depends(get_db), settings: Settings = Depends(get_settings)):
    """For mistakes: one with nothing finalized. Someone who left gets an ended_at instead.
    Its subscription drafts go with it; voided invoices keep their copy and lose the pointer."""
    db_enrollment = db.get(Enrollment, enrollment_id)
    if not db_enrollment:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    # Deleting rewrites its whole range. Closed months are never rewritten.
    if _utc(db_enrollment.started_at) < _open_period_start(settings):
        raise HTTPException(status_code=409, detail="Can't delete: this enrollment reaches into a closed billing period.")
    if _billed_between(db, db_enrollment.contact_id, db_enrollment.started_at, db_enrollment.ended_at):
        raise HTTPException(status_code=409, detail="Can't delete: sessions in this enrollment are on a finalized invoice.")
    if _has_subscription_invoice(db, enrollment_id):
        raise HTTPException(status_code=409, detail="Can't delete: this subscription has a finalized invoice.")
    # Lessons record a fee and payout against it, same as an invoice. Lessons may be removed from the
    # app; this guard goes with them.
    if db_enrollment.lessons:
        raise HTTPException(status_code=409, detail="Can't delete: this enrollment has lessons.")
    response = EnrollmentResponse.model_validate(db_enrollment)  # read before the row is gone
    # Its subscription drafts bill nothing without it
    drafts = db.query(Invoice).filter(
        Invoice.subscription_enrollment_id == enrollment_id,
        Invoice.status == "draft",
    )
    for draft in drafts:
        db.delete(draft)
    db.delete(db_enrollment)
    db.commit()
    return response
