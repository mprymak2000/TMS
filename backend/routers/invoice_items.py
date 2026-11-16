from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from billing import billable_item
from database import get_db
from models import InvoiceItem
from schemas import InvoiceItemInput, InvoiceItemResponse

router = APIRouter(prefix="/invoice-items", tags=["invoice-items"])


@router.post("/", response_model=InvoiceItemResponse, status_code=201)
def create_item(body: InvoiceItemInput, db: Session = Depends(get_db)):
    """A charge with nothing to hang off — materials, a goodwill credit. With an attendee it lands on
    their next invoice (subscription if they're on one, else calendar); without one, on the payer's
    next invoice of either kind."""
    item = InvoiceItem(**body.model_dump())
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
    return query.order_by(InvoiceItem.created.desc()).all()


@router.delete("/{item_id}", response_model=InvoiceItemResponse)
def delete_item(item_id: int, db: Session = Depends(get_db)):
    """Unbilled only — once a line points at it, it's that invoice's history."""
    item = db.query(InvoiceItem).filter(InvoiceItem.id == item_id).first()
    if item is None:
        raise HTTPException(status_code=404, detail="Item not found")
    if item.invoice_line is not None:
        raise HTTPException(status_code=409, detail="Already on an invoice")
    response = InvoiceItemResponse.model_validate(item)
    db.delete(item)
    db.commit()
    return response
