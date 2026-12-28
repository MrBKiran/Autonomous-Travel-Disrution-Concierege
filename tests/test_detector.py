from datetime import timedelta

from concierge.demo import demo_trip
from concierge.detector import MAX_EARLIER, detect, status_key
from concierge.models import DisruptionType, FlightState, FlightStatus, utcnow


def statuses(seg, state, delay_minutes=0):
    delay = timedelta(minutes=delay_minutes)
    st = FlightStatus(flight_no=seg.flight_no, departs=seg.departs, state=state,
                      estimated_departure=seg.departs + delay, estimated_arrival=seg.arrives + delay)
    return {status_key(seg.flight_no, seg.departs): st}


def test_no_disruption_when_on_time():
    trip = demo_trip()
    assert detect(trip, {}) is None
    assert detect(trip, statuses(trip.segments[0], FlightState.DELAYED, 20)) is None


def test_cancellation_of_onward_flight():
    trip = demo_trip()
    d = detect(trip, statuses(trip.segments[1], FlightState.CANCELLED))
    assert (d.type, d.segment_index, d.from_airport) == (DisruptionType.CANCELLATION, 1, "DXB")
    assert d.ready_at >= trip.segments[0].arrives


def test_delay_that_breaks_connection_is_a_missed_connection():
    trip = demo_trip()  # 120 minute connection, 75 needed
    assert detect(trip, statuses(trip.segments[0], FlightState.DELAYED, 45)) is None
    d = detect(trip, statuses(trip.segments[0], FlightState.DELAYED, 46))
    assert (d.type, d.segment_index, d.from_airport) == (DisruptionType.MISSED_CONNECTION, 1, "DXB")


def test_long_delay_depends_on_card_tier():
    trip = demo_trip()
    late = statuses(trip.segments[0], FlightState.DELAYED, 200)
    assert detect(trip, late).type == DisruptionType.LONG_DELAY
    trip.member.tier = "classic"  # threshold is 240 minutes, but the connection still breaks
    assert detect(trip, late).type == DisruptionType.MISSED_CONNECTION


def test_diversion():
    trip = demo_trip()
    assert detect(trip, statuses(trip.segments[0], FlightState.DIVERTED)).type == DisruptionType.DIVERSION


def test_finished_trip_is_ignored():
    trip = demo_trip()
    landed = statuses(trip.segments[0], FlightState.LANDED)
    assert detect(trip, landed, now=utcnow() + timedelta(hours=10)) is None


def test_tight_connection_sold_by_the_airline_is_not_a_missed_connection():
    trip = demo_trip()
    first, second = trip.segments
    second.departs = first.arrives + timedelta(minutes=50)  # below Dubai's 75 minute table value
    second.arrives = second.departs + timedelta(hours=8)
    assert detect(trip, {}) is None
    assert detect(trip, statuses(first, FlightState.DELAYED, 20)).type == DisruptionType.MISSED_CONNECTION


def test_long_delay_reports_whether_the_booking_still_works():
    trip = demo_trip()
    onward = detect(trip, statuses(trip.segments[1], FlightState.DELAYED, 240))
    assert onward.current_arrival == trip.segments[1].arrives + timedelta(minutes=240)
    first = detect(trip, statuses(trip.segments[0], FlightState.DELAYED, 240))
    assert first.current_arrival is None  # the connection is gone


def test_a_delay_does_not_hide_a_later_cancellation():
    trip = demo_trip()
    first, second = trip.segments
    second.departs = first.arrives + timedelta(hours=8)
    second.arrives = second.departs + timedelta(hours=8)
    both = statuses(first, FlightState.DELAYED, 200) | statuses(second, FlightState.CANCELLED)
    found = detect(trip, both)
    assert (found.type, found.segment_index) == (DisruptionType.CANCELLATION, 1)


def test_news_weeks_ahead_does_not_move_the_member_earlier():
    """Found against Duffel's test system: a cancellation a month out was rebooked to the same day."""
    trip = demo_trip(utcnow() + timedelta(days=30))
    for index, seg in enumerate(trip.segments):
        status = FlightStatus(flight_no=seg.flight_no, departs=seg.departs, state=FlightState.CANCELLED)
        disruption = detect(trip, {status_key(seg.flight_no, seg.departs): status})
        assert disruption.segment_index == index
        earliest = seg.departs - MAX_EARLIER
        if index:
            earliest = max(earliest, trip.segments[0].arrives)
        assert disruption.ready_at >= earliest > utcnow() + timedelta(days=29)
