"""Fictional demo data and disruption scenarios."""

from datetime import datetime, timedelta

from .models import FlightState, FlightStatus, HotelStay, Member, Segment, Trip, utcnow
from .airports import local


def demo_trip(now: datetime | None = None) -> Trip:
    now = now or utcnow()
    start = now.replace(second=0, microsecond=0) + timedelta(hours=5)
    first = Segment(flight_no="EK565", carrier="EK", origin="BLR", destination="DXB", departs=start,
                    arrives=start + timedelta(hours=4), booking_ref="ORIG01")
    onward = first.arrives + timedelta(hours=2)
    second = Segment(flight_no="EK003", carrier="EK", origin="DXB", destination="LHR", departs=onward,
                     arrives=onward + timedelta(hours=7, minutes=45), booking_ref="ORIG01")
    check_in = local(second.arrives, "LHR").date()
    return Trip(
        id="trip-1",
        member=Member(id="cm-1", name="Asha Rao", given_name="Asha", family_name="Rao", tier="platinum",
                      phone="+910000000000", email="asha.rao@example.com", home_airport="BLR",
                      born_on="1990-01-01", title="ms", gender="f"),
        segments=[first, second],
        hotels=[HotelStay(booking_ref="HTL-ORIG", name="The Kensington Court", airport="LHR",
                          check_in=check_in, check_out=check_in + timedelta(days=3), nightly_rate=280)],
    )


SCENARIOS = {
    "cancel_first": "First flight is cancelled",
    "cancel_onward": "Onward flight from the connection is cancelled",
    "missed_connection": "Inbound delay breaks the connection",
    "long_delay": "Five-hour departure delay",
    "over_limit": "Cancellation when only expensive fares are left",
    "sold_out": "Cancellation, and the best fare sells out mid-booking",
    "no_flights": "Cancellation with no seats anywhere",
}


def scenario_status(name: str, trip: Trip, world) -> FlightStatus:
    """Set up the simulated world and return the status update that starts the story."""
    first, onward = trip.segments[0], trip.segments[-1]

    def status(seg, state, delay_hours=0.0):
        delay = timedelta(hours=delay_hours)
        return FlightStatus(flight_no=seg.flight_no, departs=seg.departs, state=state,
                            estimated_departure=seg.departs + delay, estimated_arrival=seg.arrives + delay)

    if name == "cancel_onward":
        result = status(onward, FlightState.CANCELLED)
    elif name == "missed_connection":
        result = status(first, FlightState.DELAYED, 1.5)
    elif name == "long_delay":
        result = status(first, FlightState.DELAYED, 5)
    elif name in SCENARIOS:
        if name == "over_limit":
            world.price_surcharge = 1500
        if name == "no_flights":
            world.no_inventory = True
        if name == "sold_out":
            original_book = world.book

            def book_once_sold_out(option, member, key):
                world.book = original_book
                world.sold_out.add(option.id)
                return original_book(option, member, key)

            world.book = book_once_sold_out
        result = status(first, FlightState.CANCELLED)
    else:
        raise KeyError(name)
    world.set_status(result)
    return result
