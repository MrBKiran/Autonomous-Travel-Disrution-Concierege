"""The concierge agent: search, decide, execute, notify.

Safety rules for execution:
1. Only feasible options are considered, and only policy-compliant ones are
   bought without the member's approval.
2. The new ticket is issued before the old one is cancelled, so a failure never
   leaves the member with no booking.
3. A booking whose outcome is unknown is never retried; a person checks it.
"""

import logging
import threading
import uuid
from datetime import datetime, time, timedelta
from typing import Optional

from . import airports
from .models import Case, CaseStatus, Disruption, Evaluated, Trip, utcnow
from .policy import Policy, evaluate, policy_for
from .providers.base import ProviderError, SoldOut, UnknownOutcome

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 4
WORTH_SWITCHING = timedelta(minutes=30)  # smaller gains are not worth a new ticket


class ConciergeAgent:
    def __init__(self, store, flights, hotels, notifier, advisor=None):
        self.store, self.flights, self.hotels = store, flights, hotels
        self.notifier, self.advisor = notifier, advisor
        self.lock = threading.RLock()  # one change to bookings at a time

    # ----- entry points -----
    def handle(self, disruption: Disruption) -> Optional[Case]:
        with self.lock:
            trip = self.store.trip(disruption.trip_id)
            previous = [c for c in self.store.cases() if c.trip_id == trip.id]
            same = [c for c in previous if c.disruption.key == disruption.key]
            if same and not self._got_worse(same[-1], disruption):
                return None  # already handled
            # An open case for the same flights waits for a person; don't pile up alerts.
            if any(c.status in (CaseStatus.NEEDS_APPROVAL, CaseStatus.ESCALATED)
                   and c.disruption.segment_index == disruption.segment_index for c in previous):
                return None

            case = Case(id=f"case-{uuid.uuid4().hex[:8]}", trip_id=trip.id, member_id=trip.member.id,
                        disruption=disruption,
                        original_segments=trip.segments[disruption.segment_index:],
                        original_hotels=list(trip.hotels))
            case.log(f"Detected: {disruption.detail}")
            self.store.save_case(case)
            try:
                self._resolve(case, trip)
            except Exception as exc:
                log.exception("rebooking failed for %s", case.id)
                self._escalate(case, f"Unexpected error: {type(exc).__name__}")
            self._finish(case)
            return case

    def choose(self, case_id: str, option_id: str) -> Case:
        """The member picks an option: approving one, or switching after auto-rebooking."""
        with self.lock:
            case = self.store.case(case_id)
            trip = self.store.trip(case.trip_id)
            latest = [c for c in self.store.cases() if c.trip_id == trip.id][-1]
            if latest.id != case.id:
                raise ValueError("A newer disruption replaced this case")
            if case.status not in (CaseStatus.NEEDS_APPROVAL, CaseStatus.RESOLVED, CaseStatus.KEPT):
                raise ValueError("This case is with the travel desk")
            if option_id == case.chosen_option_id:
                raise ValueError("That is already your booking")
            picked = next((e for e in case.options if e.option.id == option_id and e.approvable), None)
            if picked is None:
                raise ValueError("Unknown option")
            if picked.option.departs <= utcnow():
                raise ValueError("That flight has already left")

            current = trip.segments[case.disruption.segment_index:]
            try:
                self._execute(case, trip, picked, replacing=current)
            except SoldOut:
                case.log("That fare just sold out; your booking is unchanged")
                case.options.remove(picked)
                self.store.save_case(case)
                raise ValueError("That fare just sold out")
            except UnknownOutcome as exc:
                self._escalate(case, str(exc))
                self._finish(case)
                return case
            except ProviderError as exc:
                case.log(f"Change failed, booking unchanged: {exc}")
                self.store.save_case(case)
                raise ValueError("The airline system failed; your booking is unchanged")
            case.decided_by = "member"
            case.reason = "You chose this option."
            self._finish(case)
            return case

    # ----- pipeline -----
    def _resolve(self, case: Case, trip: Trip) -> None:
        d = case.disruption
        policy = policy_for(trip.member.tier)
        case.status = CaseStatus.REBOOKING
        options = self._search(case, trip)
        case.options = evaluate(options, d, case.original_segments, policy)
        if d.current_arrival:  # only offer what beats staying on the delayed flight
            case.options = [e for e in case.options if e.option.arrives <= d.current_arrival - WORTH_SWITCHING]
        compliant = [e for e in case.options if e.compliant]
        case.log(f"Compared {len(case.options)} usable options, {len(compliant)} within card policy")

        if d.current_arrival and not compliant:
            return self._keep(case, trip, policy)
        if not case.options:
            return self._escalate(case, "No usable replacement flights were found")
        if not compliant:
            case.status = CaseStatus.NEEDS_APPROVAL
            case.log("Nothing within policy, asking the member before spending more")
            return

        order = list(compliant)
        advice = self.advisor.choose(case, order[:8]) if self.advisor else None
        if advice:
            order.sort(key=lambda e: e.option.id != advice[0])

        for attempt in order[:MAX_ATTEMPTS]:
            try:
                self._execute(case, trip, attempt, replacing=case.original_segments)
            except SoldOut as exc:
                case.log(f"{exc}; trying the next best option")
                continue
            except UnknownOutcome as exc:
                return self._escalate(case, str(exc))
            except ProviderError as exc:
                case.log(f"Booking failed: {exc}; trying the next option")
                continue
            if advice and attempt.option.id == advice[0]:
                case.decided_by, case.reason = "claude", advice[1]
            else:
                case.reason = self._explain(attempt, case)
            return
        self._escalate(case, "Every attempted booking failed")

    def _search(self, case: Case, trip: Trip):
        d = case.disruption
        for attempt in (1, 2, 3):
            try:
                options = self.flights.search(d.from_airport, trip.destination, d.ready_at, trip.member)
                # Look at the next day too when today is thin.
                if len(options) < 3:
                    seen = {o.id for o in options}
                    later = self.flights.search(d.from_airport, trip.destination,
                                                d.ready_at + timedelta(hours=24), trip.member)
                    options += [o for o in later if o.id not in seen]
                return options
            except ProviderError as exc:
                case.log(f"Flight search failed (attempt {attempt}): {exc}")
        return []

    def _keep(self, case: Case, trip: Trip, policy: Policy) -> None:
        case.status = CaseStatus.KEPT
        case.reason = "Your delayed flight is still the best way to get there within your card limits."
        case.log("Kept the current booking: nothing within policy arrives meaningfully sooner")
        departs = case.original_segments[0].departs
        self._try_hotels(case, trip, departs, case.disruption.current_arrival, policy)

    def _try_hotels(self, case: Case, trip: Trip, departs: datetime, arrives: datetime, policy: Policy) -> None:
        try:
            self._arrange_hotels(case, trip, departs, arrives, policy)
        except ProviderError as exc:
            case.follow_ups.append(f"Hotel needs a person: {exc}")
            case.hotel_actions.append("Our travel desk will sort out your hotel.")
            case.log(case.follow_ups[-1])
        self.store.save_trip(trip)

    def _execute(self, case: Case, trip: Trip, choice: Evaluated, replacing) -> None:
        index = case.disruption.segment_index
        key = f"{case.id}:{choice.option.id}"
        booked = self.flights.book(choice.option, trip.member, key)
        case.log(f"Ticketed {' + '.join(s.flight_no for s in booked)} (ref {booked[0].booking_ref})")
        trip.segments = trip.segments[:index] + booked
        self.store.save_trip(trip)  # record the purchase before anything else can fail

        case.chosen_option_id = choice.option.id
        case.status = CaseStatus.RESOLVED
        case.resolved_at = utcnow()
        policy = policy_for(trip.member.tier)
        case.member_cost = max(choice.option.price - policy.max_fare_difference, 0)

        try:
            self.flights.cancel(replacing)
            case.log(f"Released the old booking ({', '.join(s.flight_no for s in replacing)})")
        except ProviderError as exc:
            case.follow_ups.append(f"Cancel and refund the old ticket by hand: {exc}")
            case.log(case.follow_ups[-1])

        self._try_hotels(case, trip, choice.option.departs, choice.option.arrives, policy)

    def _arrange_hotels(self, case: Case, trip: Trip, departs: datetime, arrives: datetime,
                        policy: Policy) -> None:
        case.hotel_actions = []
        d = case.disruption
        self._undo_hotel_changes(case, trip)

        # A long wait away from home needs a room near the airport.
        wait = (departs - d.ready_at).total_seconds() / 3600
        if wait >= policy.overnight_hotel_after_hours and d.from_airport != trip.member.home_airport:
            night = airports.local(d.ready_at, d.from_airport)
            night = (night - timedelta(days=1)).date() if night.hour < 6 else night.date()
            covered = any(h.airport == d.from_airport and h.check_in <= night < h.check_out for h in trip.hotels)
            if not covered:
                offers = [o for o in self.hotels.search(d.from_airport, night)
                          if o.nightly_rate <= policy.max_hotel_rate]
                if offers:
                    best = min(offers, key=lambda o: (o.distance_km, o.nightly_rate))
                    stay = self.hotels.book(best, night, trip.member, f"{case.id}:{d.from_airport}:{night}")
                    trip.hotels.append(stay)
                    case.booked_hotels.append(stay.booking_ref)
                    self.store.save_trip(trip)
                    case.hotel_actions.append(f"Room booked at {stay.name} while you wait.")
                    case.log(f"Booked {stay.name} for {night} (ref {stay.booking_ref})")
                else:
                    case.follow_ups.append("No hotel within policy near the airport")
                    case.log(case.follow_ups[-1])

        # Keep the destination stay in step with the new arrival.
        arrival = airports.local(arrives, trip.destination)
        planned = airports.local(case.original_segments[-1].arrives, trip.destination)
        for i, stay in enumerate(trip.hotels):
            if stay.airport != trip.destination or not (planned.date() - timedelta(days=1) <= stay.check_in
                                                        <= arrival.date()):
                continue
            late_tonight = arrival.hour < 6 and arrival.date() == stay.check_in + timedelta(days=1)
            if arrival.date() > stay.check_in and not late_tonight:
                check_in = arrival.date()
                check_out = max(stay.check_out, check_in + timedelta(days=1))
                trip.hotels[i] = self.hotels.change_dates(stay, check_in, check_out)
                case.hotel_actions.append(f"{stay.name} moved to check in {check_in:%a} {check_in.day} {check_in:%b}.")
            elif late_tonight or (arrival - planned >= timedelta(hours=2) and
                                  arrival >= datetime.combine(stay.check_in, time(20), arrival.tzinfo)):
                trip.hotels[i] = self.hotels.notify_late_arrival(stay, arrives)
                case.hotel_actions.append(f"{stay.name} knows you'll arrive late.")
            else:
                continue
            case.log(case.hotel_actions[-1])

    def _undo_hotel_changes(self, case: Case, trip: Trip) -> None:
        """Start from the pre-disruption hotel plan when the member switches flights."""
        for stay in [h for h in trip.hotels if h.booking_ref in case.booked_hotels]:
            self.hotels.cancel(stay)
            trip.hotels.remove(stay)
            case.booked_hotels.remove(stay.booking_ref)
            case.log(f"Cancelled the room at {stay.name}")
            self.store.save_trip(trip)
        originals = {h.booking_ref: h for h in case.original_hotels}
        for i, stay in enumerate(trip.hotels):
            old = originals.get(stay.booking_ref)
            if not old:
                continue
            if (old.check_in, old.check_out) != (stay.check_in, stay.check_out):
                stay = trip.hotels[i] = self.hotels.change_dates(stay, old.check_in, old.check_out)
                self.store.save_trip(trip)
            if old.late_arrival != stay.late_arrival:
                trip.hotels[i] = self.hotels.notify_late_arrival(stay, old.late_arrival)
                self.store.save_trip(trip)

    # ----- helpers -----
    @staticmethod
    def _got_worse(previous: Case, now: Disruption) -> bool:
        """A kept delay is looked at again once it slips by another hour."""
        if previous.status != CaseStatus.KEPT:
            return False
        if now.current_arrival is None:
            return True
        return now.current_arrival >= previous.disruption.current_arrival + timedelta(hours=1)
    def _explain(self, choice: Evaluated, case: Case) -> str:
        delta = choice.option.arrives - case.original_segments[-1].arrives
        minutes = int(delta.total_seconds() // 60)
        timing = ("no later than planned" if minutes <= 0
                  else f"{minutes // 60}h {minutes % 60:02d}m later than planned")
        stops = "non-stop" if choice.option.stops == 0 else f"with {choice.option.stops} stop"
        return f"Best balance of arrival time, connections and cost: {stops}, arriving {timing}."

    def _escalate(self, case: Case, why: str) -> None:
        case.status = CaseStatus.ESCALATED
        case.follow_ups.append(why)
        case.log(f"Handed to the travel desk: {why}")

    def _finish(self, case: Case) -> None:
        self.store.save_case(case)
        self.notifier.send(case, self.store.trip(case.trip_id))
