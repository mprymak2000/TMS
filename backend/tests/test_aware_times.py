"""Every time the API takes must carry a zone. One without (2099-01-01T00:00:00) is a 422, never a
guess."""
import pytest

NAIVE = "2099-01-01T00:00:00"
AWARE = "2099-01-01T00:00:00Z"

# (method, path, body) with {t} where the time goes
CASES = {
    "bookings list": ("get", "/bookings/?time_min={t}", None),
    "bookings pages": ("get", "/bookings/pages?time_min={t}", None),
    "series occurrences": ("get", "/bookings/booking-series/x/occurrences?time_min={t}", None),
    "available slots": ("get", "/available-slots/?tutor_ids=1&booking_link_id=1&time_min={t}&time_max={t}", None),
    "enrollment create": ("post", "/enrollments/", {"contact_id": 1, "rate_id": 1, "started_at": "{t}"}),
    "enrollment update": ("put", "/enrollments/1", {"started_at": "{t}"}),
    "rate change": ("post", "/enrollments/rates", {"enrollment_ids": [1], "rate_id": 1, "effective_at": "{t}"}),
    "calendar draft": ("post", "/invoices/calendar", {"cycle": "{t}"}),
    "subscription draft": ("post", "/invoices/subscription", {"enrollment_id": 1, "cycle": "{t}"}),
    "invoice item": ("post", "/invoice-items/", {"payer_id": 1, "description": "Book", "amount": 5, "issued_at": "{t}"}),
    "booking create": ("post", "/bookings/", {
        "tutor_id": 1, "booking_link_id": 1, "start": "{t}", "end": "2099-01-01T01:00:00Z",
        "payer": {"first_name": "A", "last_name": "B", "email": "a@example.com", "phone": "555"},
    }),
    "booking reschedule": ("post", "/bookings/x/reschedule", {"tutor_id": 1, "start": "{t}", "end": "2099-01-01T01:00:00Z"}),
}


def _send(client, case, time):
    method, path, body = CASES[case]
    if body is not None:
        body = {k: (v.format(t=time) if v == "{t}" else v) for k, v in body.items()}
    return getattr(client, method)(path.format(t=time), **({"json": body} if body is not None else {}))


@pytest.mark.parametrize("case", CASES)
def test_a_time_without_a_zone_is_refused(client, case):
    response = _send(client, case, NAIVE)
    assert response.status_code == 422, response.json()


@pytest.mark.parametrize("case", CASES)
def test_the_same_time_with_a_zone_gets_past_validation(client, case):
    # It may still 404 or 409 (nothing exists here); it just mustn't be rejected for its format
    assert _send(client, case, AWARE).status_code != 422
