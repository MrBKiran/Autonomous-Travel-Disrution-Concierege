from datetime import timedelta

import pytest

from concierge.airports import local
from concierge.demo import SCENARIOS, scenario_status
from concierge.models import CaseStatus, FlightOption, FlightState, FlightStatus, utcnow
from concierge.monitor import poll_interval
from concierge.policy import is_feasible, policy_for


@pytest.mark.parametrize("name", [n for n in SCENARIOS if n not in ("over_limit", "no_flights")])
def test_scenarios_are_rebooked_within_policy(c, play, name):
    case = play(name)
    assert case.status == CaseStatus.RESOLVED
    trip = c.store.trip(case.trip_id)
    assert trip.segments[-1].destination == "LHR"
    assert all(s.booking_ref for s in trip.segments)
    chosen = next(e for e in case.options if e.option.id == case.chosen_option_id)
    assert chosen.compliant and case.member_cost == 0
    assert is_feasible(chosen.option, case.disruption, "LHR")
    assert {n.channel for n in c.store.notifications()} == {"app", "sms"}


def test_new_ticket_is_issued_before_old_is_cancelled(c, play):
    order = []
    book, cancel = c.world.book, c.world.cancel
    c.world.book = lambda *a: order.append("book") or book(*a)
    c.world.cancel = lambda *a: order.append("cancel") or cancel(*a)
    play("cancel_first")
    assert order == ["book", "cancel"]


def test_over_limit_waits_for_approval_then_books(c, play):
    case = play("over_limit")
    assert case.status == CaseStatus.NEEDS_APPROVAL
    assert c.world.bookings == {} and case.chosen_option_id is None
    pick = case.options[0]
    done = c.agent.choose(case.id, pick.option.id)
    assert done.status == CaseStatus.RESOLVED and done.decided_by == "member"
    assert done.member_cost == pick.option.price - policy_for("platinum").max_fare_difference
    assert "You pay" in c.store.notifications()[0].body


def test_nothing_available_escalates_and_keeps_booking(c, play):
    before = c.store.trips()[0]
    case = play("no_flights")
    assert case.status == CaseStatus.ESCALATED
    assert c.store.trips()[0].segments == before.segments


def test_sold_out_falls_back_to_next_option(c, play):
    case = play("sold_out")
    assert case.status == CaseStatus.RESOLVED
    assert any("sold out" in e.text for e in case.timeline)
    assert len(c.world.bookings) == 1


def test_duplicate_updates_rebook_once(c, play):
    play("cancel_first")
    status = next(iter(c.world.statuses.values()))
    assert c.monitor.ingest(status) == []
    assert c.monitor.tick() >= 0
    assert len(c.store.cases()) == 1 and len(c.world.bookings) == 1


def test_needs_approval_does_not_repeat_alerts(c, play):
    play("over_limit")
    status = next(iter(c.world.statuses.values()))
    assert c.monitor.ingest(status, now=utcnow() + timedelta(hours=1)) == []
    assert len(c.store.cases()) == 1


def test_booking_outage_escalates_without_losing_booking(c, play):
    c.world.failures["book"] = 99
    case = play("cancel_first")
    assert case.status == CaseStatus.ESCALATED
    assert c.store.trips()[0].segments[0].booking_ref == "ORIG01"
    assert c.world.cancelled_refs == set()


def land_the_next_day(c):
    """Move every replacement to land at noon the day after, so the stay must move whatever the time now."""
    planned = local(c.store.trips()[0].segments[-1].arrives, "LHR")
    noon = planned.replace(hour=12, minute=0) + timedelta(days=1)
    search = c.world.search

    def later(option):
        shift = noon - option.arrives
        return option.model_copy(update={"segments": [
            s.model_copy(update={"departs": s.departs + shift, "arrives": s.arrives + shift})
            for s in option.segments]})

    c.world.search = lambda *args: [later(o) for o in search(*args)]


@pytest.mark.parametrize("operation", ["cancel", "hotel"])
def test_partial_failures_keep_the_new_flight_and_flag_follow_up(c, play, operation):
    if operation == "hotel":
        land_the_next_day(c)
    c.world.failures[operation] = 1
    case = play("cancel_onward")
    assert case.status == CaseStatus.RESOLVED and case.follow_ups


def test_switching_restores_then_updates_hotel(c, play):
    case = play("over_limit")
    original = c.store.trips()[0].hotels[0]
    late = max(case.options, key=lambda e: e.option.arrives)
    early = min(case.options, key=lambda e: e.option.arrives)
    c.agent.choose(case.id, late.option.id)
    c.agent.choose(case.id, early.option.id)
    trip = c.store.trips()[0]
    stay = next(h for h in trip.hotels if h.booking_ref == original.booking_ref)
    assert stay.check_in <= early.option.arrives.astimezone().date() + timedelta(days=1)
    assert stay.check_out >= original.check_out
    assert [s.flight_no for s in trip.segments] == [s.flight_no for s in early.option.segments]


def test_choose_rejects_unknown_and_current_option(c, play):
    case = play("cancel_first")
    for option_id in ("nope", case.chosen_option_id):
        with pytest.raises(ValueError):
            c.agent.choose(case.id, option_id)


def test_poll_interval_tightens_near_departure(c):
    seg = c.store.trips()[0].segments[0]
    waits = [poll_interval(seg, seg.departs - timedelta(hours=h)) for h in (48, 12, 4, 1)]
    assert waits == sorted(waits, reverse=True) and waits[-1] <= timedelta(seconds=20)


def test_tick_detects_without_a_webhook(c):
    trip = c.store.trips()[0]
    scenario_status("cancel_first", trip, c.world)
    c.monitor.tick()
    assert c.store.cases()[0].status == CaseStatus.RESOLVED


def test_one_broken_status_check_does_not_stop_monitoring(c):
    trip = c.store.trips()[0]
    scenario_status("cancel_onward", trip, c.world)
    c.world.failures["status"] = 1
    c.monitor.tick()
    assert c.store.cases()


def test_failed_sms_never_undoes_a_booking(c, play):
    class Broken:
        name = "sms"
        address = staticmethod(lambda m: m.phone)

        def send(self, *a):
            raise RuntimeError("down")

    c.agent.notifier.channels[1] = Broken()
    assert play("cancel_first").status == CaseStatus.RESOLVED
    assert [n.delivered for n in c.store.notifications() if n.channel == "sms"] == [False]


def delay_last_leg(c, hours):
    seg = c.store.trips()[0].segments[1]
    by = timedelta(hours=hours)
    return c.monitor.ingest(FlightStatus(
        flight_no=seg.flight_no, departs=seg.departs, state=FlightState.DELAYED,
        estimated_departure=seg.departs + by, estimated_arrival=seg.arrives + by))


@pytest.mark.parametrize("problem", ["no_inventory", "over_limit"])
def test_delayed_flight_is_kept_when_nothing_better_is_available(c, problem):
    c.world.no_inventory = problem == "no_inventory"
    c.world.price_surcharge = 1500 if problem == "over_limit" else 0
    [case] = delay_last_leg(c, 4)
    assert case.status == CaseStatus.KEPT and c.world.bookings == {}
    assert "Nothing to do" in c.store.notifications()[0].body


def test_agent_never_swaps_a_delay_for_a_later_arrival(c):
    [case] = delay_last_leg(c, 4)
    eta = case.disruption.current_arrival
    assert all(e.option.arrives < eta for e in case.options)


def test_kept_delay_is_reassessed_when_it_gets_worse(c):
    c.world.no_inventory = True
    delay_last_leg(c, 4)
    assert delay_last_leg(c, 4.5) == []
    c.world.no_inventory = False
    [case] = delay_last_leg(c, 30)
    assert case.status == CaseStatus.RESOLVED


def test_switching_clears_a_late_arrival_notice(c, play):
    case = play("over_limit")
    late = max(case.options, key=lambda e: e.option.arrives)
    c.agent.choose(case.id, late.option.id)
    saved = c.store.case(case.id)
    saved.original_hotels[0].late_arrival = None
    stay = c.store.trips()[0]
    stay.hotels[0].late_arrival = late.option.arrives
    c.store.save_trip(stay)
    c.agent._undo_hotel_changes(saved, stay)
    assert stay.hotels[0].late_arrival is None


def test_stale_inventory_cannot_resell_the_cancelled_flight(c):
    """Found against Duffel's test system: the cancelled flight was still on sale and was rebooked."""
    trip = c.store.trips()[0]
    search = c.world.search

    def with_stale_offer(*args):
        stale = FlightOption(id="STALE", segments=[s.model_copy(update={"booking_ref": None})
                                                   for s in trip.segments], price=0)
        return [stale, *search(*args)]

    c.agent.flights.search = with_stale_offer
    [case] = c.monitor.ingest(scenario_status("cancel_first", trip, c.world))
    assert case.status == CaseStatus.RESOLVED and "STALE" not in [e.option.id for e in case.options]
