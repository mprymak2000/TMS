from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from billing import billable_item
from database import get_db
from models import Contact, Invoice, InvoiceItem, InvoiceLine
from schemas import InvoiceItemInput, InvoiceItemResponse

router = APIRouter(prefix="/invoice-items", tags=["invoice-items"])


@router.post("/", response_model=InvoiceItemResponse, status_code=201)
def create_item(body: InvoiceItemInput, db: Session = Depends(get_db)):
    """A charge with nothing to hang off — materials, a goodwill credit. Billed by the draft for the
    period its `issued_at` falls in: the attendee's subscription cycle if they're on one then, else
    the payer's calendar month. No attendee: whichever of the payer's period drafts covering that
    date runs first."""
    for contact_id in {body.payer_id, body.attendee_id} - {None}:
        if db.get(Contact, contact_id) is None:
            raise HTTPException(status_code=404, detail="Contact not found")
    item = InvoiceItem(**body.model_dump(exclude_none=True))  # no issued_at → server default (now)
    db.add(item)
    db.commit()
    db.refresh(item)
    return item


@router.get("/", response_model=list[InvoiceItemResponse])
def list_items(
    payer_id: int | None = Query(default=None),
    billable: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """billable=true: what the invoice pickers can add (no line yet, not a subscription item)."""
    query = db.query(InvoiceItem)
    if payer_id is not None:
        query = query.filter(InvoiceItem.payer_id == payer_id)
    if billable:
        query = query.filter(billable_item())
    return query.order_by(InvoiceItem.issued_at.desc()).all()


@router.delete("/{item_id}", response_model=InvoiceItemResponse)
def delete_item(item_id: int, db: Session = Depends(get_db)):
    """Refused only while it's on a finalized invoice. 
    On an invoice draft, the line loses its pointer (ondelete set null) and it's flagged as gone (same as a deleted session).
    Voided invoices aren't real billing activity, items/sessions are released, so it doesn't block this delete
    """
    # Locked first, then the invoice's status read fresh: finalize locks the same row, so the two
    # run one after the other
    item = db.query(InvoiceItem).filter(InvoiceItem.id == item_id).with_for_update().first()
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    status = db.scalar(
        select(Invoice.status)
        .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
        .where(InvoiceLine.invoice_item_id == item.id)
    )
    if status == "finalized":
        raise HTTPException(status_code=409, detail="On a finalized invoice. Void it first")
    response = InvoiceItemResponse.model_validate(item)
    db.delete(item)
    db.commit()
    return response
