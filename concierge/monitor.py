"""Live flight monitoring: adaptive polling plus push (webhook) ingestion."""

import logging
from datetime import datetime, timedelta
from typing import Optional

from .detector import detect, status_key
from .models import FlightStatus, Segment, utcnow

log = logging.getLogger(__name__)


def poll_interval(seg: Segment, now: datetime) -> timedelta:
    """Poll harder as departure approaches, so detection is fast where it counts."""
    until = seg.departs - now
    if until > timedelta(hours=24):
        return timedelta(minutes=30)
    if until > timedelta(hours=6):
        return timedelta(minutes=5)
    if until > timedelta(hours=2):
        return timedelta(minutes=1)
    return timedelta(seconds=20)


class Monitor:
    def __init__(self, store, status_provider, agent):
        self.store, self.provider, self.agent = store, status_provider, agent
        self.next_poll: dict[str, datetime] = {}

    def ingest(self, status: FlightStatus, now: Optional[datetime] = None) -> list:
        """Handle one status update (from a webhook or a poll)."""
        self.store.save_status(status)
        key = status_key(status.flight_no, status.departs)
        cases = []
        for trip in self.store.trips():
            if any(status_key(s.flight_no, s.departs) == key for s in trip.segments):
                case = self.check(trip.id, now)
                if case:
                    cases.append(case)
        return cases

    def check(self, trip_id: str, now: Optional[datetime] = None):
        with self.agent.lock:
            trip = self.store.trip(trip_id)
            disruption = detect(trip, self.store.statuses(), now)
            return self.agent.handle(disruption) if disruption else None

    def tick(self, now: Optional[datetime] = None) -> int:
        """Poll every flight that is due. Returns the number of flights polled."""
        now = now or utcnow()
        polled = 0
        for trip in self.store.trips():
            for seg in trip.segments:
                key = status_key(seg.flight_no, seg.departs)
                if seg.arrives + timedelta(hours=24) < now or self.next_poll.get(key, now) > now:
                    continue
                self.next_poll[key] = now + poll_interval(seg, now)
                try:
                    status = self.provider.status(seg)
                    polled += 1
                    if status:
                        self.ingest(status, now)
                except Exception:  # one bad flight must not stop monitoring
                    log.exception("status check failed for %s", key)
                    self.next_poll[key] = now + timedelta(seconds=30)
        return polled
