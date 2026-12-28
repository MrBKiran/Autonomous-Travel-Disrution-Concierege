"""LiteAPI hotels and Duffel schedule changes and refunds, against mocked HTTP."""

import json
from datetime import date, timedelta

import httpx
import pytest

from concierge.demo import demo_member, demo_trip, scenario_status
from concierge.models import CaseStatus, FlightState, HotelStay
from concierge.providers.base import ProviderError, SoldOut, UnknownOutcome
from concierge.providers.duffel import DuffelFlights
from concierge.providers.liteapi import LiteApiHotels

NIGHT = date(2027, 1, 5)


def liteapi(handler, key="sand_test", **kwargs):
    return LiteApiHotels(key, client=httpx.Client(transport=httpx.MockTransport(handler)), **kwargs)


def hotel_api(seen, book_status=200, price=240.0, refundable="RFN"):
    def handler(request):
        assert request.headers["X-API-Key"] == "sand_test"
        path, body = request.url.path, json.loads(request.content or b"{}")
        seen.append((request.method, path))
        if path == "/v3.0/hotels/rates":
            return httpx.Response(200, json={
                "data": [{"hotelId": "lp1", "roomTypes": [{"offerId": "offer-1", "rates": [{
                    "retailRate": {"total": [{"amount": 240.0, "currency": "USD"}]},
                    "cancellationPolicies": {"refundableTag": refundable}}]}]}],
                "hotels": [{"id": "lp1", "name": "Harbour House"}]})
        if path == "/v3.0/rates/prebook":
            return httpx.Response(200, json={"data": {"prebookId": "pb-1", "price": price}})
        if path == "/v3.0/rates/book":
            assert body["prebookId"] == "pb-1" and body["holder"]["lastName"] == "Rao"
            return httpx.Response(book_status, json={"data": {"bookingId": "B2", "status": "CONFIRMED"}})
        return httpx.Response(200, json={"data": {"bookingId": "B1", "status": "CANCELLED"}})
    return handler


def test_liteapi_search_and_book():
    seen = []
    hotels = liteapi(hotel_api(seen))
    [offer] = hotels.search("LHR", NIGHT, nights=2)
    assert (offer.name, offer.nightly_rate, offer.refundable) == ("Harbour House", 120.0, True)
    stay = hotels.book(offer, NIGHT, demo_member(), "key-1", nights=2)
    assert stay.booking_ref == "B2" and stay.managed and stay.check_out == NIGHT + timedelta(days=2)


def test_liteapi_refuses_a_price_rise_a_live_key_and_reports_doubt():
    member = demo_member()
    hotels = liteapi(hotel_api([], price=400.0))
    [offer] = hotels.search("LHR", NIGHT, nights=2)
    with pytest.raises(SoldOut):
        hotels.book(offer, NIGHT, member, "k", nights=2)
    hotels = liteapi(hotel_api([], book_status=502))
    with pytest.raises(UnknownOutcome):
        hotels.book(offer, NIGHT, member, "k", nights=2)
    seen = []
    live = liteapi(lambda r: seen.append(r), key="prod_live")
    with pytest.raises(ProviderError, match="live key"):
        live.book(offer, NIGHT, member, "k")
    assert seen == []


def test_liteapi_moves_a_stay_by_booking_first_then_cancelling():
    seen = []
    hotels = liteapi(hotel_api(seen))
    old = HotelStay(booking_ref="B1", name="Harbour House", airport="LHR", check_in=NIGHT,
                    check_out=NIGHT + timedelta(days=2), nightly_rate=120, hotel_id="lp1", managed=True)
    new = hotels.change_dates(old, NIGHT + timedelta(days=1), NIGHT + timedelta(days=3), demo_member())
    assert new.booking_ref == "B2" and new.cancel_by_hand is None
    assert seen.index(("POST", "/v3.0/rates/book")) < seen.index(("PUT", "/v3.0/bookings/B1"))


def segment(code_from, code_to, departs, number="7"):
    airport = lambda c: {"iata_code": c}
    return {"origin": airport(code_from), "destination": airport(code_to), "marketing_carrier": airport("ZZ"),
            "marketing_carrier_flight_number": number, "departing_at": departs,
            "arriving_at": departs.replace("T10", "T18")}


def test_duffel_schedule_changes_become_status_updates():
    order = {"airline_initiated_changes": [
        {"action_taken": None,
         "removed": [{"segments": [segment("BLR", "LHR", "2027-01-05T10:00:00", "1")]}],
         "added": [{"segments": [segment("BLR", "LHR", "2027-01-05T10:45:00", "1")]}]},
        {"action_taken": None, "added": [],
         "removed": [{"segments": [segment("BLR", "LHR", "2027-01-09T10:00:00", "2")]}]},
        {"action_taken": "accepted", "added": [],
         "removed": [{"segments": [segment("BLR", "LHR", "2027-01-11T10:00:00", "3")]}]},
    ]}
    provider = DuffelFlights("t", client=httpx.Client(
        base_url="https://api.duffel.com",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"data": order}))))
    updates = provider.schedule_changes("ord_1")
    assert [(u.flight_no, u.state) for u in updates] == [("ZZ1", FlightState.DELAYED), ("ZZ2", FlightState.CANCELLED)]
    with pytest.raises(ProviderError):
        provider.schedule_changes("../secrets")


class WholeFares:
    """The simulator, quoting whole fares the way Duffel does."""

    prices_are_totals = True

    def __init__(self, world, refund):
        self.world, self.refund = world, refund

    def search(self, *args):
        return [o.model_copy(update={"price": 800 + o.price, "fare": 800 + o.price})
                for o in self.world.search(*args)]

    def cancel(self, segments):
        self.world.cancel(segments)
        return self.refund

    def __getattr__(self, name):
        return getattr(self.world, name)


def whole_fare_case(c, refund, scenario="cancel_first", paid=800):
    c.agent.flights = WholeFares(c.world, refund)
    trip = c.store.trips()[0]
    trip.fare_paid = paid
    c.store.save_trip(trip)
    [case] = c.monitor.ingest(scenario_status(scenario, trip, c.world))
    return case


def ledger(c):
    return [(x.description.split(" for ")[0], x.amount, x.covered) for x in c.store.charges()]


def test_a_cancelled_ticket_counts_towards_the_new_fare(c):
    case = whole_fare_case(c, refund=800.0)
    chosen = next(e.option for e in case.options if e.option.id == case.chosen_option_id)
    assert case.status == CaseStatus.RESOLVED and chosen.price == chosen.fare - 800
    assert case.covered_cost == chosen.price and case.follow_ups == []
    assert c.store.trips()[0].fare_paid == chosen.fare
    assert len(ledger(c)) == 1


@pytest.mark.parametrize("refund,follow_up", [(500.0, "Claim"), (None, "Confirm")])
def test_a_short_or_missing_refund_is_chased(c, refund, follow_up):
    case = whole_fare_case(c, refund)
    assert case.follow_ups[0].startswith(follow_up)
    if refund:
        assert ("Not refunded by the airline", 0, 300.0) in ledger(c)


def test_a_delay_gets_no_credit_so_the_limit_covers_the_whole_fare(c):
    case = whole_fare_case(c, refund=None, scenario="missed_connection", paid=5000)
    assert all(e.option.price == e.option.fare for e in case.options)


def test_liteapi_keeps_the_cheapest_refundable_rate_of_each_hotel():
    """The test system returns many rates per hotel; the cheapest is usually non-refundable."""
    room = lambda offer, amount, tag: {"offerId": offer, "rates": [{
        "retailRate": {"total": [{"amount": amount, "currency": "USD"}]},
        "cancellationPolicies": {"refundableTag": tag}}]}
    reply = {"data": [{"hotelId": "lp1", "roomTypes": [
        room("cheap", 100, "NRFN"), room("flex-dear", 180, "RFN"), room("flex", 140, "RFN")]}]}
    hotels = liteapi(lambda r: httpx.Response(200, json=reply))
    assert sorted(o.id for o in hotels.search("LHR", NIGHT)) == ["cheap", "flex"]


@pytest.mark.parametrize("status", [400, 409])
def test_a_refused_hold_means_try_another_room(status):
    """Seen on the test system: the price moves between searching and booking."""
    handler = hotel_api([])

    def refusing(request):
        if request.url.path == "/v3.0/rates/prebook":
            return httpx.Response(status, json={"error": {"code": 2001}})
        return handler(request)

    hotels = liteapi(refusing)
    [offer] = hotels.search("LHR", NIGHT, nights=2)
    with pytest.raises(SoldOut):
        hotels.book(offer, NIGHT, demo_member(), "k", nights=2)


def test_agent_tries_the_next_airport_room(c):
    real, calls = c.agent.hotels.book, []

    def book(offer, *args):
        calls.append(offer.name)
        if len(calls) == 1:
            raise SoldOut("gone")
        return real(offer, *args)

    c.agent.hotels.book = book
    trip = c.store.trips()[0]
    trip.member.home_airport = "BOM"
    c.store.save_member(trip.member)
    c.world.price_surcharge = 0
    search = c.world.search

    def only_tomorrow(origin, destination, after, member):
        return search(origin, destination, after + timedelta(hours=14), member)

    c.world.search = only_tomorrow
    [case] = c.monitor.ingest(scenario_status("cancel_first", trip, c.world))
    assert case.status == CaseStatus.RESOLVED and len(set(calls)) == 2
    assert any("trying another hotel" in e.text for e in case.timeline)


def test_liteapi_looks_close_to_the_terminal_for_an_airport_room():
    asked = []

    def handler(request):
        asked.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [], "hotels": []})

    hotels = liteapi(handler)
    hotels.search("LHR", NIGHT, near_airport=True)
    hotels.search("LHR", NIGHT)
    near, city = asked
    assert round(near["latitude"]) == 51 and near["radius"] == 8000 and "iataCode" not in near
    assert city["iataCode"] == "LHR" and "latitude" not in city


def test_the_same_flights_at_several_fares_are_listed_once(c):
    search = c.world.search
    c.world.search = lambda *a: [x for o in search(*a)
                                 for x in (o.model_copy(update={"id": o.id + "-flex", "price": o.price + 80}), o)]
    [case] = c.monitor.ingest(scenario_status("cancel_first", c.store.trips()[0], c.world))
    flights = [tuple(s.flight_no + s.departs.isoformat() for s in e.option.segments) for e in case.options]
    assert len(flights) == len(set(flights))
    assert not any(e.option.id.endswith("-flex") for e in case.options)
