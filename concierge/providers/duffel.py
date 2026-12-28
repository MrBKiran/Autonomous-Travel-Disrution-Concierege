"""Flight search, booking and cancellation through the Duffel API (v2).

Built from Duffel's public documentation and tested against mocked responses
only. Booking refuses live-mode offers unless explicitly allowed, and fares are
paid from the Duffel balance.
"""

from datetime import datetime, timezone

import httpx

from ..airports import tz
from ..models import FlightOption, Member, Segment
from .base import ProviderError, SoldOut, UnknownOutcome

BASE_URL = "https://api.duffel.com"


class ServerError(ProviderError):
    """No definite answer from Duffel."""


class DuffelFlights:
    def __init__(self, token: str, client: httpx.Client | None = None, allow_live: bool = False):
        self.allow_live = allow_live
        self.client = client or httpx.Client(base_url=BASE_URL, timeout=30)
        self.headers = {"Authorization": f"Bearer {token}", "Duffel-Version": "v2", "Accept": "application/json"}
        self._offers: dict[str, dict] = {}
        self._orders: dict[str, list[Segment]] = {}

    def _call(self, method: str, path: str, **kwargs) -> dict:
        try:
            response = self.client.request(method, path, headers=self.headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ServerError(f"Duffel unreachable: {type(exc).__name__}") from exc
        if response.status_code >= 500:
            raise ServerError(f"Duffel {response.status_code}")
        if response.status_code >= 400:
            try:
                error = response.json()["errors"][0]
            except (ValueError, KeyError, IndexError):
                error = {}
            code = error.get("code", "")
            if code in ("offer_no_longer_available", "offer_expired"):
                raise SoldOut(code)
            raise ProviderError(f"Duffel {response.status_code}: {error.get('message') or code}")
        return response.json()["data"]

    @staticmethod
    def _time(value: str, airport: str) -> datetime:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:  # Duffel gives local airport time
            parsed = parsed.replace(tzinfo=tz(airport))
        return parsed.astimezone(timezone.utc)

    def _segment(self, raw: dict) -> Segment:
        carrier = raw["marketing_carrier"]["iata_code"]
        origin, destination = raw["origin"]["iata_code"], raw["destination"]["iata_code"]
        return Segment(
            flight_no=f"{carrier}{raw['marketing_carrier_flight_number']}", carrier=carrier,
            origin=origin, destination=destination,
            departs=self._time(raw["departing_at"], origin),
            arrives=self._time(raw["arriving_at"], destination),
        )

    def search(self, origin: str, destination: str, after: datetime, member: Member) -> list[FlightOption]:
        options = []
        first_day = after.astimezone(tz(origin)).date()
        data = self._call("POST", "/air/offer_requests", params={"return_offers": "true"}, json={"data": {
            "slices": [{"origin": origin, "destination": destination, "departure_date": first_day.isoformat()}],
            "passengers": [{"type": "adult"}], "cabin_class": "economy", "max_connections": 1,
        }})
        for offer in data.get("offers", []):
            if offer.get("total_currency") != "USD":
                continue  # policy limits are in USD
            self._offers[offer["id"]] = {**offer, "passengers": offer.get("passengers") or data["passengers"]}
            options.append(FlightOption(
                id=offer["id"], source_ref=offer["id"], price=float(offer["total_amount"]),
                segments=[self._segment(s) for s in offer["slices"][0]["segments"]],
            ))
        return options

    def book(self, option: FlightOption, member: Member, idempotency_key: str) -> list[Segment]:
        if idempotency_key in self._orders:
            return self._orders[idempotency_key]
        offer = self._offers.get(option.source_ref or "")
        if offer is None:
            raise SoldOut("offer is no longer cached; search again")
        if offer.get("live_mode", True) and not self.allow_live:
            raise ProviderError("refusing to buy a live fare; set CONCIERGE_ALLOW_LIVE=1 to permit it")
        body = {"data": {
            "selected_offers": [offer["id"]],
            "payments": [{"type": "balance", "currency": offer["total_currency"], "amount": offer["total_amount"]}],
            "passengers": [{
                "id": offer["passengers"][0]["id"], "title": member.title, "gender": member.gender,
                "given_name": member.given_name, "family_name": member.family_name,
                "born_on": member.born_on, "email": member.email, "phone_number": member.phone,
            }],
        }}
        try:
            order = self._call("POST", "/air/orders", json=body)
        except ServerError as exc:  # a timeout or 5xx may still have created the order
            raise UnknownOutcome("Duffel did not confirm the order; check the dashboard") from exc
        booked = [s.model_copy(update={"booking_ref": order["id"]}) for s in option.segments]
        self._orders[idempotency_key] = booked
        return booked

    def cancel(self, segments: list[Segment]) -> None:
        for order_id in sorted({s.booking_ref for s in segments if s.booking_ref}):
            if not order_id.startswith("ord_"):
                raise ProviderError(f"{order_id} was not booked through Duffel")
            order = self._call("GET", f"/air/orders/{order_id}")
            if "cancel" not in order.get("available_actions", []):
                raise ProviderError(f"{order_id} cannot be cancelled online")
            # Cancelling is all-or-nothing per order, so never drop segments that were already flown.
            in_order = sum(len(s["segments"]) for s in order["slices"])
            if in_order != sum(1 for s in segments if s.booking_ref == order_id):
                raise ProviderError(f"{order_id} also covers flights that are staying; cancel by hand")
            quote = self._call("POST", "/air/order_cancellations", json={"data": {"order_id": order_id}})
            self._call("POST", f"/air/order_cancellations/{quote['id']}/actions/confirm")
