"""Card-tier rebooking policy and option ranking.

The policy is the only authority on what the agent may buy. Anything else,
including the optional language model, can only pick among options that pass.
"""

from datetime import timedelta

from pydantic import BaseModel

from .airports import mct_minutes
from .models import Disruption, DisruptionType, Evaluated, FlightOption, Segment

CABINS = ["economy", "premium_economy", "business", "first"]


class Policy(BaseModel):
    max_fare_difference: float
    max_hotel_rate: float
    max_booking_fare: float = 1500  # ordinary bookings, not rebookings
    max_stops: int = 1
    max_extra_arrival_hours: float = 36
    delay_threshold_minutes: int = 180
    overnight_hotel_after_hours: float = 8


TIERS = {
    "platinum": Policy(max_fare_difference=900, max_hotel_rate=350, max_booking_fare=6000),
    "gold": Policy(max_fare_difference=500, max_hotel_rate=220, max_booking_fare=3000),
    "classic": Policy(max_fare_difference=250, max_hotel_rate=150, max_booking_fare=1500,
                      delay_threshold_minutes=240),
}


def policy_for(tier: str) -> Policy:
    return TIERS.get(tier.lower(), TIERS["classic"])


def is_feasible(option: FlightOption, disruption: Disruption, destination: str) -> bool:
    """Physically usable by the member. Infeasible options are never offered."""
    segs = option.segments
    if not segs or option.seats < 1:
        return False
    if segs[0].origin != disruption.from_airport or segs[-1].destination != destination:
        return False
    if segs[0].departs < disruption.ready_at:
        return False
    for a, b in zip(segs, segs[1:]):
        if a.destination != b.origin or b.departs - a.arrives < timedelta(minutes=mct_minutes(b.origin)):
            return False
    return all(s.arrives > s.departs for s in segs)


def distinct(items: list, option_of=lambda item: item) -> list:
    """Suppliers sell one itinerary under several fares: keep the first of each."""
    seen, kept = set(), []
    for item in items:
        flights = tuple((s.flight_no, s.departs) for s in option_of(item).segments)
        if flights not in seen:
            seen.add(flights)
            kept.append(item)
    return kept


def evaluate(
    options: list[FlightOption],
    disruption: Disruption,
    original: list[Segment],
    policy: Policy,
) -> list[Evaluated]:
    """Filter to feasible options, mark policy violations, rank best first."""
    destination = original[-1].destination
    planned_arrival = original[-1].arrives
    cabin = max((CABINS.index(s.cabin) for s in original), default=0)
    carriers = {s.carrier for s in original}

    # Supplier inventory can lag: never "rebook" someone onto the flight that just failed them.
    failed = original[0] if disruption.type != DisruptionType.MISSED_CONNECTION else None

    results = []
    for o in options:
        if failed and any(s.flight_no == failed.flight_no and abs(s.departs - failed.departs) < timedelta(hours=12)
                          for s in o.segments):
            continue
        if not is_feasible(o, disruption, destination):
            continue
        violations = []
        if o.price > policy.max_fare_difference:
            violations.append(
                f"extra cost {o.price:,.0f} is above the {policy.max_fare_difference:,.0f} card limit"
            )
        if o.stops > policy.max_stops:
            violations.append(f"{o.stops} stops, limit is {policy.max_stops}")
        offered = [CABINS.index(s.cabin) for s in o.segments]
        if max(offered) > cabin:
            violations.append("cabin is higher than originally booked")
        extra = (o.arrives - planned_arrival).total_seconds() / 3600
        if extra > policy.max_extra_arrival_hours:
            violations.append(f"arrives {extra:.0f} hours later than planned")

        # Lower is better. Weights are in "hours of lateness" equivalents.
        score = (
            max(extra, 0)
            + 2.0 * o.stops
            + o.price / 150
            + 4.0 * sum(1 for c in offered if c < cabin)
            + (0 if carriers & {s.carrier for s in o.segments} else 1.0)
        )
        results.append(Evaluated(option=o, violations=violations, score=round(score, 2)))

    results.sort(key=lambda e: (not e.compliant, e.score, e.option.arrives, e.option.id))
    return distinct(results, lambda e: e.option)
