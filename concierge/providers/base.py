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


class StatusProvider(Protocol):
    def status(self, segment: Segment) -> Optional[FlightStatus]: ...


class FlightProvider(Protocol):
    def search(self, origin: str, destination: str, after: datetime, member: Member) -> list[FlightOption]: ...

    def book(self, option: FlightOption, member: Member, idempotency_key: str) -> list[Segment]:
        """Ticket the option and return its segments with booking references."""
        ...

    def cancel(self, segments: list[Segment]) -> None: ...


class HotelProvider(Protocol):
    def change_dates(self, stay: HotelStay, check_in: date, check_out: date) -> HotelStay: ...

    def notify_late_arrival(self, stay: HotelStay, eta: Optional[datetime]) -> HotelStay: ...

    def cancel(self, stay: HotelStay) -> None: ...

    def search(self, airport: str, night: date) -> list[HotelOffer]: ...

    def book(self, offer: HotelOffer, night: date, member: Member, idempotency_key: str) -> HotelStay: ...
