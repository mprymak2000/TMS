"""Enrollments: one period of being a client, many per contact, at most one open. Each has dated
rate rows; a new rate is a new row from a date.

Dates are built from today, not hardcoded: months before this one are closed, so a fixed date
would start failing once it fell into the past. Tests run in UTC (conftest)."""
from datetime import UTC, datetime, timedelta

from dateutil.relativedelta import relativedelta

from conftest import TestingSessionLocal
import pytest

from models import ContactManager, Invoice, InvoiceItem, InvoiceLine

NOW = datetime.now(UTC).replace(microsecond=0)
MONTH_START = NOW.replace(day=1, hour=0, minute=0, second=0)  # the earliest open date
NEXT_MONTH = MONTH_START + relativedelta(months=1)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _dt(value: str) -> datetime:
    """A response datetime as UTC. SQLite drops tzinfo, so naive means UTC."""
    dt = datetime.fromisoformat(value)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _days(n: float) -> datetime:
    return NOW + timedelta(days=n)


def _contact(client, first="Student", last="A"):
    return client.post("/contacts/", json={
        "first_name": first,
        "last_name": last,
        "email": f"{first}.{last}@example.com".lower(),
    }).json()


def _rate(client, name="Hourly", amount=50, unit="per_hour"):
    body = {"name": name, "amount": amount, "unit": unit}
    if unit == "per_month":
        body |= {"included_minutes": 240, "overage_amount": 60}
    response = client.post("/rates/", json=body)
    assert response.status_code == 201, response.json()
    return response.json()


def _enroll(client, contact_id, rate_id, started_at=None, ended_at=None):
    """The raw response, so a test can check refusals too."""
    body = {"contact_id": contact_id, "rate_id": rate_id}
    if started_at is not None:
        body["started_at"] = _iso(started_at)
    if ended_at is not None:
        body["ended_at"] = _iso(ended_at)
    return client.post("/enrollments/", json=body)


def _enrolled(client, rate=None, started_at=None, first="Student", last="A"):
    """A contact on an hourly rate from tomorrow, unless told otherwise."""
    rate = rate or _rate(client)
    contact = _contact(client, first, last)
    response = _enroll(client, contact["id"], rate["id"], started_at or _days(1))
    assert response.status_code == 201, response.json()
    return response.json()


def _change(client, enrollment_ids, rate_id, effective_at):
    return client.post("/enrollments/rates", json={
        "enrollment_ids": enrollment_ids,
        "rate_id": rate_id,
        "effective_at": _iso(effective_at),
    })


def _history(client, contact_id):
    return client.get(f"/enrollments/?contact_ids={contact_id}").json()


# --- CREATE ---

def test_enroll_on_a_rate(client):
    rate = _rate(client)
    contact = _contact(client)
    response = _enroll(client, contact["id"], rate["id"], _days(1))
    assert response.status_code == 201
    data = response.json()
    assert data["contact_id"] == contact["id"]
    assert _dt(data["started_at"]) == _days(1)
    assert data["ended_at"] is None
    # The first row starts with the enrollment
    assert len(data["rates"]) == 1
    assert data["rates"][0]["rate"]["id"] == rate["id"]
    assert _dt(data["rates"][0]["effective_from"]) == _days(1)
    assert data["current_rate"]["id"] == rate["id"]


# Stripe's price_data: a one-off rate made inline, born archived so it's never offered again.
def test_enroll_on_a_custom_rate(client):
    contact = _contact(client)
    response = client.post("/enrollments/", json={
        "contact_id": contact["id"],
        "started_at": _iso(_days(1)),
        "custom_rate": {"amount": 72.5, "unit": "per_hour"},
    })
    assert response.status_code == 201
    rate = response.json()["current_rate"]
    assert rate["name"] == "Custom rate"
    assert rate["amount"] == 72.5
    assert rate["archived_at"] is not None
    assert client.get("/rates/").json() == []


def test_enroll_needs_exactly_one_rate(client):
    rate = _rate(client)
    contact = _contact(client)
    neither = {"contact_id": contact["id"], "started_at": _iso(_days(1))}
    both = {**neither, "rate_id": rate["id"], "custom_rate": {"amount": 10, "unit": "per_hour"}}
    assert client.post("/enrollments/", json=neither).status_code == 422
    assert client.post("/enrollments/", json=both).status_code == 422


def test_enroll_on_an_archived_rate(client):
    rate = _rate(client)
    client.post(f"/rates/{rate['id']}/archive")
    contact = _contact(client)
    assert _enroll(client, contact["id"], rate["id"], _days(1)).status_code == 409


def test_enroll_unknown_rate_or_contact(client):
    rate = _rate(client)
    contact = _contact(client)
    assert _enroll(client, contact["id"], 9999, _days(1)).status_code == 404
    assert _enroll(client, 9999, rate["id"], _days(1)).status_code == 404


def test_hourly_needs_a_start(client):
    rate = _rate(client)
    contact = _contact(client)
    assert _enroll(client, contact["id"], rate["id"]).status_code == 422


def test_end_must_follow_start(client):
    rate = _rate(client)
    contact = _contact(client)
    assert _enroll(client, contact["id"], rate["id"], _days(5), _days(2)).status_code == 422


def test_subscription_starts_now_by_default(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    contact = _contact(client)
    response = _enroll(client, contact["id"], rate["id"])
    assert response.status_code == 201
    assert abs(_dt(response.json()["started_at"]) - datetime.now(UTC)) < timedelta(minutes=1)


# Only cancel ends a subscription: it ends at a renewal, which a typed date wouldn't be.
def test_subscription_refuses_an_end_date(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    contact = _contact(client)
    assert _enroll(client, contact["id"], rate["id"], ended_at=_days(40)).status_code == 422


def test_cannot_start_in_a_closed_month(client):
    rate = _rate(client)
    contact = _contact(client)
    response = _enroll(client, contact["id"], rate["id"], MONTH_START - timedelta(days=1))
    assert response.status_code == 409


def test_enrollments_cannot_overlap(client):
    rate = _rate(client)
    contact = _contact(client)
    assert _enroll(client, contact["id"], rate["id"], _days(1)).status_code == 201
    assert _enroll(client, contact["id"], rate["id"], _days(3)).status_code == 409


# Clients leave and come back: a second enrollment, the first kept as it was.
def test_leaving_and_coming_back_makes_a_second_enrollment(client):
    old_rate = _rate(client, "Old", 50)
    new_rate = _rate(client, "New", 80)
    contact = _contact(client)
    first = _enroll(client, contact["id"], old_rate["id"], _days(1), _days(5)).json()
    second = _enroll(client, contact["id"], new_rate["id"], _days(10)).json()
    assert second["id"] != first["id"]

    history = _history(client, contact["id"])
    assert [e["id"] for e in history] == [second["id"], first["id"]]  # newest first
    assert history[1]["current_rate"]["id"] == old_rate["id"]


# --- EDIT DATES ---

def test_moving_the_start_moves_the_first_rate(client):
    enrollment = _enrolled(client)
    response = client.put(f"/enrollments/{enrollment['id']}", json={"started_at": _iso(_days(2))})
    assert response.status_code == 200
    data = response.json()
    assert _dt(data["started_at"]) == _days(2)
    assert _dt(data["rates"][0]["effective_from"]) == _days(2)


def test_cannot_move_dates_into_a_closed_month(client):
    enrollment = _enrolled(client)
    response = client.put(f"/enrollments/{enrollment['id']}",
                          json={"started_at": _iso(MONTH_START - timedelta(days=1))})
    assert response.status_code == 409


# Starting after the change would put the old rate after the new one.
def test_cannot_move_the_start_past_a_scheduled_change(client):
    enrollment = _enrolled(client)
    later = _rate(client, "Later", 60)
    assert _change(client, [enrollment["id"]], later["id"], _days(10)).status_code == 201
    response = client.put(f"/enrollments/{enrollment['id']}", json={"started_at": _iso(_days(20))})
    assert response.status_code == 409


def test_subscription_end_is_not_editable(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    enrollment = _enrolled(client, rate, MONTH_START)
    response = client.put(f"/enrollments/{enrollment['id']}", json={"ended_at": _iso(_days(40))})
    assert response.status_code == 422


# --- CANCEL / UNCANCEL ---

def test_cancel_ends_at_the_next_renewal(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    enrollment = _enrolled(client, rate, MONTH_START)
    response = client.post(f"/enrollments/{enrollment['id']}/cancel")
    assert response.status_code == 200
    assert _dt(response.json()["ended_at"]) == NEXT_MONTH
    # Already cancelled
    assert client.post(f"/enrollments/{enrollment['id']}/cancel").status_code == 409


# Not started: it covers no time, so it just never happens.
def test_cancelling_before_the_start_deletes_it(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    enrollment = _enrolled(client, rate, _days(5))
    assert client.post(f"/enrollments/{enrollment['id']}/cancel").status_code == 200
    assert _history(client, enrollment["contact_id"]) == []


def test_uncancel_clears_the_end(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    enrollment = _enrolled(client, rate, MONTH_START)
    # Not cancelled yet
    assert client.post(f"/enrollments/{enrollment['id']}/uncancel").status_code == 409
    client.post(f"/enrollments/{enrollment['id']}/cancel")
    response = client.post(f"/enrollments/{enrollment['id']}/uncancel")
    assert response.status_code == 200
    assert response.json()["ended_at"] is None


def test_only_a_subscription_cancels(client):
    enrollment = _enrolled(client)
    assert client.post(f"/enrollments/{enrollment['id']}/cancel").status_code == 409
    assert client.post(f"/enrollments/{enrollment['id']}/uncancel").status_code == 409


# --- RATE CHANGE ---

def test_change_rate_adds_a_row(client):
    enrollment = _enrolled(client)
    new = _rate(client, "New", 60)
    response = _change(client, [enrollment["id"]], new["id"], _days(5))
    assert response.status_code == 201
    rows = response.json()[0]["rates"]
    assert len(rows) == 2
    assert rows[1]["rate"]["id"] == new["id"]
    assert _dt(rows[1]["effective_from"]) == _days(5)


def test_change_rate_for_many_clients(client):
    old = _rate(client, "Old", 50)
    a = _enrolled(client, old, first="Ana")
    b = _enrolled(client, old, first="Ben")
    new = _rate(client, "New", 60)
    response = _change(client, [a["id"], b["id"]], new["id"], _days(5))
    assert response.status_code == 201
    assert all(e["rates"][-1]["rate"]["id"] == new["id"] for e in response.json())


# A change on the start day replaces the starting rate rather than stacking a second row on it.
def test_change_on_the_start_day_replaces_the_first_rate(client):
    enrollment = _enrolled(client)
    new = _rate(client, "New", 60)
    rows = _change(client, [enrollment["id"]], new["id"], _days(1)).json()[0]["rates"]
    assert len(rows) == 1
    assert rows[0]["rate"]["id"] == new["id"]


# A subscription keeps the month it paid for: the change lands on the next renewal.
def test_subscription_changes_at_the_next_renewal(client):
    rate = _rate(client, "Monthly", 400, "per_month")
    enrollment = _enrolled(client, rate, MONTH_START)
    new = _rate(client, "Monthly plus", 450, "per_month")
    rows = _change(client, [enrollment["id"]], new["id"], MONTH_START + timedelta(days=1)).json()[0]["rates"]
    assert _dt(rows[1]["effective_from"]) == NEXT_MONTH


def test_change_to_a_different_unit_needs_a_new_enrollment(client):
    enrollment = _enrolled(client)
    per_session = _rate(client, "Session", 70, "per_session")
    assert _change(client, [enrollment["id"]], per_session["id"], _days(5)).status_code == 422


def test_change_to_the_same_rate(client):
    rate = _rate(client)
    enrollment = _enrolled(client, rate)
    assert _change(client, [enrollment["id"]], rate["id"], _days(5)).status_code == 409


def test_change_before_a_scheduled_one(client):
    enrollment = _enrolled(client)
    assert _change(client, [enrollment["id"]], _rate(client, "B", 60)["id"], _days(10)).status_code == 201
    assert _change(client, [enrollment["id"]], _rate(client, "C", 70)["id"], _days(5)).status_code == 409


def test_change_in_a_closed_month(client):
    enrollment = _enrolled(client)
    new = _rate(client, "New", 60)
    assert _change(client, [enrollment["id"]], new["id"], MONTH_START - timedelta(days=1)).status_code == 409


def test_change_unknown_enrollment(client):
    new = _rate(client, "New", 60)
    assert _change(client, [9999], new["id"], _days(5)).status_code == 404


# One refusal stops the lot: Ana isn't moved because Ben is already there.
def test_change_is_all_or_nothing(client):
    old = _rate(client, "Old", 50)
    new = _rate(client, "New", 60)
    ana = _enrolled(client, old, first="Ana")
    ben = _enrolled(client, new, first="Ben")
    assert _change(client, [ana["id"], ben["id"]], new["id"], _days(5)).status_code == 409
    assert len(_history(client, ana["contact_id"])[0]["rates"]) == 1


# --- UNDO A RATE CHANGE ---

def test_undo_a_scheduled_change(client):
    enrollment = _enrolled(client)
    rows = _change(client, [enrollment["id"]], _rate(client, "New", 60)["id"], _days(5)).json()[0]["rates"]
    response = client.delete(f"/enrollments/{enrollment['id']}/rates/{rows[1]['id']}")
    assert response.status_code == 200
    assert len(response.json()["rates"]) == 1


def test_undo_refuses_the_starting_rate(client):
    enrollment = _enrolled(client)
    row_id = enrollment["rates"][0]["id"]
    assert client.delete(f"/enrollments/{enrollment['id']}/rates/{row_id}").status_code == 409


def test_undo_refuses_a_change_that_has_started(client):
    enrollment = _enrolled(client, started_at=MONTH_START)
    started = NOW - timedelta(seconds=1)
    rows = _change(client, [enrollment["id"]], _rate(client, "New", 60)["id"], started).json()[0]["rates"]
    assert client.delete(f"/enrollments/{enrollment['id']}/rates/{rows[1]['id']}").status_code == 409


def test_undo_unknown_row(client):
    enrollment = _enrolled(client)
    assert client.delete(f"/enrollments/{enrollment['id']}/rates/9999").status_code == 404
    assert client.delete("/enrollments/9999/rates/1").status_code == 404


# --- DELETE ---

# For mistakes only. Someone who left gets an end date instead.
def test_delete_enrollment_leaves_the_contact(client):
    enrollment = _enrolled(client)
    assert client.delete(f"/enrollments/{enrollment['id']}").status_code == 200
    assert client.get(f"/contacts/{enrollment['contact_id']}").status_code == 200
    assert _history(client, enrollment["contact_id"]) == []


def _fee_invoice(enrollment, status):
    """A subscription invoice for this month's cycle. Voided ones have their lines released."""
    fee_line = InvoiceLine(
        enrollment_id=None if status == "void" else enrollment["id"], description="Monthly", amount=400,
    )
    with TestingSessionLocal() as db:
        invoice = Invoice(
            payer_id=enrollment["contact_id"], subscription_enrollment_id=enrollment["id"],
            period_start=MONTH_START, period_end=NEXT_MONTH, status=status, lines=[fee_line],
        )
        db.add(invoice)
        db.commit()
        return invoice.id


def test_delete_refuses_an_enrollment_on_a_finalized_invoice(client):
    enrollment = _enrolled(client, _rate(client, "Monthly", 400, "per_month"), MONTH_START)
    _fee_invoice(enrollment, "finalized")
    assert client.delete(f"/enrollments/{enrollment['id']}").status_code == 409


# The voided invoice stays as the record and only loses its pointer.
def test_delete_keeps_a_voided_invoice(client):
    enrollment = _enrolled(client, _rate(client, "Monthly", 400, "per_month"), MONTH_START)
    invoice_id = _fee_invoice(enrollment, "void")
    assert client.delete(f"/enrollments/{enrollment['id']}").status_code == 200
    with TestingSessionLocal() as db:
        invoice = db.get(Invoice, invoice_id)
        assert invoice is not None
        assert invoice.subscription_enrollment_id is None


def test_delete_takes_its_subscription_drafts_with_it(client):
    enrollment = _enrolled(client, _rate(client, "Monthly", 400, "per_month"), MONTH_START)
    invoice_id = _fee_invoice(enrollment, "draft")
    assert client.delete(f"/enrollments/{enrollment['id']}").status_code == 200
    with TestingSessionLocal() as db:
        assert db.get(Invoice, invoice_id) is None


def test_delete_unknown_enrollment(client):
    assert client.delete("/enrollments/9999").status_code == 404


def test_delete_enrollment_with_lessons_conflicts(client, setup):
    enrollment, _tutor, lesson = setup
    client.post("/lessons/", json=lesson)
    assert client.delete(f"/enrollments/{enrollment['id']}").status_code == 409


def test_cannot_delete_a_contact_with_enrollments(client):
    enrollment = _enrolled(client)
    assert client.delete(f"/contacts/{enrollment['contact_id']}").status_code == 409


# --- INVOICE STATE: only finalized blocks; drafts flag, voided released everything ---

# Draft and voided allow it, finalized refuses.
BY_STATE = [("draft", True), ("finalized", False), ("void", True)]


def _billed_item(contact_id, issued_at, status):
    """An invoice item for this client on an ad-hoc invoice in `status`. Voided: released, as void does."""
    with TestingSessionLocal() as db:
        item = InvoiceItem(payer_id=contact_id, attendee_id=contact_id, description="Book", amount=20,
                           issued_at=issued_at)
        db.add(item)
        db.flush()
        line = InvoiceLine(invoice_item_id=None if status == "void" else item.id, description="Book", amount=20)
        db.add(Invoice(payer_id=contact_id, status=status, lines=[line]))
        db.commit()


@pytest.mark.parametrize(("status", "allowed"), BY_STATE)
def test_create_over_billed_work_by_state(client, status, allowed):
    contact = _contact(client)
    _billed_item(contact["id"], MONTH_START + timedelta(minutes=1), status)
    response = _enroll(client, contact["id"], _rate(client)["id"], MONTH_START)
    assert response.status_code == (201 if allowed else 409)


@pytest.mark.parametrize(("status", "allowed"), BY_STATE)
def test_moving_dates_over_billed_work_by_state(client, status, allowed):
    enrollment = _enrolled(client, started_at=MONTH_START)
    _billed_item(enrollment["contact_id"], MONTH_START + timedelta(minutes=1), status)
    # Moving the start past the item hands it back to no enrollment
    response = client.put(f"/enrollments/{enrollment['id']}", json={"started_at": _iso(MONTH_START + timedelta(minutes=2))})
    assert response.status_code == (200 if allowed else 409)


@pytest.mark.parametrize(("status", "allowed"), BY_STATE)
def test_deleting_over_billed_work_by_state(client, status, allowed):
    enrollment = _enrolled(client, started_at=MONTH_START)
    _billed_item(enrollment["contact_id"], MONTH_START + timedelta(minutes=1), status)
    assert client.delete(f"/enrollments/{enrollment['id']}").status_code == (200 if allowed else 409)


@pytest.mark.parametrize(("status", "allowed"), BY_STATE)
def test_uncancel_over_billed_work_by_state(client, status, allowed):
    """Guard check only: work after a future end can't really be billed yet."""
    enrollment = _enrolled(client, _rate(client, "Monthly", 400, "per_month"), MONTH_START)
    ended_at = _dt(client.post(f"/enrollments/{enrollment['id']}/cancel").json()["ended_at"])
    _billed_item(enrollment["contact_id"], ended_at + timedelta(days=1), status)
    response = client.post(f"/enrollments/{enrollment['id']}/uncancel")
    assert response.status_code == (200 if allowed else 409)


@pytest.mark.parametrize(("status", "allowed"), BY_STATE)
def test_rate_change_over_a_billed_fee_by_state(client, status, allowed):
    enrollment = _enrolled(client, _rate(client, "Monthly", 400, "per_month"), MONTH_START)
    # Next cycle's fee invoice: the cycle the change would land on
    with TestingSessionLocal() as db:
        line = InvoiceLine(enrollment_id=None if status == "void" else enrollment["id"], description="Monthly",
                           amount=400)
        db.add(Invoice(payer_id=enrollment["contact_id"], subscription_enrollment_id=enrollment["id"],
                       period_start=NEXT_MONTH, period_end=NEXT_MONTH + relativedelta(months=1),
                       status=status, lines=[line]))
        db.commit()
    new_rate = _rate(client, "Monthly 2", 450, "per_month")
    response = _change(client, [enrollment["id"]], new_rate["id"], NOW)
    assert response.status_code == (201 if allowed else 409)


# --- READ, through the contact ---

# The roster carries the current enrollment only. History is GET /enrollments/?contact_ids=.
def test_roster_shows_the_current_enrollment(client):
    enrollment = _enrolled(client, started_at=MONTH_START)  # current means started
    row = next(c for c in client.get("/contacts/").json()["items"] if c["id"] == enrollment["contact_id"])
    assert row["enrollment"]["id"] == enrollment["id"]


def test_unenrolled_contact_has_null_enrollment(client):
    contact = _contact(client)
    row = next(c for c in client.get("/contacts/").json()["items"] if c["id"] == contact["id"])
    assert row["enrollment"] is None


# --- FILTERS ---

def test_enrolled_filter_only_returns_the_enrolled(client):
    enrollment = _enrolled(client, first="Enrolled", last="One")
    _contact(client, first="Plain", last="Two")

    body = client.get("/contacts/?enrolled=true").json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == enrollment["contact_id"]
    assert client.get("/contacts/").json()["total"] == 2


# The two filters answer different questions, so an ended enrollment passes one and not the other.
def test_enrolled_is_ever_currently_enrolled_is_now(client):
    rate = _rate(client)
    contact = _contact(client)
    _enroll(client, contact["id"], rate["id"], MONTH_START, MONTH_START + timedelta(hours=1))
    assert client.get("/contacts/?enrolled=true").json()["total"] == 1
    assert client.get("/contacts/?currently_enrolled=true").json()["total"] == 0


def test_enrolled_filter_composes_with_search(client):
    rate = _rate(client)
    _enrolled(client, rate, first="Marcus", last="Chen")
    _enrolled(client, rate, first="Sofia", last="Chen")

    assert client.get("/contacts/?enrolled=true&search=chen").json()["total"] == 2
    assert client.get("/contacts/?enrolled=true&search=marcus").json()["total"] == 1


def test_manages_filter_returns_managers_only(client):
    payer = _contact(client, first="Rita", last="Alvarez")
    dependent = _contact(client, first="Marcus", last="Chen")
    _contact(client, first="Plain", last="Person")
    with TestingSessionLocal() as db:
        db.add(ContactManager(manager_id=payer["id"], managed_id=dependent["id"]))
        db.commit()

    body = client.get("/contacts/?manages=true").json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == payer["id"]


# --- RELATIONSHIPS ---

def test_relationships_both_directions(client):
    payer = _contact(client, first="Rita", last="Alvarez")
    kid_a = _contact(client, first="Marcus", last="Chen")
    kid_b = _contact(client, first="Ana", last="Chen")
    _contact(client, first="Plain", last="Person")
    with TestingSessionLocal() as db:
        db.add(ContactManager(manager_id=payer["id"], managed_id=kid_a["id"]))
        db.add(ContactManager(manager_id=payer["id"], managed_id=kid_b["id"]))
        db.commit()

    body = client.get(f"/contacts/{payer['id']}/relationships").json()
    assert [c["first_name"] for c in body["manages"]] == ["Ana", "Marcus"]
    assert body["managed_by"] == []

    body = client.get(f"/contacts/{kid_a['id']}/relationships").json()
    assert body["manages"] == []
    assert [c["id"] for c in body["managed_by"]] == [payer["id"]]


def test_relationships_unknown_contact(client):
    assert client.get("/contacts/9999/relationships").status_code == 404


# Independent booleans, not one enum, so they can be AND'd: an adult who pays for a child and is
# enrolled themselves is in both sets, and only the intersection finds them.
def test_filters_combine(client):
    rate = _rate(client)
    both = _enrolled(client, rate, first="Both", last="Roles")
    _enrolled(client, rate, first="Only", last="Enrolled")
    only_manages = _contact(client, first="Only", last="Manages")
    dependent = _contact(client, first="Some", last="Kid")
    with TestingSessionLocal() as db:
        db.add(ContactManager(manager_id=both["contact_id"], managed_id=dependent["id"]))
        db.add(ContactManager(manager_id=only_manages["id"], managed_id=dependent["id"]))
        db.commit()

    assert client.get("/contacts/?enrolled=true").json()["total"] == 2
    assert client.get("/contacts/?manages=true").json()["total"] == 2
    intersection = client.get("/contacts/?enrolled=true&manages=true").json()
    assert intersection["total"] == 1
    assert intersection["items"][0]["id"] == both["contact_id"]
