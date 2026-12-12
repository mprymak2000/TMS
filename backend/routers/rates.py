"""What the business sells. A custom rate for one client is just another rate, born archived.
Amounts never change: a price hike makes a new rate (see the enrollments router), so the only edits
here are the name and archiving."""
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from database import get_db
from models import Rate
from schemas import RateCreate, RateResponse, RateUpdate

router = APIRouter(prefix="/rates", tags=["rates"])

NAME_TAKEN = "A live rate already has that name"


def _get_rate(db: Session, rate_id: int) -> Rate:
    rate = db.get(Rate, rate_id)
    if rate is None:
        raise HTTPException(status_code=404, detail="Rate not found")
    return rate


def _commit_name(db: Session) -> None:
    """Commit, turning a clash on the live-name index into a 409."""
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=NAME_TAKEN)


@router.get("/", response_model=list[RateResponse])
def get_rates(
    include_archived: bool = Query(default=False),
    db: Session = Depends(get_db),
):
    """Rates still offered. Archived ones only when asked for."""
    query = db.query(Rate)
    if not include_archived:
        query = query.filter(Rate.archived_at.is_(None))
    return query.order_by(Rate.name, Rate.unit, Rate.amount).all()


@router.post("/", response_model=RateResponse, status_code=201)
def create_rate(rate_in: RateCreate, db: Session = Depends(get_db)):
    rate = Rate(**rate_in.model_dump())
    db.add(rate)
    _commit_name(db)
    db.refresh(rate)
    return rate


@router.put("/{rate_id}", response_model=RateResponse)
def update_rate(rate_id: int, rate_in: RateUpdate, db: Session = Depends(get_db)):
    """Rename. A rename is a correction, so it reaches everyone on the rate."""
    rate = _get_rate(db, rate_id)
    rate.name = rate_in.name
    _commit_name(db)
    db.refresh(rate)
    return rate


@router.post("/{rate_id}/archive", response_model=RateResponse)
def archive_rate(rate_id: int, db: Session = Depends(get_db)):
    """No longer offered for new sign-ups or links. Anyone already on it keeps it."""
    rate = _get_rate(db, rate_id)
    if rate.archived_at is not None:
        raise HTTPException(status_code=409, detail="This rate is already archived")
    rate.archived_at = datetime.now(UTC)
    db.commit()
    db.refresh(rate)
    return rate


@router.post("/{rate_id}/unarchive", response_model=RateResponse)
def unarchive_rate(rate_id: int, db: Session = Depends(get_db)):
    """Offer it again. Refused if a live rate has taken its name since."""
    rate = _get_rate(db, rate_id)
    if rate.archived_at is None:
        raise HTTPException(status_code=409, detail="This rate isn't archived")
    rate.archived_at = None
    _commit_name(db)
    db.refresh(rate)
    return rate
