"""Persistence on SQLite or PostgreSQL. Records are stored as JSON documents."""

import sqlite3
import threading
from typing import Optional, Type, TypeVar

from pydantic import BaseModel

from .detector import status_key
from .models import Case, Charge, FlightStatus, Member, Notification, Trip, User

M = TypeVar("M", bound=BaseModel)


class Conflict(Exception):
    """A record with this id already exists."""


class Store:
    """``url`` is ':memory:', a SQLite file path, or a postgresql:// connection string."""

    def __init__(self, url: str = ":memory:"):
        self._lock = threading.RLock()
        self.url = url
        self.postgres = url.startswith(("postgres://", "postgresql://"))
        self._db = self._connect()
        serial = "BIGSERIAL PRIMARY KEY" if self.postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
        self._run(f"CREATE TABLE IF NOT EXISTS docs (seq {serial}, kind TEXT NOT NULL, id TEXT NOT NULL, "
                  "owner TEXT, body TEXT NOT NULL, UNIQUE (kind, id))")
        self._run("CREATE INDEX IF NOT EXISTS docs_owner ON docs (kind, owner)")

    def _connect(self):
        if self.postgres:
            import psycopg

            return psycopg.connect(self.url, autocommit=True)
        return sqlite3.connect(self.url, check_same_thread=False, isolation_level=None)

    def _run(self, sql: str, params: tuple = (), fetch: bool = False):
        if self.postgres:
            sql = sql.replace("?", "%s")
        with self._lock:
            if self.postgres and self._db.closed:
                self._db = self._connect()
            cursor = self._db.execute(sql, params)
            return cursor.fetchall() if fetch else cursor.rowcount

    def claim_single_instance(self) -> bool:
        """Two agents on one database could buy two tickets. Only PostgreSQL can be shared."""
        if not self.postgres:
            return True
        return self._run("SELECT pg_try_advisory_lock(727274)", fetch=True)[0][0]

    def ping(self) -> None:
        self._run("SELECT 1", fetch=True)

    # ----- generic documents -----
    def put(self, kind: str, key: str, doc: BaseModel, owner: Optional[str] = None) -> None:
        self._run("INSERT INTO docs (kind, id, owner, body) VALUES (?, ?, ?, ?) "
                  "ON CONFLICT (kind, id) DO UPDATE SET body = excluded.body, owner = excluded.owner",
                  (kind, key, owner, doc.model_dump_json()))

    def insert(self, kind: str, key: str, doc: BaseModel, owner: Optional[str] = None) -> None:
        added = self._run("INSERT INTO docs (kind, id, owner, body) VALUES (?, ?, ?, ?) ON CONFLICT DO NOTHING",
                          (kind, key, owner, doc.model_dump_json()))
        if not added:
            raise Conflict(f"{kind} {key} already exists")

    def find(self, kind: str, key: str, model: Type[M]) -> Optional[M]:
        rows = self._run("SELECT body FROM docs WHERE kind = ? AND id = ?", (kind, key), fetch=True)
        return model.model_validate_json(rows[0][0]) if rows else None

    def get(self, kind: str, key: str, model: Type[M]) -> M:
        doc = self.find(kind, key, model)
        if doc is None:
            raise KeyError(key)
        return doc

    def all(self, kind: str, model: Type[M], owner: Optional[str] = None) -> list[M]:
        sql, params = "SELECT body FROM docs WHERE kind = ?", [kind]
        if owner is not None:
            sql += " AND owner = ?"
            params.append(owner)
        return [model.model_validate_json(r[0]) for r in self._run(sql + " ORDER BY seq", tuple(params), fetch=True)]

    def delete(self, kind: str, key: Optional[str] = None, owner: Optional[str] = None) -> None:
        sql, params = "DELETE FROM docs WHERE kind = ?", [kind]
        if key is not None:
            sql, params = sql + " AND id = ?", params + [key]
        if owner is not None:
            sql, params = sql + " AND owner = ?", params + [owner]
        self._run(sql, tuple(params))

    # ----- members and trips -----
    def save_member(self, member: Member) -> None:
        self.put("member", member.id, member, member.id)

    def member(self, member_id: str) -> Member:
        return self.get("member", member_id, Member)

    def save_trip(self, trip: Trip) -> None:
        self.put("trip", trip.id, trip, trip.member.id)
        if self.find("member", trip.member.id, Member) is None:
            self.save_member(trip.member)

    def _current_member(self, trip: Trip) -> Trip:
        member = self.find("member", trip.member.id, Member)  # tier or phone may have changed
        return trip.model_copy(update={"member": member}) if member else trip

    def trip(self, trip_id: str) -> Trip:
        return self._current_member(self.get("trip", trip_id, Trip))

    def trips(self, member_id: Optional[str] = None) -> list[Trip]:
        return [self._current_member(t) for t in self.all("trip", Trip, member_id)]

    # ----- cases, statuses, messages, money -----
    def save_case(self, case: Case) -> None:
        self.put("case", case.id, case, case.member_id)

    def case(self, case_id: str) -> Case:
        return self.get("case", case_id, Case)

    def cases(self, member_id: Optional[str] = None) -> list[Case]:
        return self.all("case", Case, member_id)

    def save_status(self, status: FlightStatus) -> None:
        self.put("status", status_key(status.flight_no, status.departs), status)

    def statuses(self) -> dict[str, FlightStatus]:
        return {status_key(s.flight_no, s.departs): s for s in self.all("status", FlightStatus)}

    def save_notification(self, n: Notification) -> None:
        self.put("notification", n.id, n, n.member_id)

    def notifications(self, member_id: Optional[str] = None) -> list[Notification]:
        """Newest first."""
        return self.all("notification", Notification, member_id)[::-1]

    def add_charge(self, charge: Charge) -> None:
        self.put("charge", charge.id, charge, charge.member_id)

    def charges(self, member_id: Optional[str] = None) -> list[Charge]:
        return self.all("charge", Charge, member_id)

    # ----- users -----
    def add_user(self, user: User) -> None:
        self.insert("email", user.email, user, user.id)  # the unique key on email
        self.put("user", user.id, user, user.id)

    def save_user(self, user: User) -> None:
        self.put("email", user.email, user, user.id)
        self.put("user", user.id, user, user.id)

    def user(self, user_id: str) -> Optional[User]:
        return self.find("user", user_id, User)

    def user_by_email(self, email: str) -> Optional[User]:
        return self.find("email", email, User)

    def users(self) -> list[User]:
        return self.all("user", User)
