"""Card-member messages: what happened, what we did, what you need to do."""

import logging
from datetime import timedelta

from .airports import city, clock
from .models import Case, CaseStatus, Notification, Trip, TripSource, utcnow

log = logging.getLogger(__name__)
SMS_LIMIT = 320
MAX_ATTEMPTS = 5


def _flights(segments) -> str:
    first, last = segments[0], segments[-1]
    numbers = " + ".join(s.flight_no for s in segments)
    return (f"{numbers} leaves {city(first.origin)} {clock(first.departs, first.origin)}, "
            f"lands {city(last.destination)} {clock(last.arrives, last.destination)}")


def _option(case: Case, option_id: str):
    return next(e for e in case.options if e.option.id == option_id)


def compose(case: Case, trip: Trip, short: bool) -> tuple[str, str]:
    what = case.disruption.detail + "."
    if case.status == CaseStatus.RESOLVED:
        chosen = _option(case, case.chosen_option_id)
        title = "You're rebooked"
        cost = "No cost to you." if case.member_cost == 0 else f"You pay ${case.member_cost:,.0f}."
        todo = list(case.member_actions)
        lines = [what, f"Rebooked: {_flights(chosen.option.segments)}.", *case.hotel_actions, cost, *todo]
        closing = "Details are in the app." if todo else "Nothing to do. Change it in the app if you like."
    elif case.status == CaseStatus.NEEDS_APPROVAL:
        title = "Your approval is needed"
        why = ("You booked this trip elsewhere, so nothing is bought until you approve."
               if case.trip_source == TripSource.EXTERNAL else
               "The options we found are outside your card's limits, so nothing is booked yet.")
        lines = [what, why]
        if case.recommended_option_id:
            best = _option(case, case.recommended_option_id)
            lines.insert(1, f"Best option: {_flights(best.option.segments)}.")
        closing = "Open the app to choose."
    elif case.status == CaseStatus.KEPT:
        title = "Keeping your delayed flight"
        lines = [what, "It still gets you there soonest within your card limits, so we have not changed it.",
                 *case.hotel_actions]
        closing = "Nothing to do. We're still watching it."
    else:
        title = "We're on it with our travel desk"
        lines = [what, "We could not rebook this automatically, so a travel specialist has the case."]
        closing = "Your current booking is unchanged. Expect a call."
    if short:
        # Keep the essentials within two SMS segments: drop extras before the action line.
        while len(" ".join([*lines, closing])) > SMS_LIMIT and len(lines) > 2:
            lines.pop(-2 if case.status == CaseStatus.RESOLVED else -1)
        text = " ".join([*lines, closing])
        return title, text if len(text) <= SMS_LIMIT else text[: SMS_LIMIT - len(closing) - 2] + "… " + closing
    return title, "\n".join([*lines, closing])


class Notifier:
    """Records every message first, then delivers it, retrying failures."""

    def __init__(self, store, channels):
        self.store, self.channels = store, channels

    def send(self, case: Case, trip: Trip) -> None:
        for channel in self.channels:
            title, body = compose(case, trip, short=channel.name == "sms")
            record = Notification(case_id=case.id, member_id=trip.member.id, channel=channel.name,
                                  to=channel.address(trip.member), title=title, body=body, delivered=False)
            self._deliver(channel, record, trip.member)

    def notice(self, trip: Trip, title: str, body: str) -> None:
        """News that needs no decision, such as an airline moving a flight."""
        for channel in self.channels:
            record = Notification(case_id="", member_id=trip.member.id, channel=channel.name,
                                  to=channel.address(trip.member), title=title,
                                  body=body[:SMS_LIMIT] if channel.name == "sms" else body, delivered=False)
            self._deliver(channel, record, trip.member)

    def _deliver(self, channel, record: Notification, member) -> None:
        record.attempts += 1
        try:
            channel.send(member, record.title, record.body)
            record.delivered, record.error, record.next_attempt = True, "", None
        except Exception as exc:  # a dead channel must never undo a booking
            log.warning("%s notification failed: %s", channel.name, type(exc).__name__)
            record.error = type(exc).__name__
            record.next_attempt = (utcnow() + timedelta(seconds=30 * 4 ** (record.attempts - 1))
                                   if record.attempts < MAX_ATTEMPTS else None)
        self.store.save_notification(record)

    def retry_due(self, now=None) -> int:
        now = now or utcnow()
        channels = {c.name: c for c in self.channels}
        due = [n for n in self.store.notifications()
               if not n.delivered and n.next_attempt and n.next_attempt <= now and n.channel in channels]
        for record in due:
            self._deliver(channels[record.channel], record, self.store.member(record.member_id))
        return len(due)
