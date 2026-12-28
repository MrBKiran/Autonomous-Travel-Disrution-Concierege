"""Interfaces every travel provider implements. Swap one without touching the agent."""

from datetime import date, datetime
from typing import Optional, Protocol

from ..models import FlightOption, FlightStatus, HotelOffer, HotelStay, Member, Segment


class ProviderError(Exception):
    """A provider call failed."""


class SoldOut(ProviderError):
    """The fare or room is no longer available."""


class UnknownOutcome(ProviderError):
    """A booking request may or may not have gone through. Never retry blindly."""


class NotConfigured(ProviderError):
    """No supplier is connected for this."""


class StatusProvider(Protocol):
    def status(self, segment: Segment) -> Optional[FlightStatus]: ...


class FlightProvider(Protocol):
    def search(self, origin: str, destination: str, after: datetime, member: Member) -> list[FlightOption]: ...

    def book(self, option: FlightOption, member: Member, idempotency_key: str) -> list[Segment]:
        """Ticket the option and return its segments with booking references, marked managed."""
        ...

    def cancel(self, segments: list[Segment]) -> Optional[float]:
        """Release tickets. Returns the refund when the supplier states one."""
        ...


class HotelProvider(Protocol):
    can_notify_hotel: bool  # whether late arrivals can be sent to the property

    def search(self, airport: str, night: date, nights: int = 1, near_airport: bool = False) -> list[HotelOffer]:
        """Rooms in the airport's city, or with near_airport only those close to the terminal."""
        ...

    def book(self, offer: HotelOffer, night: date, member: Member, idempotency_key: str,
             nights: int = 1) -> HotelStay: ...

    def change_dates(self, stay: HotelStay, check_in: date, check_out: date, member: Member) -> HotelStay: ...

    def notify_late_arrival(self, stay: HotelStay, eta: Optional[datetime]) -> HotelStay: ...

    def cancel(self, stay: HotelStay) -> None: ...


class Unconfigured:
    """Stands in for a supplier with no credentials, so nothing is ever faked."""

    can_notify_hotel = False

    def __init__(self, what: str):
        self.what = what

    def _no(self, *args, **kwargs):
        raise NotConfigured(f"no {self.what} supplier is connected")

    search = book = cancel = change_dates = notify_late_arrival = _no

    def status(self, segment: Segment) -> None:
        return None
