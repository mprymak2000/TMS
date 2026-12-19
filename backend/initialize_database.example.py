import requests
import psycopg2
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo
from dateutil.relativedelta import relativedelta

API = "http://localhost:8000"
DB_URL = "postgresql://postgres:password@localhost:5432/tms"

# Template only — replace with your real data in a local, gitignored initialize_database.py.
# Identity and enrollment are separate rows: the name and email make a Contact, the rate and dates
# make the Enrollment that bills them.
students = [
    {"first_name": "Jane", "last_name": "Doe", "email": "jane.doe@example.com", "phone": "555-0100",
     "rate": 50, "rate_unit": "per_hour", "started_at": "2026-01-01T05:00:00Z"},
    {"first_name": "John", "last_name": "Smith", "email": "john.smith@example.com", "phone": "555-0101",
     "rate": 50, "rate_unit": "per_hour", "started_at": "2025-01-01T05:00:00Z"},
]

tutors = [
    {"first_name": "Your", "last_name": "Name", "pay_rate": 0, "is_active": True, "calendar_id": "your-email@example.com", "check_calendar_conflicts": True},
]

conn = psycopg2.connect(DB_URL)
cur = conn.cursor()
cur.execute("""
    TRUNCATE TABLE
        invoice_lines, invoices, invoice_items,
        booking_requests, bookings, booking_series,
        lessons, booking_link_availability, schedule_days,
        schedules, booking_links, booking_types,
        contact_managers, enrollment_rates, enrollments, rates, contacts, tutors
    RESTART IDENTITY CASCADE;
""")
conn.commit()
print("All tables cleared.")

# Settings (business_timezone) only gets created via GET /settings/'s get-or-create
# logic — nothing else creates this singleton row automatically.
requests.get(f"{API}/settings/")

UNIT_WORDS = {"per_session": "a session", "per_hour": "an hour"}
rate_ids = {}


def rate_id(amount, unit):
    """One named rate per amount and unit, shared by enrollments and links."""
    if (amount, unit) not in rate_ids:
        r = requests.post(f"{API}/rates/", json={"name": f"${amount} {UNIT_WORDS[unit]}", "amount": amount, "unit": unit})
        r.raise_for_status()
        rate_ids[(amount, unit)] = r.json()["id"]
    return rate_ids[(amount, unit)]


# Contacts through the API. Enrollments go in with SQL: their start dates are historical, and the
# API refuses anything before this month (closed billing periods). This is a data migration.
contact_ids = {}     # first name -> contact id, for bookings
enrollment_ids = {}  # first name -> enrollment id, for lessons
for s in students:
    contact = requests.post(f"{API}/contacts/", json={
        "first_name": s["first_name"],
        "last_name": s["last_name"],
        "email": s["email"],
        "phone": s["phone"],
    }).json()
    cur.execute("INSERT INTO enrollments (contact_id, started_at) VALUES (%s, %s) RETURNING id",
                (contact["id"], s["started_at"]))
    enrollment_id = cur.fetchone()[0]
    cur.execute("INSERT INTO enrollment_rates (enrollment_id, effective_from, rate_id) VALUES (%s, %s, %s)",
                (enrollment_id, s["started_at"], rate_id(s["rate"], s["rate_unit"])))
    contact_ids[s["first_name"]] = contact["id"]
    enrollment_ids[s["first_name"]] = enrollment_id
    print("enrolled", s["first_name"], s["last_name"])
conn.commit()
cur.close()
conn.close()

print("\nAll enrollments created\n")

for t in tutors:
    r = requests.post(f"{API}/tutors", json=t)
    print(r.status_code, r.json().get("first_name"), r.json().get("last_name"))

print("\nAll tutors created\n")

tutors_response = requests.get(f"{API}/tutors").json()

weekday_days = [
    {"day_of_week": i, "start_time": "10:30:00", "end_time": "22:00:00"}
    for i in range(5)  # Mon-Fri
]
weekend_days = [
    {"day_of_week": i, "start_time": "10:30:00", "end_time": "14:00:00"}
    for i in range(5, 7)  # Sat-Sun
]
schedule_days = weekday_days + weekend_days

schedule_ids = {}
for t in tutors_response:
    r = requests.post(f"{API}/schedules", json={
        "tutor_id": t["id"],
        "name": "Regular Hours",
        "is_default": True,
        "timezone": "America/New_York",
        "days": schedule_days,
    })
    schedule_ids[t["id"]] = r.json()["id"]
    print(r.status_code, f"Schedule for {t['first_name']}")

print("\nAll schedules created\n")

booking_link_recurring = requests.post(f"{API}/booking_links", json={
    "slug": "tutoring-session",
    "description": "Recurring — books a weekly repeating slot (same tutor, day, and time every week) rather than a single date. Cancellations and reschedules are approved automatically if requested at least 24 hours before the session; requests inside that 24-hour window are held for manual approval instead.",
    "duration_minutes": 90,
    "recurring": True,
    "rate_id": rate_id(100, "per_session"),
    "cancel_mode": "auto_window_request",
    "cancel_notice_minutes": 1440,
    "reschedule_mode": "auto_window_request",
    "reschedule_notice_minutes": 1440,
    "availability": [{"tutor_id": t["id"], "schedule_id": schedule_ids[t["id"]]} for t in tutors_response],
}).json()
print(f"Event type created: {booking_link_recurring['slug']} (id={booking_link_recurring['id']})")

booking_link_standalone = requests.post(f"{API}/booking_links", json={
    "slug": "one-time-lesson",
    "description": "Standalone — a single one-off session, not part of a recurring weekly series. Same 24-hour cancellation/reschedule policy as the recurring option: auto-approved outside the 24-hour window, held for manual approval if requested closer to the session.",
    "duration_minutes": 60,
    "recurring": False,
    "rate_id": rate_id(80, "per_session"),
    "cancel_mode": "auto_window_request",
    "cancel_notice_minutes": 1440,
    "reschedule_mode": "auto_window_request",
    "reschedule_notice_minutes": 1440,
    "availability": [{"tutor_id": t["id"], "schedule_id": schedule_ids[t["id"]]} for t in tutors_response],
}).json()
print(f"Event type created: {booking_link_standalone['slug']} (id={booking_link_standalone['id']})\n")

# ~3 months of fake historical lessons, hardcoded (not read from a spreadsheet — this is
# synthetic demo data either way, so generating it directly here skips a pointless
# Python -> xlsx -> Python round trip. The real initialize_database.py still imports
# actual historical lessons from a real xlsx, since that's a genuine one-time data
# migration need, not something worth mirroring in a demo template).
# Lessons point at the enrollment, bookings at the contact.
jane_id, john_id = enrollment_ids["Jane"], enrollment_ids["John"]
jane_contact, john_contact = contact_ids["Jane"], contact_ids["John"]
tutor_id = tutors_response[0]["id"]

lesson_students = [
    {"enrollment_id": jane_id, "day_offset": 0},  # Mondays
    {"enrollment_id": john_id, "day_offset": 2},  # Wednesdays
]
notes_cycle = ["Great progress", "Review session", "Quiz prep", "Homework review", ""]
start = date(2026, 1, 5)  # first Monday of Jan 2026
weeks = 13  # ~3 months

lessons = []
for week in range(weeks):
    for s in lesson_students:
        lesson_date = start + timedelta(weeks=week, days=s["day_offset"])
        lessons.append({
            "date": str(lesson_date),
            "enrollment_id": s["enrollment_id"],
            "tutor_id": tutor_id,
            "hrs": 1.0,
            "pay_status": True,
            "notes": notes_cycle[len(lessons) % len(notes_cycle)],
        })

print(f"{len(lessons)} lessons generated. Submitting...")
response = requests.post(f"{API}/lessons/bulk_create", json=lessons)
if response.ok:
    print(f"Done. {len(response.json())} lessons created.")
else:
    print(f"Failed: {response.status_code} — {response.json()}")

# --- Demo bookings, inserted directly into the DB (bypassing the API) ---
#
# POST /bookings/ requires a real Google Calendar service account (it creates the
# calendar event first, then the DB row, atomically) — booking_id.google_event_id is
# NOT NULL by design (see CLAUDE.md: "a booking without a calendar event is a broken
# record"). There's no sensible way to fake a Google account for a public demo, so
# this seed script can't go through the real create_booking flow at all. Instead we
# insert Booking/BookingSeries rows directly with an obviously-fake google_event_id.
# These rows will LOOK like real bookings in the UI, but any reschedule/cancel action
# on them will fail — those endpoints all call get_calendar_service(), which needs a
# real GOOGLE_SERVICE_ACCOUNT_JSON in .env. That's expected in this demo environment,
# not a bug — see CLAUDE.md's Google Calendar Integration section for the real setup.
#
# TRAP when editing the INSERTs below: several NOT NULL columns get their value from a
# PYTHON-side default (Column(..., default=...)), which SQLAlchemy applies on ORM writes but
# raw SQL bypasses completely. Miss one and this script dies on a NOT NULL violation — there's
# no static check that catches it. As of now that set is:
#   bookings        public_id, status, sms_opt_in
#   booking_series  public_id, freq, interval, sms_opt_in
# Add a NOT NULL column with a Python-side default to either model and it must be added here too.
# To list the current set: for each NOT NULL, non-PK column, flag any with .default set and
# .server_default None. TODO: server_default would make these safe for raw SQL and delete this
# whole footgun — needs Alembic first (see the tms-roadmap skill).
tz = ZoneInfo("America/New_York")


def next_weekday(target_weekday: int) -> date:
    today = date.today()
    days_ahead = (target_weekday - today.weekday()) % 7
    days_ahead = days_ahead or 7  # always the *next* occurrence, not today
    return today + timedelta(days=days_ahead)


def to_utc(local_date: date, local_time: str) -> datetime:
    hour, minute = map(int, local_time.split(":"))
    return datetime(local_date.year, local_date.month, local_date.day, hour, minute, tzinfo=tz).astimezone(ZoneInfo("UTC"))


conn = psycopg2.connect(DB_URL)
cur = conn.cursor()


def insert_standalone_booking(event_date, start_time, end_time, booking_link, contact_id, google_event_id):
    """payer and attendee are the same contact here — these demo clients book for themselves.
    rate_id is the link's, copied the way create_booking does."""
    cur.execute("""
        INSERT INTO bookings (
            public_id, tutor_id, booking_link_id, rate_id, start, "end", google_event_id, status,
            sms_opt_in, payer_id, attendee_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'confirmed', false, %s, %s)
    """, (
        str(uuid4()), tutor_id, booking_link["id"], booking_link["rate_id"],
        to_utc(event_date, start_time), to_utc(event_date, end_time),
        google_event_id, contact_id, contact_id,
    ))


# A few ordinary standalone bookings, spread across different days/times.
insert_standalone_booking(
    next_weekday(1), "16:00", "17:00",  # next Tuesday
    booking_link_standalone, jane_contact,
    "demo-standalone-fake-event-id-1",
)
insert_standalone_booking(
    next_weekday(4), "11:00", "12:00",  # next Friday
    booking_link_standalone, jane_contact,
    "demo-standalone-fake-event-id-2",
)
insert_standalone_booking(
    next_weekday(4), "15:00", "16:00",  # next Friday
    booking_link_standalone, john_contact,
    "demo-standalone-fake-event-id-3",
)
insert_standalone_booking(
    date.today() - timedelta(days=14), "13:00", "14:00",  # two weeks ago — exercises the "Past" view
    booking_link_standalone, jane_contact,
    "demo-standalone-fake-event-id-4",
)

# Fully books the tutor's entire schedule window on this day (10:30-22:00, matching the
# weekday_days schedule above) — nothing else can fit, so GET /bookings/available-slots
# for this date should return zero free slots. Demonstrates the busy-block exclusion
# logic actually working, not just an empty/never-tested code path.
conflict_date = next_weekday(3)  # next Thursday
insert_standalone_booking(
    conflict_date, "10:30", "22:00",
    booking_link_standalone, john_contact,
    "demo-fully-booked-day-fake-event-id",
)

# Recurring series: John, Tutoring Session, weekly Wednesdays 5:00-6:30pm, 8 occurrences.
series_start = next_weekday(2)  # Wednesday
series_dtstart = datetime.combine(series_start, time(17, 0))
series_dtend = datetime.combine(series_start, time(18, 30))
series_until = series_start + timedelta(weeks=7)
series_public_id = str(uuid4())
cur.execute("""
    INSERT INTO booking_series (
        public_id, tutor_id, booking_link_id, rate_id, dtstart, dtend, freq, interval, until, google_event_id,
        sms_opt_in, payer_id, attendee_id
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, false, %s, %s)
    RETURNING id
""", (
    series_public_id, tutor_id, booking_link_recurring["id"], booking_link_recurring["rate_id"],
    series_dtstart, series_dtend,
    "WEEKLY", 1, series_until,
    "demo-series-fake-event-id",
    john_contact, john_contact,
))
series_id = cur.fetchone()[0]

# A bounded series has EVERY occurrence materialized at creation — only indefinite series are kept
# sparse for the extender to fill in. Occurrence public_ids use the composite
# "{series.public_id}:{unix_timestamp}" form that _ensure_occurrence writes in production.
for week in range(8):
    occ_date = series_start + timedelta(weeks=week)
    occ_start = to_utc(occ_date, "17:00")
    cur.execute("""
        INSERT INTO bookings (
            public_id, series_id, tutor_id, booking_link_id, rate_id, start, "end", google_event_id,
            status, sms_opt_in, payer_id, attendee_id
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'confirmed', false, %s, %s)
    """, (
        f"{series_public_id}:{int(occ_start.timestamp())}",
        series_id, tutor_id, booking_link_recurring["id"], booking_link_recurring["rate_id"],
        occ_start, to_utc(occ_date, "18:30"),
        "demo-series-fake-event-id",
        john_contact, john_contact,
    ))

conn.commit()
print("\n5 standalone bookings (one past, one fully blocking a day) + 1 recurring series (8 occurrences) created.")

# Billing data, all made up. Three months back and two months back are billed, last month is left
# to draft, and this month so far has sessions to pick.
today = datetime.now(tz).date()
this_month = today.replace(day=1)
last_month = this_month - relativedelta(months=1)
two_back = this_month - relativedelta(months=2)
three_back = this_month - relativedelta(months=3)


def at(day, hour, minute=0):
    """Local wall clock on a date, as UTC."""
    return datetime.combine(day, time(hour, minute), tz).astimezone(UTC)


def weekly(weekday, start_day):
    """Every given weekday from start_day up to yesterday."""
    day = start_day + timedelta(days=(weekday - start_day.weekday()) % 7)
    while day < today:
        yield day
        day += timedelta(days=7)


def new_contact(first, email):
    r = requests.post(f"{API}/contacts/", json={"first_name": first, "last_name": "Demo", "email": email})
    r.raise_for_status()
    contact_ids[first] = r.json()["id"]
    return r.json()["id"]


def enroll(first, start, rate, end=None, payer=None):
    """An enrollment with its first rate row. Returns its id."""
    cur.execute("INSERT INTO enrollments (contact_id, started_at, ended_at, payer_id) VALUES (%s, %s, %s, %s) RETURNING id",
                (contact_ids[first], start, end, contact_ids[payer] if payer else None))
    enrollment_id = cur.fetchone()[0]
    cur.execute("INSERT INTO enrollment_rates (enrollment_id, effective_from, rate_id) VALUES (%s, %s, %s)",
                (enrollment_id, start, rate))
    return enrollment_id


def demo_rate(name, amount, unit="per_hour", **monthly):
    r = requests.post(f"{API}/rates/", json={"name": name, "amount": amount, "unit": unit, **monthly})
    r.raise_for_status()
    return r.json()["id"]


def nth(days, n, since):
    """The nth day on or after `since`."""
    later = [d for d in days if d >= since]
    return later[n] if n < len(later) else None


def add_booking(attendee, payer, start, minutes, status="confirmed", charge=None, priced=True,
                description=None):
    link = booking_link_standalone
    cur.execute("""
        INSERT INTO bookings (public_id, tutor_id, booking_link_id, start, "end", google_event_id,
            status, charge, description, rate_id, cancel_mode, cancel_notice_minutes, reschedule_mode,
            reschedule_notice_minutes, payer_id, attendee_id, sms_opt_in)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, false)
    """, (str(uuid4()), tutor_id, link["id"], start, start + timedelta(minutes=minutes),
          "demo-billing-fake-event-id", status, charge, description, link["rate_id"] if priced else None,
          link["cancel_mode"], link["cancel_notice_minutes"],
          link["reschedule_mode"], link["reschedule_notice_minutes"],
          contact_ids[payer], contact_ids[attendee]))


monthly_rate = demo_rate("Demo monthly rate", 300, "per_month", included_minutes=240, overage_amount=70)
rate_a = demo_rate("Demo hourly rate A", 60)
rate_b = demo_rate("Demo hourly rate B", 65)

# Two regulars paying for themselves: Jane on Mondays, John on Tuesdays. Two months back, Jane's
# invoice is voided and John's is left unpaid.
for day in weekly(0, three_back):
    add_booking("Jane", "Jane", at(day, 16), 60)
for day in weekly(1, three_back):
    add_booking("John", "John", at(day, 17), 90)

# A subscriber paying for themselves: 4 hours a month from the 5th of last month, Wed and Fri 3pm
new_contact("Subscriber", "subscriber@example.com")
sub_start = at(last_month.replace(day=5), 0)
enroll("Subscriber", sub_start, monthly_rate)
for weekday in (2, 4):
    for day in weekly(weekday, sub_start.astimezone(tz).date()):
        add_booking("Subscriber", "Subscriber", at(day, 15), 60)

# A payer with only an invoice item
new_contact("Payer", "payer@example.com")

# One parent paying for four kids, each billed a different way
new_contact("Parent", "parent@example.com")
for kid in ("Kid1", "Kid2", "Kid3", "Kid4"):
    new_contact(kid, None)
    cur.execute("INSERT INTO contact_managers (manager_id, managed_id) VALUES (%s, %s)",
                (contact_ids["Parent"], contact_ids[kid]))

# Kid1: hourly from three months back, rate goes from $60 to $65 last month. Wednesdays 5pm.
kid1_enrollment = enroll("Kid1", at(three_back, 0), rate_a, payer="Parent")
cur.execute("INSERT INTO enrollment_rates (enrollment_id, effective_from, rate_id) VALUES (%s, %s, %s)",
            (kid1_enrollment, at(last_month, 0), rate_b))
kid1_days = list(weekly(2, three_back))
# (status, charge, description) by date
kid1_exceptions = {
    nth(kid1_days, 1, two_back): ("no_show", None, "Didn't show; billed in full"),
    nth(kid1_days, 0, last_month): ("cancelled", 30, "Cancelled an hour before; late-cancel fee"),
    nth(kid1_days, 1, last_month): ("cancelled", None, "Cancelled a week ahead; not billed"),
    nth(kid1_days, 2, last_month): ("confirmed", 0, "Waived: technical issues on our side"),
}
for day in kid1_days:
    status, charge, description = kid1_exceptions.get(day, ("confirmed", None, None))
    add_booking("Kid1", "Parent", at(day, 17), 60, status, charge, description=description)

# Kid2: subscription from the 5th two months back, Tuesdays 4pm for 90 minutes, so each cycle goes
# over the allowance. One cancelled session in the second cycle still uses allowance.
kid2_start = two_back.replace(day=5)
kid2_enrollment = enroll("Kid2", at(kid2_start, 0), monthly_rate, payer="Parent")
kid2_days = list(weekly(1, kid2_start))
kid2_cancelled = nth(kid2_days, 1, last_month.replace(day=5))
for day in kid2_days:
    status = "cancelled" if day == kid2_cancelled else "confirmed"
    add_booking("Kid2", "Parent", at(day, 16), 90, status)

# Kid3: not enrolled, and no price on the sessions: shows "needs a price" last month
for day in (last_month.replace(day=7), last_month.replace(day=21)):
    add_booking("Kid3", "Parent", at(day, 11), 60, priced=False)

# Kid4: enrolled three months back, left, came back last month at another rate. Sessions in
# between have no enrollment, so they bill at the link's price. Fridays 4pm.
enroll("Kid4", at(three_back, 0), rate_a, end=at(two_back, 0), payer="Parent")
enroll("Kid4", at(last_month, 0), rate_b, payer="Parent")
for day in weekly(4, three_back):
    add_booking("Kid4", "Parent", at(day, 16), 60)
conn.commit()
cur.close()
conn.close()

# Invoice items. A payer-level one goes on the calendar invoice; one for the subscribed kid rides
# the subscription invoice; a credit for Kid1; one for a payer with nothing else.
invoice_items = [
    {"payer_id": contact_ids["Parent"], "description": "Demo materials", "amount": 25,
     "issued_at": at(two_back.replace(day=15), 12).isoformat()},
    {"payer_id": contact_ids["Parent"], "attendee_id": contact_ids["Kid2"],
     "description": "Demo workbook", "amount": 15, "issued_at": at(two_back.replace(day=20), 12).isoformat()},
    {"payer_id": contact_ids["Parent"], "attendee_id": contact_ids["Kid1"],
     "description": "Demo credit", "amount": -10, "issued_at": at(last_month.replace(day=10), 12).isoformat()},
    {"payer_id": contact_ids["Payer"], "description": "Demo item", "amount": 35,
     "issued_at": at(last_month.replace(day=15), 12).isoformat()},
]
for body in invoice_items:
    requests.post(f"{API}/invoice-items/", json=body).raise_for_status()

# Three and two months back are billed: finalized and paid, Jane's voided and John's left unpaid
# two months back. Invoices with sessions needing a price can't be finalized, so they stay drafts.
for month in (three_back, two_back):
    r = requests.post(f"{API}/invoices/calendar", json={"cycle": at(month.replace(day=15), 12).isoformat()})
    r.raise_for_status()
    for invoice in r.json():
        if invoice["unpriced_count"] > 0:
            continue
        url = f"{API}/invoices/{invoice['id']}"
        requests.put(f"{url}/status", json={"status": "finalized"}).raise_for_status()
        if month == two_back and invoice["payer_id"] == contact_ids["Jane"]:
            # Voided: its sessions are unbilled again and show as missed
            requests.put(f"{url}/status", json={"status": "void"}).raise_for_status()
        elif not (month == two_back and invoice["payer_id"] == contact_ids["John"]):
            requests.put(f"{url}/payment", json={"payment_status": "paid"}).raise_for_status()

# Kid2's first two cycles are billed: the first is the fee only; the second is the fee plus the
# first cycle's sessions (with overage) and the workbook. The third is left as missed.
for cycle in (two_back.replace(day=15), last_month.replace(day=15)):
    r = requests.post(f"{API}/invoices/subscription", json={
        "enrollment_id": kid2_enrollment, "cycle": at(cycle, 12).isoformat(),
    })
    r.raise_for_status()
    url = f"{API}/invoices/{r.json()['id']}"
    requests.put(f"{url}/status", json={"status": "finalized"}).raise_for_status()
    requests.put(f"{url}/payment", json={"payment_status": "paid"}).raise_for_status()

# A session logged after its cycle was billed. It goes on the next subscription draft as a late
# line, unpriced until Set price.
conn = psycopg2.connect(DB_URL)
cur = conn.cursor()
add_booking("Kid2", "Parent", at(two_back.replace(day=24), 10), 60, description="Extra session, logged late")
conn.commit()
cur.close()
conn.close()

print(f"Billing data seeded: {three_back:%B} and {two_back:%B} billed, {last_month:%B} to draft")
print("Note: these have fake google_event_id values — reschedule/cancel on them will")
print("fail without a real GOOGLE_SERVICE_ACCOUNT_JSON configured in .env.")
