from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session, joinedload

from billing import (
    DraftDiff, InvoiceExists, apply_diff, calendar_payers, draft_calendar_invoice, draft_diff,
    draft_subscription_invoice, is_late_line, missed, money, retotal, set_invoice_lines,
)
from booking_utils import materialize_past, resolve_ref
from database import get_db, get_settings
from models import Booking, BookingSeries, Contact, Enrollment, Invoice, InvoiceItem, InvoiceLine
from schemas import (
    AdHocInvoiceCreate, CalendarInvoicesCreate, DiffChange, DiffLine, InvoiceDiffResponse,
    InvoiceLineAdjustmentInput, InvoiceLinePriceInput, InvoicePagedResponse, InvoicePaymentUpdate, InvoiceRefreshResponse,
    InvoiceResponse, InvoiceLinesUpdate, InvoiceStatusUpdate, MissedCycle, MissedResponse,
    SubscriptionInvoiceCreate,
)

router = APIRouter(prefix="/invoices", tags=["invoices"])

# draft -> finalized -> void. No going back: a finalized invoice is a record of what the client was
# told, so a mistake is voided and the period drafted again. Payment isn't a status transition — see
# update_payment.
_NEXT_STATUS = {
    "draft": {"finalized"},  # a draft was never issued: delete it, don't void it
    "finalized": {"void"},
    "void": set(),
}


def _editable_invoice(public_id: str, db: Session, lock: bool = False) -> Invoice:
    """Drafts only. Once finalised, the lines are what the client was told they owe, so a mistake is
    voided and drafted again rather than edited underneath them.
    `lock`: hold the row until commit, so two refreshes or a refresh and a finalize can't interleave."""
    query = db.query(Invoice).filter(Invoice.public_id == public_id)
    if lock:
        query = query.with_for_update()
    invoice = query.first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if invoice.status != "draft":
        raise HTTPException(status_code=409, detail="Only a draft invoice can be edited")
    return invoice


def _resolve_booking_refs(refs: list[str], db: Session, settings) -> list[int]:
    """Refs to internal ids, materializing any not-yet-real series occurrence on the way — the
    write-intent moment for a virtual occurrence is being put on an invoice, same as reschedule or
    cancel is for the others. Not committed here; the caller's own commit covers it."""
    return [resolve_ref(ref, db, settings).id for ref in refs]


def _allocate_invoice_number(db: Session, year: int) -> str:
    """Next INV-{year}-{seq:04d}. Locked so two finalizes at once can't collide."""
    prefix = f"INV-{year}-"
    highest = (
        db.query(Invoice)
        .filter(Invoice.number.like(f"{prefix}%"))
        .order_by(Invoice.number.desc())
        .with_for_update()
        .first()
    )
    seq = int(highest.number.removeprefix(prefix)) + 1 if highest else 1
    return f"{prefix}{seq:04d}"


@router.get("/", response_model=InvoicePagedResponse)
def get_invoices(
    payer_id: int | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    """Page numbers rather than a cursor, same call as the client roster: a short list that shows a
    total and gets jumped around, not a feed scrolled to the end."""
    # The response reads payer_name and lines, so preload both — otherwise each invoice costs two
    # more queries at serialize time.
    query = db.query(Invoice).options(
        joinedload(Invoice.payer),
        # lines -> booking as well: each line exposes its booking's ref, which is a query per line
        # otherwise, times every invoice on the page.
        joinedload(Invoice.lines).joinedload(InvoiceLine.booking),
    )
    if payer_id is not None:
        query = query.filter(Invoice.payer_id == payer_id)
    if status is not None:
        query = query.filter(Invoice.status == status)

    total = query.count()
    invoices = (
        # Newest first by when it was drawn up. Ordering on period_start instead would strand every
        # ad-hoc invoice at one end of the list, since those have no period at all.
        query.order_by(Invoice.created.desc(), Invoice.id.desc())
        .offset((page - 1) * page_size).limit(page_size).all()
    )
    return InvoicePagedResponse(items=invoices, total=total)


def _diff_line(line: InvoiceLine) -> DiffLine:
    return DiffLine(
        line_id=line.id, description=line.description, amount=line.amount,
        booking_start=line.booking_start, booking_end=line.booking_end,
    )


def _diff_response(diff: DraftDiff) -> InvoiceDiffResponse:
    changed = [
        DiffChange(
            line_id=line.id, was=_diff_line(line), now=_diff_line(now),
            drops_adjustment=line.adjustment_amount is not None or line.adjustment_percent is not None,
        )
        for line, now in diff.changed
    ]
    return InvoiceDiffResponse(
        changed=changed,
        gone=[_diff_line(line) for line in diff.gone],
        new=[_diff_line(line) for line in diff.new],
        is_clean=diff.is_clean,
    )


# Before /{public_id}, or "missed" matches as an invoice id
@router.get("/missed", response_model=MissedResponse)
def get_missed(db: Session = Depends(get_db), settings=Depends(get_settings)):
    """Unbilled past sessions and invoice items whose period is already invoiced, plus started
    cycles with no invoice."""
    result = missed(db, settings)
    return MissedResponse(
        calendar_sessions=result.calendar_sessions,
        calendar_items=result.calendar_items,
        subscription_sessions=result.subscription_sessions,
        subscription_items=result.subscription_items,
        cycles=[MissedCycle(enrollment_id=e, cycle_start=c) for e, c in result.cycles],
        count=result.count,
    )


@router.get("/{public_id}", response_model=InvoiceResponse)
def get_invoice(public_id: str, db: Session = Depends(get_db), settings=Depends(get_settings)):
    """A draft comes with its diff: what Refresh would change."""
    invoice = db.query(Invoice).filter(Invoice.public_id == public_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    response = InvoiceResponse.model_validate(invoice)
    if invoice.status == "draft":
        response.diff = _diff_response(draft_diff(db, invoice, settings))
    return response


@router.post("/calendar", response_model=list[InvoiceResponse], status_code=201)
def draft_calendar_invoices(
    body: CalendarInvoicesCreate,
    db: Session = Depends(get_db),
    settings=Depends(get_settings),
):
    """Draft the calendar invoices for the cycle around `cycle`, the same as the monthly job. Unlike
    the job, it works on a cycle whose invoice was voided.
    payer_ids narrows to a specific set; omitted, everyone with something to bill that cycle.
    A payer who already has a live one is skipped. One commit each, so one bad payer doesn't roll
    back the rest."""
    payer_ids = body.payer_ids
    if payer_ids is None:
        materialize_past(db, settings)  # rows first: calendar_payers reads rows only
        db.commit()
        payer_ids = calendar_payers(db, body.cycle, settings)

    invoices = []
    for payer_id in payer_ids:
        try:
            invoice = draft_calendar_invoice(db, payer_id, body.cycle, settings)
        except InvoiceExists:
            continue
        if invoice is not None:
            invoices.append(invoice)
    return invoices


@router.post("/subscription", response_model=InvoiceResponse, status_code=201)
def draft_subscription(
    body: SubscriptionInvoiceCreate,
    db: Session = Depends(get_db),
    settings=Depends(get_settings),
):
    """Draft one subscription cycle's invoice by hand, the same as the daily job. Unlike the job,
    it works on a cycle whose invoice was voided. A live invoice for the cycle is a 409."""
    enrollment = db.get(Enrollment, body.enrollment_id)
    if enrollment is None:
        raise HTTPException(status_code=404, detail="Enrollment not found")
    if enrollment.unit != "per_month":
        raise HTTPException(status_code=409, detail="Only a subscription has cycles to draft")
    try:
        return draft_subscription_invoice(db, enrollment, body.cycle, settings)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except InvoiceExists:
        raise HTTPException(status_code=409, detail="This cycle already has an invoice")


@router.post("/", response_model=InvoiceResponse, status_code=201)
def create_ad_hoc(
    body: AdHocInvoiceCreate,
    db: Session = Depends(get_db),
    settings=Depends(get_settings),
):
    """An ad-hoc draft for one payer, no period. Starts empty, this endpoint intializes; sessions and invoice items are added
    after, with PUT /{id}/lines. Finalize refuses it while it's still empty."""
    if db.get(Contact, body.payer_id) is None:
        raise HTTPException(status_code=404, detail="Payer not found")
    materialize_past(db, settings, BookingSeries.payer_id == body.payer_id)  # guards against past recurrent sessions that somehow weren't materialized as rows. should be a no-op if the daily scheduled job is runs as intended
    invoice = Invoice(payer_id=body.payer_id)
    db.add(invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


@router.post("/{public_id}/refresh", response_model=InvoiceRefreshResponse)
def refresh(public_id: str, db: Session = Depends(get_db), settings=Depends(get_settings)):
    """Make a draft match its sources (the whole diff, nothing picked). Returns the invoice and what
    was applied, including which lines lost an adjustment."""
    invoice = _editable_invoice(public_id, db, lock=True)
    diff = draft_diff(db, invoice, settings)
    applied = _diff_response(diff)  # read before applying: it describes the old lines
    apply_diff(db, invoice, diff)
    db.commit()
    db.refresh(invoice)
    return InvoiceRefreshResponse(invoice=InvoiceResponse.model_validate(invoice), applied=applied)


@router.put("/{public_id}/status", response_model=InvoiceResponse)
def update_status(
    public_id: str, body: InvoiceStatusUpdate, db: Session = Depends(get_db), settings=Depends(get_settings),
):
    """A verb subroute because it isn't a field write: only some transitions are legal, and
    finalizing stamps `sent_at`. Payment is a separate axis — see update_payment.

    Finalize locks the invoice and its sessions, then refuses unless the draft matches its sources,
    so nothing stale goes out even if it changed after it was loaded."""
    # Locked until commit: a refresh or a second finalize waits
    invoice = db.query(Invoice).filter(Invoice.public_id == public_id).with_for_update().first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if body.status not in _NEXT_STATUS[invoice.status]:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot move an invoice from {invoice.status} to {body.status}",
        )

    if body.status == "finalized":
        # Lock its sessions and invoice items, so none changes between the check and the commit.
        # Their write paths lock the same rows before checking, so they wait for this.
        booking_ids = [line.booking_id for line in invoice.lines if line.booking_id is not None]
        item_ids = [line.invoice_item_id for line in invoice.lines if line.invoice_item_id is not None]
        db.query(Booking).filter(Booking.id.in_(booking_ids)).with_for_update().populate_existing().all()
        db.query(InvoiceItem).filter(InvoiceItem.id.in_(item_ids)).with_for_update().populate_existing().all()
        if invoice.period_start is None and not invoice.lines:  # ad hoc starts empty
            raise HTTPException(status_code=409, detail="Add at least one session or invoice item first")
        unpriced = sum(1 for line in invoice.lines if line.amount is None)
        if unpriced:
            raise HTTPException(status_code=409, detail=f"{unpriced} line(s) need a price first")
        if not draft_diff(db, invoice, settings).is_clean:
            raise HTTPException(status_code=409, detail="This draft is out of date with its sessions. Refresh it first")

    invoice.status = body.status
    if body.status == "finalized":
        now = datetime.now(UTC)
        invoice.sent_at = now
        invoice.number = _allocate_invoice_number(db, now.year)
        # Copy the payer as billed, so a rename never changes an issued invoice
        invoice.billed_to_name = f"{invoice.payer.first_name} {invoice.payer.last_name}"
        invoice.billed_to_email = invoice.payer.email
    if body.status == "void":
        # Release the lines so their sources can be billed again
        for line in invoice.lines:
            line.booking_id = None
            line.invoice_item_id = None
            line.enrollment_id = None
    db.commit()
    db.refresh(invoice)
    return invoice


@router.put("/{public_id}/payment", response_model=InvoiceResponse)
def update_payment(public_id: str, body: InvoicePaymentUpdate, db: Session = Depends(get_db)):
    """Money received, independent of the document's own state. A draft has nothing to be paid for
    yet, so this requires the invoice to be finalized first; voided is left reachable, since
    correcting a payment record on a voided invoice is still a legitimate admin action."""
    invoice = db.query(Invoice).filter(Invoice.public_id == public_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if invoice.status == "draft":
        raise HTTPException(status_code=409, detail="A draft invoice has nothing to be paid")

    invoice.payment_status = body.payment_status
    invoice.paid_at = datetime.now(UTC) if body.payment_status == "paid" else None
    db.commit()
    db.refresh(invoice)
    return invoice



# ── lines ────────────────────────────────────────────────────────────────────
@router.put("/{public_id}/lines", response_model=InvoiceResponse)
def update_lines(public_id: str, body: InvoiceLinesUpdate, db: Session = Depends(get_db), settings=Depends(get_settings)):
    """Set the draft's picked lines in one call. The picker sends the full set it ended up with, not
    a delta. Lines that stay keep their adjustments; the subscription fee isn't part of this set."""
    invoice = _editable_invoice(public_id, db)
    booking_ids = _resolve_booking_refs(body.booking_ids, db, settings)
    try:
        set_invoice_lines(db, invoice, settings, booking_ids, body.item_ids)
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    db.commit()
    db.refresh(invoice)
    return invoice


@router.put("/{public_id}/lines/{line_id}", response_model=InvoiceResponse)
def update_line(public_id: str, line_id: int, body: InvoiceLineAdjustmentInput, db: Session = Depends(get_db)):
    """Set or clear a line's correction. Writes straight onto the line's own adjustment_amount/
    adjustment_percent — amount itself is never touched, so this is always undoable by sending both
    fields null."""
    invoice = _editable_invoice(public_id, db)
    line = next((l for l in invoice.lines if l.id == line_id), None)
    if line is None:
        raise HTTPException(status_code=404, detail="Line not found on this invoice")
    setting_one = body.adjustment_amount is not None or body.adjustment_percent is not None
    if line.amount is None and setting_one:
        raise HTTPException(status_code=409, detail="This line has no price to adjust. Set its price first")

    # Decimal, not the float Pydantic parsed — the arithmetic below mixes it with amount.
    line.adjustment_amount = None if body.adjustment_amount is None else money(body.adjustment_amount)
    line.adjustment_percent = None if body.adjustment_percent is None else money(body.adjustment_percent)
    retotal(db, invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


@router.put("/{public_id}/lines/{line_id}/price", response_model=InvoiceResponse)
def set_line_price(
    public_id: str, line_id: int, body: InvoiceLinePriceInput, db: Session = Depends(get_db), settings=Depends(get_settings),
):
    """Set a session line's price, whether it had one or not. Writes the session's charge too, so the
    line and its session agree and a redraft gives the same price. Drops the line's adjustment, which
    was a correction to the old price. Calendar and ad hoc session lines, and late session lines on a
    subscription invoice (outside the allowance, so they need their own price)."""
    invoice = _editable_invoice(public_id, db)
    line = next((l for l in invoice.lines if l.id == line_id), None)
    if line is None:
        raise HTTPException(status_code=404, detail="Line not found on this invoice")
    if line.booking_id is None:
        raise HTTPException(status_code=409, detail="Only a session line's price can be set")
    if invoice.subscription_enrollment_id is not None and not is_late_line(db, invoice, line, settings):
        raise HTTPException(
            status_code=409,
            detail="A subscription session is priced by the fee. Use an adjustment or an invoice item",
        )

    # Locked like every write to a billed session (see _require_not_finalized)
    booking = db.query(Booking).filter(Booking.id == line.booking_id).with_for_update().one()
    price = money(body.price)
    booking.charge = price
    line.amount = price
    line.adjustment_amount = line.adjustment_percent = None
    retotal(db, invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


@router.delete("/{public_id}/lines/{line_id}", response_model=InvoiceResponse)
def delete_line(public_id: str, line_id: int, db: Session = Depends(get_db)):
    """Remove a line. Whatever it billed is billable again."""
    invoice = _editable_invoice(public_id, db)
    line = next((l for l in invoice.lines if l.id == line_id), None)
    if line is None:
        raise HTTPException(status_code=404, detail="Line not found on this invoice")
    # On a subscription invoice only charges come off; the fee and sessions are fixed.
    if invoice.subscription_enrollment_id is not None and line.invoice_item_id is None:
        raise HTTPException(
            status_code=409,
            detail="Only charges can be removed from a subscription invoice. Add a credit instead.",
        )

    invoice.lines.remove(line)
    retotal(db, invoice)
    db.commit()
    db.refresh(invoice)
    return invoice


@router.delete("/{public_id}", response_model=InvoiceResponse)
def delete_invoice(public_id: str, db: Session = Depends(get_db)):
    """Drafts only — a draft is just a calculation nobody has seen. Once it's sent it's void, never
    deleted, so the numbering has no holes in it."""
    invoice = db.query(Invoice).filter(Invoice.public_id == public_id).first()
    if not invoice:
        raise HTTPException(status_code=404, detail="Invoice not found")
    if invoice.status != "draft":
        raise HTTPException(status_code=409, detail="Only a draft can be deleted; void it instead")
    response = InvoiceResponse.model_validate(invoice)
    db.delete(invoice)
    db.commit()
    return response
