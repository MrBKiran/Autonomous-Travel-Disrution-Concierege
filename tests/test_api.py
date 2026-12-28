"""The HTTP API: sign-in, isolation between members, the travel desk and webhooks."""

import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from concierge import airports
from concierge.api import create_app
from concierge.app import build
from concierge.models import utcnow
from conftest import DEMO

HEADERS = {"X-Requested-With": "concierge"}
PASSWORD = DEMO["CONCIERGE_DEMO_PASSWORD"]


def make(extra=None):
    env = {**DEMO, **(extra or {})}
    concierge = build(env)
    return concierge, create_app(concierge, poll=False)


def browser(app, email=None, password=PASSWORD):
    api = TestClient(app, headers=HEADERS)
    if email:
        assert api.post("/api/login", json={"email": email, "password": password}).status_code == 200
    return api


@pytest.fixture
def site():
    return make()


@pytest.fixture
def asha(site):
    return browser(site[1], "asha@example.com")


@pytest.fixture
def desk(site):
    return browser(site[1], "desk@example.com")


def new_member(desk, email="ben@example.com"):
    body = {"email": email, "password": "another-pass-1", "given_name": "Ben", "family_name": "Lee",
            "tier": "gold", "phone": "+447700900123", "home_airport": "LHR"}
    assert desk.post("/api/desk/members", json=body).status_code == 200
    return body


def external_body(days=3, **changes):
    day = (utcnow() + timedelta(days=days)).date().isoformat()
    body = {"flights": [{"flight_no": "BA 142", "origin": "bom", "destination": "LHR",
                         "departs": f"{day}T10:00", "arrives": f"{day}T15:00", "booking_ref": "ABC123"}],
            "hotels": []}
    body.update(changes)
    return body


def test_everything_needs_a_session(site):
    api = browser(site[1])
    assert api.get("/").status_code == 200
    assert api.get("/static/app.js").status_code == 200
    assert api.get("/healthz").json() == {"ok": True}
    for path in ("/api/me", "/api/state", "/api/desk"):
        assert api.get(path).status_code == 401
    assert api.post("/api/demo/reset").status_code == 401


def test_login_logout_and_lockout(site):
    api = browser(site[1])
    for email in ("asha@example.com", "nobody@example.com"):
        reply = api.post("/api/login", json={"email": email, "password": "wrong-password"})
        assert reply.status_code == 401 and reply.json()["detail"] == "Wrong email or password"
    api.post("/api/login", json={"email": "Asha@Example.com", "password": PASSWORD})
    cookie = api.cookies.get("concierge_session")
    assert api.get("/api/me").json() == {"email": "asha@example.com", "role": "member"}
    api.post("/api/logout")
    api.cookies.set("concierge_session", cookie)
    assert api.get("/api/me").status_code == 401  # the old token is dead server-side

    for _ in range(8):
        api.post("/api/login", json={"email": "desk@example.com", "password": "guess-guess"})
    blocked = api.post("/api/login", json={"email": "desk@example.com", "password": PASSWORD})
    assert blocked.status_code == 429


def test_session_cookie_and_passwords_are_protected(site):
    concierge, app = site
    reply = browser(app).post("/api/login", json={"email": "asha@example.com", "password": PASSWORD})
    cookie = reply.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert all(PASSWORD not in u.password_hash and u.password_hash.startswith("scrypt$")
               for u in concierge.store.users())


def test_requests_without_the_app_header_are_refused(site):
    api = TestClient(site[1])
    assert api.post("/api/login", json={"email": "asha@example.com", "password": PASSWORD}).status_code == 403


def test_changing_the_password_signs_out_everywhere(site, asha):
    other = browser(site[1], "asha@example.com")
    assert asha.post("/api/password", json={"current": "nope", "new": "brand-new-pass"}).status_code == 400
    assert asha.post("/api/password", json={"current": PASSWORD, "new": "short"}).status_code == 400
    assert asha.post("/api/password", json={"current": PASSWORD, "new": "brand-new-pass"}).status_code == 200
    assert other.get("/api/me").status_code == 401
    browser(site[1], "asha@example.com", "brand-new-pass")


def test_roles_are_separate(asha, desk):
    assert asha.get("/api/desk").status_code == 403
    assert asha.post("/api/desk/members", json={}).status_code in (403, 422)
    assert desk.get("/api/state").status_code == 403


def test_disruption_and_approval_flow(asha):
    [case_id] = asha.post("/api/demo/over_limit").json()["cases"]
    option = asha.get("/api/state").json()["cases"][0]["options"][0]["option"]["id"]
    choose = lambda cid: asha.post(f"/api/cases/{cid}/choose", json={"option_id": option})
    assert choose(case_id).json()["status"] == "resolved"
    assert choose(case_id).status_code == 409
    assert choose("nope").status_code == 404
    assert asha.get("/api/state").json()["charges"]
    asha.post("/api/demo/reset")
    assert asha.get("/api/state").json()["cases"] == []


def test_members_cannot_touch_each_other(site, asha, desk):
    [case_id] = asha.post("/api/demo/over_limit").json()["cases"]
    mine = asha.get("/api/state").json()
    trip_id, option = mine["trips"][0]["id"], mine["cases"][0]["options"][0]["option"]["id"]
    new_member(desk)
    ben = browser(site[1], "ben@example.com", "another-pass-1")
    state = ben.get("/api/state").json()
    assert state["trips"] == state["cases"] == state["notifications"] == state["charges"] == []
    assert ben.post(f"/api/cases/{case_id}/choose", json={"option_id": option}).status_code == 404
    assert ben.delete(f"/api/trips/{trip_id}").status_code == 404
    assert ben.post(f"/api/trips/{trip_id}/cancel").status_code == 404
    assert ben.post(f"/api/trips/{trip_id}/hotels/search", json={"nights": 1}).status_code == 404


def test_duplicate_member_is_refused(desk):
    body = new_member(desk)
    assert desk.post("/api/desk/members", json=body).status_code == 400
    assert len([m for m in desk.get("/api/desk").json()["members"] if m["email"] == body["email"]]) == 1


def test_outside_trip_is_watched_but_never_bought_without_approval(site, desk):
    concierge = site[0]
    new_member(desk)
    ben = browser(site[1], "ben@example.com", "another-pass-1")
    trip = ben.post("/api/trips", json=external_body()).json()
    segment = trip["segments"][0]
    assert trip["source"] == "external" and segment["flight_no"] == "BA142" and not segment["managed"]
    assert segment["departs"].endswith("+05:30")  # typed as Mumbai local time

    hook = {"flight_no": "BA142", "departs": segment["departs"], "state": "cancelled"}
    [case_id] = browser(site[1]).post("/api/webhooks/flight-status", json=hook).json()["cases"]
    case = ben.get("/api/state").json()["cases"][0]
    assert case["status"] == "needs_approval" and case["recommended_option_id"]
    assert concierge.world.bookings == {}

    done = ben.post(f"/api/cases/{case_id}/choose", json={"option_id": case["recommended_option_id"]}).json()
    assert done["status"] == "resolved" and len(concierge.world.bookings) == 1
    assert "ABC123" in done["member_actions"][0]  # we cannot cancel their old ticket
    assert concierge.world.cancelled_refs == set()


@pytest.mark.parametrize("change", [
    {"flight_no": "nonsense"}, {"origin": "ZZZ"}, {"arrives": "2020-01-01T00:00"},
    {"departs": "2020-01-01T10:00", "arrives": "2020-01-01T15:00"},
])
def test_bad_outside_trips_are_rejected(asha, change):
    body = external_body()
    body["flights"][0].update(change)
    assert asha.post("/api/trips", json=body).status_code == 422


def test_book_flight_and_hotel_then_cancel(site, asha):
    concierge = site[0]
    day = airports.local(utcnow() + timedelta(days=5), "BLR").date().isoformat()
    search = {"origin": "BLR", "destination": "DXB", "date": day}
    found = asha.post("/api/flights/search", json=search).json()
    assert found
    trip = asha.post("/api/flights/book", json={"quote_id": found[0]["quote_id"]}).json()
    assert trip["source"] == "booked" and trip["segments"][0]["managed"]
    again = asha.post("/api/flights/book", json={"quote_id": found[0]["quote_id"]})
    assert again.status_code == 409 and len(concierge.world.bookings) == 1

    rooms = asha.post(f"/api/trips/{trip['id']}/hotels/search", json={"nights": 2}).json()
    booked = asha.post("/api/hotels/book", json={"quote_id": rooms[0]["quote_id"]}).json()
    assert booked["hotels"][0]["managed"]
    assert sum(c["amount"] for c in asha.get("/api/state").json()["charges"]) > 0

    assert asha.delete(f"/api/trips/{trip['id']}").status_code == 409  # would strand the ticket
    assert asha.post(f"/api/trips/{trip['id']}/cancel").status_code == 200
    assert concierge.world.cancelled_refs and trip["id"] not in [t.id for t in concierge.store.trips()]
    hotel = [c for c in concierge.store.charges() if rooms[0]["offer"]["name"] in c.description]
    assert len(hotel) == 2 and sum(c.amount for c in hotel) == 0  # the room is credited back


def test_booking_needs_traveller_details(site, desk):
    new_member(desk)
    ben = browser(site[1], "ben@example.com", "another-pass-1")
    day = (utcnow() + timedelta(days=5)).date().isoformat()
    found = ben.post("/api/flights/search", json={"origin": "BLR", "destination": "DXB", "date": day}).json()
    refused = ben.post("/api/flights/book", json={"quote_id": found[0]["quote_id"]})
    assert refused.status_code == 409 and "traveller details" in refused.json()["detail"]
    profile = {"given_name": "Ben", "family_name": "Lee", "phone": "+447700900123", "home_airport": "lhr",
               "born_on": "1988-02-02", "title": "mr", "gender": "m"}
    assert ben.put("/api/profile", json=profile).json()["home_airport"] == "LHR"
    assert ben.post("/api/flights/book", json={"quote_id": found[0]["quote_id"]}).status_code == 200


def test_desk_queue_close_and_review(site, asha, desk):
    concierge = site[0]
    [case_id] = asha.post("/api/demo/no_flights").json()["cases"]
    queue = desk.get("/api/desk").json()
    assert [q["case"]["id"] for q in queue["cases"]] == [case_id]
    assert desk.post(f"/api/desk/cases/{case_id}/close", json={"note": "Booked by phone"}).status_code == 200
    assert desk.get("/api/desk").json()["cases"] == []

    concierge.agent.journal.store.put("action", "book_flight:x", __import__("concierge.journal").journal.Action(
        key="x", kind="book_flight", case_id="", member_id="cm-1", description="buy X", state="unknown"), "cm-1")
    assert len(desk.get("/api/desk").json()["unconfirmed"]) == 1
    assert desk.post("/api/desk/actions/reviewed", json={"option_id": "book_flight:x"}).status_code == 200
    assert desk.get("/api/desk").json()["unconfirmed"] == []


def test_webhook_checks_secret():
    concierge, app = make({"CONCIERGE_WEBHOOK_SECRET": "s3cret"})
    seg = concierge.store.trips()[0].segments[0]
    body = {"flight_no": seg.flight_no, "departs": seg.departs.isoformat(), "state": "cancelled"}
    api = TestClient(app)
    assert api.post("/api/webhooks/flight-status", json=body).status_code == 401
    ok = api.post("/api/webhooks/flight-status", json=body, headers={"X-Webhook-Secret": "s3cret"})
    assert len(ok.json()["cases"]) == 1


def test_demo_controls_disappear_with_a_real_provider():
    _, app = make({"DUFFEL_ACCESS_TOKEN": "x"})
    asha = browser(app, "asha@example.com")
    assert asha.post("/api/demo/reset").status_code == 404
    assert asha.get("/api/state").json()["scenarios"] == {}
    body = {"flight_no": "A1", "departs": "2027-01-01T00:00:00Z"}
    assert TestClient(app).post("/api/webhooks/flight-status", json=body).status_code == 503


def test_live_mode_invents_nothing():
    """Without demo mode and without suppliers, nothing is simulated."""
    concierge = build({"CONCIERGE_DB": ":memory:"})
    assert concierge.world is None and concierge.store.users() == []
    assert set(concierge.modes.values()) <= {"not connected", "off", "rules"}
    app = create_app(concierge, poll=False)
    concierge.accounts.create("desk@example.com", "desk-password-1", __import__("concierge.models").models.Role.DESK)
    desk = TestClient(app, headers=HEADERS, base_url="https://testserver")
    reply = desk.post("/api/login", json={"email": "desk@example.com", "password": "desk-password-1"})
    assert "secure" in reply.headers["set-cookie"].lower()
    new_member(desk)
    ben = TestClient(app, headers=HEADERS, base_url="https://testserver")
    ben.post("/api/login", json={"email": "ben@example.com", "password": "another-pass-1"})
    day = (utcnow() + timedelta(days=5)).date().isoformat()
    search = ben.post("/api/flights/search", json={"origin": "BLR", "destination": "DXB", "date": day})
    assert search.status_code == 409 and "no flight supplier" in search.json()["detail"]
    assert ben.post("/api/demo/reset").status_code == 404


def duffel_signature(secret, body, stamp="1700000000"):
    return f"t={stamp},v1=" + hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def test_duffel_webhook_reads_the_order_once():
    concierge, app = make({"DUFFEL_ACCESS_TOKEN": "x", "DUFFEL_WEBHOOK_SECRET": "whsec"})
    seg = concierge.store.trips()[0].segments[0]
    reads = []

    class Flights:
        def schedule_changes(self, order_id):
            reads.append(order_id)
            from concierge.models import FlightState, FlightStatus
            return [FlightStatus(flight_no=seg.flight_no, departs=seg.departs, state=FlightState.CANCELLED)]

        def __getattr__(self, name):
            return getattr(concierge.world, name)

    concierge.agent.flights = Flights()
    api = TestClient(app)
    body = json.dumps({"id": "wev_1", "idempotency_key": "k1", "type": "order.airline_initiated_change_detected",
                       "data": {"object": {"order_id": "ord_1"}}}).encode()
    send = lambda sig: api.post("/api/webhooks/duffel", content=body, headers={"X-Duffel-Signature": sig})
    assert send(duffel_signature("wrong", body)).status_code == 401
    assert len(send(duffel_signature("whsec", body)).json()["cases"]) == 1
    assert send(duffel_signature("whsec", body)).json() == {"duplicate": True}
    assert reads == ["ord_1"]
