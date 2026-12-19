"""The wall table: what void, drafts and finalized invoices allow, and how the jobs treat them.

Bookings are built as rows (POST /bookings/ needs Google Calendar). Dates come from today: billing
is past-only, so sessions sit in last month.

The old design's tests (prices, /generate, stints) were removed; the plan's Phase 7 list has what to
rewrite here (pricing, routing, adjustments, numbering, picker)."""
import threading
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from dateutil.relativedelta import relativedelta
from sqlalchemy.exc import IntegrityError

from billing import _cycle_bounds, calendar_payers, draft_diff, due_subscription_cycles
from conftest import TestingSessionLocal, series_rows
from models import Booking, BookingLink, Enrollment, EnrollmentRate, Invoice, InvoiceItem, InvoiceLine, Settings

NOW = datetime.now(UTC).replace(microsecond=0)
MONTH_START = NOW.replace(day=1, hour=0, minute=0, second=0)
LAST_MONTH = MONTH_START - relativedelta(months=1) + timedelta(days=14)  # mid last month


def _booking(link, tutor, payer, start=LAST_MONTH):
    with TestingSessionLocal() as db:
        booking = Booking(
            tutor_id=tutor["id"], booking_link_id=link["id"], rate_id=link["rate_id"],
            payer_id=payer["id"], attendee_id=payer["id"],
            start=start, end=start + timedelta(hours=1), google_event_id=f"evt-{uuid4().hex[:8]}",
        )
        db.add(booking)
        db.commit()
        return {"id": booking.id, "public_id": booking.public_id}


def _item(payer, issued_at, amount=25, attendee=None):
    with TestingSessionLocal() as db:
        item = InvoiceItem(payer_id=payer["id"], attendee_id=attendee and attendee["id"], description="Book",
                           amount=amount, issued_at=issued_at)
        db.add(item)
        db.commit()
        return item.id


def _draft_month(client, cycle=LAST_MONTH):
    response = client.post("/invoices/calendar", json={"cycle": cycle.isoformat()})
    assert response.status_code == 201, response.json()
    return response.json()


def _ad_hoc(client, payer, booking_ids=(), item_ids=()):
    """An empty ad-hoc draft, then the picks added to it."""
    created = client.post("/invoices/", json={"payer_id": payer["id"]})
    assert created.status_code == 201, created.json()
    body = {"booking_ids": list(booking_ids), "item_ids": list(item_ids)}
    response = client.put(f"/invoices/{created.json()['id']}/lines", json=body)
    assert response.status_code == 200, response.json()
    return response.json()


def _set_status(client, invoice, status):
    return client.put(f"/invoices/{invoice['id']}/status", json={"status": status})


def _finalized(client):
    invoice = _draft_month(client)[0]
    assert _set_status(client, invoice, "finalized").status_code == 200
    return invoice


def _in_state(client, status):
    """Last month's calendar invoice, moved to `status`."""
    invoice = _draft_month(client)[0]
    if status in ("finalized", "void"):
        _set_status(client, invoice, "finalized")
    if status == "void":
        _set_status(client, invoice, "void")
    return invoice


def _line_sources(invoice_public_id):
    with TestingSessionLocal() as db:
        invoice = db.query(Invoice).filter(Invoice.public_id == invoice_public_id).one()
        return [(line.booking_id, line.invoice_item_id, line.enrollment_id) for line in invoice.lines]


# --- void ---

def test_void_releases_every_line(client, link, tutor, payer):
    _booking(link, tutor, payer)
    _item(payer, LAST_MONTH)
    invoice = _finalized(client)
    assert _set_status(client, invoice, "void").status_code == 200
    assert _line_sources(invoice["id"]) == [(None, None, None), (None, None, None)]


def test_void_keeps_the_lines_as_the_record(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _finalized(client)
    _set_status(client, invoice, "void")
    client.delete(f"/bookings/{booking['public_id']}/permanent")  # free once released
    lines = client.get(f"/invoices/{invoice['id']}").json()["lines"]
    assert [(line["description"], line["amount"]) for line in lines] == [
        (f"Pat Payer — session {LAST_MONTH:%b %-d}", 80.0),
    ]


def test_a_draft_cannot_be_voided(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    assert _set_status(client, invoice, "void").status_code == 409


def test_a_voided_month_can_be_drafted_again_by_hand(client, link, tutor, payer):
    _booking(link, tutor, payer)
    _set_status(client, _finalized(client), "void")
    redrafted = _draft_month(client)
    assert len(redrafted) == 1
    assert len(redrafted[0]["lines"]) == 1


@pytest.mark.parametrize("status", ["draft", "finalized", "void"])
def test_the_job_skips_a_month_with_any_invoice(client, link, tutor, payer, status):
    _booking(link, tutor, payer)
    _in_state(client, status)
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))  # unbilled, so the payer has work
    with TestingSessionLocal() as db:
        settings = db.get(Settings, 1)
        assert calendar_payers(db, LAST_MONTH, settings, skip_invoiced=True) == set()
        assert calendar_payers(db, LAST_MONTH, settings) == {payer["id"]}


def test_an_ad_hoc_invoice_never_stops_the_job(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _item(payer, LAST_MONTH)
    _ad_hoc(client, payer, [booking["public_id"]])
    with TestingSessionLocal() as db:
        assert calendar_payers(db, LAST_MONTH, db.get(Settings, 1), skip_invoiced=True) == {payer["id"]}


def test_drafting_by_hand_skips_a_live_invoice(client, link, tutor, payer):
    _booking(link, tutor, payer)
    _finalized(client)
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))
    assert _draft_month(client) == []


# --- the invoice itself, by state ---

def test_finalize_gives_a_number(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    assert invoice["number"] is None
    assert _set_status(client, invoice, "finalized").json()["number"].startswith("INV-")


@pytest.mark.parametrize("status", ["finalized", "void"])
def test_an_issued_invoice_is_read_only(client, link, tutor, payer, status):
    booking = _booking(link, tutor, payer)
    invoice = _in_state(client, status)
    line_id = invoice["lines"][0]["id"]
    base = f"/invoices/{invoice['id']}"
    assert client.put(f"{base}/lines", json={"booking_ids": [booking["public_id"]], "item_ids": []}).status_code == 409
    assert client.put(f"{base}/lines/{line_id}", json={"adjustment_amount": 5}).status_code == 409
    assert client.delete(f"{base}/lines/{line_id}").status_code == 409
    assert client.delete(base).status_code == 409


def test_deleting_a_draft_releases_its_sessions(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    assert client.delete(f"/invoices/{invoice['id']}").status_code == 200
    assert len(_draft_month(client)) == 1  # billable again


def test_a_draft_can_be_adjusted(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    line_id = invoice["lines"][0]["id"]
    adjusted = client.put(f"/invoices/{invoice['id']}/lines/{line_id}", json={"adjustment_amount": -10})
    assert adjusted.status_code == 200
    assert adjusted.json()["total"] == 70.0


@pytest.mark.parametrize(("status", "code"), [("draft", 409), ("finalized", 200), ("void", 200)])
def test_payment_by_state(client, link, tutor, payer, status, code):
    _booking(link, tutor, payer)
    invoice = _in_state(client, status)
    response = client.put(f"/invoices/{invoice['id']}/payment", json={"payment_status": "paid"})
    assert response.status_code == code


# --- invoice items are dated ---

def test_a_draft_only_takes_items_issued_in_its_month(client, link, tutor, payer):
    _booking(link, tutor, payer)
    in_month = _item(payer, LAST_MONTH)
    _item(payer, NOW)  # this month's, not last month's
    lines = _draft_month(client)[0]["lines"]
    assert [line["invoice_item_id"] for line in lines if line["invoice_item_id"]] == [in_month]


def test_an_item_on_a_draft_can_be_deleted(client, payer):
    item_id = _item(payer, LAST_MONTH)
    invoice = _draft_month(client)[0]
    assert client.delete(f"/invoice-items/{item_id}").status_code == 200
    assert _line_sources(invoice["id"]) == [(None, None, None)]


def test_an_item_on_a_finalized_invoice_cannot_be_deleted(client, payer):
    item_id = _item(payer, LAST_MONTH)
    _finalized(client)
    assert client.delete(f"/invoice-items/{item_id}").status_code == 409


def test_an_item_released_by_a_void_can_be_deleted(client, payer):
    item_id = _item(payer, LAST_MONTH)
    _in_state(client, "void")
    assert client.delete(f"/invoice-items/{item_id}").status_code == 200


# --- sessions on a finalized invoice are locked ---

def _put_body(link):
    return {"booking_link_id": link["id"], "cancel_mode": "auto", "reschedule_mode": "auto", "charge": 0}


def test_a_finalized_session_charge_cannot_be_edited(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _finalized(client)
    assert client.put(f"/bookings/{booking['public_id']}", json=_put_body(link)).status_code == 409


def test_a_finalized_session_link_cannot_be_edited(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _finalized(client)
    with TestingSessionLocal() as db:
        other = BookingLink(slug="other", duration_minutes=60)
        db.add(other)
        db.commit()
        other_id = other.id
    body = {**_put_body(link), "charge": None, "booking_link_id": other_id}
    assert client.put(f"/bookings/{booking['public_id']}", json=body).status_code == 409


def test_a_finalized_session_description_type_and_policy_can_be_edited(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _finalized(client)
    kind = client.post("/booking_types/", json={"label": "Exam prep"}).json()
    body = {
        **_put_body(link),
        "charge": None,
        "description": "Came 30 minutes late",
        "booking_type_id": kind["id"],
        "cancel_mode": "blocked",
    }
    response = client.put(f"/bookings/{booking['public_id']}", json=body)
    assert response.status_code == 200
    assert response.json()["description"] == "Came 30 minutes late"
    assert response.json()["cancel_mode"] == "blocked"


def test_a_draft_session_can_be_edited(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _draft_month(client)
    assert client.put(f"/bookings/{booking['public_id']}", json=_put_body(link)).status_code == 200


@pytest.mark.parametrize(("status", "code"), [("draft", 200), ("finalized", 409), ("void", 200)])
def test_cancel_by_state(client, link, tutor, payer, status, code):
    booking = _booking(link, tutor, payer)
    _in_state(client, status)
    with patch("routers.bookings.get_calendar_service", return_value=MagicMock()):
        assert client.delete(f"/bookings/{booking['public_id']}").status_code == code


@pytest.mark.parametrize(("status", "code"), [("draft", 200), ("finalized", 409), ("void", 200)])
def test_reschedule_by_state(client, link, tutor, payer, status, code):
    booking = _booking(link, tutor, payer)
    _in_state(client, status)
    later = (NOW + timedelta(days=3)).replace(hour=10, minute=0, second=0)
    body = {"tutor_id": tutor["id"], "start": later.isoformat(), "end": (later + timedelta(hours=1)).isoformat()}
    calendar = MagicMock()  # stands in for the Google Calendar sync the route does
    calendar.events().insert().execute.return_value = {"id": "evt-new"}
    with patch("routers.bookings.get_calendar_service", return_value=calendar):
        response = client.post(f"/bookings/{booking['public_id']}/reschedule", json=body)
    assert response.status_code == code, response.json()


@pytest.mark.parametrize(("status", "code"), [("draft", 204), ("finalized", 409), ("void", 204)])
def test_hard_delete_by_state(client, link, tutor, payer, status, code):
    booking = _booking(link, tutor, payer)
    _in_state(client, status)
    assert client.delete(f"/bookings/{booking['public_id']}/permanent").status_code == code


def test_a_voided_session_is_free_again(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _set_status(client, _finalized(client), "void")
    assert client.put(f"/bookings/{booking['public_id']}", json=_put_body(link)).status_code == 200


# --- payer copy ---

def test_finalize_copies_the_payer(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _finalized(client)
    client.put(f"/contacts/{payer['id']}", json={"first_name": "Renamed", "last_name": "Payer"})
    shown = client.get(f"/invoices/{invoice['id']}").json()
    assert shown["payer_name"] == "Pat Payer"
    assert shown["payer_email"] == "pat@example.com"


def test_a_draft_shows_the_live_payer(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    client.put(f"/contacts/{payer['id']}", json={"first_name": "Renamed", "last_name": "Payer"})
    assert client.get(f"/invoices/{invoice['id']}").json()["payer_name"] == "Renamed Payer"


@pytest.mark.parametrize("status", ["draft", "finalized", "void"])
def test_a_contact_with_any_invoice_cannot_be_deleted(client, payer, status):
    item_id = _item(payer, LAST_MONTH)  # an item, not a booking: a booking would block on its own
    _in_state(client, status)
    if status == "void":
        client.delete(f"/invoice-items/{item_id}")  # leave only the invoice pointing at them
    assert client.delete(f"/contacts/{payer['id']}").status_code == 409


# --- finalize versus an edit at the same moment ---

def _in_thread(call):
    """Run a request in another thread; returns the thread and a dict that gets the response."""
    result = {}
    thread = threading.Thread(target=lambda: result.update(response=call()))
    thread.start()
    return thread, result


def test_an_edit_waits_for_finalize_then_is_refused(client, link, tutor, payer):
    """Finalize goes first: an edit arriving mid-finalize waits for its lock, then sees finalized."""
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]

    # Finalize's transaction, held open: the session's row locked, the invoice marked finalized
    finalize = TestingSessionLocal()
    finalize.query(Booking).filter(Booking.id == booking["id"]).with_for_update().one()
    finalize.query(Invoice).filter(Invoice.public_id == invoice["id"]).update({"status": "finalized"})

    thread, result = _in_thread(lambda: client.put(f"/bookings/{booking['public_id']}", json=_put_body(link)))
    thread.join(timeout=1)
    assert thread.is_alive()  # blocked on the lock, not checking a stale status

    finalize.commit()
    finalize.close()
    thread.join(timeout=10)
    assert result["response"].status_code == 409


def test_finalize_waits_for_an_edit_then_refuses(client, link, tutor, payer):
    """The edit goes first: finalize waits for its lock, then its diff sees the change."""
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]

    # The edit's transaction, held open: the session's row locked and its charge changed
    edit = TestingSessionLocal()
    row = edit.query(Booking).filter(Booking.id == booking["id"]).with_for_update().one()
    row.charge = 50
    edit.flush()

    thread, result = _in_thread(lambda: _set_status(client, invoice, "finalized"))
    thread.join(timeout=1)
    assert thread.is_alive()  # blocked on the lock

    edit.commit()
    edit.close()
    thread.join(timeout=10)
    assert result["response"].status_code == 409  # out of date: refresh first


def test_finalize_waits_for_an_item_delete(client, payer):
    """Same for invoice items: finalize waits on the item's lock, then sees it gone."""
    item_id = _item(payer, LAST_MONTH)
    _item(payer, LAST_MONTH)
    invoice = _draft_month(client)[0]

    delete = TestingSessionLocal()
    delete.query(InvoiceItem).filter(InvoiceItem.id == item_id).with_for_update().one()
    delete.query(InvoiceItem).filter(InvoiceItem.id == item_id).delete()

    thread, result = _in_thread(lambda: _set_status(client, invoice, "finalized"))
    thread.join(timeout=1)
    assert thread.is_alive()

    delete.commit()
    delete.close()
    thread.join(timeout=10)
    assert result["response"].status_code == 409


# --- the draft diff ---

def _diff(invoice):
    """(changed, gone, new) counts for a draft."""
    with TestingSessionLocal() as db:
        row = db.query(Invoice).filter(Invoice.public_id == invoice["id"]).one()
        diff = draft_diff(db, row, db.get(Settings, 1))
        return len(diff.changed), len(diff.gone), len(diff.new)


def _move(booking, start):
    """An admin moving a session in place (direct edit isn't built yet)."""
    with TestingSessionLocal() as db:
        row = db.get(Booking, booking["id"])
        row.start, row.end = start, start + timedelta(hours=1)
        db.commit()


def test_a_fresh_draft_is_clean(client, link, tutor, payer):
    _booking(link, tutor, payer)
    _item(payer, LAST_MONTH)
    assert _diff(_draft_month(client)[0]) == (0, 0, 0)


def test_a_moved_session_is_changed(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    _move(booking, LAST_MONTH + timedelta(days=1))
    assert _diff(invoice) == (1, 0, 0)


def test_a_new_charge_is_changed(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    client.put(f"/bookings/{booking['public_id']}", json={**_put_body(link), "charge": 50})
    assert _diff(invoice) == (1, 0, 0)


def test_a_deleted_session_is_gone(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    client.delete(f"/bookings/{booking['public_id']}/permanent")
    assert _diff(invoice) == (0, 1, 0)


def test_a_cancelled_session_is_gone(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    with patch("routers.bookings.get_calendar_service", return_value=MagicMock()):
        client.delete(f"/bookings/{booking['public_id']}")
    assert _diff(invoice) == (0, 1, 0)


def test_a_session_moved_out_of_the_month_is_gone(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    _move(booking, MONTH_START + timedelta(hours=1))
    assert _diff(invoice) == (0, 1, 0)


def test_a_late_session_and_item_are_new(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=2))
    _item(payer, LAST_MONTH)
    assert _diff(invoice) == (0, 0, 2)


def test_an_ad_hoc_invoice_has_nothing_new(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _ad_hoc(client, payer, [booking["public_id"]])
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=2))
    _move(booking, LAST_MONTH + timedelta(days=1))
    assert _diff(invoice) == (1, 0, 0)


def test_get_returns_the_diff_for_a_draft(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    line_id = invoice["lines"][0]["id"]
    client.put(f"/invoices/{invoice['id']}/lines/{line_id}", json={"adjustment_amount": -5})
    client.put(f"/bookings/{booking['public_id']}", json={**_put_body(link), "charge": 50})
    diff = client.get(f"/invoices/{invoice['id']}").json()["diff"]
    assert diff["is_clean"] is False
    change = diff["changed"][0]
    assert (change["line_id"], change["was"]["amount"], change["now"]["amount"]) == (line_id, 80.0, 50.0)
    assert change["drops_adjustment"] is True


def test_an_issued_invoice_has_no_diff(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _finalized(client)
    assert client.get(f"/invoices/{invoice['id']}").json()["diff"] is None


def test_refresh_applies_the_whole_diff(client, link, tutor, payer):
    changed = _booking(link, tutor, payer)
    gone = _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))
    invoice = _draft_month(client)[0]
    client.put(f"/bookings/{changed['public_id']}", json={**_put_body(link), "charge": 50})
    client.delete(f"/bookings/{gone['public_id']}/permanent")
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=2))  # new

    response = client.post(f"/invoices/{invoice['id']}/refresh")
    assert response.status_code == 200
    body = response.json()
    applied = body["applied"]
    assert (len(applied["changed"]), len(applied["gone"]), len(applied["new"])) == (1, 1, 1)
    assert sorted(line["amount"] for line in body["invoice"]["lines"]) == [50.0, 80.0]
    assert body["invoice"]["total"] == 130.0
    assert _diff(invoice) == (0, 0, 0)


def test_refresh_drops_a_changed_lines_adjustment(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    line_id = invoice["lines"][0]["id"]
    client.put(f"/invoices/{invoice['id']}/lines/{line_id}", json={"adjustment_amount": -5})
    client.put(f"/bookings/{booking['public_id']}", json={**_put_body(link), "charge": 50})
    line = client.post(f"/invoices/{invoice['id']}/refresh").json()["invoice"]["lines"][0]
    assert (line["amount"], line["adjustment_amount"]) == (50.0, None)


def test_refresh_keeps_an_unchanged_lines_adjustment(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    line_id = invoice["lines"][0]["id"]
    client.put(f"/invoices/{invoice['id']}/lines/{line_id}", json={"adjustment_amount": -5})
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=2))  # something else changes
    lines = client.post(f"/invoices/{invoice['id']}/refresh").json()["invoice"]["lines"]
    kept = next(line for line in lines if line["id"] == line_id)
    assert kept["adjustment_amount"] == -5.0


def _cancel(client, booking):
    with patch("routers.bookings.get_calendar_service", return_value=MagicMock()):
        client.delete(f"/bookings/{booking['public_id']}")


def _rename_attendee(client, payer):
    client.put(f"/contacts/{payer['id']}", json={"first_name": "Renamed", "last_name": "Payer"})


# Every way a calendar draft goes stale. Each gets the draft's booking and its context.
STALE = {
    "charge changed": lambda c, b, link, tutor, payer: c.put(f"/bookings/{b['public_id']}", json={**_put_body(link), "charge": 50}),
    "moved in the month": lambda c, b, link, tutor, payer: _move(b, LAST_MONTH + timedelta(days=1)),
    "attendee renamed": lambda c, b, link, tutor, payer: _rename_attendee(c, payer),
    "deleted": lambda c, b, link, tutor, payer: c.delete(f"/bookings/{b['public_id']}/permanent"),
    "cancelled": lambda c, b, link, tutor, payer: _cancel(c, b),
    "moved out of the month": lambda c, b, link, tutor, payer: _move(b, MONTH_START + timedelta(hours=1)),
    "new session": lambda c, b, link, tutor, payer: _booking(link, tutor, payer, LAST_MONTH + timedelta(days=2)),
    "new item": lambda c, b, link, tutor, payer: _item(payer, LAST_MONTH),
}


@pytest.mark.parametrize("change", STALE)
def test_a_stale_draft_cannot_be_finalized(client, link, tutor, payer, change):
    booking = _booking(link, tutor, payer)
    _item(payer, LAST_MONTH - timedelta(days=1))  # an item already on it, so "deleted" still leaves a line
    invoice = _draft_month(client)[0]
    STALE[change](client, booking, link, tutor, payer)
    assert _set_status(client, invoice, "finalized").status_code == 409
    client.post(f"/invoices/{invoice['id']}/refresh")
    assert _set_status(client, invoice, "finalized").status_code == 200


def test_a_deleted_item_blocks_finalizing(client, payer):
    item_id = _item(payer, LAST_MONTH)
    _item(payer, LAST_MONTH)
    invoice = _draft_month(client)[0]
    client.delete(f"/invoice-items/{item_id}")
    assert _set_status(client, invoice, "finalized").status_code == 409


def test_a_stale_ad_hoc_invoice_cannot_be_finalized(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _ad_hoc(client, payer, [booking["public_id"]])
    _move(booking, LAST_MONTH + timedelta(days=1))
    assert _set_status(client, invoice, "finalized").status_code == 409


def test_a_stale_subscription_draft_cannot_be_finalized(client, payer, link, tutor):
    """Built as rows: simulates an enrollment made last month."""
    rate = client.post("/rates/", json={
        "name": "Monthly", "amount": 400, "unit": "per_month", "included_minutes": 60, "overage_amount": 60,
    }).json()
    started = MONTH_START - relativedelta(months=1)
    with TestingSessionLocal() as db:
        enrollment = Enrollment(contact_id=payer["id"], started_at=started,
                                rates=[EnrollmentRate(effective_from=started, rate_id=rate["id"])])
        db.add(enrollment)
        db.commit()
        enrollment_id = enrollment.id
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    _booking(link, tutor, payer, LAST_MONTH)  # a late session in the previous cycle
    assert _set_status(client, invoice, "finalized").status_code == 409


def test_a_clean_draft_finalizes(client, link, tutor, payer):
    _booking(link, tutor, payer)
    assert _set_status(client, _draft_month(client)[0], "finalized").status_code == 200


def test_only_a_draft_can_be_refreshed(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _finalized(client)
    assert client.post(f"/invoices/{invoice['id']}/refresh").status_code == 409


def test_a_subscription_draft_sees_a_late_session(client, payer, link, tutor):
    """Built as rows: simulates an enrollment made last month."""
    rate = client.post("/rates/", json={
        "name": "Monthly", "amount": 400, "unit": "per_month", "included_minutes": 60, "overage_amount": 60,
    }).json()
    started = MONTH_START - relativedelta(months=1)
    with TestingSessionLocal() as db:
        enrollment = Enrollment(contact_id=payer["id"], started_at=started,
                                rates=[EnrollmentRate(effective_from=started, rate_id=rate["id"])])
        db.add(enrollment)
        db.commit()
        enrollment_id = enrollment.id
    _booking(link, tutor, payer, LAST_MONTH)  # uses the hour included
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    assert _diff(invoice) == (0, 0, 0)
    # A late session before it: it takes the hour, so the first one becomes overage
    _booking(link, tutor, payer, LAST_MONTH - timedelta(days=1))
    assert _diff(invoice) == (1, 0, 1)


# --- drafting a subscription cycle by hand ---

def _subscription(client, payer):
    rate = client.post("/rates/", json={
        "name": "Monthly", "amount": 400, "unit": "per_month", "included_minutes": 240, "overage_amount": 60,
    }).json()
    return client.post("/enrollments/", json={
        "contact_id": payer["id"], "rate_id": rate["id"], "started_at": MONTH_START.isoformat(),
    }).json()


def test_a_subscription_cycle_can_be_drafted_by_hand(client, payer):
    enrollment = _subscription(client, payer)
    body = {"enrollment_id": enrollment["id"], "cycle": NOW.isoformat()}
    first = client.post("/invoices/subscription", json=body)
    assert first.status_code == 201, first.json()
    assert client.post("/invoices/subscription", json=body).status_code == 409  # live invoice
    _set_status(client, first.json(), "finalized")
    _set_status(client, first.json(), "void")
    assert client.post("/invoices/subscription", json=body).status_code == 201  # voided: allowed


def test_the_subscription_job_skips_a_voided_cycle(client, payer):
    enrollment = _subscription(client, payer)
    with TestingSessionLocal() as db:
        assert [e for e, _ in due_subscription_cycles(db, db.get(Settings, 1))] == [enrollment["id"]]
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment["id"], "cycle": NOW.isoformat()}).json()
    _set_status(client, invoice, "finalized")
    _set_status(client, invoice, "void")
    with TestingSessionLocal() as db:
        assert due_subscription_cycles(db, db.get(Settings, 1)) == []


def test_a_subscription_fee_line_is_fixed(client, payer):
    enrollment = _subscription(client, payer)
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment["id"], "cycle": NOW.isoformat()}).json()
    fee_line = invoice["lines"][0]
    assert client.delete(f"/invoices/{invoice['id']}/lines/{fee_line['id']}").status_code == 409


def test_a_first_cycle_takes_no_items(client, payer):
    enrollment = _subscription(client, payer)
    _item(payer, NOW - timedelta(minutes=1))  # payer-level, issued this cycle
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment["id"], "cycle": NOW.isoformat()}).json()
    assert [line["invoice_item_id"] for line in invoice["lines"]] == [None]  # the fee alone


def test_a_cycle_takes_items_issued_in_the_previous_cycle(client, payer):
    """Built as rows: simulates an enrollment made last month (the API won't backdate into it now)."""
    rate = client.post("/rates/", json={
        "name": "Monthly", "amount": 400, "unit": "per_month", "included_minutes": 240, "overage_amount": 60,
    }).json()
    started = MONTH_START - relativedelta(months=1)
    with TestingSessionLocal() as db:
        enrollment = Enrollment(contact_id=payer["id"], started_at=started,
                                rates=[EnrollmentRate(effective_from=started, rate_id=rate["id"])])
        db.add(enrollment)
        db.commit()
        enrollment_id = enrollment.id
    previous = _item(payer, LAST_MONTH, attendee=payer)            # in the previous cycle: taken
    _item(payer, started - timedelta(days=1), attendee=payer)       # before it: left for its own period
    _item(payer, NOW - timedelta(minutes=1), attendee=payer)        # this cycle: waits for the next invoice
    _item(payer, LAST_MONTH)                                        # payer-level: calendar invoice
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()})
    assert invoice.status_code == 201, invoice.json()
    assert [line["invoice_item_id"] for line in invoice.json()["lines"] if line["invoice_item_id"]] == [previous]


def test_only_a_subscription_has_cycles_to_draft(client, payer):
    rate = client.post("/rates/", json={"name": "Hourly", "amount": 50, "unit": "per_hour"}).json()
    enrollment = client.post("/enrollments/", json={
        "contact_id": payer["id"], "rate_id": rate["id"], "started_at": MONTH_START.isoformat(),
    }).json()
    body = {"enrollment_id": enrollment["id"], "cycle": NOW.isoformat()}
    assert client.post("/invoices/subscription", json=body).status_code == 409
    assert client.post("/invoices/subscription", json={**body, "enrollment_id": 9999}).status_code == 404


# --- missed ---

def _missed(client):
    response = client.get("/invoices/missed")
    assert response.status_code == 200, response.json()
    return response.json()


def _last_month_subscription(client, payer):
    """Built as rows: an enrollment that started last month."""
    rate = client.post("/rates/", json={
        "name": "Monthly", "amount": 400, "unit": "per_month", "included_minutes": 240, "overage_amount": 60,
    }).json()
    started = MONTH_START - relativedelta(months=1)
    with TestingSessionLocal() as db:
        enrollment = Enrollment(contact_id=payer["id"], started_at=started,
                                rates=[EnrollmentRate(effective_from=started, rate_id=rate["id"])])
        db.add(enrollment)
        db.commit()
        return enrollment.id


def test_a_session_released_by_a_void_is_missed(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _set_status(client, _finalized(client), "void")
    assert [s["id"] for s in _missed(client)["calendar_sessions"]] == [booking["public_id"]]


def test_a_session_in_a_month_with_no_invoice_is_not_missed(client, link, tutor, payer):
    _booking(link, tutor, payer)
    assert _missed(client)["count"] == 0


def test_an_item_issued_in_an_invoiced_month_is_missed(client, link, tutor, payer):
    _booking(link, tutor, payer)
    _finalized(client)
    item_id = _item(payer, LAST_MONTH)  # added after the month was invoiced
    assert [i["id"] for i in _missed(client)["calendar_items"]] == [item_id]


def test_an_ad_hoc_invoice_does_not_make_a_month_invoiced(client, link, tutor, payer):
    billed = _booking(link, tutor, payer)
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))
    _ad_hoc(client, payer, [billed["public_id"]])
    assert _missed(client)["count"] == 0


def test_billing_a_missed_session_clears_it(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _set_status(client, _finalized(client), "void")
    _ad_hoc(client, payer, [booking["public_id"]])
    assert _missed(client)["count"] == 0


def test_a_started_cycle_with_no_invoice_is_missed(client, payer):
    enrollment = _subscription(client, payer)
    cycles = _missed(client)["cycles"]
    assert [c["enrollment_id"] for c in cycles] == [enrollment["id"]]


def test_a_subscription_session_released_by_a_void_is_missed(client, link, tutor, payer):
    enrollment_id = _last_month_subscription(client, payer)
    booking = _booking(link, tutor, payer, LAST_MONTH)  # last cycle: billed on this cycle's invoice
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    _set_status(client, invoice, "finalized")
    _set_status(client, invoice, "void")
    missed = _missed(client)
    assert [s["id"] for s in missed["subscription_sessions"]] == [booking["public_id"]]
    assert missed["calendar_sessions"] == []
    # Plus last month's cycle, never invoiced
    assert len(missed["cycles"]) == 1
    assert missed["count"] == 2


def test_a_payer_level_item_goes_on_the_calendar_invoice_not_the_subscription(client, payer):
    enrollment_id = _last_month_subscription(client, payer)
    item_id = _item(payer, LAST_MONTH)
    subscription = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    assert [line["invoice_item_id"] for line in subscription["lines"]] == [None]  # the fee alone
    calendar = _draft_month(client)
    assert [line["invoice_item_id"] for line in calendar[0]["lines"]] == [item_id]


def test_a_payer_level_item_released_by_a_void_is_missed(client, payer):
    _last_month_subscription(client, payer)
    item_id = _item(payer, LAST_MONTH)
    _set_status(client, _finalized(client), "void")
    missed = _missed(client)
    assert [i["id"] for i in missed["calendar_items"]] == [item_id]
    assert missed["subscription_items"] == []


def test_a_subscription_item_released_by_a_void_is_missed(client, payer):
    enrollment_id = _last_month_subscription(client, payer)
    item_id = _item(payer, LAST_MONTH, attendee=payer)
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    _set_status(client, invoice, "finalized")
    _set_status(client, invoice, "void")
    assert [i["id"] for i in _missed(client)["subscription_items"]] == [item_id]


# --- past sessions still virtual (the extend job fell behind) ---

LAST_MONTH_START = MONTH_START - relativedelta(months=1)


def test_the_calendar_draft_bills_past_sessions_that_were_still_virtual(client, virtual_series):
    invoice = _draft_month(client)[0]
    last_month = series_rows(virtual_series["id"], LAST_MONTH_START, MONTH_START)
    assert len(last_month) >= 4
    assert {line["booking_id"] for line in invoice["lines"]} == {b.public_id for b in last_month}


def test_the_subscription_draft_bills_past_sessions_that_were_still_virtual(client, payer, virtual_series):
    enrollment_id = _last_month_subscription(client, payer)
    invoice = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    last_month = series_rows(virtual_series["id"], LAST_MONTH_START, MONTH_START)
    assert len(last_month) >= 4
    assert {line["booking_id"] for line in invoice["lines"] if line["booking_id"]} == {b.public_id for b in last_month}


def test_an_ad_hoc_draft_makes_the_rows_the_picker_lists(client, payer, virtual_series):
    _ad_hoc(client, payer)
    assert len(series_rows(virtual_series["id"])) == virtual_series["past"]
    picker = client.get(f"/bookings/?billable=true&payer_ids={payer['id']}&page_size=100").json()
    assert len(picker["items"]) == virtual_series["past"]


def test_the_missed_view_makes_no_rows(client, virtual_series):
    client.get("/invoices/missed")
    assert series_rows(virtual_series["id"]) == []


def test_making_past_rows_twice_adds_nothing(client, payer, virtual_series):
    _ad_hoc(client, payer)
    _ad_hoc(client, payer)
    assert len(series_rows(virtual_series["id"])) == virtual_series["past"]


# --- unpriced sessions: shown and billable, only finalize waits for a price ---

def _unprice(booking):
    """No charge, no enrollment, no rate: nothing prices it."""
    with TestingSessionLocal() as db:
        db.get(Booking, booking["id"]).rate_id = None
        db.commit()


def _line(invoice):
    return invoice["lines"][0]


def _set_price(client, invoice, price):
    return client.put(f"/invoices/{invoice['id']}/lines/{_line(invoice)['id']}/price", json={"price": price})


def test_the_calendar_draft_takes_an_unpriced_session(client, link, tutor, payer):
    _booking(link, tutor, payer)
    _unprice(_booking(link, tutor, payer, LAST_MONTH + timedelta(days=1)))
    invoice = _draft_month(client)[0]
    assert sorted(line["amount"] is None for line in invoice["lines"]) == [False, True]
    assert invoice["unpriced_count"] == 1
    assert invoice["total"] == 80  # the unpriced line adds nothing yet


def test_the_picker_adds_an_unpriced_session(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _unprice(booking)
    invoice = _ad_hoc(client, payer, [booking["public_id"]])
    assert _line(invoice)["amount"] is None


def test_finalize_waits_for_every_price(client, link, tutor, payer):
    _unprice(_booking(link, tutor, payer))
    invoice = _draft_month(client)[0]
    assert _set_status(client, invoice, "finalized").status_code == 409
    assert _set_price(client, invoice, 60).status_code == 200
    assert _set_status(client, invoice, "finalized").status_code == 200


def test_setting_a_price_writes_the_session_charge(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _unprice(booking)
    invoice = _set_price(client, _draft_month(client)[0], 60).json()
    assert (_line(invoice)["amount"], invoice["total"], invoice["unpriced_count"]) == (60, 60, 0)
    with TestingSessionLocal() as db:
        assert db.get(Booking, booking["id"]).charge == 60
    assert _diff(invoice) == (0, 0, 0)  # line and session agree


def test_setting_a_price_on_a_priced_line_replaces_it_and_drops_the_adjustment(client, link, tutor, payer):
    _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    client.put(f"/invoices/{invoice['id']}/lines/{_line(invoice)['id']}", json={"adjustment_amount": -10})
    line = _line(_set_price(client, invoice, 50).json())
    assert (line["amount"], line["adjustment_amount"], line["charged_amount"]) == (50, None, 50)


def test_only_a_calendar_session_line_can_be_priced(client, link, tutor, payer):
    _item(payer, LAST_MONTH)
    item_invoice = _draft_month(client)[0]
    assert _set_price(client, item_invoice, 10).status_code == 409  # an invoice item has its own amount

    enrollment_id = _last_month_subscription(client, payer)
    subscription = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()}).json()
    fee_line = next(line for line in subscription["lines"] if line["enrollment_id"])
    url = f"/invoices/{subscription['id']}/lines/{fee_line['id']}/price"
    assert client.put(url, json={"price": 10}).status_code == 409


def test_an_unpriced_line_cannot_be_adjusted(client, link, tutor, payer):
    _unprice(_booking(link, tutor, payer))
    invoice = _draft_month(client)[0]
    url = f"/invoices/{invoice['id']}/lines/{_line(invoice)['id']}"
    assert client.put(url, json={"adjustment_percent": 10}).status_code == 409


def test_losing_a_price_is_a_change_not_gone(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    _unprice(booking)
    assert _diff(invoice) == (1, 0, 0)
    refreshed = client.post(f"/invoices/{invoice['id']}/refresh").json()["invoice"]
    assert (_line(refreshed)["amount"], refreshed["unpriced_count"]) == (None, 1)


# --- lines point at what they bill ---

def test_a_session_can_be_on_only_one_line(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    with TestingSessionLocal() as db:
        first = Invoice(payer_id=payer["id"])
        second = Invoice(payer_id=payer["id"])
        first.lines.append(InvoiceLine(booking_id=booking["id"], description="a", amount=80))
        second.lines.append(InvoiceLine(booking_id=booking["id"], description="b", amount=80))
        db.add_all([first, second])
        with pytest.raises(IntegrityError):
            db.commit()


def test_removing_a_line_makes_its_session_billable_again(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _ad_hoc(client, payer, [booking["public_id"]])
    client.delete(f"/invoices/{invoice['id']}/lines/{_line(invoice)['id']}")
    picker = client.get(f"/bookings/?billable=true&payer_ids={payer['id']}").json()["items"]
    assert [b["id"] for b in picker] == [booking["public_id"]]


# --- subscription pricing ---

def _subscription_rows(client, payer, started, ended=None, included=60):
    """Built as rows, so it can start in a closed month. $400 a month, $60 an hour over."""
    rate = client.post("/rates/", json={
        "name": f"Monthly {included}", "amount": 400, "unit": "per_month",
        "included_minutes": included, "overage_amount": 60,
    }).json()
    with TestingSessionLocal() as db:
        enrollment = Enrollment(contact_id=payer["id"], started_at=started, ended_at=ended,
                                rates=[EnrollmentRate(effective_from=started, rate_id=rate["id"])])
        db.add(enrollment)
        db.commit()
        return enrollment.id


def _set(booking, **fields):
    with TestingSessionLocal() as db:
        row = db.get(Booking, booking["id"])
        for name, value in fields.items():
            setattr(row, name, value)
        db.commit()


def _draft_cycle(client, enrollment_id):
    response = client.post("/invoices/subscription", json={"enrollment_id": enrollment_id, "cycle": NOW.isoformat()})
    assert response.status_code == 201, response.json()
    return response.json()


def _session_amounts(invoice):
    """Session line amounts, in session order."""
    sessions = sorted((line for line in invoice["lines"] if line["booking_id"]), key=lambda line: line["booking_start"])
    return [line["amount"] for line in sessions]


def test_sessions_use_the_allowance_then_go_to_overage(client, link, tutor, payer):
    enrollment_id = _subscription_rows(client, payer, LAST_MONTH_START)
    _set(_booking(link, tutor, payer, LAST_MONTH), charge=5)               # covered; charge ignored
    _set(_booking(link, tutor, payer, LAST_MONTH + timedelta(days=1)), status="cancelled")  # uses allowance too
    long = _booking(link, tutor, payer, LAST_MONTH + timedelta(days=2))
    _set(long, end=LAST_MONTH + timedelta(days=2, hours=1, minutes=30))  # 90 minutes over
    _set(_booking(link, tutor, payer, LAST_MONTH + timedelta(days=3)), status="rescheduled")  # moved away: not billed
    invoice = _draft_cycle(client, enrollment_id)
    assert _session_amounts(invoice) == [0, 60, 90]
    assert [line["amount"] for line in invoice["lines"] if line["enrollment_id"]] == [400]


def test_a_no_show_uses_the_allowance(client, link, tutor, payer):
    enrollment_id = _subscription_rows(client, payer, LAST_MONTH_START)
    _set(_booking(link, tutor, payer, LAST_MONTH), status="no_show")
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))
    assert _session_amounts(_draft_cycle(client, enrollment_id)) == [0, 60]


def test_a_no_show_on_a_finalized_invoice_cannot_be_changed(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    _finalized(client)
    assert client.post(f"/bookings/{booking['public_id']}/no-show").status_code == 409


def test_the_session_crossing_the_allowance_splits(client, link, tutor, payer):
    enrollment_id = _subscription_rows(client, payer, LAST_MONTH_START, included=90)
    _booking(link, tutor, payer, LAST_MONTH)
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))
    assert _session_amounts(_draft_cycle(client, enrollment_id)) == [0, 30]  # 30 covered, 30 over


def test_a_subscription_session_refuses_a_charge(client, link, tutor, payer):
    _subscription_rows(client, payer, LAST_MONTH_START)
    booking = _booking(link, tutor, payer)
    response = client.put(f"/bookings/{booking['public_id']}", json={**_put_body(link), "charge": 5})
    assert response.status_code == 409


def test_a_cycle_anchored_on_the_31st_ends_on_the_last_day_of_shorter_months():
    enrollment = Enrollment(started_at=datetime(2026, 1, 31, 12, tzinfo=UTC))
    utc = ZoneInfo("UTC")
    assert _cycle_bounds(enrollment, datetime(2026, 2, 15, tzinfo=UTC), utc) == (
        datetime(2026, 1, 31, 12, tzinfo=UTC), datetime(2026, 2, 28, 12, tzinfo=UTC))
    assert _cycle_bounds(enrollment, datetime(2026, 3, 30, tzinfo=UTC), utc) == (
        datetime(2026, 2, 28, 12, tzinfo=UTC), datetime(2026, 3, 31, 12, tzinfo=UTC))


def test_the_final_invoice_is_usage_only(client, link, tutor, payer):
    enrollment_id = _subscription_rows(client, payer, LAST_MONTH_START - relativedelta(months=1), ended=MONTH_START)
    _booking(link, tutor, payer)
    invoice = _draft_cycle(client, enrollment_id)
    assert [line["enrollment_id"] for line in invoice["lines"]] == [None]  # the session, no fee


def test_a_session_before_the_subscription_goes_on_the_calendar_invoice(client, link, tutor, payer):
    _subscription_rows(client, payer, LAST_MONTH)
    before = _booking(link, tutor, payer, LAST_MONTH - timedelta(days=3))
    _booking(link, tutor, payer, LAST_MONTH + timedelta(days=1))  # under the subscription
    lines = _draft_month(client)[0]["lines"]
    assert [(line["booking_id"], line["amount"]) for line in lines] == [(before["public_id"], 80)]


# --- what the picker lists ---

def _picker_ids(client, payer):
    items = client.get(f"/bookings/?billable=true&payer_ids={payer['id']}").json()["items"]
    return {b["id"]: b["billable_amount"] for b in items}


def test_the_picker_lists_a_free_session_and_skips_moved_and_subscription_ones(client, link, tutor, payer):
    free = _booking(link, tutor, payer, LAST_MONTH - timedelta(days=3))
    _set(free, charge=0)
    _set(_booking(link, tutor, payer, LAST_MONTH - timedelta(days=2)), status="rescheduled")
    _subscription_rows(client, payer, LAST_MONTH)
    _set(_booking(link, tutor, payer, LAST_MONTH + timedelta(days=1)), charge=5)  # on a subscription: never here
    assert _picker_ids(client, payer) == {free["public_id"]: 0}


# --- the diff follows the session's payer and attendee ---

def _contact(client, first):
    return client.post("/contacts/", json={"first_name": first, "last_name": "X"}).json()


def test_a_session_moved_to_another_payer_is_gone(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    _set(booking, payer_id=_contact(client, "Other")["id"])
    assert _diff(invoice) == (0, 1, 0)


def test_a_session_moved_to_another_attendee_is_changed(client, link, tutor, payer):
    booking = _booking(link, tutor, payer)
    invoice = _draft_month(client)[0]
    _set(booking, attendee_id=_contact(client, "Sibling")["id"])
    assert _diff(invoice) == (1, 0, 0)  # the description names the attendee


# --- late subscription sessions: their cycle's invoice is already finalized ---

TWO_MONTHS_AGO = LAST_MONTH_START - relativedelta(months=1)


def _late_setup(client, link, tutor, payer, finalize=True):
    """A subscription from two months ago whose last-month invoice (billing the first cycle) is out,
    then a session in that first cycle recorded late."""
    enrollment_id = _subscription_rows(client, payer, TWO_MONTHS_AGO)
    body = {"enrollment_id": enrollment_id, "cycle": LAST_MONTH.isoformat()}
    issued = client.post("/invoices/subscription", json=body).json()
    if finalize:
        _set_status(client, issued, "finalized")
    late = _booking(link, tutor, payer, TWO_MONTHS_AGO + timedelta(days=10))
    return enrollment_id, late


def _late_lines(invoice):
    return [line for line in invoice["lines"] if line["description"].endswith("(late)")]


def test_a_late_session_goes_on_the_next_invoice_outside_the_allowance(client, link, tutor, payer):
    enrollment_id, late = _late_setup(client, link, tutor, payer)
    _booking(link, tutor, payer, LAST_MONTH)  # last cycle's session: still uses the allowance
    invoice = _draft_cycle(client, enrollment_id)
    assert [(line["booking_id"], line["amount"]) for line in _late_lines(invoice)] == [(late["public_id"], None)]
    on_time = [line["amount"] for line in invoice["lines"] if line["booking_id"] and line not in _late_lines(invoice)]
    assert on_time == [0]  # the late one didn't use up the allowance
    assert _missed(client)["subscription_sessions"] == []


def test_a_late_session_is_priced_by_hand(client, link, tutor, payer):
    enrollment_id, _ = _late_setup(client, link, tutor, payer)
    invoice = _draft_cycle(client, enrollment_id)
    assert _set_status(client, invoice, "finalized").status_code == 409  # unpriced
    url = f"/invoices/{invoice['id']}/lines/{_late_lines(invoice)[0]['id']}/price"
    assert client.put(url, json={"price": 60}).status_code == 200
    assert _diff(invoice) == (0, 0, 0)  # the price lives on the session, so a redraft agrees
    assert _set_status(client, invoice, "finalized").status_code == 200


def test_a_session_whose_invoice_is_still_a_draft_is_not_late(client, link, tutor, payer):
    enrollment_id, _ = _late_setup(client, link, tutor, payer, finalize=False)
    assert _late_lines(_draft_cycle(client, enrollment_id)) == []  # its own draft takes it

