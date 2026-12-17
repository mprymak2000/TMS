# The policy modes are optional on create but required on PUT (full replace), and these payloads
# get spread into both.
_MODES = {
    "cancel_mode": "auto",
    "reschedule_mode": "auto",
    "series_cancel_mode": "auto",
    "series_reschedule_mode": "auto",
}

booking_link_tutoring = {
    "slug": "tutoring-session",
    "duration_minutes": 90,
    "recurring": True,
    **_MODES,
}

booking_link_custom_duration = {
    "slug": "flexible-session",
    "duration_minutes": 60,
    "min_duration_minutes": 30,
    "max_duration_minutes": 120,
    "recurring": False,
}

# PUT is a full replace, so the policy modes are required — omitting one would silently reset it.
booking_link_updated = {
    "slug": "tutoring-session-updated",
    "duration_minutes": 60,
    "recurring": True,
    "cancel_mode": "auto",
    "reschedule_mode": "auto",
    "series_cancel_mode": "auto",
    "series_reschedule_mode": "auto",
}

_schedule = {
    "name": "Default",
    "is_default": True,
    "timezone": "America/New_York",
    "days": [{"day_of_week": 0, "start_time": "09:00:00", "end_time": "17:00:00"}],
}


def make_availability(client):
    """Creates a tutor+schedule and returns an availability list for use in event type payloads."""
    tutor = client.post("/tutors/", json={"first_name": "T", "last_name": "T", "pay_rate": 0}).json()
    schedule = client.post("/schedules/", json={**_schedule, "tutor_id": tutor["id"]}).json()
    return [{"tutor_id": tutor["id"], "schedule_id": schedule["id"]}]


# --- CREATE ---

def test_create_booking_link_required_fields(client):
    payload = {**booking_link_tutoring, "availability": make_availability(client)}
    response = client.post("/booking_links/", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["slug"] == booking_link_tutoring["slug"]
    assert data["duration_minutes"] == booking_link_tutoring["duration_minutes"]
    assert data["recurring"] == True
    assert data["min_duration_minutes"] is None
    assert "id" in data

def test_create_booking_link_custom_duration(client):
    payload = {**booking_link_custom_duration, "availability": make_availability(client)}
    response = client.post("/booking_links/", json=payload)
    assert response.status_code == 201
    data = response.json()
    assert data["min_duration_minutes"] == 30
    assert data["max_duration_minutes"] == 120

def test_create_booking_link_missing_duration(client):
    # fails schema validation (no duration_minutes) — availability omitted intentionally
    response = client.post("/booking_links/", json={"slug": "bad-type", "recurring": True})
    assert response.status_code == 422

def test_create_booking_link_custom_duration_missing_min_max(client):
    # schema passes, router-level check fails (min without max)
    bad = {"slug": "bad-custom", "duration_minutes": 60, "min_duration_minutes": 30, "recurring": True,
           "availability": make_availability(client)}
    assert client.post("/booking_links/", json=bad).status_code == 400

def test_create_booking_link_duplicate_slug(client):
    av = make_availability(client)
    client.post("/booking_links/", json={**booking_link_tutoring, "availability": av})
    assert client.post("/booking_links/", json={**booking_link_tutoring, "availability": av}).status_code == 409


# --- GET ---

def test_get_booking_links(client):
    av = make_availability(client)
    client.post("/booking_links/", json={**booking_link_tutoring, "availability": av})
    client.post("/booking_links/", json={**booking_link_custom_duration, "availability": av})
    response = client.get("/booking_links/")
    assert response.status_code == 200
    assert len(response.json()) == 2

def test_get_booking_link_by_id(client):
    created = client.post("/booking_links/", json={**booking_link_tutoring, "availability": make_availability(client)}).json()
    response = client.get(f"/booking_links/{created['id']}")
    assert response.status_code == 200
    assert response.json()["slug"] == booking_link_tutoring["slug"]

def test_get_booking_link_not_found(client):
    assert client.get("/booking_links/9999").status_code == 404


# --- UPDATE ---

def test_update_booking_link(client):
    av = make_availability(client)
    created = client.post("/booking_links/", json={**booking_link_tutoring, "availability": av}).json()
    response = client.put(f"/booking_links/{created['id']}", json={**booking_link_updated, "availability": av})
    assert response.status_code == 200
    data = response.json()
    assert data["slug"] == booking_link_updated["slug"]
    assert data["duration_minutes"] == booking_link_updated["duration_minutes"]

def test_update_booking_link_not_found(client):
    # body still needs to be schema-valid or FastAPI returns 422 before the router runs
    av = make_availability(client)
    assert client.put("/booking_links/9999", json={**booking_link_updated, "availability": av}).status_code == 404

def test_update_booking_link_duplicate_slug(client):
    av = make_availability(client)
    client.post("/booking_links/", json={**booking_link_tutoring, "availability": av})
    second = client.post("/booking_links/", json={**booking_link_custom_duration, "availability": av}).json()
    bad = {**booking_link_updated, "slug": booking_link_tutoring["slug"], "availability": av}
    assert client.put(f"/booking_links/{second['id']}", json=bad).status_code == 409

def test_update_booking_link_same_slug_allowed(client):
    av = make_availability(client)
    created = client.post("/booking_links/", json={**booking_link_tutoring, "availability": av}).json()
    assert client.put(f"/booking_links/{created['id']}", json={**booking_link_tutoring, "duration_minutes": 60, "availability": av}).status_code == 200

def test_update_booking_link_custom_duration_missing_min_max(client):
    av = make_availability(client)
    created = client.post("/booking_links/", json={**booking_link_tutoring, "availability": av}).json()
    bad = {**booking_link_tutoring, "min_duration_minutes": 30, "availability": av}
    assert client.put(f"/booking_links/{created['id']}", json=bad).status_code == 400


# --- DELETE ---

def test_delete_booking_link(client):
    created = client.post("/booking_links/", json={**booking_link_tutoring, "availability": make_availability(client)}).json()
    assert client.delete(f"/booking_links/{created['id']}").status_code == 200
    assert client.get(f"/booking_links/{created['id']}").status_code == 404

def test_delete_booking_link_not_found(client):
    assert client.delete("/booking_links/9999").status_code == 404


# --- RATE ---

def _rate(client, unit="per_session", name="Session"):
    return client.post("/rates/", json={"name": name, "amount": 80, "unit": unit, **(
        {"included_minutes": 240, "overage_amount": 60} if unit == "per_month" else {}
    )}).json()


def _link_with_rate(client, rate_id, availability=None, slug="tutoring-session"):
    payload = {**booking_link_tutoring, "slug": slug, "availability": availability or make_availability(client), "rate_id": rate_id}
    return client.post("/booking_links/", json=payload)


def test_a_link_takes_an_hourly_or_per_session_rate(client):
    response = _link_with_rate(client, _rate(client)["id"])
    assert response.status_code == 201, response.json()


def test_a_link_refuses_a_missing_rate(client):
    assert _link_with_rate(client, 9999).status_code == 404


def test_a_link_refuses_a_monthly_rate(client):
    assert _link_with_rate(client, _rate(client, "per_month", "Monthly")["id"]).status_code == 422


def test_a_new_link_refuses_an_archived_rate_but_a_link_on_it_keeps_it(client):
    rate = _rate(client)
    availability = make_availability(client)
    link = _link_with_rate(client, rate["id"], availability).json()
    client.post(f"/rates/{rate['id']}/archive")
    assert _link_with_rate(client, rate["id"], availability, slug="another").status_code == 409
    update = {**booking_link_updated, "availability": availability, "rate_id": rate["id"]}
    assert client.put(f"/booking_links/{link['id']}", json=update).status_code == 200
