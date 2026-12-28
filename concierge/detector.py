"""Disruption detection. Pure functions over an itinerary and live statuses."""

from datetime import datetime, timedelta, timezone
from typing import Optional

from .airports import city, mct_minutes
from .models import Disruption, DisruptionType, FlightState, FlightStatus, Segment, Trip, utcnow
from .policy import policy_for

# Time a member at the airport needs before they can board a replacement.
REBOOK_LEAD = timedelta(minutes=60)
# A replacement may leave a little before the planned flight, never days before it.
MAX_EARLIER = timedelta(hours=3)


def status_key(flight_no: str, departs: datetime) -> str:
    return f"{flight_no}@{departs.astimezone(timezone.utc).date().isoformat()}"


def _find(statuses: dict[str, FlightStatus], seg: Segment) -> Optional[FlightStatus]:
    return statuses.get(status_key(seg.flight_no, seg.departs))


def _eta(seg: Segment, st: Optional[FlightStatus]) -> datetime:
    if st and st.estimated_arrival:
        return st.estimated_arrival
    if st and st.estimated_departure:
        return st.estimated_departure + (seg.arrives - seg.departs)
    return seg.arrives


def _required_connection(inbound: Segment, seg: Segment) -> timedelta:
    """Minimum connection time. A tighter connection the airline sold is still legal."""
    sold = seg.departs - inbound.arrives - timedelta(minutes=15)
    return max(min(timedelta(minutes=mct_minutes(seg.origin)), sold), timedelta(minutes=25))


def _arrival_if_kept(trip: Trip, statuses, start: int) -> Optional[datetime]:
    """Final arrival on the current booking, or None if it no longer connects."""
    previous = None
    for seg in trip.segments[start:]:
        st = _find(statuses, seg)
        if st and st.state in (FlightState.CANCELLED, FlightState.DIVERTED):
            return None
        departs = st.estimated_departure if st and st.estimated_departure else seg.departs
        if previous:
            landing = _eta(previous, _find(statuses, previous))
            moved = landing > previous.arrives or departs < seg.departs
            if moved and departs - landing < _required_connection(previous, seg):
                return None
        previous = seg
    return _eta(previous, _find(statuses, previous))


def detect(trip: Trip, statuses: dict[str, FlightStatus], now: Optional[datetime] = None) -> Optional[Disruption]:
    """Return the earliest disruption on the trip that still needs action."""
    now = now or utcnow()
    policy = policy_for(trip.member.tier)

    def make(kind, index, cause, detail, available_at, airport, current_arrival=None):
        return Disruption(
            current_arrival=current_arrival,
            trip_id=trip.id, type=kind, segment_index=index, cause_flight=cause.flight_no,
            detail=detail, from_airport=airport, detected_at=now,
            ready_at=max(available_at, now + REBOOK_LEAD),
        )

    def at_airport(i):
        """The earliest a replacement for segment i should leave."""
        planned = trip.segments[i].departs - MAX_EARLIER  # news can arrive weeks ahead
        if not i:
            return max(planned, now)
        inbound = trip.segments[i - 1]
        landed = _eta(inbound, _find(statuses, inbound))
        return max(planned, landed + timedelta(minutes=mct_minutes(trip.segments[i].origin)))

    # Cancellations and diversions first: a delay we chose to sit out must not hide them.
    for i, seg in enumerate(trip.segments):
        st = _find(statuses, seg)
        if st and st.state == FlightState.CANCELLED:
            return make(DisruptionType.CANCELLATION, i, seg,
                        f"{seg.flight_no} from {city(seg.origin)} to {city(seg.destination)} was cancelled",
                        at_airport(i), seg.origin)
        if st and st.state == FlightState.DIVERTED:
            return make(DisruptionType.DIVERSION, i, seg,
                        f"{seg.flight_no} to {city(seg.destination)} was diverted",
                        max(at_airport(i), _eta(seg, st)), seg.origin)

    for i, seg in enumerate(trip.segments):
        st = _find(statuses, seg)
        if st and st.state == FlightState.LANDED:
            continue
        departed = (st.estimated_departure if st and st.estimated_departure else seg.departs) <= now

        if i and not departed:
            inbound = trip.segments[i - 1]
            departure = st.estimated_departure if st and st.estimated_departure else seg.departs
            landing = _eta(inbound, _find(statuses, inbound))
            moved = landing > inbound.arrives or departure < seg.departs
            if moved and departure - landing < _required_connection(inbound, seg):
                gap = int((departure - landing).total_seconds() // 60)
                return make(DisruptionType.MISSED_CONNECTION, i, inbound,
                            f"Flight times changed: {inbound.flight_no} now leaves {max(gap, 0)} minutes "
                            f"to make {seg.flight_no} in {city(seg.origin)}",
                            at_airport(i), seg.origin)

        if st and (st.estimated_arrival or st.estimated_departure):
            delay = int((_eta(seg, st) - seg.arrives).total_seconds() // 60)
            # A delay only matters for rebooking while the member has not left.
            if delay >= policy.delay_threshold_minutes and not departed:
                return make(DisruptionType.LONG_DELAY, i, seg,
                            f"{seg.flight_no} is delayed by {delay // 60}h {delay % 60:02d}m",
                            at_airport(i), seg.origin, _arrival_if_kept(trip, statuses, i))
    return None
