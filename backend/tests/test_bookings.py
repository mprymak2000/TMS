from datetime import date, datetime, timedelta, UTC
from uuid import uuid4
import time
from unittest.mock import patch, MagicMock
import pytest
from conftest import TestingSessionLocal, series_rows
from booking_utils import _ensure_occurrence
from models import Booking, BookingSeries, Settings, Tutor
from tasks import extend_single_series
from schemas import BookingResponse
from routers.bookings import PAGE_SIZE, DEFAULT_PAGE_SIZE


def _all_bookings():
    """Raw DB truth (all rows, any status) — direct DB query, distinct from GET /bookings/
    (which merges in virtual occurrences and applies time_min/time_max filtering)."""
    with TestingSessionLocal() as db:
        rows = db.query(Booking).order_by(Booking.id).all()
        return [BookingResponse.model_validate(b).model_dump(mode="json") for b in rows]


tutor_payload = {"first_name": "Tutor", "last_name": "Test", "pay_rate": 0, "calendar_id": "tutor@calendar.com"}

# Standalone — each POST creates exactly 1 Booking row
# Optional on create, required on PUT (full replace) — this gets spread into both.
booking_link_standalone = {
    "slug": "one-off-session",
    "duration_minutes": 90,
    "recurring": False,
    "cancel_mode": "auto",
    "reschedule_mode": "auto",
    "series_cancel_mode": "auto",
    "series_reschedule_mode": "auto",
}

# Recurring indefinite (Mode C) — each POST creates 27 rows (week 0..26)
booking_link_recurring = {
    "slug": "tutoring-session",
    "duration_minutes": 90,
    "recurring": True,
    "cancel_mode": "auto",
    "reschedule_mode": "auto",
    "series_cancel_mode": "auto",
    "series_reschedule_mode": "auto",
}

booking_link_strict_notice = {
    "slug": "strict-notice-session",
    "duration_minutes": 90,
    "recurring": False,
    # 50M-minute notice: booking in 2099 (~38.4M min away) is always inside the window,
    # so token endpoints queue a request instead of executing immediately
    "cancel_mode": "auto_window_request",
    "cancel_notice_minutes": 50000000,
    "reschedule_mode": "auto_window_request",
    "reschedule_notice_minutes": 50000000,
}

booking_link_recurring_strict_notice = {
    **booking_link_strict_notice,
    "slug": "recurring-strict-notice-session",
    "recurring": True,
}

booking_payload = {
    "tutor_id": None,
    "booking_link_id": None,
    "start": "2099-06-10T16:00:00-04:00",
    "end": "2099-06-10T17:30:00-04:00",
    # No attendee block: the payer is booking for themselves, so both FKs land on one contact.
    "payer": {
        "first_name": "Test",
        "last_name": "Smith",
        "email": "alex@example.com",
        "phone": "555-1234",
    },
}

reschedule_payload = {
    "tutor_id": None,
    "start": "2099-08-10T16:00:00-04:00",
    "end": "2099-08-10T17:30:00-04:00",
}

MOCK_EVENT_ID = "google_event_abc123"
MOCK_INSTANCE_ID = "google_event_abc123_instance"


class _FakeBatch:
    """Minimal stand-in for google-api-python-client's BatchHttpRequest — real success responses
    for each added request, so batched-delete code paths are genuinely exercised in tests
    instead of silently no-op'd by a generic MagicMock."""
    def __init__(self, callback=None):
        self._callback = callback
        self._requests = []

    def add(self, request, request_id=None, callback=None):
        self._requests.append((request_id, callback or self._callback))
        return self

    def execute(self):
        for request_id, cb in self._requests:
            if cb:
                cb(request_id, {}, None)


def mock_calendar_service():
    svc = MagicMock()
    svc.events().insert().execute.return_value = {"id": MOCK_EVENT_ID}
    svc.events().delete().execute.return_value = {}
    svc.events().patch().execute.return_value = {"id": MOCK_EVENT_ID}
    svc.events().get().execute.return_value = {"id": MOCK_EVENT_ID, "summary": "old"}
    svc.events().instances().execute.return_value = {"items": [{"id": MOCK_INSTANCE_ID, "start": {"dateTime": "2099-06-10T20:00:00Z"}, "end": {"dateTime": "2099-06-10T21:30:00Z"}}]}
    svc.new_batch_http_request.side_effect = lambda callback=None: _FakeBatch(callback)
    return svc


# Wide open, every day. create_booking/reschedule now require the slot to sit inside the tutor's
# schedule, and these tests are about booking mechanics, not availability — a narrow schedule would
# make most of them fail for a reason they aren't testing. Schedule enforcement has its own tests
# below; slot generation is covered in test_available_slots.py.
_schedule = {
    "name": "Default",
    "is_default": True,
    "timezone": "America/New_York",
    "days": [{"day_of_week": d, "start_time": "00:00:00", "end_time": "23:59:00"} for d in range(7)],
}


def make_tutor_with_schedule(client):
    tutor = client.post("/tutors/", json=tutor_payload).json()
    schedule = client.post("/schedules/", json={**_schedule, "tutor_id": tutor["id"]}).json()
    return tutor, [{"tutor_id": tutor["id"], "schedule_id": schedule["id"]}]


def setup_standalone(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability}).json()
    return tutor, booking_link


def setup_recurring(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability}).json()
    return tutor, booking_link


def setup_strict_notice(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_strict_notice, "availability": availability}).json()
    return tutor, booking_link


def setup_recurring_strict_notice(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_recurring_strict_notice, "availability": availability}).json()
    return tutor, booking_link


# ── CREATE ──────────────────────────────────────────────────────────────────

def test_create_standalone_booking(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["payer"]["first_name"] == "Test"
    assert data["tutor_id"] == tutor["id"]
    assert data["google_event_id"] == MOCK_EVENT_ID
    assert data["series_id"] is None
    assert data["status"] == "confirmed"
    assert data["request"] is None


def test_create_recurring_booking_creates_series(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["series_id"] is not None
    assert data["status"] == "confirmed"
    # Mode C indefinite: 1 row created upfront; chained trigger generates the rest
    assert len(_all_bookings()) == 1


def test_create_booking_mode_a_fixed_expiry(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        "slug": "summer-class",
        "duration_minutes": 60,
        "recurring": True,
        "expires_on": "2099-09-01",
        "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201
    assert response.json()["series_id"] is not None
    all_bookings = _all_bookings()
    assert all(b["start"][:10] <= "2099-09-01" for b in all_bookings)
    assert len(all_bookings) == 12  # Jun 10 .. Aug 26 (12 Tuesdays ≤ Sep 1)


def test_create_booking_mode_b_locked(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        "slug": "8-week-course",
        "duration_minutes": 60,
        "recurring": True,
        "count": 8,
        "booker_can_set_recur_until": False,
        "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201
    assert len(_all_bookings()) == 8  # weeks 0..7


def test_create_booking_mode_b_booker_set(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        "slug": "flexible-course",
        "duration_minutes": 60,
        "recurring": True,
        "count": 8,
        "booker_can_set_count": True,
        "availability": availability,
    }).json()
    payload = {
        **booking_payload,
        "tutor_id": tutor["id"],
        "booking_link_id": booking_link["id"],
        "recur_count": 5,  # booker shortens the 8-week default to 5 sessions
    }
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201
    assert len(_all_bookings()) == 5  # Jun 10, 17, 24, Jul 1, 8


def test_create_booking_tutor_not_found(client):
    _, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": 9999, "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/", json=payload).status_code == 404


def test_create_booking_booking_link_not_found(client):
    tutor, _ = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": 9999}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/", json=payload).status_code == 404


def test_create_booking_tutor_no_calendar(client):
    tutor = client.post("/tutors/", json={"first_name": "No", "last_name": "Cal", "pay_rate": 0}).json()
    _, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_standalone, "slug": "no-cal-et", "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/", json=payload).status_code == 400


def test_create_booking_no_payer_email(client):
    """Required by PayerInput, since the email is what keys the contact."""
    tutor, booking_link = setup_standalone(client)
    payer = {k: v for k, v in booking_payload["payer"].items() if k != "email"}
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "payer": payer}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/", json=payload).status_code == 422


def test_create_booking_no_phone_is_allowed(client):
    """Phone is data, not a key, so it's optional on both roles."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "payer": {**booking_payload["payer"], "phone": None}}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201
    assert response.json()["payer"]["phone"] is None


def test_create_booking_end_before_start(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": "2099-06-10T17:30:00-04:00", "end": "2099-06-10T16:00:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/", json=payload).status_code == 422


def test_create_booking_in_past(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": "2020-01-01T10:00:00-05:00", "end": "2020-01-01T11:30:00-05:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/", json=payload).status_code == 422


def test_create_booking_calendar_failure_rolls_back(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    svc = mock_calendar_service()
    svc.events().insert().execute.side_effect = Exception("Google API down")
    with patch("routers.bookings.get_calendar_service", return_value=svc):
        assert client.post("/bookings/", json=payload).status_code == 500
    assert _all_bookings() == []


# ── GET ──────────────────────────────────────────────────────────────────────

def test_get_booking_by_id(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    response = client.get(f"/bookings/{created['id']}")
    assert response.status_code == 200
    assert response.json()["payer"]["first_name"] == "Test"


def test_get_booking_not_found(client):
    assert client.get("/bookings/9999").status_code == 404


def test_get_bookings_pending_only(client):
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")
    assert len(_all_bookings()) == 1  # booking still exists (not executed)
    pending = client.get("/bookings/?pending_only=true").json()["items"]
    assert len(pending) == 1
    assert pending[0]["request"]["type"] == "cancel_occurrence"
    assert pending[0]["request"]["status"] == "pending"


def test_pending_only_ignores_time_range_params(client):
    """pending_only has no time dimension — time_min/time_max are silently irrelevant there,
    not an error and don't change the result. Deliberately passing an inverted range
    (time_min after time_max) to prove they're truly ignored, not just coincidentally satisfied."""
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")

    items = client.get("/bookings/?pending_only=true&time_min=2099-01-01T00:00:00Z&time_max=2000-01-01T00:00:00Z").json()["items"]
    assert len(items) == 1
    assert items[0]["request"]["type"] == "cancel_occurrence"


def test_pending_only_has_more_and_page_size(client):
    tutor, booking_link = setup_strict_notice(client)
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        for i in range(3):
            payload = {
                **booking_payload,
                "tutor_id": tutor["id"],
                "booking_link_id": booking_link["id"],
                "start": f"2099-06-{10 + i:02d}T16:00:00-04:00",
                "end": f"2099-06-{10 + i:02d}T17:00:00-04:00",
            }
            created = client.post("/bookings/", json=payload).json()
            client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")

    page1 = client.get("/bookings/pages?pending_only=true&page=1&page_size=2").json()
    assert page1["has_more"] is True
    assert page1["page_size"] == 2
    assert len(page1["items"]) == 2

    page2 = client.get("/bookings/pages?pending_only=true&page=2&page_size=2").json()
    assert page2["has_more"] is False
    assert len(page2["items"]) == 1


def test_my_bookings_include_cancelled(client):
    """include_cancelled is an independent filter, not tied to time direction — default excludes
    cancelled rows (mirrors Google Calendar's showDeleted), opt-in shows everything."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.delete(f"/bookings/{created['id']}")

    default_items = client.get(f"/bookings/").json()["items"]
    assert created["id"] not in [i["id"] for i in default_items]

    all_items = client.get(f"/bookings/?include_cancelled=true").json()["items"]
    assert created["id"] in [i["id"] for i in all_items]


# ── CANCEL (soft-delete) ──────────────────────────────────────────────────────

def test_cancel_booking(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.delete(f"/bookings/{created['id']}")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert client.get(f"/bookings/{created['id']}").json()["status"] == "cancelled"


def test_admin_cancel_ignores_blocked_policy(client):
    """Admin's DELETE /{ref} deliberately ignores event-type cancel_mode policy — only the
    booking's own confirmed status is enforced. Policy (and the past-time floor) are booker-
    facing rules that don't apply to admin, who needs to be able to override both."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={"slug": "no-cancel-et", "duration_minutes": 60, "recurring": False, "cancel_mode": "blocked", "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        assert client.delete(f"/bookings/{created['id']}").status_code == 200


def test_cancel_booking_not_found(client):
    assert client.delete("/bookings/9999").status_code == 404


def test_cancel_already_cancelled(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.delete(f"/bookings/{created['id']}")
        assert client.delete(f"/bookings/{created['id']}").status_code == 400


# ── PERMANENT DELETE ──────────────────────────────────────────────────────────

def test_permanent_delete(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.delete(f"/bookings/{created['id']}/permanent")
    assert response.status_code == 204
    assert client.get(f"/bookings/{created['id']}").status_code == 404


def test_permanent_delete_cascade(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        rescheduled = client.post(f"/bookings/{original['id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]}).json()
        assert client.delete(f"/bookings/{rescheduled['id']}/permanent").status_code == 409
        assert client.delete(f"/bookings/{rescheduled['id']}/permanent?cascade=true").status_code == 204
    assert client.get(f"/bookings/{rescheduled['id']}").status_code == 404
    assert client.get(f"/bookings/{original['id']}").status_code == 404


def test_permanent_delete_series(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.delete(f"/bookings/booking-series/{created['series_id']}/permanent")
    assert response.status_code == 204
    assert client.get(f"/bookings/manage-series/{created['series_id']}").status_code == 404
    assert client.get(f"/bookings/{created['id']}").status_code == 404


def test_permanent_delete_series_cascade(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        rescheduled = client.post(f"/bookings/booking-series/{original['series_id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]}).json()
        assert client.delete(f"/bookings/booking-series/{rescheduled['id']}/permanent").status_code == 409
        assert client.delete(f"/bookings/booking-series/{rescheduled['id']}/permanent?cascade=true").status_code == 204
    assert client.get(f"/bookings/manage-series/{rescheduled['id']}").status_code == 404
    assert client.get(f"/bookings/manage-series/{original['series_id']}").status_code == 404


def test_permanent_delete_series_not_found(client):
    assert client.delete("/bookings/booking-series/bad-ref/permanent").status_code == 404


# ── DELETION SAFETY: TUTOR ─────────────────────────────────────────────────────

def test_delete_tutor_blocked_with_active_booking(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)
    assert client.delete(f"/tutors/{tutor['id']}").status_code == 409


def test_delete_tutor_blocked_with_active_series(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)
    assert client.delete(f"/tutors/{tutor['id']}").status_code == 409


def test_create_booking_inactive_tutor_rejected(client):
    tutor, booking_link = setup_standalone(client)
    client.put(f"/tutors/{tutor['id']}", json={"pay_rate": 0, "is_active": False, "calendar_id": tutor_payload["calendar_id"]})
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 400


def test_available_slots_excludes_inactive_tutor(client):
    tutor, booking_link = setup_standalone(client)
    client.put(f"/tutors/{tutor['id']}", json={"pay_rate": 0, "is_active": False, "calendar_id": tutor_payload["calendar_id"]})
    response = client.get("/available-slots/", params={
        "tutor_ids": [tutor["id"]],
        "booking_link_id": booking_link["id"],
        "time_min": "2099-06-01T00:00:00Z",
        "time_max": "2099-06-30T00:00:00Z",
    })
    assert response.status_code == 200
    assert response.json() == []


# ── UPDATE (contact + no-show) ────────────────────────────────────────────────

def test_update_contact_details_on_the_contact(client):
    """Contact details aren't on the booking any more, so editing them is a PUT to /contacts.
    The change reaches every booking that person has, since the booking reads through the FK."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    contact_id = created["payer"]["id"]

    response = client.put(f"/contacts/{contact_id}", json={
        "first_name": "Test",
        "last_name": "Smith",
        "email": "new@example.com",
        "phone": "555-9999",
    })
    assert response.status_code == 200

    refetched = client.get(f"/bookings/{created['id']}").json()
    assert refetched["payer"]["email"] == "new@example.com"
    assert refetched["payer"]["phone"] == "555-9999"


def test_mark_and_undo_a_no_show(client, link, tutor, payer):
    ref = _past_session(link, tutor, payer, rate_id=link["rate_id"])
    response = client.post(f"/bookings/{ref}/no-show")
    assert response.status_code == 200
    assert response.json()["status"] == "no_show"
    assert client.post(f"/bookings/{ref}/no-show").status_code == 400  # already one
    assert client.delete(f"/bookings/{ref}/no-show").json()["status"] == "confirmed"


def test_a_future_session_cannot_be_a_no_show(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    assert client.post(f"/bookings/{created['id']}/no-show").status_code == 400


def test_a_no_show_stays_on_the_timeline_and_bills(client, link, tutor, payer):
    ref = _past_session(link, tutor, payer, rate_id=link["rate_id"])
    client.post(f"/bookings/{ref}/no-show")
    timeline = client.get(f"/bookings/?attendee_ids={payer['id']}").json()["items"]
    assert [b["status"] for b in timeline] == ["no_show"]
    assert [(b["id"], b["billable_amount"]) for b in _billable(client, payer)] == [(ref, 80)]


# ── RESCHEDULE ────────────────────────────────────────────────────────────────

def test_reschedule_standalone(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/{original['id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]})
    assert response.status_code == 200
    new_booking = response.json()
    assert new_booking["status"] == "confirmed"
    assert new_booking["series_id"] is None
    original_updated = client.get(f"/bookings/{original['id']}").json()
    assert original_updated["status"] == "rescheduled"
    assert original_updated["rescheduled_to"] == new_booking["id"]


def test_a_description_is_set_and_kept_on_reschedule(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        assert original["description"] is None
        updated = client.put(f"/bookings/{original['id']}", json={
            "booking_link_id": booking_link["id"],
            "cancel_mode": "auto",
            "reschedule_mode": "auto",
            "description": "Came 30 minutes late",
        })
        assert updated.status_code == 200
        assert updated.json()["description"] == "Came 30 minutes late"
        moved = client.post(f"/bookings/{original['id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]})
    assert moved.json()["description"] == "Came 30 minutes late"


def test_reschedule_not_found(client):
    tutor = client.post("/tutors/", json=tutor_payload).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/9999/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]}).status_code == 404


def test_reschedule_not_confirmed(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        client.delete(f"/bookings/{original['id']}")
        assert client.post(f"/bookings/{original['id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]}).status_code == 400


def test_reschedule_booking_inactive_tutor_rejected(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        client.put(f"/tutors/{tutor['id']}", json={"pay_rate": 0, "is_active": False, "calendar_id": tutor_payload["calendar_id"]})
        response = client.post(f"/bookings/{original['id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]})
    assert response.status_code == 400


def test_reschedule_series_inactive_tutor_rejected(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.put(f"/tutors/{tutor['id']}", json={"pay_rate": 0, "is_active": False, "calendar_id": tutor_payload["calendar_id"]})
        response = client.post(f"/bookings/booking-series/{created['series_id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]})
    assert response.status_code == 400


def test_admin_reschedule_ignores_blocked_policy(client):
    """Admin's POST /{ref}/reschedule deliberately ignores event-type reschedule_mode policy —
    same reasoning as test_admin_cancel_ignores_blocked_policy above."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={"slug": "no-reschedule-et", "duration_minutes": 60, "recurring": False, "reschedule_mode": "blocked", "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        original = client.post("/bookings/", json=payload).json()
        assert client.post(f"/bookings/{original['id']}/reschedule", json={**reschedule_payload, "tutor_id": tutor["id"]}).status_code == 200


# ── SERIES CANCEL ─────────────────────────────────────────────────────────────

def test_cancel_series(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first = client.post("/bookings/", json=payload).json()
        series_id = first["series_id"]
        response = client.delete(f"/bookings/booking-series/{series_id}")
    assert response.status_code == 200
    assert response.json()["is_active"] is False
    # all 2099 occurrences are future → bulk-deleted
    assert len(_all_bookings()) == 0


def test_cancel_series_batches_instance_deletes(client):
    """Deleting more than one batch's worth of instances (50) must chunk into multiple batch
    requests rather than one oversized batch or falling back to per-instance calls — this is
    the fix for cancel-series hanging on an indefinite series with many future instances."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    many_instances = {"items": [
        {"id": f"inst-{i}", "start": {"dateTime": "2099-06-10T20:00:00Z"}, "end": {"dateTime": "2099-06-10T21:30:00Z"}}
        for i in range(120)
    ]}
    svc = mock_calendar_service()
    svc.events().instances().execute.return_value = many_instances
    with patch("routers.bookings.get_calendar_service", return_value=svc):
        first = client.post("/bookings/", json=payload).json()
        response = client.delete(f"/bookings/booking-series/{first['series_id']}")
    assert response.status_code == 200
    # 120 instances / 50 per batch = 3 batch calls, not 120 individual delete() calls
    assert svc.new_batch_http_request.call_count == 3


def test_cancel_series_not_found(client):
    assert client.delete("/bookings/booking-series/9999").status_code == 404


def test_cancel_already_cancelled_series(client):
    """Previously missing entirely — DELETE /booking-series/{id} didn't check is_active at all,
    so cancelling an already-cancelled series would silently re-run the whole cancel saga."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first = client.post("/bookings/", json=payload).json()
        series_id = first["series_id"]
        assert client.delete(f"/bookings/booking-series/{series_id}").status_code == 200
        assert client.delete(f"/bookings/booking-series/{series_id}").status_code == 400


# ── MANAGE OCCURRENCE ─────────────────────────────────────────────────────────

def test_manage_occurrence_get(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    response = client.get(f"/bookings/manage-occurrence/{created['id']}")
    assert response.status_code == 200
    assert response.json()["id"] == created["id"]


def test_manage_occurrence_get_not_found(client):
    assert client.get("/bookings/manage-occurrence/bad-token").status_code == 404


def test_manage_occurrence_cancel_direct(client):
    """min_notice=0 + far-future booking → executes cancel immediately."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"


def test_manage_occurrence_cancel_blocked_policy(client):
    """cancel_mode=blocked → 400."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={"slug": "no-cancel-token-et", "duration_minutes": 60, "recurring": False, "cancel_mode": "blocked", "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        assert client.post(f"/bookings/manage-occurrence/{created['id']}/cancel").status_code == 400


def test_manage_occurrence_cancel_creates_request(client):
    """min_notice > time until booking → queues cancel_occurrence request, booking stays confirmed."""
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "confirmed"
    assert data["request"]["type"] == "cancel_occurrence"
    assert data["request"]["status"] == "pending"


def test_manage_occurrence_reschedule_direct(client):
    """min_notice=0 → executes reschedule immediately, returns new booking."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(
            f"/bookings/manage-occurrence/{created['id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        )
    assert response.status_code == 200
    new_booking = response.json()
    assert new_booking["status"] == "confirmed"
    assert new_booking["id"] != created["id"]
    assert client.get(f"/bookings/{created['id']}").json()["status"] == "rescheduled"


def test_manage_occurrence_reschedule_creates_request(client):
    """min_notice > time until booking → queues reschedule_occurrence request."""
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(
            f"/bookings/manage-occurrence/{created['id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        )
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "confirmed"
    assert data["request"]["type"] == "reschedule_occurrence"
    assert data["request"]["status"] == "pending"
    assert data["request"]["requested_tutor_id"] == tutor["id"]


# ── MY-BOOKINGS ──────────────────────────────────────────────────────────────

def test_my_bookings_upcoming_merges_real_and_virtual(client):
    """Regression: real rows (Booking ORM objects) and virtual occurrences (BookingResponse
    instances) sorted together must not crash on naive-vs-aware datetime comparison."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    response = client.get(f"/bookings/?time_min=2099-01-01T00:00:00Z&page=1")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) >= 2  # occurrence 1 (real) + at least one virtual occurrence
    assert items[0]["id"] == created["id"]  # sorted chronologically, real occurrence 1 comes first
    starts = [i["start"] for i in items]
    assert starts == sorted(starts)


def test_bookings_filter_by_attendee(client):
    """The email query param is gone — scoping to one person is an attendee_ids facet filter now."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    # different time to avoid the same-tutor overlap conflict check, not just a different attendee
    other_payload = {**payload, "payer": {**payload["payer"], "email": "someone-else@example.com"},
                     "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)
        other = client.post("/bookings/", json=other_payload).json()

    items = client.get(
        f"/bookings/?attendee_ids={other['attendee']['id']}&time_min=2099-01-01T00:00:00Z"
    ).json()["items"]
    assert len(items) == 1
    assert items[0]["payer"]["email"] == "someone-else@example.com"


def test_my_bookings_no_email_shows_everyone(client):
    """The admin/no-filter case: omitting every filter merges everyone's real + virtual
    occurrences — an admin shouldn't see a degraded, materialized-only view."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    other_payload = {**payload, "payer": {**payload["payer"], "email": "someone-else@example.com"},
                     "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)
        client.post("/bookings/", json=other_payload)
    items = client.get("/bookings/?time_min=2099-01-01T00:00:00Z").json()["items"]
    emails = {i["payer"]["email"] for i in items}
    assert "alex@example.com" in emails
    assert "someone-else@example.com" in emails
    assert any(":" in i["id"] for i in items)  # includes virtual occurrences, not just real rows


def test_my_bookings_tutor_ids_filters_scope(client):
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})
    items = client.get(f"/bookings/?tutor_ids={tutor_a['id']}&time_min=2099-01-01T00:00:00Z").json()["items"]
    assert len(items) == 1
    assert items[0]["tutor_id"] == tutor_a["id"]

    # multi-value: both tutors requested at once returns both bookings
    items = client.get(f"/bookings/?tutor_ids={tutor_a['id']}&tutor_ids={tutor_b['id']}&time_min=2099-01-01T00:00:00Z").json()["items"]
    assert {i["tutor_id"] for i in items} == {tutor_a["id"], tutor_b["id"]}


def test_my_bookings_booking_link_ids_filters_scope(client):
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})
    items = client.get(f"/bookings/?booking_link_ids={booking_link_a['id']}&time_min=2099-01-01T00:00:00Z").json()["items"]
    assert len(items) == 1
    assert items[0]["booking_link_id"] == booking_link_a["id"]

    items = client.get(f"/bookings/?booking_link_ids={booking_link_a['id']}&booking_link_ids={booking_link_b['id']}&time_min=2099-01-01T00:00:00Z").json()["items"]
    assert {i["booking_link_id"] for i in items} == {booking_link_a["id"], booking_link_b["id"]}


def test_my_bookings_past(client):
    """BookingCreate rejects past-dated starts outright, so a past booking has to be
    created normally and then backdated directly in the DB — the API itself can't produce one."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    db = TestingSessionLocal()
    booking = db.query(Booking).filter(Booking.public_id == created["id"]).first()
    booking.start = datetime(2020, 1, 7, 16, 0, tzinfo=UTC)
    booking.end = datetime(2020, 1, 7, 17, 0, tzinfo=UTC)
    db.commit()
    db.close()

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    upcoming = client.get(f"/bookings/?time_min={now_iso}").json()["items"]
    past = client.get(f"/bookings/?time_max={now_iso}").json()["items"]
    assert created["id"] not in [i["id"] for i in upcoming]
    assert created["id"] in [i["id"] for i in past]


def test_my_bookings_never_writes_to_db(client):
    """Browsing a page deep enough to require many virtual occurrences must not materialize any of them."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.get(f"/bookings/?time_min=2099-01-01T00:00:00Z&page=3")
    all_bookings = _all_bookings()
    assert len(all_bookings) == 1  # only the real occurrence 1 — nothing materialized by browsing


def test_my_bookings_no_bounds_returns_since_inception(client):
    """Omitting time_min entirely must not implicitly default to 'now' — it means unbounded,
    starting from the series' actual dtstart, however far in the past that is."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    db = TestingSessionLocal()
    series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
    series.dtstart = datetime(2020, 1, 8, 16, 0)  # well before "now" and far before the booking's 2099 start
    db.commit()
    db.close()

    items = client.get(f"/bookings/").json()["items"]
    assert items[0]["start"] < "2021-01-01"  # earliest item comes from 2020, not "now" (~2026)


def test_my_bookings_time_max_stops_virtual_generation(client):
    """time_max, when given, stops virtual generation early — independent of page/page_size."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    # weekly occurrences land on 06-10 (real), 06-17, 06-24, 07-01, ... — time_max cuts off after 06-24
    items = client.get(f"/bookings/?time_max=2099-06-24T23:59:59Z").json()["items"]
    assert len(items) == 3
    assert items[-1]["start"].startswith("2099-06-24")


def test_my_bookings_bounded_range_paginates_with_total_count(client):
    """A bounded range (both time_min and time_max) still paginates normally via page/page_size —
    it's not "return everything." What's different is the range is cheap to walk to completion
    (time_max alone guarantees termination), so the true total is known and surfaced via
    X-Total-Count, letting the frontend render real page navigation instead of incremental
    Load More."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    # weekly from 06-10 through 08-26 = 12 occurrences, more than PAGE_SIZE
    base = f"/bookings/pages?time_min=2099-06-01T00:00:00Z&time_max=2099-08-26T23:59:59Z&page_size={PAGE_SIZE}"
    page1 = client.get(f"{base}&page=1").json()
    assert page1["total"] == 12
    items1 = page1["items"]
    assert len(items1) == PAGE_SIZE
    assert items1[0]["start"].startswith("2099-06-10")

    page2 = client.get(f"{base}&page=2").json()
    assert page2["total"] == 12
    items2 = page2["items"]
    assert len(items2) == 12 - PAGE_SIZE
    assert items2[-1]["start"].startswith("2099-08-26")


def test_my_bookings_time_max_only_still_gets_total_count(client):
    """time_max alone is enough to guarantee termination (the walk's floor is always a real
    anchor — series.dtstart when time_min is omitted), so a time_max-only query is just as
    safely bounded as a fully-specified range and should get the same real total, not fall back
    to the unbounded/Load-More path. Same 12-occurrence series as the fully-bounded test above,
    with time_min dropped entirely (the series itself starts 2099-06-10, same effective floor)."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    response = client.get(f"/bookings/pages?time_max=2099-08-26T23:59:59Z&page=1&page_size={PAGE_SIZE}").json()
    assert response["total"] == 12
    assert len(response["items"]) == PAGE_SIZE


def test_my_bookings_default_page_size_returns_all_in_one_page(client):
    """page_size defaults to 250 (DEFAULT_PAGE_SIZE) when omitted — a naturally-bounded window
    (Day/Week/Month) gets everything in one page without needing to ask for it explicitly."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    response = client.get(f"/bookings/pages?time_max=2099-08-26T23:59:59Z&page=1").json()
    assert response["total"] == 12
    assert response["page_size"] == DEFAULT_PAGE_SIZE
    assert len(response["items"]) == 12


def test_my_bookings_page_size_rejects_out_of_range(client):
    assert client.get("/bookings/?page_size=0").status_code == 422
    assert client.get("/bookings/?page_size=501").status_code == 422


def test_my_bookings_unbounded_has_no_total(client):
    """Unbounded queries (plain Upcoming/Past) never compute a total — only meaningful for a
    genuinely bounded range."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)

    response = client.get("/bookings/pages?time_min=2099-01-01T00:00:00Z").json()
    assert response["total"] is None


def test_my_bookings_time_min_narrows_real_rows(client):
    """time_min narrows real rows too, not just virtual generation — a genuinely new capability,
    since the floor used to be hardcoded to 'now'."""
    tutor, booking_link = setup_standalone(client)
    early_payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    late_payload = {**early_payload, "start": "2099-08-10T16:00:00-04:00", "end": "2099-08-10T17:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        early = client.post("/bookings/", json=early_payload).json()
        late = client.post("/bookings/", json=late_payload).json()

    items = client.get(f"/bookings/?time_min=2099-07-01T00:00:00Z").json()["items"]
    ids = [i["id"] for i in items]
    assert early["id"] not in ids
    assert late["id"] in ids


def test_my_bookings_order_desc_paginates_from_most_recent(client):
    """order=desc must fetch the most-recent-first page, not just display-reverse whatever the
    oldest-first page happened to be. Regression test for a real bug: an unbounded-below query
    (time_max=now, no time_min) always paginated starting from the earliest matching row —
    reversing an already-fetched page can't fix that, since it doesn't change which rows got
    fetched in the first place. 15 past bookings, more than PAGE_SIZE, so the bug (fetching the
    oldest page instead of the most recent) would actually be visible here."""
    tutor, booking_link = setup_standalone(client)
    created_ids = []
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        for i in range(15):
            payload = {
                **booking_payload,
                "tutor_id": tutor["id"],
                "booking_link_id": booking_link["id"],
                "start": f"2099-06-{10 + i:02d}T16:00:00-04:00",
                "end": f"2099-06-{10 + i:02d}T17:00:00-04:00",
            }
            created_ids.append(client.post("/bookings/", json=payload).json()["id"])

    db = TestingSessionLocal()
    for i, booking_id in enumerate(created_ids):
        booking = db.query(Booking).filter(Booking.public_id == booking_id).first()
        booking.start = datetime(2020, 1, 1 + i, 16, 0, tzinfo=UTC)  # 2020-01-01 .. 2020-01-15
        booking.end = datetime(2020, 1, 1 + i, 17, 0, tzinfo=UTC)
    db.commit()
    db.close()

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    items = client.get(f"/bookings/?time_max={now_iso}&order=desc&page=1&page_size={PAGE_SIZE}").json()["items"]
    assert len(items) == PAGE_SIZE
    assert items[0]["start"].startswith("2020-01-15")  # most recent of the 15, comes first
    assert items[-1]["start"].startswith(f"2020-01-{16 - PAGE_SIZE:02d}")  # PAGE_SIZE-th most recent


def test_my_bookings_order_rejects_invalid_value(client):
    assert client.get("/bookings/?order=sideways").status_code == 400


def test_virtual_occurrences_anchored_to_dtstart_not_earliest_booking(client):
    """The lower bound for virtual generation must come from series.dtstart, not from
    scanning for the earliest surviving real row — proven by deleting that row entirely."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    db = TestingSessionLocal()
    db.query(Booking).filter(Booking.public_id == created["id"]).delete()
    db.commit()
    db.close()
    assert _all_bookings() == []  # no real rows left for this series at all

    items = client.get(f"/bookings/").json()["items"]
    assert len(items) > 0
    assert items[0]["start"].startswith("2099-06-10")  # still anchored correctly, purely virtual now


def test_rescheduled_occurrence_not_double_counted(client):
    """Rescheduling one occurrence must not leave a phantom virtual duplicate at the original
    slot, and must not disrupt virtual generation for the following week."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        series_id = created["series_id"]

        # occurrence 2 (06-17, 16:00 America/New_York = 20:00 UTC) is virtual until acted on by ref
        ref = f"{series_id}:{int(datetime(2099, 6, 17, 20, 0, tzinfo=UTC).timestamp())}"
        reschedule_body = {**reschedule_payload, "tutor_id": tutor["id"], "start": "2099-06-18T16:00:00-04:00", "end": "2099-06-18T17:30:00-04:00"}
        rescheduled = client.post(f"/bookings/{ref}/reschedule", json=reschedule_body).json()

        items = client.get(f"/bookings/?time_min=2099-01-01T00:00:00Z").json()["items"]

    starts = [i["start"] for i in items]
    ids = [i["id"] for i in items]
    assert not any(s.startswith("2099-06-17") for s in starts)  # original slot gone entirely
    assert ids.count(rescheduled["id"]) == 1  # new slot appears exactly once
    assert any(s.startswith("2099-06-24") for s in starts)  # following week's occurrence still generates


# ── SERVER-COMPUTED POLICY VERDICTS ─────────────────────────────────────────────

def test_booking_response_exposes_auto_policy(client):
    """No cancel_mode/reschedule_mode set on the event type → both actions are 'auto'."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    assert created["cancel_action"] == "auto"
    assert created["reschedule_action"] == "auto"


def test_booking_response_exposes_blocked_policy(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        "slug": "no-cancel-or-reschedule-et", "duration_minutes": 60, "recurring": False,
        "cancel_mode": "blocked", "reschedule_mode": "blocked", "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    assert created["cancel_action"] == "blocked"
    assert created["reschedule_action"] == "blocked"


def test_booking_response_exposes_request_policy(client):
    """Inside the strict notice window → 'request'."""
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    assert created["cancel_action"] == "request"
    assert created["reschedule_action"] == "request"


def test_booking_series_response_exposes_policy_from_next_upcoming(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    series = client.get(f"/bookings/manage-series/{created['series_id']}").json()
    assert series["cancel_action"] == "auto"
    assert series["reschedule_action"] == "auto"


# ── MANAGE SERIES ──────────────────────────────────────────────────────────────

def test_manage_series_get(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    response = client.get(f"/bookings/manage-series/{created['series_id']}")
    assert response.status_code == 200
    assert response.json()["id"] == created["series_id"]


def test_manage_series_get_not_found(client):
    assert client.get("/bookings/manage-series/bad-ref").status_code == 404


def test_manage_series_cancel_direct(client):
    """min_notice=0 + far-future booking → executes cancel immediately."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/manage-series/{created['series_id']}/cancel")
    assert response.status_code == 200
    assert response.json()["is_active"] is False


def test_manage_series_cancel_blocked_policy(client):
    """cancel_mode=blocked → 400."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={"slug": "no-cancel-series-et", "duration_minutes": 60, "recurring": True, "cancel_mode": "blocked", "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        assert client.post(f"/bookings/manage-series/{created['series_id']}/cancel").status_code == 400


def test_manage_series_cancel_creates_request(client):
    """min_notice > time until booking → queues cancel_series request, series stays active."""
    tutor, booking_link = setup_recurring_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/manage-series/{created['series_id']}/cancel")
    assert response.status_code == 200
    assert response.json()["is_active"] is True


def test_manage_series_reschedule_direct(client):
    """min_notice=0 → executes reschedule immediately."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(
            f"/bookings/manage-series/{created['series_id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        )
    assert response.status_code == 200
    # Reschedule inserts a new, immutable series row rather than mutating the old one in place -
    # the response is the new series, distinct from (but linked back to) the original.
    assert response.json()["id"] != created["series_id"]
    assert response.json()["rescheduled_from"] == created["series_id"]
    all_bookings = _all_bookings()
    assert any(b["start"].startswith("2099-08-10") for b in all_bookings)


def test_manage_series_reschedule_creates_request(client):
    """min_notice > time until booking → queues reschedule_series request, series untouched."""
    tutor, booking_link = setup_recurring_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(
            f"/bookings/manage-series/{created['series_id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        )
    assert response.status_code == 200
    all_bookings = _all_bookings()
    assert not any(b["start"].startswith("2099-08-10") for b in all_bookings)
    assert any(b["start"].startswith("2099-06-10") for b in all_bookings)  # original untouched


# ── APPROVE / DENY ────────────────────────────────────────────────────────────

def test_approve_cancel_request(client):
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")
        request_id = client.get(f"/bookings/{created['id']}").json()["request"]["id"]
        response = client.post(f"/bookings/booking-request/{request_id}/approve")
    assert response.status_code == 200
    assert client.get(f"/bookings/{created['id']}").json()["status"] == "cancelled"


def test_deny_cancel_request(client):
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")
    request_id = client.get(f"/bookings/{created['id']}").json()["request"]["id"]
    response = client.post(f"/bookings/booking-request/{request_id}/deny")
    assert response.status_code == 200
    assert response.json()["status"] == "denied"
    assert client.get(f"/bookings/{created['id']}").json()["status"] == "confirmed"


def test_approve_reschedule_request(client):
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.post(
            f"/bookings/manage-occurrence/{created['id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        )
        request_id = client.get(f"/bookings/{created['id']}").json()["request"]["id"]
        response = client.post(f"/bookings/booking-request/{request_id}/approve")
    assert response.status_code == 200
    assert client.get(f"/bookings/{created['id']}").json()["status"] == "rescheduled"


def test_approve_request_not_found(client):
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.post("/bookings/booking-request/9999/approve").status_code == 404


def test_deny_request_not_found(client):
    assert client.post("/bookings/booking-request/9999/deny").status_code == 404


def test_approve_already_processed(client):
    tutor, booking_link = setup_strict_notice(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.post(f"/bookings/manage-occurrence/{created['id']}/cancel")
        request_id = client.get(f"/bookings/{created['id']}").json()["request"]["id"]
        client.post(f"/bookings/booking-request/{request_id}/deny")
        assert client.post(f"/bookings/booking-request/{request_id}/deny").status_code == 400


# ── PUBLIC_ID REF RESOLUTION (resolve_ref) ──────────────────────────────────

def _next_occurrence_ref(first_booking: dict) -> str:
    """Given occurrence 1's response, build the ref for occurrence 2 (7 days later) —
    a genuinely virtual occurrence, since indefinite series only materialize occurrence 1
    at creation time."""
    start = datetime.fromisoformat(first_booking["start"])
    next_start = start + timedelta(days=7)
    return f"{first_booking['series_id']}:{int(next_start.timestamp())}"


def test_standalone_id_has_no_colon(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        booking = client.post("/bookings/", json=payload).json()
    assert ":" not in booking["id"]
    assert booking["series_id"] is None


def test_series_occurrence_id_matches_series_and_timestamp(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        booking = client.post("/bookings/", json=payload).json()
    assert ":" in booking["id"]
    series_part, ts_part = booking["id"].split(":")
    assert series_part == booking["series_id"]
    assert ts_part.isdigit()


def test_get_virtual_occurrence_does_not_materialize(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first_booking = client.post("/bookings/", json=payload).json()
    virtual_ref = _next_occurrence_ref(first_booking)

    response = client.get(f"/bookings/{virtual_ref}")
    assert response.status_code == 404

    # Confirm nothing was written to the DB as a side effect of the read.
    all_bookings = _all_bookings()
    assert len(all_bookings) == 1


def test_cancel_virtual_occurrence_materializes_it(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first_booking = client.post("/bookings/", json=payload).json()
        virtual_ref = _next_occurrence_ref(first_booking)

        response = client.delete(f"/bookings/{virtual_ref}")
    assert response.status_code == 200
    assert response.json()["status"] == "cancelled"
    assert response.json()["id"] == virtual_ref

    # Now materialized — a plain GET (which never materializes) finds it directly.
    fetched = client.get(f"/bookings/{virtual_ref}")
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "cancelled"

    all_bookings = _all_bookings()
    assert len(all_bookings) == 2  # occurrence 1 + the newly materialized occurrence 2


def test_permanent_delete_rejected_for_series_occurrences(client):
    """The cancelled row is what suppresses that date — delete it and the occurrence regenerates."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first_booking = client.post("/bookings/", json=payload).json()
    virtual_ref = _next_occurrence_ref(first_booking)

    # Materialized occurrence 1 and a virtual occurrence 2 are both refused.
    assert client.delete(f"/bookings/{first_booking['id']}/permanent").status_code == 409
    assert client.delete(f"/bookings/{virtual_ref}/permanent").status_code == 409

    # And the refusal doesn't materialize the virtual one as a side effect.
    assert len(_all_bookings()) == 1


def test_action_on_virtual_occurrence_is_idempotent(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first_booking = client.post("/bookings/", json=payload).json()
        virtual_ref = _next_occurrence_ref(first_booking)

        first_cancel = client.delete(f"/bookings/{virtual_ref}")
        assert first_cancel.status_code == 200

        # Second call resolves the same (now real) row rather than materializing a duplicate —
        # it correctly 400s since the row is no longer confirmed, not because it's missing.
        second_cancel = client.delete(f"/bookings/{virtual_ref}")
    assert second_cancel.status_code == 400

    all_bookings = _all_bookings()
    assert len(all_bookings) == 2


def test_resolve_ref_unknown_series(client):
    response = client.delete("/bookings/00000000-0000-0000-0000-000000000000:1753952400")
    assert response.status_code == 404


def test_resolve_ref_invalid_timestamp(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first_booking = client.post("/bookings/", json=payload).json()
    response = client.delete(f"/bookings/{first_booking['series_id']}:not-a-timestamp")
    assert response.status_code == 400


def test_resolve_ref_rejects_occurrence_before_series_earliest(client):
    """A ref referencing a date before the series' earliest real row (correct weekday/time,
    but predating anything that ever actually existed) must not be materializable — otherwise
    anyone who knows a series' public_id could fabricate historical "confirmed" bookings."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        first_booking = client.post("/bookings/", json=payload).json()
    start = datetime.fromisoformat(first_booking["start"])
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    earlier_start = start - timedelta(weeks=1)  # same weekday/time, one week before the series began
    fabricated_ref = f"{first_booking['series_id']}:{int(earlier_start.timestamp())}"
    response = client.delete(f"/bookings/{fabricated_ref}")
    assert response.status_code == 400


# ── BOOKING-SERIES LIST + PER-SERIES OCCURRENCES ────────────────────────────────

def test_get_booking_series_lists_active_series(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    series_list = client.get("/bookings/booking-series").json()["items"]
    assert len(series_list) == 1
    assert series_list[0]["id"] == created["series_id"]


def test_get_booking_series_excludes_standalone(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)

    assert client.get("/bookings/booking-series").json()["items"] == []


def test_get_booking_series_excludes_cancelled_series(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.delete(f"/bookings/booking-series/{created['series_id']}")

    assert client.get("/bookings/booking-series").json()["items"] == []


def test_get_booking_series_excludes_naturally_expired_series(client):
    """A series never cancelled, whose `until` has simply passed, must read as inactive too —
    not just explicitly cancelled/rescheduled ones."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    db = TestingSessionLocal()
    series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
    # A series that ran its course: `until` has passed AND no occurrence is still upcoming. Both
    # matter — "still running" is derived from the occurrences, not from `until` alone, so that an
    # occurrence rescheduled past `until` keeps its series alive instead of stranding it.
    series.until = date.today() - timedelta(days=1)
    finished = datetime.now(UTC) - timedelta(days=30)
    for b in series.bookings:
        b.start = finished
        b.end = finished + timedelta(hours=1)
    db.commit()
    db.close()

    assert client.get("/bookings/booking-series").json()["items"] == []
    manage = client.get(f"/bookings/manage-series/{created['series_id']}").json()
    assert manage["is_active"] is False


def test_get_booking_series_attendee_filter(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    other_payload = {**payload, "payer": {**payload["payer"], "email": "someone-else@example.com"},
                     "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)
        other = client.post("/bookings/", json=other_payload).json()

    items = client.get(f"/bookings/booking-series?attendee_ids={other['attendee']['id']}").json()["items"]
    assert len(items) == 1
    assert items[0]["payer"]["email"] == "someone-else@example.com"


def test_get_booking_series_tutor_ids_filters_scope(client):
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_recurring, "slug": "tutoring-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created_a = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]}).json()
        created_b = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"}).json()

    items = client.get(f"/bookings/booking-series?tutor_ids={tutor_a['id']}").json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == created_a["series_id"]

    # multi-value: both tutors requested at once returns both series
    items = client.get(f"/bookings/booking-series?tutor_ids={tutor_a['id']}&tutor_ids={tutor_b['id']}").json()["items"]
    assert {i["id"] for i in items} == {created_a["series_id"], created_b["series_id"]}


def test_get_booking_series_booking_link_ids_filters_scope(client):
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_recurring, "slug": "tutoring-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created_a = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]}).json()
        created_b = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"}).json()

    items = client.get(f"/bookings/booking-series?booking_link_ids={booking_link_a['id']}").json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == created_a["series_id"]

    items = client.get(f"/bookings/booking-series?booking_link_ids={booking_link_a['id']}&booking_link_ids={booking_link_b['id']}").json()["items"]
    assert {i["id"] for i in items} == {created_a["series_id"], created_b["series_id"]}


def test_booking_series_occurrences_upcoming_merges_real_and_virtual(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    response = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_min=2099-01-01T00:00:00Z&page=1")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) >= 2  # occurrence 1 (real) + at least one virtual occurrence
    assert items[0]["id"] == created["id"]
    starts = [i["start"] for i in items]
    assert starts == sorted(starts)


def test_booking_series_occurrences_never_writes_to_db(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_min=2099-01-01T00:00:00Z&page=3")
    all_bookings = _all_bookings()
    assert len(all_bookings) == 1  # only the real occurrence 1 — nothing materialized by browsing


def test_booking_series_occurrences_past(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    db = TestingSessionLocal()
    booking = db.query(Booking).filter(Booking.public_id == created["id"]).first()
    # Jan 8 2020 — must be a Wednesday, matching the series' own dtstart-derived weekday.
    booking.start = datetime(2020, 1, 8, 16, 0, tzinfo=UTC)
    booking.end = datetime(2020, 1, 8, 17, 0, tzinfo=UTC)
    # series.dtstart must move too — otherwise the series still legitimately claims to start
    # in 2099, the floor stays clamped there regardless of time_min, and virtual generation
    # regenerates a phantom duplicate of the now-orphaned 2099 slot (existing_starts no longer
    # contains it once the row's start moved away from it).
    series = db.query(BookingSeries).filter(BookingSeries.id == booking.series_id).first()
    series.dtstart = datetime(2020, 1, 8, 16, 0)
    db.commit()
    db.close()

    now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    upcoming = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_min={now_iso}").json()["items"]
    past = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_max={now_iso}").json()["items"]
    assert created["id"] not in [i["id"] for i in upcoming]
    assert created["id"] in [i["id"] for i in past]


def test_booking_series_occurrences_not_found(client):
    response = client.get("/bookings/booking-series/00000000-0000-0000-0000-000000000000/occurrences")
    assert response.status_code == 404


def test_booking_series_occurrences_excludes_other_series(client):
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability}).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    other_payload = {**payload, "payer": {**payload["payer"], "email": "someone-else@example.com"},
                     "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        other_created = client.post("/bookings/", json=other_payload).json()

    items = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_min=2099-01-01T00:00:00Z").json()["items"]
    ids = [i["id"] for i in items]
    assert created["id"] in ids
    assert other_created["id"] not in ids


def test_booking_series_occurrences_no_bounds_returns_since_inception(client):
    """Same guarantee as the flat list endpoint: omitting time_min doesn't default to 'now'."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    db = TestingSessionLocal()
    series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
    series.dtstart = datetime(2020, 1, 8, 16, 0)
    db.commit()
    db.close()

    items = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences").json()["items"]
    assert items[0]["start"] < "2021-01-01"


def test_booking_series_occurrences_time_max_stops_virtual_generation(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    items = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_max=2099-06-24T23:59:59Z").json()["items"]
    assert len(items) == 3
    assert items[-1]["start"].startswith("2099-06-24")


def test_booking_series_occurrences_bounded_range_paginates_with_cursor(client):
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    # weekly from 06-10 through 08-26 = 12 occurrences, more than PAGE_SIZE (10)
    base = f"/bookings/booking-series/{created['series_id']}/occurrences?time_min=2099-06-01T00:00:00Z&time_max=2099-08-26T23:59:59Z"
    page1 = client.get(base).json()
    assert len(page1["items"]) == 10
    assert page1["next_cursor"] is not None

    page2 = client.get(f"{base}&cursor={page1['next_cursor']}").json()
    assert len(page2["items"]) == 2
    assert page2["next_cursor"] is None


def test_booking_series_occurrences_time_min_narrows(client):
    """time_min excludes an earlier real occurrence while keeping a later virtual one."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    items = client.get(f"/bookings/booking-series/{created['series_id']}/occurrences?time_min=2099-06-15T00:00:00Z").json()["items"]
    ids = [i["id"] for i in items]
    starts = [i["start"] for i in items]
    assert created["id"] not in ids  # occurrence 1 (06-10) excluded, before time_min
    assert any(s.startswith("2099-06-17") for s in starts)  # occurrence 2 included


# ── FACETS ────────────────────────────────────────────────────────────────────

def test_list_bookings_facets_self_exclusion(client):
    """Selecting Tutor A must not remove Tutor B from facets.tutors (self-exclusion) — but
    should narrow facets.booking_links/facets.attendees down to only what A actually has."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"],
                                        "payer": {"first_name": "Alice", "last_name": "Smith", "email": "alice@example.com", "phone": "555-0001"}})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"],
                                        "payer": {"first_name": "Bob", "last_name": "Jones", "email": "bob@example.com", "phone": "555-0002"},
                                        "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})

    body = client.get(f"/bookings/?tutor_ids={tutor_a['id']}&time_min=2099-01-01T00:00:00Z").json()
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_ids_in_facets == {tutor_a["id"], tutor_b["id"]}  # self-exclusion: both still shown

    booking_link_ids_in_facets = {e["id"] for e in body["facets"]["booking_links"]}
    assert booking_link_ids_in_facets == {booking_link_a["id"]}  # narrowed by tutor_ids

    attendees_in_facets = {(a["first_name"], a["last_name"]) for a in body["facets"]["attendees"]}
    assert attendees_in_facets == {("Alice", "Smith")}


def test_list_bookings_attendee_filter_does_not_cross_match(client):
    """Two people sharing a first name are separate contacts, so filtering by one id can't pull in
    the other. The old (first, last) tuple matching this replaced could cross-match on a shared name."""
    tutor, booking_link = setup_standalone(client)
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        smith = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
                                                "payer": {"first_name": "John", "last_name": "Smith", "email": "jsmith@example.com", "phone": "555-0001"}}).json()
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
                                        "payer": {"first_name": "John", "last_name": "Doe", "email": "jdoe@example.com", "phone": "555-0002"},
                                        "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})

    items = client.get(
        f"/bookings/?attendee_ids={smith['attendee']['id']}&time_min=2099-01-01T00:00:00Z"
    ).json()["items"]
    assert len(items) == 1
    assert items[0]["payer"]["last_name"] == "Smith"


def test_list_bookings_facets_exclude_options_with_no_matches_in_window(client):
    """A tutor whose only booking falls outside the queried time window must not appear in
    facets.tutors — facets reflect the current query scope, not the whole business."""
    tutor_in, availability_in = make_tutor_with_schedule(client)
    tutor_out = client.post("/tutors/", json={**tutor_payload, "last_name": "Outside"}).json()
    schedule_out = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_out["id"]}).json()
    availability_out = [{"tutor_id": tutor_out["id"], "schedule_id": schedule_out["id"]}]
    booking_link_in = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_in}).json()
    booking_link_out = client.post("/booking_links/", json={**booking_link_standalone, "slug": "outside-et", "availability": availability_out}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_in["id"], "booking_link_id": booking_link_in["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_out["id"], "booking_link_id": booking_link_out["id"], "start": "2099-12-25T16:00:00-04:00", "end": "2099-12-25T17:00:00-04:00"})

    body = client.get("/bookings/?time_min=2099-01-01T00:00:00Z&time_max=2099-08-01T00:00:00Z").json()
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_ids_in_facets == {tutor_in["id"]}


def test_pending_only_facets_self_exclusion(client):
    """Requests-tab facets follow the same self-exclusion rule as the main list."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_strict_notice, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_strict_notice, "slug": "strict-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created_a = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]}).json()
        client.post(f"/bookings/manage-occurrence/{created_a['id']}/cancel")
        created_b = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"}).json()
        client.post(f"/bookings/manage-occurrence/{created_b['id']}/cancel")

    body = client.get(f"/bookings/?pending_only=true&tutor_ids={tutor_a['id']}").json()
    assert len(body["items"]) == 1
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_ids_in_facets == {tutor_a["id"], tutor_b["id"]}  # self-exclusion


def test_get_booking_series_facets_self_exclusion(client):
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_recurring, "slug": "tutoring-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"})

    body = client.get(f"/bookings/booking-series?tutor_ids={tutor_a['id']}").json()
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_ids_in_facets == {tutor_a["id"], tutor_b["id"]}  # self-exclusion
    booking_link_ids_in_facets = {e["id"] for e in body["facets"]["booking_links"]}
    assert booking_link_ids_in_facets == {booking_link_a["id"]}


def test_get_booking_series_facets_exclude_cancelled_series(client):
    """A cancelled series must not contribute to facets, same as it's already excluded from items."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_recurring, "slug": "tutoring-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        created_b = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"}).json()
        client.delete(f"/bookings/booking-series/{created_b['series_id']}")

    body = client.get("/bookings/booking-series").json()
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_ids_in_facets == {tutor_a["id"]}


def test_list_bookings_facets_keep_selected_tutor_with_zero_matches(client):
    """Selecting Tutor A must keep A in facets.tutors even if booking_link filtering leaves A
    with zero matching bookings — narrowing shouldn't make the active selection disappear."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})

    body = client.get(f"/bookings/?tutor_ids={tutor_a['id']}&booking_link_ids={booking_link_b['id']}&time_min=2099-01-01T00:00:00Z").json()
    assert body["items"] == []
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_a["id"] in tutor_ids_in_facets


def test_list_bookings_facets_keep_selected_booking_link_with_zero_matches(client):
    """Selecting Event Type A must keep A in facets.booking_links even if tutor filtering leaves
    A with zero matching bookings."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})

    body = client.get(f"/bookings/?booking_link_ids={booking_link_a['id']}&tutor_ids={tutor_b['id']}&time_min=2099-01-01T00:00:00Z").json()
    assert body["items"] == []
    booking_link_ids_in_facets = {e["id"] for e in body["facets"]["booking_links"]}
    assert booking_link_a["id"] in booking_link_ids_in_facets


def test_list_bookings_facets_keep_selected_attendee_with_zero_matches(client):
    """Selecting an attendee must keep them in facets.attendees even if tutor filtering leaves
    them with zero matching bookings."""
    tutor_a, booking_link_a = setup_standalone(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        alice = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"],
                                                "payer": {"first_name": "Alice", "last_name": "Smith", "email": "alice@example.com", "phone": "555-0001"}}).json()
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"],
                                        "payer": {"first_name": "Bob", "last_name": "Jones", "email": "bob@example.com", "phone": "555-0002"},
                                        "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})

    alice_id = alice["attendee"]["id"]
    body = client.get(f"/bookings/?attendee_ids={alice_id}&tutor_ids={tutor_b['id']}&time_min=2099-01-01T00:00:00Z").json()
    assert body["items"] == []
    assert alice_id in {a["id"] for a in body["facets"]["attendees"]}


def test_get_booking_series_facets_keep_selected_tutor_with_zero_matches(client):
    """Selecting Tutor A must keep A in booking-series facets.tutors even if booking_link
    filtering leaves A with zero matching series — exercises compute_series_facets' union step."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_recurring, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_recurring, "slug": "tutoring-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:30:00-04:00"})

    body = client.get(f"/bookings/booking-series?tutor_ids={tutor_a['id']}&booking_link_ids={booking_link_b['id']}").json()
    assert body["items"] == []
    tutor_ids_in_facets = {t["id"] for t in body["facets"]["tutors"]}
    assert tutor_a["id"] in tutor_ids_in_facets


def test_cursor_pagination_no_duplicates_no_gaps(client):
    """Walking every page via next_cursor must return each item exactly once, in order,
    with no duplicates or gaps at page boundaries."""
    tutor, booking_link = setup_standalone(client)
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        for day in range(10, 15):  # 5 bookings, 2099-06-10 through 2099-06-14
            client.post("/bookings/", json={
                **booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
                "start": f"2099-06-{day:02d}T16:00:00-04:00", "end": f"2099-06-{day:02d}T17:00:00-04:00",
            })

    seen_ids = []
    cursor = None
    for _ in range(10):  # generous cap so a bug can't spin the test loop forever
        url = f"/bookings/?time_min=2099-01-01T00:00:00Z&page_size=2"
        if cursor:
            url += f"&cursor={cursor}"
        body = client.get(url).json()
        seen_ids.extend(item["id"] for item in body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            break

    assert len(seen_ids) == 5
    assert len(set(seen_ids)) == 5  # no duplicates


def test_cursor_tiebreak_same_start_time(client):
    """Two bookings sharing the exact same start time (different tutors) must still be split
    correctly across pages, using public_id as the tiebreaker - no duplication, no loss."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created_a = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]}).json()
        created_b = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"]}).json()

    page1 = client.get("/bookings/?time_min=2099-01-01T00:00:00Z&page_size=1").json()
    assert len(page1["items"]) == 1
    assert page1["next_cursor"] is not None

    page2 = client.get(f"/bookings/?time_min=2099-01-01T00:00:00Z&page_size=1&cursor={page1['next_cursor']}").json()
    assert len(page2["items"]) == 1
    assert page2["next_cursor"] is None

    ids = {page1["items"][0]["id"], page2["items"][0]["id"]}
    assert ids == {created_a["id"], created_b["id"]}


def test_cursor_rejected_when_filters_change(client):
    """A cursor minted under one tutor_ids filter must be rejected if replayed under a
    different one - prevents a stale/mismatched cursor from silently seeking into the wrong scope."""
    tutor_a, availability_a = make_tutor_with_schedule(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_a = client.post("/booking_links/", json={**booking_link_standalone, "availability": availability_a}).json()
    booking_link_b = client.post("/booking_links/", json={**booking_link_standalone, "slug": "one-off-session-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"], "start": "2099-06-10T16:00:00-04:00", "end": "2099-06-10T17:00:00-04:00"})
        client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"], "start": "2099-06-11T16:00:00-04:00", "end": "2099-06-11T17:00:00-04:00"})

    page1 = client.get(f"/bookings/?time_min=2099-01-01T00:00:00Z&tutor_ids={tutor_a['id']}&page_size=1").json()
    cursor = page1["next_cursor"]
    assert cursor is not None

    mismatched = client.get(f"/bookings/?time_min=2099-01-01T00:00:00Z&tutor_ids={tutor_b['id']}&page_size=1&cursor={cursor}")
    assert mismatched.status_code == 400


def test_booking_series_occurrences_cursor_rejected_for_different_series(client):
    """A cursor minted against series A's occurrences must be rejected if replayed against
    series B - series_id is part of the cursor's fingerprint, not just the other filters."""
    tutor_a, booking_link_a = setup_recurring(client)
    tutor_b = client.post("/tutors/", json={**tutor_payload, "last_name": "Other"}).json()
    schedule_b = client.post("/schedules/", json={**_schedule, "tutor_id": tutor_b["id"]}).json()
    availability_b = [{"tutor_id": tutor_b["id"], "schedule_id": schedule_b["id"]}]
    booking_link_b = client.post("/booking_links/", json={**booking_link_recurring, "slug": "tutoring-b", "availability": availability_b}).json()
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created_a = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_a["id"], "booking_link_id": booking_link_a["id"]}).json()
        created_b = client.post("/bookings/", json={**booking_payload, "tutor_id": tutor_b["id"], "booking_link_id": booking_link_b["id"]}).json()

    page1 = client.get(f"/bookings/booking-series/{created_a['series_id']}/occurrences?page_size=1").json()
    cursor = page1["next_cursor"]
    assert cursor is not None

    mismatched = client.get(f"/bookings/booking-series/{created_b['series_id']}/occurrences?page_size=1&cursor={cursor}")
    assert mismatched.status_code == 400


def test_wide_window_does_not_trigger_unbounded_walk(client):
    """Regression test: a request spanning a huge time window against an indefinite series must
    stay cheap and capped at page_size, since cursor-seeking bounds cost by page_size, not by
    window width. Before this, a wide window walked every week of the range - here that's ~100
    years, which would be far too slow to still pass a tight time budget if it regressed."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post("/bookings/", json=payload)

    start = time.time()
    response = client.get("/bookings/?time_min=2000-01-01T00:00:00Z&time_max=2099-12-31T23:59:59Z&page_size=5")
    elapsed = time.time() - start

    assert response.status_code == 200
    body = response.json()
    assert len(body["items"]) <= 5
    assert elapsed < 2.0


# ── RESCHEDULE SELF-EXCLUSION ─────────────────────────────────────────────────
# A booking must not block itself out of its own reschedule slot picker. Overlapping its own
# current time is legitimate (a 15-min nudge); only the *identical* slot is rejected.

_MONDAY = "2099-06-08"  # the test schedule is day_of_week=0, 09:00-17:00, business tz is UTC


def _slots_on_monday(client, tutor_id, booking_link_id, **extra):
    params = {
        "tutor_ids": [tutor_id],
        "booking_link_id": booking_link_id,
        "time_min": f"{_MONDAY}T00:00:00Z",
        "time_max": f"{_MONDAY}T23:59:59Z",
        **extra,
    }
    return client.get("/available-slots/", params=params).json()


def test_available_slots_excludes_booking_being_rescheduled(client):
    """Overlapping the booking's own time becomes offerable; the identical slot stays withheld.

    interval_minutes=30 with a 90-min duration puts slots on a 30-min grid (09:00, 09:30, 10:00...)
    so "overlaps but isn't identical" is actually expressible — on the default grid, where interval
    equals duration, the only overlapping slot IS the identical one.
    """
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        **booking_link_standalone, "interval_minutes": 30, "availability": availability,
    }).json()
    # timezone=UTC so the payload's wall-clock time is also the stored UTC time
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": f"{_MONDAY}T10:30:00Z", "end": f"{_MONDAY}T12:00:00Z"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    blocked = [s["start"] for s in _slots_on_monday(client, tutor["id"], booking_link["id"])]
    assert f"{_MONDAY}T09:00:00Z" in blocked, "sanity: unrelated slots still offered"
    assert f"{_MONDAY}T10:00:00Z" not in blocked, "overlapping slot blocked while not excluded"
    assert f"{_MONDAY}T10:30:00Z" not in blocked

    freed = [s["start"] for s in _slots_on_monday(client, tutor["id"], booking_link["id"], exclude_ref=created["id"])]
    assert f"{_MONDAY}T10:00:00Z" in freed, "excluded booking must not block an overlapping slot"
    assert f"{_MONDAY}T11:00:00Z" in freed, "overlap on the other side too"
    assert f"{_MONDAY}T10:30:00Z" not in freed, "its own exact slot stays withheld — a no-op reschedule"


def test_available_slots_unknown_exclude_ref_is_ignored(client):
    """A virtual (not-yet-materialized) occurrence has no row to exclude — don't 404, just no-op."""
    tutor, booking_link = setup_standalone(client)
    response = client.get("/available-slots/", params={
        "tutor_ids": [tutor["id"]], "booking_link_id": booking_link["id"],
        "time_min": f"{_MONDAY}T00:00:00Z", "time_max": f"{_MONDAY}T23:59:59Z",
        "exclude_ref": "does-not-exist",
    })
    assert response.status_code == 200


def test_reschedule_to_identical_slot_rejected(client):
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/{created['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": booking_payload["start"],
            "end": booking_payload["end"],        })
    assert response.status_code == 400


def test_reschedule_overlapping_own_slot_allowed(client):
    """15-min nudge overlaps the original time — legitimate, must not be blocked."""
    tutor, booking_link = setup_standalone(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/{created['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-06-10T16:15:00-04:00",
            "end": "2099-06-10T17:45:00-04:00",        })
    assert response.status_code == 200


def test_reschedule_series_to_identical_pattern_rejected(client):
    """Series identity is weekday + time-of-day + tutor, not an absolute instant."""
    tutor, booking_link = setup_recurring(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        # a different date, but same weekday and same time-of-day — still the same pattern
        response = client.post(f"/bookings/booking-series/{created['series_id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-06-17T16:00:00-04:00",
            "end": "2099-06-17T17:30:00-04:00",        })
    assert response.status_code == 400


def test_available_slots_opens_band_for_single_occurrence_of_infinite_series(client):
    """Rescheduling ONE occurrence of an infinite series: the block comes from the series' whole
    (weekday, time) band, not that occurrence's row — so excluding the row alone does nothing.
    exclude_ref must punch a one-day hole in the band, on that occurrence's date only."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        **booking_link_recurring, "interval_minutes": 30, "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": f"{_MONDAY}T10:30:00Z", "end": f"{_MONDAY}T12:00:00Z"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    blocked = [s["start"] for s in _slots_on_monday(client, tutor["id"], booking_link["id"])]
    assert f"{_MONDAY}T10:00:00Z" not in blocked, "series band blocks its whole window"

    freed = [s["start"] for s in _slots_on_monday(client, tutor["id"], booking_link["id"], exclude_ref=created["id"])]
    assert f"{_MONDAY}T10:00:00Z" in freed, "band must open on this occurrence's date"
    assert f"{_MONDAY}T10:30:00Z" not in freed, "the occurrence's own exact slot stays withheld"

    # the band must still be closed on every OTHER date — only this one occurrence moved
    next_monday = "2099-06-15"
    later = client.get("/available-slots/", params={
        "tutor_ids": [tutor["id"]], "booking_link_id": booking_link["id"],
        "time_min": f"{next_monday}T00:00:00Z", "time_max": f"{next_monday}T23:59:59Z",
        "exclude_ref": created["id"],
    }).json()
    assert f"{next_monday}T10:00:00Z" not in [s["start"] for s in later], "other dates stay blocked"


def test_available_slots_withholds_series_own_pattern(client):
    """Rescheduling a whole series frees its band, but not the pattern it already occupies —
    that'd be a no-op, and the endpoint would 400 it on submit."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        **booking_link_recurring, "interval_minutes": 30, "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": f"{_MONDAY}T10:30:00Z", "end": f"{_MONDAY}T12:00:00Z"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    freed = [s["start"] for s in _slots_on_monday(
        client, tutor["id"], booking_link["id"], exclude_series_ref=created["series_id"])]
    assert f"{_MONDAY}T10:00:00Z" in freed, "series band freed for overlapping moves"
    assert f"{_MONDAY}T10:30:00Z" not in freed, "its own pattern stays withheld"


# ── SERIES RESCHEDULE: COUNT ARITHMETIC + EXCEPTION HANDLING ────────────────

def _count_link(client, count: int) -> tuple[dict, dict]:
    """A recurring link that ends on a quota rather than a date."""
    tutor, availability = make_tutor_with_schedule(client)
    booking_link = client.post("/booking_links/", json={
        **booking_link_recurring, "count": count, "availability": availability,
    }).json()
    return tutor, booking_link


def test_reschedule_series_materializes_every_occurrence_of_a_bounded_series(client):
    """A bounded series has ALL its occurrences as rows — the invariant _virtual_occurrences
    asserts on. Reschedule used to regenerate only occurrence 1, leaving 2..N unmaterialized
    with nothing to ever generate them (extend_all_series only picks up indefinite series)."""
    tutor, booking_link = _count_link(client, 8)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        assert len(_all_bookings()) == 8
        rescheduled = client.post(
            f"/bookings/booking-series/{created['series_id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        ).json()

    with TestingSessionLocal() as db:
        new_series = db.query(BookingSeries).filter(BookingSeries.public_id == rescheduled["id"]).first()
        assert new_series.count == 8, "nothing consumed yet — the whole quota moves"
        assert new_series.until is None, "a count series stays a count series"
        assert db.query(Booking).filter(Booking.series_id == new_series.id).count() == 8


def test_reschedule_series_count_excludes_rescheduled_originals(client):
    """5 delivered, #6 moved into the future, then the series is rescheduled. The moved
    occurrence's ORIGINAL row is past and status='rescheduled'; its replacement is future and
    gets dropped with everything else. Counting the original as consumed would spend that slot
    twice and hand the client 4 sessions instead of the 5 they're owed."""
    tutor, booking_link = _count_link(client, 10)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        occurrences = sorted(_all_bookings(), key=lambda b: b["start"])
        # move #6 to well after the last scheduled occurrence
        client.post(f"/bookings/{occurrences[5]['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-12-08T16:00:00-05:00", "end": "2099-12-08T17:30:00-05:00",        })

    # deliver the first six slots: 1-5 confirmed, plus #6's soft-deleted original
    with TestingSessionLocal() as db:
        series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
        rows = db.query(Booking).filter(Booking.series_id == series.id).order_by(Booking.start).all()
        for i, b in enumerate(rows[:6]):
            past = datetime.now(UTC) - timedelta(days=7 * (6 - i))
            b.start, b.end = past, past + timedelta(minutes=90)
        db.commit()

    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        rescheduled = client.post(
            f"/bookings/booking-series/{created['series_id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        ).json()

    with TestingSessionLocal() as db:
        new_series = db.query(BookingSeries).filter(BookingSeries.public_id == rescheduled["id"]).first()
        assert new_series.count == 5, "moved-#6 plus #7-10 are still owed"
        assert db.query(Booking).filter(Booking.series_id == new_series.id).count() == 5


def test_reschedule_series_drops_future_exceptions_but_keeps_past_ones(client):
    """Matches Google: changing all following instances resets exceptions after the pivot, and
    leaves earlier ones alone. The pivot is always now."""
    tutor, booking_link = _count_link(client, 6)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        occurrences = sorted(_all_bookings(), key=lambda b: b["start"])
        # 6 weekly occurrences run 6/10–7/15, so 7/22 is the same weekday and past the last one
        moved = client.post(f"/bookings/{occurrences[1]['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-07-22T16:00:00-04:00", "end": "2099-07-22T17:30:00-04:00",        }).json()

    # push occurrence 1 into the past so there's a pre-pivot row to survive
    with TestingSessionLocal() as db:
        series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
        first = db.query(Booking).filter(Booking.series_id == series.id).order_by(Booking.start).first()
        past = datetime.now(UTC) - timedelta(days=30)
        first.start, first.end = past, past + timedelta(minutes=90)
        db.commit()
        survivor_id = first.public_id

    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        client.post(
            f"/bookings/booking-series/{created['series_id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        )

    with TestingSessionLocal() as db:
        assert db.query(Booking).filter(Booking.public_id == survivor_id).first() is not None, \
            "a past occurrence predates the pivot and is untouched"
        assert db.query(Booking).filter(Booking.public_id == moved["id"]).first() is None, \
            "a future exception is reset along with every other future occurrence"


def test_reschedule_series_count_when_an_occurrence_moved_inside_the_window(client):
    """The move that isn't past the series end: #5 lands between #6 and #7, still future, still
    inside the window. Its original row is future too, so unlike the past-original case it never
    reaches the consumed tally from either side — the client is owed everything undelivered."""
    tutor, booking_link = _count_link(client, 10)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        occurrences = sorted(_all_bookings(), key=lambda b: b["start"])  # 6/10 .. 8/12, weekly
        # #5 (7/8) -> 7/19, which sits between #6 (7/15) and #7 (7/22)
        moved = client.post(f"/bookings/{occurrences[4]['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-07-19T16:00:00-04:00", "end": "2099-07-19T17:30:00-04:00",        }).json()

    # deliver the first three only
    with TestingSessionLocal() as db:
        series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
        rows = db.query(Booking).filter(Booking.series_id == series.id).order_by(Booking.start).all()
        for i, b in enumerate(rows[:3]):
            past = datetime.now(UTC) - timedelta(days=7 * (3 - i))
            b.start, b.end = past, past + timedelta(minutes=90)
        db.commit()

    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        rescheduled = client.post(
            f"/bookings/booking-series/{created['series_id']}/reschedule",
            json={**reschedule_payload, "tutor_id": tutor["id"]},
        ).json()

    with TestingSessionLocal() as db:
        new_series = db.query(BookingSeries).filter(BookingSeries.public_id == rescheduled["id"]).first()
        assert new_series.count == 7, "3 delivered of 10 — the moved one is still owed"
        assert db.query(Booking).filter(Booking.series_id == new_series.id).count() == 7
        assert db.query(Booking).filter(Booking.public_id == moved["id"]).first() is None, \
            "an in-window exception is reset like any other future occurrence"


# ── SCHEDULE ENFORCEMENT ON THE WRITE PATH ─────────────────────────────────

def _narrow_schedule_link(client):
    """Tutor works Wednesdays 09:00-17:00 ET only — booking_payload's 16:00-17:30 runs past the end."""
    tutor = client.post("/tutors/", json=tutor_payload).json()
    schedule = client.post("/schedules/", json={
        "name": "Narrow", "is_default": True, "timezone": "America/New_York", "tutor_id": tutor["id"],
        "days": [{"day_of_week": 2, "start_time": "09:00:00", "end_time": "17:00:00"}],
    }).json()
    availability = [{"tutor_id": tutor["id"], "schedule_id": schedule["id"]}]
    booking_link = client.post("/booking_links/", json={
        **booking_link_standalone, "availability": availability,
    }).json()
    return tutor, booking_link


def test_create_booking_rejects_a_slot_outside_the_schedule(client):
    """/available-slots runs before the write and can simply be skipped, so the rules have to hold
    at the write too — otherwise a direct POST books a tutor on a day they don't work."""
    tutor, booking_link = _narrow_schedule_link(client)
    # 2099-06-13 is a Saturday; the tutor only works Wednesdays
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": "2099-06-13T10:00:00-04:00", "end": "2099-06-13T11:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 400
    assert "availability" in response.json()["detail"]
    assert _all_bookings() == []


def test_create_booking_rejects_a_slot_that_runs_past_the_schedule_end(client):
    """Right weekday, starts inside the window, but ends after it — containment, not just overlap."""
    tutor, booking_link = _narrow_schedule_link(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": "2099-06-10T16:00:00-04:00", "end": "2099-06-10T17:30:00-04:00"}  # Wed, 17:30 > 17:00
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 400


def test_create_booking_accepts_a_slot_inside_the_schedule(client):
    tutor, booking_link = _narrow_schedule_link(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": "2099-06-10T14:00:00-04:00", "end": "2099-06-10T15:30:00-04:00"}  # Wed, inside 09:00-17:00
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 201


def test_reschedule_rejects_a_slot_outside_the_schedule(client):
    """Same hole on the move path — rescheduling to 3am bypasses availability exactly like creating there."""
    tutor, booking_link = _narrow_schedule_link(client)
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": booking_link["id"],
               "start": "2099-06-10T14:00:00-04:00", "end": "2099-06-10T15:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
        response = client.post(f"/bookings/{created['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-06-17T03:00:00-04:00", "end": "2099-06-17T04:30:00-04:00",  # Wed, but before hours
        })
    assert response.status_code == 400


def test_create_booking_rejects_a_tutor_who_does_not_host_the_link(client):
    """No availability row means no schedule to check against — that's a rejection, not a pass."""
    tutor, booking_link = _narrow_schedule_link(client)
    other = client.post("/tutors/", json={**tutor_payload, "first_name": "Other"}).json()
    payload = {**booking_payload, "tutor_id": other["id"], "booking_link_id": booking_link["id"],
               "start": "2099-06-10T14:00:00-04:00", "end": "2099-06-10T15:30:00-04:00"}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        response = client.post("/bookings/", json=payload)
    assert response.status_code == 400
    assert "does not host" in response.json()["detail"]


# ── POLICY FREEZE ──────────────────────────────────────────────────────────

def _link_with_policy(client, **modes):
    tutor, availability = make_tutor_with_schedule(client)
    link = client.post("/booking_links/", json={
        **booking_link_standalone, "slug": f"policy-{uuid4().hex[:6]}",
        **modes, "availability": availability,
    }).json()
    return tutor, link, availability


def test_editing_a_links_policy_leaves_existing_bookings_alone(client):
    """The whole point of the pass: policy is a promise made to one client at one moment, so
    tightening the link later must not restate the terms of a booking already sold."""
    tutor, link, availability = _link_with_policy(client, cancel_mode="auto")
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()
    assert created["cancel_action"] == "auto"

    assert client.put(f"/booking_links/{link['id']}", json={
        **booking_link_standalone, "slug": link["slug"], "cancel_mode": "blocked",
        "availability": availability,
    }).status_code == 200

    assert client.get(f"/bookings/{created['id']}").json()["cancel_action"] == "auto", \
        "an existing booking keeps the terms it was created under"

    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        later = client.post("/bookings/", json={
            **payload, "start": "2099-06-17T16:00:00-04:00", "end": "2099-06-17T17:30:00-04:00",
        }).json()
    assert later["cancel_action"] == "blocked", "a new booking picks up the edited policy"


def test_editing_a_links_policy_does_not_reach_future_occurrences_of_a_series(client):
    """The sharpest edge: _ensure_occurrence copies off the SERIES, so a series missing frozen
    policy would silently hand every occurrence Procrastinate generates the link's current terms."""
    tutor, availability = make_tutor_with_schedule(client)
    link = client.post("/booking_links/", json={
        **booking_link_recurring, "cancel_mode": "auto", "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    assert client.put(f"/booking_links/{link['id']}", json={
        **booking_link_recurring, "slug": link["slug"], "cancel_mode": "blocked",
        "availability": availability,
    }).status_code == 200

    with TestingSessionLocal() as db:
        series = db.query(BookingSeries).filter(BookingSeries.public_id == created["series_id"]).first()
        assert series.cancel_mode == "auto", "the series froze its own template"

        # An occurrence materialized AFTER the link was edited — this is the path Procrastinate
        # takes, and the one that silently reverts if _ensure_occurrence reads the link.
        settings = db.query(Settings).filter(Settings.id == 1).first()
        later_start = series.bookings[0].start.replace(tzinfo=UTC) + timedelta(days=7)
        materialized = _ensure_occurrence(series, later_start, db, settings)
        assert materialized.cancel_mode == "auto"

    # ...and the same occurrence while still virtual, via the list endpoint
    virtual = [b for b in client.get(
        f"/bookings/booking-series/{created['series_id']}/occurrences?page_size=5"
    ).json()["items"] if b["id"] != created["id"]]
    assert virtual and all(b["cancel_action"] == "auto" for b in virtual)


def test_reschedule_carries_the_bookings_own_policy_forward(client):
    """Not a fresh read off the link — moving a session must not restate its terms."""
    tutor, link, availability = _link_with_policy(client, cancel_mode="auto")
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    assert client.put(f"/booking_links/{link['id']}", json={
        **booking_link_standalone, "slug": link["slug"], "cancel_mode": "blocked",
        "availability": availability,
    }).status_code == 200

    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        moved = client.post(f"/bookings/{created['id']}/reschedule", json={
            "tutor_id": tutor["id"],
            "start": "2099-06-17T16:00:00-04:00", "end": "2099-06-17T17:30:00-04:00",        }).json()
    assert moved["cancel_action"] == "auto", "the moved booking keeps its original terms"


def test_series_level_policy_is_independent_of_occurrence_policy(client):
    """Ending an engagement and dropping one session are different promises."""
    tutor, availability = make_tutor_with_schedule(client)
    link = client.post("/booking_links/", json={
        **booking_link_recurring, "cancel_mode": "auto", "series_cancel_mode": "request",
        "availability": availability,
    }).json()
    payload = {**booking_payload, "tutor_id": tutor["id"], "booking_link_id": link["id"]}
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json=payload).json()

    assert created["cancel_action"] == "auto", "one session is freely cancellable"
    series = client.get(f"/bookings/manage-series/{created['series_id']}").json()
    assert series["cancel_action"] == "request", "the whole series needs approval"


def test_billable_cursor_round_trips(client):
    """Regression test: the main branch's next_cursor must carry payer_ids/billable in its
    fingerprint. Minted without them, decode_cursor rejects the cursor it just handed out, so a
    billable list longer than one page could never be paged past the first."""
    tutor, availability = make_tutor_with_schedule(client)
    rate = client.post("/rates/", json={"name": "Session", "amount": 80, "unit": "per_session"}).json()
    link = client.post("/booking_links/", json={
        **booking_link_standalone, "availability": availability, "rate_id": rate["id"],
    }).json()
    payer_id = client.post("/contacts/", json={"first_name": "Pay", "last_name": "Er"}).json()["id"]
    # Billing is past-only, so the two sessions are last week's, built as rows (no calendar call)
    with TestingSessionLocal() as db:
        for days_ago in (7, 6):
            start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=days_ago)
            db.add(Booking(
                tutor_id=tutor["id"], booking_link_id=link["id"], rate_id=rate["id"],
                payer_id=payer_id, attendee_id=payer_id, start=start, end=start + timedelta(hours=1),
                google_event_id=f"evt-{uuid4().hex[:8]}",
            ))
        db.commit()

    time_min = (datetime.now(UTC) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = f"/bookings/?time_min={time_min}&billable=true&payer_ids={payer_id}&page_size=1"
    page1 = client.get(base).json()
    assert len(page1["items"]) == 1
    assert page1["next_cursor"] is not None

    page2 = client.get(f"{base}&cursor={page1['next_cursor']}")
    assert page2.status_code == 200
    body = page2.json()
    assert len(body["items"]) == 1
    assert body["items"][0]["id"] != page1["items"][0]["id"]


def _past_session(link, tutor, payer, **fields):
    """A session last week, built as rows (no calendar call)."""
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(days=7)
    with TestingSessionLocal() as db:
        booking = Booking(
            tutor_id=tutor["id"], booking_link_id=link["id"], payer_id=payer["id"], attendee_id=payer["id"],
            start=start, end=start + timedelta(hours=1), google_event_id=f"evt-{uuid4().hex[:8]}", **fields,
        )
        db.add(booking)
        db.commit()
        return booking.public_id


def _billable(client, payer):
    return client.get(f"/bookings/?billable=true&payer_ids={payer['id']}").json()["items"]


def test_the_billable_list_prices_each_session(client, link, tutor, payer):
    _past_session(link, tutor, payer, rate_id=link["rate_id"])
    assert [b["billable_amount"] for b in _billable(client, payer)] == [80]


def test_an_unpriced_session_is_listed_not_dropped(client, link, tutor, payer):
    ref = _past_session(link, tutor, payer)  # no rate, no charge, not enrolled
    assert [(b["id"], b["billable_amount"]) for b in _billable(client, payer)] == [(ref, None)]


def test_a_cancelled_session_with_a_charge_is_billable(client, link, tutor, payer):
    ref = _past_session(link, tutor, payer, status="cancelled", charge=30)
    _past_session(link, tutor, payer, status="cancelled")  # no charge: forgiven, not billable
    assert [(b["id"], b["billable_amount"]) for b in _billable(client, payer)] == [(ref, 30)]


def test_business_timezone_is_locked_while_a_series_runs(client):
    """BookingSeries.dtstart is a naive business-local wall clock and Booking.start is absolute UTC;
    Settings.business_timezone is the only thing tying them together. Moving it slides the rule's grid
    off the rows already materialized from it, which duplicates occurrences in every listing and makes
    emailed manage links for unmaterialized ones fail _ensure_occurrence's grid check. Rejected rather
    than auto-shifted, since correcting a mislabelled zone and relocating the business want opposite
    migrations and look identical here."""
    before = client.get("/settings/").json()
    assert before["timezone_locked"] is False
    # Freely changeable until a series exists.
    assert client.put("/settings/", json={
        "business_timezone": "America/Chicago", "billing_automation_enabled": False,
    }).status_code == 200

    tutor, link = setup_recurring(client)
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        created = client.post("/bookings/", json={
            **booking_payload, "tutor_id": tutor["id"], "booking_link_id": link["id"],
        }).json()

    assert client.get("/settings/").json()["timezone_locked"] is True
    blocked = client.put("/settings/", json={
        "business_timezone": "America/New_York", "billing_automation_enabled": False,
    })
    assert blocked.status_code == 409
    assert "anchored" in blocked.json()["detail"]
    assert client.get("/settings/").json()["business_timezone"] == "America/Chicago"

    # The other field is unaffected — only the zone is anchored to anything.
    assert client.put("/settings/", json={
        "business_timezone": "America/Chicago", "billing_automation_enabled": True,
    }).status_code == 200

    # Cancelling the series releases the lock: it generates nothing and resolves no refs any more.
    with patch("routers.bookings.get_calendar_service", return_value=mock_calendar_service()):
        assert client.delete(f"/bookings/booking-series/{created['series_id']}").status_code == 200
    assert client.get("/settings/").json()["timezone_locked"] is False
    assert client.put("/settings/", json={
        "business_timezone": "America/New_York", "billing_automation_enabled": True,
    }).status_code == 200


def test_an_invalid_business_timezone_is_rejected(client):
    r = client.put("/settings/", json={
        "business_timezone": "Mars/Olympus_Mons", "billing_automation_enabled": False,
    })
    assert r.status_code == 422


# ── PAST SESSIONS STILL VIRTUAL (the extend job fell behind) ──────────────────

def _empty_calendar():
    service = MagicMock()
    service.events().instances().execute.return_value = {"items": []}
    service.events().insert().execute.return_value = {"id": "evt-new"}
    return service


def test_the_billable_list_makes_no_rows(client, payer, virtual_series):
    client.get(f"/bookings/?billable=true&payer_ids={payer['id']}")
    assert series_rows(virtual_series["id"]) == []


def test_cancelling_a_series_keeps_its_past_sessions(client, virtual_series):
    with patch("routers.bookings.get_calendar_service", return_value=_empty_calendar()):
        response = client.delete(f"/bookings/booking-series/{virtual_series['public_id']}")
    assert response.status_code == 200, response.json()
    assert len(series_rows(virtual_series["id"])) == virtual_series["past"]


def test_rescheduling_a_series_keeps_its_past_sessions(client, tutor, virtual_series):
    start = (datetime.now(UTC) + timedelta(days=3)).replace(minute=0, second=0, microsecond=0)
    body = {"tutor_id": tutor["id"], "start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()}
    with patch("routers.bookings.get_calendar_service", return_value=_empty_calendar()):
        response = client.post(f"/bookings/booking-series/{virtual_series['public_id']}/reschedule", json=body)
    assert response.status_code == 200, response.json()
    assert len(series_rows(virtual_series["id"])) == virtual_series["past"]


@pytest.mark.parametrize("tutor_active", [True, False])
def test_the_extend_job_catches_up_every_missed_week(client, tutor, virtual_series, tutor_active):
    with TestingSessionLocal() as db:
        db.get(Tutor, tutor["id"]).is_active = tutor_active
        db.commit()
    with patch("tasks.SessionLocal", TestingSessionLocal):
        extend_single_series(virtual_series["id"])
    rows = series_rows(virtual_series["id"])
    upcoming = [b for b in rows if b.start > datetime.now(UTC)]
    assert len(rows) - len(upcoming) == virtual_series["past"]
    assert len(upcoming) == (1 if tutor_active else 0)  # an inactive tutor gets no new future session
