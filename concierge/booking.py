"""Buying trips through the concierge. Only these can be rebooked automatically."""

import threading
import uuid
from datetime import date, datetime, time, timedelta

from . import airports
from .models import Charge, FlightOption, HotelOffer, Member, Trip, TripSource, utcnow
from .policy import distinct, policy_for
from .providers.base import ProviderError, UnknownOutcome

QUOTE_LIFETIME = timedelta(minutes=20)
MAX_RESULTS = 30  # a real search returns hundreds of fares


class BookingError(Exception):
    """Something the member can act on."""


class Bookings:
    def __init__(self, store, agent):
        self.store, self.agent = store, agent
        self._quotes: dict[str, tuple] = {}  # quote id -> (member id, expires, offer, extra)
        self._lock = threading.Lock()

    def _quote(self, member: Member, offer, extra=None) -> str:
        quote_id = uuid.uuid4().hex
        with self._lock:
            now = utcnow()
            self._quotes = {k: v for k, v in self._quotes.items() if v[1] > now}
            self._quotes[quote_id] = (member.id, now + QUOTE_LIFETIME, offer, extra)
        return quote_id

    def _take(self, member: Member, quote_id: str, kind) -> tuple:
        """A quote can be bought once, so a double click never buys two tickets."""
        with self._lock:
            found = self._quotes.get(quote_id)
            if not found or found[0] != member.id or found[1] <= utcnow() or not isinstance(found[2], kind):
                raise BookingError("That price has expired. Search again.")
            del self._quotes[quote_id]
        return found[2], found[3]

    # ----- flights -----
    def search_flights(self, member: Member, origin: str, destination: str, day: date) -> list[dict]:
        if not (airports.known(origin) and airports.known(destination)) or origin == destination:
            raise BookingError("Check the airport codes")
        start = datetime.combine(day, time(0), airports.tz(origin))
        if start + timedelta(days=1) <= utcnow():
            raise BookingError("That date has passed")
        limit = policy_for(member.tier).max_booking_fare
        try:
            options = self.agent.flights.search(origin, destination, max(start, utcnow()), member)
        except ProviderError as exc:
            raise BookingError(f"Flight search is unavailable: {exc}")
        found = [o for o in options if o.departs > utcnow() + timedelta(hours=1) and o.price <= limit
                 and airports.local(o.departs, origin).date() == day]
        cheapest = distinct(sorted(found, key=lambda o: o.price))[:MAX_RESULTS]
        return [{"quote_id": self._quote(member, o), "option": o} for o in cheapest]

    def book_flights(self, member: Member, quote_id: str) -> Trip:
        if not (member.born_on and member.title and member.gender and member.given_name and member.family_name):
            raise BookingError("Complete your traveller details before booking")
        option, _ = self._take(member, quote_id, FlightOption)
        flights = " + ".join(s.flight_no for s in option.segments)
        try:
            segments = self.agent.journal.run(
                "book_flight", quote_id, f"buy {flights} for {member.name}",
                lambda: self.agent.flights.book(option, member, quote_id), member_id=member.id,
                reference=lambda s: s[0].booking_ref or "")
        except UnknownOutcome:
            raise BookingError("The airline did not confirm. Our travel desk is checking; do not book again.")
        except ProviderError as exc:
            raise BookingError(f"Booking failed, nothing was charged: {exc}")
        trip = Trip(id=f"trip-{uuid.uuid4().hex[:12]}", member=member, source=TripSource.BOOKED, segments=segments,
                    fare_paid=option.price)
        self.store.save_trip(trip)
        self.store.add_charge(Charge(member_id=member.id, trip_id=trip.id, description=f"Flights {flights}",
                                     amount=option.price, currency=self.agent.currency))
        return trip

    # ----- hotels -----
    def search_hotels(self, member: Member, trip: Trip, nights: int) -> list[dict]:
        if not 1 <= nights <= 30:
            raise BookingError("Stays are 1 to 30 nights")
        arrival = airports.local(trip.segments[-1].arrives, trip.destination)
        night = arrival.date() - timedelta(days=1) if arrival.hour < 6 else arrival.date()
        try:
            offers = self.agent.hotels.search(trip.destination, night, nights)
        except ProviderError as exc:
            raise BookingError(f"Hotel search is unavailable: {exc}")
        limit = policy_for(member.tier).max_hotel_rate
        return [{"quote_id": self._quote(member, o, (trip.id, night, nights)), "offer": o, "check_in": night}
                for o in sorted(offers, key=lambda o: o.nightly_rate) if o.nightly_rate <= limit][:MAX_RESULTS]

    def book_hotel(self, member: Member, quote_id: str) -> Trip:
        offer, (trip_id, night, nights) = self._take(member, quote_id, HotelOffer)
        with self.agent.lock(trip_id):
            trip = self.store.trip(trip_id)
            try:
                stay = self.agent.journal.run(
                    "book_hotel", quote_id, f"book {offer.name} for {member.name}",
                    lambda: self.agent.hotels.book(offer, night, member, quote_id, nights), member_id=member.id,
                    reference=lambda s: s.booking_ref)
            except UnknownOutcome:
                raise BookingError("The hotel did not confirm. Our travel desk is checking; do not book again.")
            except ProviderError as exc:
                raise BookingError(f"Booking failed, nothing was charged: {exc}")
            trip.hotels.append(stay)
            self.store.save_trip(trip)
        self.store.add_charge(Charge(member_id=member.id, trip_id=trip.id, description=f"Hotel {offer.name}",
                                     amount=offer.nightly_rate * nights, currency=self.agent.currency))
        return trip
