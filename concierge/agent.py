"""The concierge agent: search, decide, execute, notify.

Safety rules for execution:
1. Only feasible options are considered, and only policy-compliant ones are
   bought without the member's approval.
2. Trips bought elsewhere are never changed without approval, because we cannot
   cancel the old ticket and the member could end up paying twice.
3. The new ticket is issued before the old one is cancelled, so a failure never
   leaves the member with no booking.
4. Every purchase is journalled first. A booking whose outcome is unknown is
   never retried; a person checks it.
"""

import logging
import threading
import uuid
from datetime import datetime, time, timedelta
from typing import Optional

from . import airports
from .journal import Journal
from .models import (Case, CaseStatus, Charge, Disruption, DisruptionType, Evaluated, Trip, TripSource,
                     utcnow)
from .policy import Policy, evaluate, policy_for
from .providers.base import NotConfigured, ProviderError, SoldOut, UnknownOutcome

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 4
WORTH_SWITCHING = timedelta(minutes=30)  # smaller gains are not worth a new ticket
CHOOSABLE = (CaseStatus.NEEDS_APPROVAL, CaseStatus.RESOLVED, CaseStatus.KEPT)
FLIGHT_GONE = (DisruptionType.CANCELLATION, DisruptionType.DIVERSION)


class ConciergeAgent:
    def __init__(self, store, flights, hotels, notifier, advisor=None, currency: str = "USD"):
        self.store, self.flights, self.hotels = store, flights, hotels
        self.notifier, self.advisor, self.currency = notifier, advisor, currency
        self.journal = Journal(store)
        self._locks: dict[str, threading.RLock] = {}
        self._guard = threading.Lock()

    def lock(self, trip_id: str) -> threading.RLock:
        """One change to a trip's bookings at a time."""
        with self._guard:
            return self._locks.setdefault(trip_id, threading.RLock())

    # ----- entry points -----
    def handle(self, disruption: Disruption) -> Optional[Case]:
        with self.lock(disruption.trip_id):
            trip = self.store.trip(disruption.trip_id)
            previous = [c for c in self.store.cases(trip.member.id) if c.trip_id == trip.id]
            same = [c for c in previous if c.disruption.key == disruption.key]
            if same and not self._got_worse(same[-1], disruption):
                return None  # already handled
            if any(self._still_waiting(c, disruption) for c in previous):
                return None  # a person already has this; don't pile up alerts

            case = Case(id=f"case-{uuid.uuid4().hex[:12]}", trip_id=trip.id, member_id=trip.member.id,
                        disruption=disruption, trip_source=trip.source,
                        original_segments=trip.segments[disruption.segment_index:],
                        original_hotels=list(trip.hotels))
            case.log(f"Detected: {disruption.detail}")
            self.store.save_case(case)
            self._run_pipeline(case, trip)
            return case

    def choose(self, case_id: str, option_id: str, member_id: Optional[str] = None) -> Case:
        """The member picks an option: approving one, or switching after auto-rebooking."""
        trip_id = self._owned(case_id, member_id).trip_id
        with self.lock(trip_id):
            case = self.store.case(case_id)
            trip = self.store.trip(case.trip_id)
            latest = [c for c in self.store.cases(case.member_id) if c.trip_id == trip.id][-1]
            if latest.id != case.id:
                raise ValueError("A newer disruption replaced this case")
            if case.status not in CHOOSABLE:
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
                case.log("That fare is no longer available; your booking is unchanged")
                self._refresh_options(case, trip)
                self.store.save_case(case)
                raise ValueError("That fare has gone. The options shown are now up to date.")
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

    def close(self, case_id: str, note: str) -> Case:
        """The travel desk has dealt with a case."""
        with self.lock(self.store.case(case_id).trip_id):
            case = self.store.case(case_id)
            case.status, case.follow_ups = CaseStatus.CLOSED, []
            case.log(f"Closed by the travel desk: {note}")
            case.reason = note
            self.store.save_case(case)
            return case

    def recover(self) -> int:
        """Run once at start-up: deal with anything interrupted by a crash or restart."""
        actions = self.journal.actions()
        for action in actions:
            if action.state == "started":
                action.state = "unknown"
                self.store.put("action", f"{action.kind}:{action.key}", action, action.member_id or None)
        recovered = 0
        for case in self.store.cases():
            mine = [a for a in actions if a.case_id == case.id]
            doubtful = [a for a in mine if a.state == "unknown"]
            interrupted = case.status in (CaseStatus.DETECTED, CaseStatus.REBOOKING)
            if not interrupted and not (doubtful and case.status in CHOOSABLE):
                continue
            recovered += 1
            with self.lock(case.trip_id):
                if interrupted and not mine:  # nothing was bought, so it is safe to start again
                    self._run_pipeline(case, self.store.trip(case.trip_id))
                else:
                    checks = "; ".join(a.description for a in (doubtful or mine))
                    self._escalate(case, f"The service stopped mid-booking. Check with the supplier: {checks}")
                    self._finish(case)
        return recovered

    # ----- pipeline -----
    def _run_pipeline(self, case: Case, trip: Trip) -> None:
        try:
            self._resolve(case, trip)
        except Exception as exc:
            log.exception("rebooking failed for %s", case.id)
            self._escalate(case, f"Unexpected error: {type(exc).__name__}")
        self._finish(case)

    def _resolve(self, case: Case, trip: Trip) -> None:
        d = case.disruption
        policy = policy_for(trip.member.tier)
        case.status = CaseStatus.REBOOKING
        self.store.save_case(case)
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

        order = list(compliant)
        advice = self.advisor.choose(case, order[:8]) if self.advisor and order else None
        if advice:
            order.sort(key=lambda e: e.option.id != advice[0])
        case.recommended_option_id = (order or case.options)[0].option.id

        if trip.source == TripSource.EXTERNAL:
            case.status = CaseStatus.NEEDS_APPROVAL
            case.reason = "You booked this trip elsewhere, so nothing is bought until you approve."
            if advice:
                case.decided_by = "claude"
                case.reason += f" {advice[1]}"
            case.log("Trip was booked elsewhere, so asking the member before buying")
            return
        if not compliant:
            case.status = CaseStatus.NEEDS_APPROVAL
            case.log("Nothing within policy, asking the member before spending more")
            return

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
                if sum(o.departs >= d.ready_at for o in options) < 3:
                    seen = {o.id for o in options}
                    later = self.flights.search(d.from_airport, trip.destination,
                                                d.ready_at + timedelta(hours=24), trip.member)
                    options += [o for o in later if o.id not in seen]
                return self._as_differences(options, d, trip)
            except NotConfigured as exc:
                case.log(str(exc))
                break
            except ProviderError as exc:
                case.log(f"Flight search failed (attempt {attempt}): {exc}")
        return []

    def _as_differences(self, options, d: Disruption, trip: Trip):
        """Suppliers that quote whole fares: take off the refund the old ticket is due.

        Only a cancellation or diversion of the entire ticket is sure to be refunded.
        Otherwise the card's limit applies to the whole new fare.
        """
        if not (getattr(self.flights, "prices_are_totals", False) and d.type in FLIGHT_GONE
                and d.segment_index == 0 and trip.source == TripSource.BOOKED):
            return options
        return [o.model_copy(update={"price": max(o.price - trip.fare_paid, 0)}) for o in options]

    def _refresh_options(self, case: Case, trip: Trip) -> None:
        fresh = evaluate(self._search(case, trip), case.disruption, case.original_segments,
                         policy_for(trip.member.tier))
        case.options = [e for e in fresh if e.option.departs > utcnow()]
        compliant = [e for e in case.options if e.compliant]
        case.recommended_option_id = (compliant or case.options)[0].option.id if case.options else None
        case.chosen_option_id = None

    def _keep(self, case: Case, trip: Trip, policy: Policy) -> None:
        case.status = CaseStatus.KEPT
        case.reason = "Your delayed flight is still the best way to get there within your card limits."
        case.log("Kept the current booking: nothing within policy arrives meaningfully sooner")
        departs = case.original_segments[0].departs
        self._try_hotels(case, trip, departs, case.disruption.current_arrival, policy)

    def _execute(self, case: Case, trip: Trip, choice: Evaluated, replacing) -> None:
        index = case.disruption.segment_index
        option = choice.option
        flights = " + ".join(s.flight_no for s in option.segments)
        booked = self.journal.run(
            "book_flight", f"{case.id}:{option.id}", f"buy {flights} for {trip.member.name}",
            lambda: self.flights.book(option, trip.member, f"{case.id}:{option.id}"),
            case.id, trip.member.id, reference=lambda segs: segs[0].booking_ref or "")
        case.log(f"Ticketed {flights} (ref {booked[0].booking_ref})")
        previous_choice = next((e.option for e in case.options if e.option.id == case.chosen_option_id), None)
        old_fare = previous_choice.fare if previous_choice else trip.fare_paid
        trip.segments = trip.segments[:index] + booked
        trip.fare_paid = (option.fare or option.price) + (trip.fare_paid if index and not previous_choice else 0)
        self.store.save_trip(trip)  # record the purchase before anything else can fail

        policy = policy_for(trip.member.tier)
        previous = (case.member_cost, case.covered_cost)
        case.chosen_option_id = option.id
        case.status = CaseStatus.RESOLVED
        case.resolved_at = utcnow()
        case.member_cost = max(option.price - policy.max_fare_difference, 0)
        case.covered_cost = min(option.price, policy.max_fare_difference)
        self.store.save_case(case)
        self._charge(trip, f"Replacement flights {flights}", case.member_cost, case.covered_cost)

        ours = [s for s in replacing if s.managed]
        theirs = [s for s in replacing if not s.managed]
        if ours:
            old = ", ".join(s.flight_no for s in ours)
            try:
                refund = self.journal.run(
                    "cancel_flight", f"{case.id}:{ours[0].booking_ref}:{old}", f"cancel {old}",
                    lambda: self.flights.cancel(ours), case.id, trip.member.id)
                case.log(f"Released the old booking ({old})")
                self._settle(case, trip, old, option, old_fare, refund, previous)
            except ProviderError as exc:
                case.follow_ups.append(f"Cancel and refund {old} by hand: {exc}")
                case.log(case.follow_ups[-1])
        if theirs:
            old = ", ".join(s.flight_no for s in theirs)
            refs = ", ".join(sorted({s.booking_ref for s in theirs if s.booking_ref}))
            case.member_actions.append(
                f"Cancel {old} with your airline and ask for a refund" + (f" (ref {refs})." if refs else "."))
            case.log(case.member_actions[-1])

        self._try_hotels(case, trip, option.departs, option.arrives, policy)

    # ----- hotels -----
    def _try_hotels(self, case: Case, trip: Trip, departs: datetime, arrives: datetime, policy: Policy) -> None:
        try:
            self._arrange_hotels(case, trip, departs, arrives, policy)
        except ProviderError as exc:
            case.follow_ups.append(f"Hotel needs a person: {exc}")
            case.hotel_actions.append("Our travel desk will sort out your hotel.")
            case.log(case.follow_ups[-1])
        self.store.save_trip(trip)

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
                self._book_airport_room(case, trip, night, policy)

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
                day = f"{check_in:%a} {check_in.day} {check_in:%b}"
                if stay.managed and stay.refundable:
                    check_out = max(stay.check_out, check_in + timedelta(days=1))
                    trip.hotels[i] = self.journal.run(
                        "change_hotel", f"{case.id}:{stay.booking_ref}:{check_in}", f"move {stay.name} to {day}",
                        lambda: self.hotels.change_dates(stay, check_in, check_out, trip.member),
                        case.id, trip.member.id, reference=lambda s: s.booking_ref)
                    case.hotel_actions.append(f"{stay.name} moved to check in {day}.")
                    if trip.hotels[i].cancel_by_hand:
                        case.follow_ups.append(f"Cancel the old {stay.name} booking {trip.hotels[i].cancel_by_hand}")
                elif stay.managed:
                    case.hotel_actions.append(f"Your {stay.name} room is non-refundable, so we kept it. "
                                              "Tell them you'll arrive late.")
                else:
                    case.hotel_actions.append(f"Ask {stay.name} to move your check-in to {day}.")
            elif late_tonight or (arrival - planned >= timedelta(hours=2) and
                                  arrival >= datetime.combine(stay.check_in, time(20), arrival.tzinfo)):
                if stay.managed and self.hotels.can_notify_hotel:
                    trip.hotels[i] = self.hotels.notify_late_arrival(stay, arrives)
                    case.hotel_actions.append(f"{stay.name} knows you'll arrive late.")
                else:
                    case.hotel_actions.append(f"Tell {stay.name} you'll arrive late.")
            else:
                continue
            case.log(case.hotel_actions[-1])

    def _book_airport_room(self, case: Case, trip: Trip, night, policy: Policy) -> None:
        airport = case.disruption.from_airport
        offers = [o for o in self.hotels.search(airport, night, near_airport=True)
                  if o.nightly_rate <= policy.max_hotel_rate]
        if not offers:
            case.follow_ups.append("No hotel within policy near the airport")
            case.log(case.follow_ups[-1])
            return
        ranked = sorted(offers, key=lambda o: (not o.refundable, o.distance_km, o.nightly_rate))
        for attempt, best in enumerate(ranked[:3]):
            key = f"{case.id}:{airport}:{night}:{attempt}"
            try:
                stay = self.journal.run(
                    "book_hotel", key, f"book {best.name} for {night}",
                    lambda: self.hotels.book(best, night, trip.member, key),
                    case.id, trip.member.id, reference=lambda s: s.booking_ref)
                break
            except SoldOut as exc:
                case.log(f"{best.name}: {exc}; trying another hotel")
        else:
            raise ProviderError("no room near the airport could be confirmed")
        trip.hotels.append(stay)
        case.booked_hotels.append(stay.booking_ref)
        self.store.save_trip(trip)
        self._charge(trip, f"Airport room, {stay.name}", 0, stay.nightly_rate)
        case.hotel_actions.append(f"Room booked at {stay.name} while you wait.")
        case.log(f"Booked {stay.name} for {night} (ref {stay.booking_ref})")

    def _undo_hotel_changes(self, case: Case, trip: Trip) -> None:
        """Start from the pre-disruption hotel plan when the member switches flights."""
        for stay in [h for h in trip.hotels if h.booking_ref in case.booked_hotels]:
            self.journal.run("cancel_hotel", f"{case.id}:{stay.booking_ref}", f"cancel {stay.name}",
                             lambda: self.hotels.cancel(stay), case.id, trip.member.id)
            trip.hotels.remove(stay)
            case.booked_hotels.remove(stay.booking_ref)
            case.log(f"Cancelled the room at {stay.name}")
            self.store.save_trip(trip)
            self._charge(trip, f"Cancelled airport room, {stay.name}", 0, -stay.nightly_rate)
        originals = {h.airport: h for h in case.original_hotels if h.managed}
        for i, stay in enumerate(trip.hotels):
            old = originals.get(stay.airport)
            if not (old and stay.managed):
                continue
            if (old.check_in, old.check_out) != (stay.check_in, stay.check_out):
                stay = trip.hotels[i] = self.journal.run(
                    "change_hotel", f"{case.id}:{stay.booking_ref}:{old.check_in}", f"restore {stay.name}",
                    lambda: self.hotels.change_dates(stay, old.check_in, old.check_out, trip.member),
                    case.id, trip.member.id, reference=lambda s: s.booking_ref)
                self.store.save_trip(trip)
            if old.late_arrival != stay.late_arrival and self.hotels.can_notify_hotel:
                trip.hotels[i] = self.hotels.notify_late_arrival(stay, old.late_arrival)
                self.store.save_trip(trip)

    # ----- helpers -----
    def _owned(self, case_id: str, member_id: Optional[str]) -> Case:
        case = self.store.case(case_id)
        if member_id is not None and case.member_id != member_id:
            raise KeyError(case_id)  # never reveal another member's case
        return case

    def _settle(self, case: Case, trip: Trip, old: str, option, old_fare, refund, previous) -> None:
        """Record what releasing the old ticket means for the member and the card."""
        if any(previous):
            self._charge(trip, f"Reversed charge for {old}", -previous[0], -previous[1])
        if option.fare is None:  # the supplier quotes differences, so there is nothing more to net off
            if refund and not any(previous):
                self._charge(trip, f"Airline refund for {old}", 0, -refund)
            return
        counted_on = old_fare if any(previous) else option.fare - option.price
        if not counted_on:  # nothing was netted off: a refund first repays the card
            if refund:
                to_card = min(refund, case.covered_cost)
                self._charge(trip, f"Airline refund for {old}", -(refund - to_card), -to_card)
            return
        if refund is None:
            case.follow_ups.append(f"Confirm the airline refunded {old} ({self.currency} {counted_on:,.2f})")
        elif refund < counted_on - 0.01:
            self._charge(trip, f"Not refunded by the airline for {old}", 0, counted_on - refund)
            case.follow_ups.append(f"Claim {self.currency} {counted_on - refund:,.2f} for {old} from the airline")
        elif refund > counted_on + 0.01:
            self._charge(trip, f"Refund beyond the new fare for {old}", -(refund - counted_on), 0)

    def _charge(self, trip: Trip, description: str, amount: float, covered: float) -> None:
        if amount or covered:
            self.store.add_charge(Charge(member_id=trip.member.id, trip_id=trip.id, description=description,
                                         amount=amount, covered=covered, currency=self.currency))

    @staticmethod
    def _still_waiting(previous: Case, now: Disruption) -> bool:
        if previous.disruption.segment_index != now.segment_index:
            return False
        if previous.disruption.cause_flight != now.cause_flight:
            return False
        if previous.status == CaseStatus.ESCALATED:
            return True
        # A cancellation replaces an approval request that was only about a delay.
        worse = now.type in FLIGHT_GONE and previous.disruption.type not in FLIGHT_GONE
        return previous.status == CaseStatus.NEEDS_APPROVAL and not worse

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
