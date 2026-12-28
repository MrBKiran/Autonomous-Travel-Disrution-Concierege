"""Hotel search, booking and cancellation through LiteAPI (v3.0).

Built from LiteAPI's published OpenAPI schema and tested against mocked
responses only. Live (non-sandbox) keys cannot book unless explicitly allowed.
"""

import logging
from datetime import date, datetime, timedelta
from typing import Optional

import httpx

from .. import airports
from ..models import HotelOffer, HotelStay, Member
from .base import ProviderError, SoldOut, UnknownOutcome

log = logging.getLogger(__name__)
SEARCH_URL = "https://api.liteapi.travel/v3.0"
BOOK_URL = "https://book.liteapi.travel/v3.0"
AIRPORT_RADIUS_M = 8000
MAX_PRICE_RISE = 1.25  # when moving a stay, refuse a rate this much above the old one


class LiteApiHotels:
    can_notify_hotel = False  # there is no call for telling a property about a late arrival

    def __init__(self, api_key: str, client: httpx.Client | None = None, allow_live: bool = False,
                 currency: str = "USD", nationality: str = "US", payment_method: str = "ACC_CREDIT_CARD"):
        self.client = client or httpx.Client(timeout=30)
        self.headers = {"X-API-Key": api_key, "Accept": "application/json"}
        self.live = not api_key.startswith("sand_")
        self.allow_live, self.currency = allow_live, currency
        self.nationality, self.payment_method = nationality, payment_method

    def _call(self, method: str, url: str, booking: bool = False, **kwargs):
        unsure = UnknownOutcome if booking else ProviderError
        try:
            response = self.client.request(method, url, headers=self.headers, **kwargs)
        except httpx.HTTPError as exc:
            raise unsure(f"LiteAPI did not answer: {type(exc).__name__}") from exc
        if response.status_code == 410:
            raise SoldOut("that room is gone")
        if response.status_code >= 500 or response.status_code == 409:
            raise unsure(f"LiteAPI {response.status_code}")
        if response.status_code >= 400:
            raise ProviderError(f"LiteAPI {response.status_code}")
        try:
            return response.json()
        except ValueError as exc:
            raise unsure("LiteAPI sent an unreadable reply") from exc

    def search(self, airport: str, night: date, nights: int = 1, near_airport: bool = False,
               hotel_id: Optional[str] = None) -> list[HotelOffer]:
        here = airports.coords(airport)
        if hotel_id:
            where = {"hotelIds": [hotel_id]}
        elif near_airport:  # an airport code alone returns hotels from all over the city
            where = {"latitude": here[0], "longitude": here[1], "radius": AIRPORT_RADIUS_M}
        else:
            where = {"iataCode": airport}
        reply = self._call("POST", f"{SEARCH_URL}/hotels/rates", json={
            **where, "checkin": night.isoformat(), "checkout": (night + timedelta(days=nights)).isoformat(),
            "currency": self.currency, "guestNationality": self.nationality,
            "occupancies": [{"adults": 1}], "maxRatesPerHotel": 10, "includeHotelData": True, "limit": 30,
        })
        names = {h.get("id"): h.get("name") for h in reply.get("hotels", [])}
        away = {h.get("id"): round(airports.distance_km(here, (h["latitude"], h["longitude"])), 1)
                for h in reply.get("hotels", []) if h.get("latitude") is not None and h.get("longitude") is not None}
        best = {}  # (hotel, refundable) -> cheapest offer
        for hotel in reply.get("data", []):
            for room in hotel.get("roomTypes", []):
                try:
                    rate = room["rates"][0]
                    total = rate["retailRate"]["total"][0]
                    if total["currency"] != self.currency:
                        continue
                    offer = HotelOffer(
                        id=room["offerId"], hotel_id=hotel["hotelId"], airport=airport,
                        name=names.get(hotel["hotelId"]) or hotel["hotelId"],
                        nightly_rate=round(float(total["amount"]) / nights, 2),
                        refundable=rate.get("cancellationPolicies", {}).get("refundableTag") == "RFN",
                        distance_km=away.get(hotel["hotelId"], 0.0))
                    key = (offer.hotel_id, offer.refundable)
                    if key not in best or offer.nightly_rate < best[key].nightly_rate:
                        best[key] = offer
                except (KeyError, IndexError, TypeError, ValueError):
                    log.warning("skipping a hotel rate with an unexpected shape")
        # A non-refundable rate is only worth showing when it is the cheaper one.
        return [o for (hotel, refundable), o in best.items()
                if refundable or (hotel, True) not in best or o.nightly_rate < best[hotel, True].nightly_rate]

    def book(self, offer: HotelOffer, night: date, member: Member, idempotency_key: str,
             nights: int = 1) -> HotelStay:
        if self.live and not self.allow_live:
            raise ProviderError("refusing to book with a live key; set CONCIERGE_ALLOW_LIVE=1 to permit it")
        try:  # nothing is bought yet, so any refusal here just means "pick another room"
            quoted = self._call("POST", f"{BOOK_URL}/rates/prebook",
                                json={"offerId": offer.id, "usePaymentSdk": False})["data"]
        except ProviderError as exc:
            raise SoldOut(f"the supplier could not hold that room ({exc})") from exc
        if float(quoted["price"]) > offer.nightly_rate * nights * 1.02 + 1:
            raise SoldOut("the price went up before we could book")
        first, last = member.given_name or member.name.split()[0], member.family_name or member.name.split()[-1]
        reply = self._call("POST", f"{BOOK_URL}/rates/book", booking=True, json={
            "prebookId": quoted["prebookId"], "clientReference": idempotency_key,
            "holder": {"firstName": first, "lastName": last, "email": member.email, "phone": member.phone},
            "guests": [{"occupancyNumber": 1, "firstName": first, "lastName": last, "email": member.email}],
            "payment": {"method": self.payment_method},
        })
        data = reply.get("data") or {}
        if data.get("status") != "CONFIRMED" or not data.get("bookingId"):
            raise UnknownOutcome("LiteAPI did not confirm the booking")
        return HotelStay(booking_ref=data["bookingId"], name=offer.name, airport=offer.airport,
                         hotel_id=offer.hotel_id, check_in=night, check_out=night + timedelta(days=nights),
                         nightly_rate=offer.nightly_rate, refundable=offer.refundable, managed=True)

    def cancel(self, stay: HotelStay) -> None:
        reply = self._call("PUT", f"{BOOK_URL}/bookings/{stay.booking_ref}", booking=True)
        status = (reply.get("data") or {}).get("status", "")
        if not status.startswith("CANCELLED"):
            raise ProviderError(f"cancellation of {stay.booking_ref} was not confirmed")

    def change_dates(self, stay: HotelStay, check_in: date, check_out: date, member: Member) -> HotelStay:
        """Book the new dates first, then release the old booking."""
        nights = (check_out - check_in).days
        offers = [o for o in self.search(stay.airport, check_in, nights, hotel_id=stay.hotel_id)
                  if o.refundable and o.nightly_rate <= stay.nightly_rate * MAX_PRICE_RISE]
        if not offers:
            raise ProviderError(f"{stay.name} has no comparable rate for the new dates")
        new = self.book(min(offers, key=lambda o: o.nightly_rate), check_in, member,
                        f"{stay.booking_ref}:{check_in.isoformat()}", nights)
        try:
            self.cancel(stay)
        except ProviderError:
            new.cancel_by_hand = stay.booking_ref
        return new

    def notify_late_arrival(self, stay: HotelStay, eta: Optional[datetime]) -> HotelStay:
        raise ProviderError("LiteAPI cannot notify the hotel")
