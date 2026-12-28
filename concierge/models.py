from __future__ import annotations

from datetime import date, datetime, timezone
from enum import Enum
from typing import Optional

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Segment(BaseModel):
    flight_no: str
    carrier: str
    origin: str
    destination: str
    departs: datetime
    arrives: datetime
    cabin: str = "economy"
    booking_ref: Optional[str] = None


class HotelStay(BaseModel):
    booking_ref: str
    name: str
    airport: str
    check_in: date
    check_out: date
    nightly_rate: float
    late_arrival: Optional[datetime] = None


class Member(BaseModel):
    id: str
    name: str
    tier: str
    phone: str
    email: str
    home_airport: str
    # Needed by real booking APIs. The demo data is fictional.
    given_name: str = ""
    family_name: str = ""
    born_on: str = ""
    title: str = "mr"
    gender: str = "m"


class Trip(BaseModel):
    id: str
    member: Member
    segments: list[Segment]
    hotels: list[HotelStay] = Field(default_factory=list)

    @property
    def destination(self) -> str:
        return self.segments[-1].destination


class FlightState(str, Enum):
    SCHEDULED = "scheduled"
    DELAYED = "delayed"
    CANCELLED = "cancelled"
    DIVERTED = "diverted"
    LANDED = "landed"


class FlightStatus(BaseModel):
    flight_no: str
    departs: datetime  # scheduled departure, identifies the dated flight
    state: FlightState = FlightState.SCHEDULED
    estimated_departure: Optional[datetime] = None
    estimated_arrival: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=utcnow)


class DisruptionType(str, Enum):
    CANCELLATION = "cancellation"
    MISSED_CONNECTION = "missed_connection"
    LONG_DELAY = "long_delay"
    DIVERSION = "diversion"


class Disruption(BaseModel):
    trip_id: str
    type: DisruptionType
    segment_index: int  # first segment that has to be replaced
    cause_flight: str
    detail: str
    ready_at: datetime  # earliest time the member can board a replacement
    from_airport: str
    current_arrival: Optional[datetime] = None  # if the delayed booking still works
    detected_at: datetime = Field(default_factory=utcnow)

    @property
    def key(self) -> str:
        return f"{self.trip_id}:{self.cause_flight}:{self.type.value}:{self.ready_at.date()}"


class FlightOption(BaseModel):
    id: str
    segments: list[Segment]
    price: float  # fare difference charged for the replacement, in USD
    seats: int = 9
    source_ref: Optional[str] = None  # provider offer id

    @property
    def departs(self) -> datetime:
        return self.segments[0].departs

    @property
    def arrives(self) -> datetime:
        return self.segments[-1].arrives

    @property
    def stops(self) -> int:
        return len(self.segments) - 1


class HotelOffer(BaseModel):
    id: str
    name: str
    airport: str
    nightly_rate: float
    distance_km: float


class Evaluated(BaseModel):
    option: FlightOption
    violations: list[str] = Field(default_factory=list)
    approvable: bool = True
    score: float = 0.0

    @property
    def compliant(self) -> bool:
        return not self.violations


class CaseStatus(str, Enum):
    DETECTED = "detected"
    REBOOKING = "rebooking"
    RESOLVED = "resolved"
    NEEDS_APPROVAL = "needs_approval"
    ESCALATED = "escalated"
    KEPT = "kept"  # a delay where the current flight is still the best way there


class Event(BaseModel):
    at: datetime = Field(default_factory=utcnow)
    text: str


class Case(BaseModel):
    id: str
    trip_id: str
    member_id: str
    disruption: Disruption
    status: CaseStatus = CaseStatus.DETECTED
    options: list[Evaluated] = Field(default_factory=list)
    chosen_option_id: Optional[str] = None
    reason: str = ""
    decided_by: str = "rules"
    member_cost: float = 0.0
    hotel_actions: list[str] = Field(default_factory=list)
    follow_ups: list[str] = Field(default_factory=list)
    timeline: list[Event] = Field(default_factory=list)
    original_segments: list[Segment] = Field(default_factory=list)
    original_hotels: list[HotelStay] = Field(default_factory=list)
    booked_hotels: list[str] = Field(default_factory=list)  # rooms this case bought
    created_at: datetime = Field(default_factory=utcnow)
    resolved_at: Optional[datetime] = None

    def log(self, text: str) -> None:
        self.timeline.append(Event(text=text))


class Notification(BaseModel):
    case_id: str
    channel: str
    to: str
    title: str
    body: str
    delivered: bool = True
    error: str = ""
    at: datetime = Field(default_factory=utcnow)
