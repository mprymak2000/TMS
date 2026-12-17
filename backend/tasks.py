import logging
import os
import procrastinate
from sqlalchemy.orm import joinedload
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo
from database import SessionLocal
from models import Booking, BookingSeries, Enrollment, EnrollmentRate, Lesson, Rate, Settings
from billing import (
    InvoiceExists, calendar_payers, draft_calendar_invoice, draft_subscription_invoice,
    due_subscription_cycles, money,
)
from booking_utils import _ensure_occurrence, active_series_filter, indefinite_series_filter, is_series_active, materialize_past, series_step

# Strip SQLAlchemy dialect prefix (+psycopg2) — psycopg3 expects plain postgresql://
_dsn = os.getenv("DATABASE_URL", "").replace("+psycopg2", "")

# App is the central Procrastinate registry.
# connector: PsycopgConnector is async psycopg3 — required for running the worker.
#   (SQLAlchemyPsycopg2Connector is the alternative for deferring jobs inside FastAPI
#    transactions, but can't run the worker. We'll add that later for emails.)
# import_paths: tells the worker where to find task definitions on startup.
app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(conninfo=_dsn),
    import_paths=["tasks"],
)


# @app.task registers the function as a Procrastinate task.
# @app.periodic wraps it with a cron schedule — the worker inserts a job row at 2am daily.
# timestamp: Unix timestamp of when the job was scheduled, injected by Procrastinate.
#
# DESIGN: polling chosen over chained triggers for simplicity.
# extend_all_series (cron) fans out one extend_single_series job per active indefinite series.
# Each job is independently tracked and retried by Procrastinate — full visibility per series.
# Steady state: 1 upcoming row per series.
#
# FUTURE — chained trigger (more elegant, revisit at scale):
#   After _ensure_occurrence creates row N, defer a job to fire at row N's end time
#   (run_at=booking.end). That job creates row N+1 and defers itself again. Wrap both
#   ops in one DB transaction via SQLAlchemyPsycopg2Connector so occurrence exists ↔
#   next link is scheduled (transactional outbox). Keep this polling job as safety net.
@app.periodic(cron="0 2 * * *")
@app.task
def extend_all_series(timestamp: int):
    """Daily: fan out one extend_single_series job per active indefinite series."""
    db = SessionLocal()
    try:
        settings = db.query(Settings).filter(Settings.id == 1).first()
        if settings is None:
            raise RuntimeError("Settings row not found")
        today = datetime.now(ZoneInfo(settings.business_timezone)).date()
        series_list = db.query(BookingSeries).filter(
            active_series_filter(),
            indefinite_series_filter(),
        ).all()
        for series in series_list:
            # .defer() inserts a row into procrastinate_jobs — the worker picks it up and
            # calls extend_single_series(series_id=...) in a separate execution.
            extend_single_series.defer(series_id=series.id)
    except Exception:
        logging.exception("extend_all_series failed")
        raise
    finally:
        db.close()


# @app.task without @app.periodic — not scheduled directly, only deferred by extend_all_series.
# series_id: injected by Procrastinate from the job row kwargs.
@app.task
def extend_single_series(series_id: int):
    """Make every past occurrence of an active indefinite series a row, and keep one upcoming one."""
    db = SessionLocal()
    try:
        settings = db.query(Settings).filter(Settings.id == 1).first()
        if settings is None:
            raise RuntimeError("Settings row not found")
        tz = ZoneInfo(settings.business_timezone)

        series = db.query(BookingSeries).filter(BookingSeries.id == series_id).first()
        if series is None:
            logging.warning(f"extend_single_series: series {series_id} not found")
            return
        # Enqueued when the series was active - may have been cancelled/closed since (a real
        # race, since jobs sit queued before a worker picks them up). Expected, not an error:
        # return cleanly rather than let _ensure_occurrence's ValueError trigger a retry loop
        # that would just hit the same permanent state forever.
        today = datetime.now(tz).date()
        if not is_series_active(series, db):
            return

        # Catch up first: in the event past recurring sessions (series) were somehow not materialized,
        # create them now. This is a no-op if all past occurrences already exist (idempotent)
        materialize_past(db, settings, BookingSeries.id == series.id)

        # Same race as above, different cause: the series' tutor may have gone inactive since this
        # job was enqueued. Don't attach new future occurrences to a tutor no longer taking them.
        # Past ones still happened, so the catch-up above runs regardless.
        if not series.tutor.is_active:
            db.commit()
            return

        has_future = (
            db.query(Booking)
            .filter(
                Booking.series_id == series.id,
                Booking.status == "confirmed",
                Booking.start > datetime.now(UTC),
            )
            .first()
        )
        latest = (
            db.query(Booking)
            .filter(Booking.series_id == series.id)
            .order_by(Booking.start.desc())
            .first()
        )
        # Then the next upcoming one, unless one is already there
        if not has_future and latest is not None:
            next_date = latest.start.astimezone(tz).date() + series_step(series)
            next_start_utc = datetime.combine(next_date, series.dtstart.time(), tzinfo=tz).astimezone(UTC)
            _ensure_occurrence(series, next_start_utc, db, settings)
        db.commit()
    except Exception:
        logging.exception(f"extend_single_series: failed for series {series_id}")
        db.rollback()
        raise
    finally:
        db.close()


@app.periodic(cron="0 6 * * 0")
@app.task
def draft_lessons(timestamp: int):
    """Sunday 6am: create draft Lesson rows for past confirmed bookings that have no lesson yet."""
    # TODO: review before enabling — verify fee/payout defaults and idempotency
    db = SessionLocal()
    try:
        settings = db.query(Settings).filter(Settings.id == 1).first()
        if settings is None:
            logging.error("draft_lessons: Settings row not found")
            return
        tz = ZoneInfo(settings.business_timezone)

        # Bookings that should become a lesson. Hourly enrollments only: a subscription has no hrs x rate.
        bookings = (
            db.query(Booking)
            .options(
                joinedload(Booking.covering_enrollment),  # preload the enrollment (its rates come with it)
                joinedload(Booking.tutor),                # and the tutor, for the payout
            )
            .filter(
                Booking.status == "confirmed",          # took place
                Booking.start <= datetime.now(UTC),     # already started
                ~Booking.lesson.has(),                  # no lesson yet
                Booking.covering_enrollment.has(        # attendee was enrolled at the time
                    Enrollment.rates.any(EnrollmentRate.rate.has(Rate.unit == "per_hour"))  # at an hourly rate
                ),
            )
            .all()
        )

        for booking in bookings:
            hrs = (booking.end - booking.start).total_seconds() / 3600
            enrollment = booking.covering_enrollment
            tutor = booking.tutor
            db.add(Lesson(
                booking_id=booking.id,
                enrollment_id=enrollment.id,
                tutor_id=booking.tutor_id,
                date=booking.start.astimezone(tz).date(),
                hrs=hrs,
                fee=money(hrs) * enrollment.rate_on(booking.start).amount,  # the rate that day
                tutor_payout=money(hrs) * tutor.pay_rate,
            ))
        db.commit()
        logging.info(f"draft_lessons: created {len(bookings)} lesson(s)")
    except Exception:
        logging.exception("draft_lessons failed")
        db.rollback()
        raise
    finally:
        db.close()


def _automation_settings(db, job: str):
    """Settings, or None if billing automation is off (logged)."""
    settings = db.query(Settings).filter(Settings.id == 1).first()
    if settings is None:
        logging.error(f"{job}: Settings row not found")
        return None
    if not settings.billing_automation_enabled:
        logging.info(f"{job}: billing automation disabled, skipping")
        return None
    return settings


# Invoice jobs fan out one job per payer or enrollment, same as extend_all_series: one failure doesn't
# block everyone after it, and each retries on its own. Drafts only; finalizing stays a human action.

@app.periodic(cron="0 3 1 * *")
@app.task
def draft_all_calendar_invoices(timestamp: int):
    """3am on the 1st: one job per payer with something to bill last month."""
    db = SessionLocal()
    try:
        settings = _automation_settings(db, "draft_all_calendar_invoices")
        if settings is None:
            return
        last_month = datetime.now(UTC) - timedelta(days=1)
        materialize_past(db, settings)  # rows first: calendar_payers reads rows only
        db.commit()
        payer_ids = calendar_payers(db, last_month, settings, skip_invoiced=True)
        for payer_id in payer_ids:
            # ISO string: job kwargs have to be JSON.
            draft_one_calendar_invoice.defer(payer_id=payer_id, at=last_month.isoformat())
        logging.info(f"draft_all_calendar_invoices: deferred {len(payer_ids)} payer(s)")
    finally:
        db.close()


@app.task
def draft_one_calendar_invoice(payer_id: int, at: str):
    """One payer's calendar invoice. Safe to rerun: one that already exists is skipped."""
    db = SessionLocal()
    try:
        settings = db.query(Settings).filter(Settings.id == 1).first()
        invoice = draft_calendar_invoice(db, payer_id, datetime.fromisoformat(at), settings)
        if invoice is None:
            logging.info(f"draft_one_calendar_invoice: nothing to bill for payer {payer_id}")
        else:
            logging.info(f"draft_one_calendar_invoice: drafted {invoice.public_id} for payer {payer_id}")
    except InvoiceExists:
        logging.info(f"draft_one_calendar_invoice: payer {payer_id} already has one")
    finally:
        db.close()


@app.periodic(cron="0 3 * * *")
@app.task
def draft_all_subscription_invoices(timestamp: int):
    """3am daily: one job per subscription cycle that has started with no invoice yet (fee ahead,
    last cycle's usage behind), plus final usage-only invoices for ended subscriptions."""
    db = SessionLocal()
    try:
        settings = _automation_settings(db, "draft_all_subscription_invoices")
        if settings is None:
            return
        due = due_subscription_cycles(db, settings)
        for enrollment_id, start in due:
            draft_one_subscription_invoice.defer(enrollment_id=enrollment_id, at=start.isoformat())
        logging.info(f"draft_all_subscription_invoices: deferred {len(due)} cycle(s)")
    finally:
        db.close()


@app.task
def draft_one_subscription_invoice(enrollment_id: int, at: str):
    """One subscription cycle's invoice. Safe to rerun: one that already exists is skipped."""
    db = SessionLocal()
    try:
        settings = db.query(Settings).filter(Settings.id == 1).first()
        enrollment = db.get(Enrollment, enrollment_id)
        invoice = draft_subscription_invoice(db, enrollment, datetime.fromisoformat(at), settings)
        logging.info(f"draft_one_subscription_invoice: drafted {invoice.public_id} for enrollment {enrollment_id}")
    except InvoiceExists:
        logging.info(f"draft_one_subscription_invoice: enrollment {enrollment_id} already has one")
    finally:
        db.close()
