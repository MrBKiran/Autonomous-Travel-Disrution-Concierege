"""Card-member messages: what happened, what we did, what you need to do."""

import logging

from .airports import city, clock
from .models import Case, CaseStatus, Notification, Trip

log = logging.getLogger(__name__)
SMS_LIMIT = 320


def _flights(segments) -> str:
    first, last = segments[0], segments[-1]
    numbers = " + ".join(s.flight_no for s in segments)
    return (f"{numbers} leaves {city(first.origin)} {clock(first.departs, first.origin)}, "
            f"lands {city(last.destination)} {clock(last.arrives, last.destination)}")


def compose(case: Case, trip: Trip, short: bool) -> tuple[str, str]:
    what = case.disruption.detail + "."
    if case.status == CaseStatus.RESOLVED:
        chosen = next(e for e in case.options if e.option.id == case.chosen_option_id)
        title = "You're rebooked"
        cost = "No cost to you." if case.member_cost == 0 else f"You pay ${case.member_cost:,.0f}."
        lines = [what, f"Rebooked: {_flights(chosen.option.segments)}.", *case.hotel_actions, cost]
        closing = "Nothing to do. Change it in the app if you like."
    elif case.status == CaseStatus.NEEDS_APPROVAL:
        title = "Your approval is needed"
        lines = [what, "The options we found are outside your card's limits, so nothing is booked yet."]
        closing = "Open the app and pick one."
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
            lines.pop(-2)
        text = " ".join([*lines, closing])
        return title, text if len(text) <= SMS_LIMIT else text[: SMS_LIMIT - len(closing) - 2] + "… " + closing
    return title, "\n".join([*lines, closing])


class Notifier:
    def __init__(self, store, channels):
        self.store, self.channels = store, channels

    def send(self, case: Case, trip: Trip) -> None:
        for channel in self.channels:
            title, body = compose(case, trip, short=channel.name == "sms")
            record = Notification(case_id=case.id, channel=channel.name,
                                  to=channel.address(trip.member), title=title, body=body)
            try:
                channel.send(trip.member, title, body)
            except Exception as exc:  # a dead channel must never undo a booking
                log.warning("%s notification failed: %s", channel.name, type(exc).__name__)
                record.delivered, record.error = False, type(exc).__name__
            self.store.add_notification(record)
