import os
import sys
from datetime import UTC, datetime, time, timedelta
from uuid import uuid4

import pytest
from dateutil.relativedelta import relativedelta
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(__file__))

from database import Base, get_db
from main import app
from models import Booking, BookingLink, BookingLinkAvailability, BookingSeries, Schedule, ScheduleDay, Settings

# Tests run on Postgres, the same database as production, in their own database so they never touch
# real data. Docker must be up.
# - Database: created if missing (new machine, CI, after `docker compose down -v`), otherwise reused
# - Tables: dropped and recreated every pytest run, so model changes need no reset
# - Rows: emptied after every test
TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL", "postgresql+psycopg2://postgres:password@localhost:5432/tms_test")

engine = create_engine(TEST_DATABASE_URL)
TestingSessionLocal = sessionmaker(bind=engine)


def _create_test_database():
    """Create the test database if it's missing (e.g. after `docker compose down -v`)."""
    url = make_url(TEST_DATABASE_URL)
    server = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with server.connect() as conn:
        exists = conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :name"), {"name": url.database})
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    server.dispose()


@pytest.fixture(scope="session", autouse=True)
def _schema():
    """Fresh tables once per run, so a model change is picked up without a manual reset."""
    _create_test_database()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield


@pytest.fixture
def client():
    # Seed the required Settings singleton. Tests use UTC so schedule/busy times align.
    # DST-specific tests call _set_business_tz(db, "America/New_York") to override.
    with TestingSessionLocal() as s:
        s.add(Settings(id=1, business_timezone="UTC"))
        s.commit()

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db

    yield TestClient(app)

    app.dependency_overrides.clear()
    # Empty every table between tests; ids restart at 1
    tables = ", ".join(f'"{table.name}"' for table in Base.metadata.sorted_tables)
    with engine.begin() as conn:
        conn.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))


@pytest.fixture
def payer(client):
    return client.post("/contacts/", json={
        "first_name": "Pat", "last_name": "Payer", "email": "pat@example.com",
    }).json()


@pytest.fixture
def tutor(client):
    return client.post("/tutors/", json={
        "first_name": "T", "last_name": "T", "pay_rate": 0, "calendar_id": "cal@example.com",
    }).json()


@pytest.fixture
def link(client, tutor):
    """A link at $80 a session, built as rows. The all-day schedule is only there so a reschedule
    passes the slot check."""
    rate = client.post("/rates/", json={"name": "Session", "amount": 80, "unit": "per_session"}).json()
    with TestingSessionLocal() as db:
        row = BookingLink(slug=f"s-{uuid4().hex[:8]}", duration_minutes=60, rate_id=rate["id"])
        schedule = Schedule(tutor_id=tutor["id"], name="All day", is_default=True, timezone="UTC")
        db.add_all([row, schedule])
        db.flush()
        for day in range(7):
            db.add(ScheduleDay(schedule_id=schedule.id, day_of_week=day, start_time=time(0, 0), end_time=time(23, 59)))
        db.add(BookingLinkAvailability(booking_link_id=row.id, tutor_id=tutor["id"], schedule_id=schedule.id))
        db.commit()
        return {"id": row.id, "rate_id": rate["id"]}


@pytest.fixture
def virtual_series(link, tutor, payer):
    """A weekly indefinite series from the 1st of last month with no occurrence rows, as if the
    extend job never ran. `past`: how many of its occurrences have started by now."""
    now = datetime.now(UTC)
    first = (now.replace(day=1) - relativedelta(months=1)).replace(hour=10, minute=0, second=0, microsecond=0)
    with TestingSessionLocal() as db:
        series = BookingSeries(
            tutor_id=tutor["id"], booking_link_id=link["id"], rate_id=link["rate_id"],
            payer_id=payer["id"], attendee_id=payer["id"],
            dtstart=first.replace(tzinfo=None), dtend=first.replace(tzinfo=None) + timedelta(hours=1),  # naive; tests run in UTC
            google_event_id=f"evt-{uuid4().hex[:8]}",
        )
        db.add(series)
        db.commit()
        past = sum(1 for week in range(10) if first + timedelta(weeks=week) < now)
        return {"id": series.id, "public_id": series.public_id, "past": past}


def series_rows(series_id, start=None, end=None):
    """A series' occurrence rows, optionally those starting in [start, end)."""
    with TestingSessionLocal() as db:
        query = db.query(Booking).filter(Booking.series_id == series_id)
        if start is not None:
            query = query.filter(Booking.start >= start, Booking.start < end)
        return query.all()


@pytest.fixture
def setup(client):
    # Identity first, then enrollment: enrollment is a rate on a contact, not a person of its own.
    contact = client.post("/contacts/", json={
        "first_name": "Student",
        "last_name": "Test",
        "email": "student@example.com",
    }).json()
    rate = client.post("/rates/", json={
        "name": "Hourly",
        "amount": 50,
        "unit": "per_hour",   # what Lesson's fee math assumes
    }).json()
    # The 1st of this month: the earliest date that isn't in a closed month.
    from datetime import UTC, datetime
    month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    enrollment = client.post("/enrollments/", json={
        "contact_id": contact["id"],
        "rate_id": rate["id"],
        "started_at": month_start.isoformat(),
    }).json()
    tutor = client.post("/tutors/", json={
        "first_name": "Tutor",
        "last_name": "Test",
        "pay_rate": 30,
    }).json()
    lesson = {
        "enrollment_id": enrollment["id"],
        "tutor_id": tutor["id"],
        "date": "2024-01-01"
    }
    return enrollment, tutor, lesson


@pytest.fixture
def setup_update(setup):
    enrollment, tutor, lesson = setup
    return enrollment, tutor, {**lesson, "pay_status": False}
