import os
import sys

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.dirname(__file__))

from database import Base, get_db
from main import app
from models import Settings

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
