"""Try the flight and hotel adapters against the suppliers' test systems.

    python -m scripts.live_check

Searches, books and then cancels one test flight and one sandbox room, with a
fictional traveller. It refuses any key that is not a test or sandbox key.
Reads DUFFEL_ACCESS_TOKEN (or DUFFEL_TEST_TOKEN) and LITEAPI_KEY (or
LITEAPI_SANDBOX_KEY).
"""

import os
import sys
import uuid
from datetime import timedelta

import httpx

from concierge.models import Member, utcnow
from concierge.providers.duffel import BASE_URL, DuffelFlights
from concierge.providers.liteapi import LiteApiHotels

TRAVELLER = Member(id="live-check", name="Asha Rao", given_name="Asha", family_name="Rao", tier="platinum",
                   phone="+442080160508", email="test@example.com", home_airport="LHR",
                   born_on="1990-01-01", title="ms", gender="f")


def show_errors(response: httpx.Response) -> None:
    if response.status_code >= 400:
        response.read()
        print(f"   {response.request.method} {response.request.url.path} -> {response.status_code}: "
              f"{response.text[:600]}")


def check_flights(token: str, currency: str) -> None:
    client = httpx.Client(base_url=BASE_URL, timeout=60, event_hooks={"response": [show_errors]})
    duffel = DuffelFlights(token, client=client, currency=currency)
    options = duffel.search("LHR", "JFK", utcnow() + timedelta(days=30), TRAVELLER)
    print(f"   search: {len(options)} bookable offers in {currency}")
    if not options:
        raw = duffel._call("POST", "/air/offer_requests", params={"return_offers": "true"}, json={"data": {
            "slices": [{"origin": "LHR", "destination": "JFK",
                        "departure_date": (utcnow() + timedelta(days=30)).date().isoformat()}],
            "passengers": [{"type": "adult"}], "cabin_class": "economy"}})
        seen = sorted({o.get("total_currency") for o in raw.get("offers", [])})
        raise RuntimeError(f"no usable offer; currencies returned: {seen}. Set CONCIERGE_CURRENCY to match.")
    # Duffel's own test airline (ZZ) always behaves; fall back to the cheapest.
    option = min(options, key=lambda o: (o.segments[0].carrier != "ZZ", o.price))
    booked = duffel.book(option, TRAVELLER, uuid.uuid4().hex)
    order = booked[0].booking_ref
    print(f"   booked: order {order}, {' + '.join(s.flight_no for s in booked)}, {option.price:.2f} {currency}")
    print(f"   schedule changes on the new order: {len(duffel.schedule_changes(order))}")
    refund = duffel.cancel(booked)
    print(f"   cancelled: refund {refund}")


def check_hotels(key: str, currency: str) -> None:
    client = httpx.Client(timeout=60, event_hooks={"response": [show_errors]})
    hotels = LiteApiHotels(key, client=client, currency=currency)
    night = (utcnow() + timedelta(days=30)).date()
    offers = hotels.search("LHR", night)
    refundable = [o for o in offers if o.refundable]
    print(f"   search: {len(offers)} rates, {len(refundable)} refundable")
    if not refundable:
        raise RuntimeError("no refundable rate to try booking")
    offer = min(refundable, key=lambda o: o.nightly_rate)
    stay = hotels.book(offer, night, TRAVELLER, uuid.uuid4().hex)
    print(f"   booked: {stay.name}, {stay.booking_ref}, {stay.nightly_rate} {currency}")
    hotels.cancel(stay)
    print("   cancelled")


def main() -> int:
    env = os.environ
    currency = env.get("CONCIERGE_CURRENCY") or "USD"
    token = env.get("DUFFEL_ACCESS_TOKEN") or env.get("DUFFEL_TEST_TOKEN", "")
    key = env.get("LITEAPI_KEY") or env.get("LITEAPI_SANDBOX_KEY", "")
    failed = 0
    for name, value, prefix, check in (("Duffel flights", token, "duffel_test_", check_flights),
                                       ("LiteAPI hotels", key, "sand_", check_hotels)):
        print(name)
        if not value.startswith(prefix):
            print(f"   skipped: no key starting with {prefix}")
            failed += 1
            continue
        try:
            check(value, currency)
        except Exception as exc:
            print(f"   FAILED: {type(exc).__name__}: {exc}")
            failed += 1
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
