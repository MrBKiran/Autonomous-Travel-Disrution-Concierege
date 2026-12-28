"""Live flight monitoring: adaptive polling plus push (webhook) ingestion."""

import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Optional

from .detector import detect, status_key
from .models import FlightStatus, Segment, utcnow

log = logging.getLogger(__name__)
WORKERS = 8


def poll_interval(seg: Segment, now: datetime) -> timedelta:
    """Poll harder as departure approaches, so detection is fast where it counts."""
    until = seg.departs - now
    if until > timedelta(hours=48):
        return timedelta(hours=6)
    if until > timedelta(hours=24):
        return timedelta(minutes=30)
    if until > timedelta(hours=6):
        return timedelta(minutes=5)
    if until > timedelta(hours=2):
        return timedelta(minutes=1)
    return timedelta(seconds=20)


class Monitor:
    def __init__(self, store, status_provider, agent, scale: float = 1.0):
        self.store, self.provider, self.agent = store, status_provider, agent
        self.scale = scale  # raise above 1 to spend less on a metered status feed
        self.next_poll: dict[str, datetime] = {}
        self.last_tick: Optional[datetime] = None

    def ingest(self, status: FlightStatus, now: Optional[datetime] = None) -> list:
        """Handle one status update (from a webhook or a poll)."""
        self.store.save_status(status)
        key = status_key(status.flight_no, status.departs)
        affected = [t.id for t in self.store.trips()
                    if any(status_key(s.flight_no, s.departs) == key for s in t.segments)]
        # One member's slow airline system must not hold up everyone else on the flight.
        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            cases = list(pool.map(lambda trip_id: self.check(trip_id, now), affected))
        return [c for c in cases if c]

    def check(self, trip_id: str, now: Optional[datetime] = None):
        try:
            with self.agent.lock(trip_id):
                trip = self.store.trip(trip_id)
                disruption = detect(trip, self.store.statuses(), now)
                return self.agent.handle(disruption) if disruption else None
        except Exception:
            log.exception("disruption check failed for trip %s", trip_id)
            return None

    def tick(self, now: Optional[datetime] = None) -> int:
        """Poll every flight that is due. Returns the number of flights polled."""
        now = now or utcnow()
        due: dict[str, Segment] = {}
        for trip in self.store.trips():
            for seg in trip.segments:
                key = status_key(seg.flight_no, seg.departs)
                if seg.arrives + timedelta(hours=24) >= now and self.next_poll.get(key, now) <= now:
                    due[key] = seg  # members on the same flight share one status call
        for key, seg in due.items():
            self.next_poll[key] = now + poll_interval(seg, now) * self.scale
            try:
                status = self.provider.status(seg)
                if status:
                    self.ingest(status, now)
            except Exception:  # one bad flight must not stop monitoring
                log.exception("status check failed for %s", key)
                self.next_poll[key] = now + timedelta(seconds=30)
        self.agent.notifier.retry_due(now)
        self.last_tick = utcnow()
        return len(due)
