"""SQLite persistence. Records are stored as JSON documents."""

import sqlite3
import threading
from typing import Optional

from .detector import status_key
from .models import Case, FlightStatus, Notification, Trip

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (kind TEXT, id TEXT, body TEXT, PRIMARY KEY (kind, id));
CREATE TABLE IF NOT EXISTS notifications (seq INTEGER PRIMARY KEY AUTOINCREMENT, case_id TEXT, body TEXT);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.RLock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def _put(self, kind: str, key: str, body: str) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT OR REPLACE INTO docs VALUES (?, ?, ?)", (kind, key, body))

    def _get(self, kind: str, key: str) -> Optional[str]:
        with self._lock:
            row = self._db.execute("SELECT body FROM docs WHERE kind=? AND id=?", (kind, key)).fetchone()
        return row[0] if row else None

    def _all(self, kind: str) -> list[str]:
        with self._lock:
            rows = self._db.execute("SELECT body FROM docs WHERE kind=? ORDER BY rowid", (kind,)).fetchall()
        return [r[0] for r in rows]

    def save_trip(self, trip: Trip) -> None:
        self._put("trip", trip.id, trip.model_dump_json())

    def trip(self, trip_id: str) -> Trip:
        body = self._get("trip", trip_id)
        if body is None:
            raise KeyError(trip_id)
        return Trip.model_validate_json(body)

    def trips(self) -> list[Trip]:
        return [Trip.model_validate_json(b) for b in self._all("trip")]

    def save_case(self, case: Case) -> None:
        self._put("case", case.id, case.model_dump_json())

    def case(self, case_id: str) -> Case:
        body = self._get("case", case_id)
        if body is None:
            raise KeyError(case_id)
        return Case.model_validate_json(body)

    def cases(self) -> list[Case]:
        return [Case.model_validate_json(b) for b in self._all("case")]

    def save_status(self, status: FlightStatus) -> None:
        self._put("status", status_key(status.flight_no, status.departs), status.model_dump_json())

    def statuses(self) -> dict[str, FlightStatus]:
        found = [FlightStatus.model_validate_json(b) for b in self._all("status")]
        return {status_key(s.flight_no, s.departs): s for s in found}

    def add_notification(self, n: Notification) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO notifications (case_id, body) VALUES (?, ?)",
                             (n.case_id, n.model_dump_json()))

    def notifications(self) -> list[Notification]:
        with self._lock:
            rows = self._db.execute("SELECT body FROM notifications ORDER BY seq DESC").fetchall()
        return [Notification.model_validate_json(r[0]) for r in rows]

    def clear(self) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM docs")
            self._db.execute("DELETE FROM notifications")
