"""Live flight status from FlightAware AeroAPI (GET /flights/{ident}).

Tested against mocked responses only.
"""

from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx

from ..models import FlightState, FlightStatus, Segment, utcnow
from .base import ProviderError

BASE_URL = "https://aeroapi.flightaware.com/aeroapi"


def _time(value: Optional[str]) -> Optional[datetime]:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc) if value else None


class AeroApiStatus:
    def __init__(self, api_key: str, client: httpx.Client | None = None):
        self.client = client or httpx.Client(timeout=15)
        self.headers = {"x-apikey": api_key}

    def status(self, segment: Segment) -> Optional[FlightStatus]:
        try:
            response = self.client.get(f"{BASE_URL}/flights/{segment.flight_no}", headers=self.headers)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise ProviderError(f"AeroAPI request failed: {type(exc).__name__}") from exc
        for flight in response.json().get("flights", []):
            scheduled = _time(flight.get("scheduled_out"))
            # The endpoint returns several days of the same flight number.
            if not scheduled or abs(scheduled - segment.departs) > timedelta(hours=3):
                continue
            departure, arrival = _time(flight.get("estimated_out")), _time(flight.get("estimated_in"))
            if flight.get("cancelled"):
                state = FlightState.CANCELLED
            elif flight.get("diverted"):
                state = FlightState.DIVERTED
            elif flight.get("actual_in"):
                state = FlightState.LANDED
            elif (flight.get("departure_delay") or 0) > 900 or (flight.get("arrival_delay") or 0) > 900:
                state = FlightState.DELAYED
            else:
                state = FlightState.SCHEDULED
            return FlightStatus(flight_no=segment.flight_no, departs=segment.departs, state=state,
                                estimated_departure=departure, estimated_arrival=arrival, updated_at=utcnow())
        return None
