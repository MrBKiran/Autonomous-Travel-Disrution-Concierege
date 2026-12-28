"""HTTP API and web app for card members and the travel desk."""

import asyncio
import hmac
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from . import airports
from .app import Concierge, build
from .auth import SESSION_LIFETIME, AuthError, TooManyAttempts
from .booking import BookingError
from .demo import SCENARIOS, scenario_status
from .models import (CaseStatus, Charge, FlightState, FlightStatus, HotelStay, Member, Role, Segment, Trip,
                     TripSource, User, utcnow)
from .providers.base import ProviderError
from .providers.duffel import verify_signature
from .store import Conflict

log = logging.getLogger(__name__)
WEB = Path(__file__).parent / "web"
COOKIE = "concierge_session"
CSRF_HEADER = "concierge"
FLIGHT_NO = re.compile(r"^([A-Z]{2}|[A-Z][0-9]|[0-9][A-Z])[0-9]{1,4}$")


def _airport(code: str) -> str:
    code = code.strip().upper()
    if not airports.known(code):
        raise ValueError(f"Unknown airport code {code}")
    return code


class Login(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


class PasswordChange(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


class Profile(BaseModel):
    given_name: str = Field(min_length=1, max_length=60)
    family_name: str = Field(min_length=1, max_length=60)
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")
    home_airport: str
    born_on: str = Field(pattern=r"^(\d{4}-\d{2}-\d{2})?$")
    title: str = Field(pattern=r"^(|mr|ms|mrs|miss|dr)$")
    gender: str = Field(pattern=r"^(|m|f)$")

    _home = field_validator("home_airport")(_airport)


class NewMember(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)
    given_name: str = Field(min_length=1, max_length=60)
    family_name: str = Field(min_length=1, max_length=60)
    tier: str = Field(pattern=r"^(platinum|gold|classic)$")
    phone: str = Field(pattern=r"^\+[1-9][0-9]{7,14}$")
    home_airport: str

    _home = field_validator("home_airport")(_airport)


class FlightIn(BaseModel):
    flight_no: str
    origin: str
    destination: str
    departs: datetime  # local time at the origin
    arrives: datetime  # local time at the destination
    booking_ref: str = Field(default="", max_length=20)

    _codes = field_validator("origin", "destination")(_airport)

    @field_validator("flight_no")
    @classmethod
    def _flight(cls, value: str) -> str:
        value = value.replace(" ", "").upper()
        if not FLIGHT_NO.match(value):
            raise ValueError("Flight numbers look like EK565")
        return value


class HotelIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    airport: str
    check_in: date
    check_out: date
    booking_ref: str = Field(default="", max_length=40)

    _code = field_validator("airport")(_airport)


class NewTrip(BaseModel):
    flights: list[FlightIn] = Field(min_length=1, max_length=6)
    hotels: list[HotelIn] = Field(default_factory=list, max_length=4)


class FlightSearch(BaseModel):
    origin: str
    destination: str
    date: date

    _codes = field_validator("origin", "destination")(_airport)


class Quote(BaseModel):
    quote_id: str = Field(max_length=64)


class Nights(BaseModel):
    nights: int = Field(ge=1, le=30)


class Choice(BaseModel):
    option_id: str = Field(max_length=200)


class Note(BaseModel):
    note: str = Field(min_length=3, max_length=500)


class Seen(BaseModel):
    at: datetime = Field(default_factory=utcnow)


def external_trip(member: Member, body: NewTrip) -> Trip:
    """Turn what a member typed into a trip, checking that it holds together."""
    segments = []
    for f in body.flights:
        departs = f.departs.replace(tzinfo=None).replace(tzinfo=airports.tz(f.origin))
        arrives = f.arrives.replace(tzinfo=None).replace(tzinfo=airports.tz(f.destination))
        if not timedelta(0) < arrives - departs < timedelta(hours=24):
            raise ValueError(f"Check the times of {f.flight_no}: it should land after it leaves")
        if segments and (segments[-1].destination != f.origin or departs <= segments[-1].arrives):
            raise ValueError(f"{f.flight_no} does not connect from the flight before it")
        segments.append(Segment(flight_no=f.flight_no, carrier=f.flight_no[:2], origin=f.origin,
                                destination=f.destination, departs=departs, arrives=arrives,
                                booking_ref=f.booking_ref or None))
    if segments[0].departs <= utcnow():
        raise ValueError("The first flight has already left")
    hotels = []
    for h in body.hotels:
        if h.check_out <= h.check_in:
            raise ValueError(f"Check the dates at {h.name}")
        hotels.append(HotelStay(booking_ref=h.booking_ref or "-", name=h.name, airport=h.airport,
                                check_in=h.check_in, check_out=h.check_out))
    return Trip(id=f"trip-{uuid.uuid4().hex[:12]}", member=member, source=TripSource.EXTERNAL,
                segments=segments, hotels=hotels)


def create_app(concierge: Concierge | None = None, env: dict | None = None, poll: bool = True) -> FastAPI:
    c = concierge or build(env)
    settings = c.settings
    secure = settings.flag("CONCIERGE_SECURE_COOKIES", default=not settings.demo)
    secret = settings.concierge_webhook_secret

    async def loop():
        while True:
            try:
                await asyncio.to_thread(c.monitor.tick)
            except Exception:
                log.exception("monitor tick failed")
            await asyncio.sleep(2)

    @asynccontextmanager
    async def lifespan(_):
        if not c.store.claim_single_instance():
            raise RuntimeError("Another concierge is already running on this database")
        await asyncio.to_thread(c.agent.recover)
        task = asyncio.create_task(loop()) if poll else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Travel disruption concierge", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.middleware("http")
    async def security(request: Request, call_next):
        # Browsers cannot add this header from another site without a preflight we never grant.
        if (request.method not in ("GET", "HEAD") and not request.url.path.startswith("/api/webhooks/")
                and request.headers.get("x-requested-with") != CSRF_HEADER):
            return JSONResponse({"detail": "Missing request header"}, 403)
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        if secure:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(AuthError)
    async def auth_error(_, exc):
        return JSONResponse({"detail": str(exc)}, 429 if isinstance(exc, TooManyAttempts) else 400)

    @app.exception_handler(BookingError)
    async def booking_error(_, exc):
        return JSONResponse({"detail": str(exc)}, 409)

    # ----- who is asking -----
    def user(request: Request) -> User:
        found = c.accounts.user_for(request.cookies.get(COOKIE, ""))
        if not found:
            raise HTTPException(401, "Please sign in")
        return found

    def member(account: User = Depends(user)) -> Member:
        if account.role != Role.MEMBER:
            raise HTTPException(403, "This is for card members")
        return c.store.member(account.id)

    def desk(account: User = Depends(user)) -> User:
        if account.role != Role.DESK:
            raise HTTPException(403, "This is for the travel desk")
        return account

    def places(codes) -> dict:
        return {k: {"city": airports.city(k), "tz": airports.tz_name(k)} for k in codes}

    def own_trip(trip_id: str, who: Member) -> Trip:
        try:
            trip = c.store.trip(trip_id)
        except KeyError:
            raise HTTPException(404, "No such trip")
        if trip.member.id != who.id:
            raise HTTPException(404, "No such trip")
        return trip

    # ----- health and sign-in -----
    @app.get("/healthz")
    def health():
        c.store.ping()
        stale = poll and c.monitor.last_tick and utcnow() - c.monitor.last_tick > timedelta(minutes=5)
        return JSONResponse({"ok": not stale}, 503 if stale else 200)

    @app.post("/api/login")
    def login(body: Login, request: Request, response: Response):
        try:
            token, account = c.accounts.login(body.email, body.password,
                                              request.client.host if request.client else "")
        except TooManyAttempts:
            raise
        except AuthError as exc:
            raise HTTPException(401, str(exc))
        response.set_cookie(COOKIE, token, max_age=int(SESSION_LIFETIME.total_seconds()), httponly=True,
                            secure=secure, samesite="strict")
        return {"role": account.role}

    @app.post("/api/logout")
    def logout(request: Request, response: Response):
        c.accounts.logout(request.cookies.get(COOKIE, ""))
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.post("/api/password")
    def password(body: PasswordChange, response: Response, account: User = Depends(user)):
        c.accounts.change_password(account, body.current, body.new)
        response.delete_cookie(COOKIE)
        return {"ok": True}

    @app.get("/api/me")
    def me(account: User = Depends(user)):
        return {"email": account.email, "role": account.role}

    # ----- member -----
    @app.get("/api/state")
    def state(who: Member = Depends(member)):
        trips, cases = c.store.trips(who.id), c.store.cases(who.id)
        segments = [s for t in trips for s in t.segments]
        codes = {who.home_airport} | {x for s in segments for x in (s.origin, s.destination)}
        codes |= {x for k in cases for e in k.options for s in e.option.segments for x in (s.origin, s.destination)}
        wanted = {(s.flight_no, s.departs) for s in segments}
        return {
            "member": who, "trips": trips, "cases": cases,
            "notifications": c.store.notifications(who.id)[:30], "charges": c.store.charges(who.id),
            "statuses": [s for s in c.store.statuses().values() if (s.flight_no, s.departs) in wanted],
            "airports": places(codes),
            "modes": c.modes, "scenarios": SCENARIOS if c.scenarios_allowed else {}, "currency": c.agent.currency,
        }

    @app.put("/api/profile")
    def profile(body: Profile, who: Member = Depends(member)):
        updated = who.model_copy(update={**body.model_dump(), "name": f"{body.given_name} {body.family_name}"})
        c.store.save_member(updated)
        return updated

    @app.post("/api/trips")
    def add_trip(body: NewTrip, who: Member = Depends(member)):
        try:
            trip = external_trip(who, body)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        if len(c.store.trips(who.id)) >= 50:
            raise HTTPException(409, "Remove an old trip first")
        c.store.save_trip(trip)
        return trip

    @app.delete("/api/trips/{trip_id}")
    def remove_trip(trip_id: str, who: Member = Depends(member)):
        with c.agent.lock(trip_id):
            trip = own_trip(trip_id, who)
            ours = any(s.managed for s in trip.segments) or any(h.managed for h in trip.hotels)
            if ours and trip.segments[-1].arrives > utcnow():
                raise HTTPException(409, "This trip has bookings made here. Cancel it instead.")
            c.store.delete("trip", trip_id)
        return {"ok": True}

    @app.post("/api/trips/{trip_id}/cancel")
    def cancel_trip(trip_id: str, who: Member = Depends(member)):
        with c.agent.lock(trip_id):
            trip = own_trip(trip_id, who)
            if trip.segments[0].departs <= utcnow():
                raise HTTPException(409, "The trip has started. Contact the travel desk.")
            ours = [s for s in trip.segments if s.managed]
            try:
                refund = c.agent.journal.run("cancel_flight", f"{trip.id}:member", f"cancel trip for {who.name}",
                                             lambda: c.agent.flights.cancel(ours), member_id=who.id) if ours else None
                for stay in [h for h in trip.hotels if h.managed]:
                    c.agent.journal.run("cancel_hotel", f"{trip.id}:{stay.booking_ref}", f"cancel {stay.name}",
                                        lambda: c.agent.hotels.cancel(stay), member_id=who.id)
                    if stay.refundable:
                        _reverse_room(who, trip, stay)
                    trip.hotels.remove(stay)
                    c.store.save_trip(trip)
            except ProviderError as exc:
                raise HTTPException(409, f"Could not cancel: {exc}. The travel desk can help.")
            if refund:  # the card gets back what it covered first, the member the rest
                covered = sum(x.covered for x in c.store.charges(who.id) if x.trip_id == trip.id)
                to_card = min(refund, max(covered, 0))
                c.store.add_charge(Charge(member_id=who.id, trip_id=trip.id, description="Flight refund",
                                          amount=-(refund - to_card), covered=-to_card, currency=c.agent.currency))
            c.store.delete("trip", trip_id)
        return {"ok": True}

    def _reverse_room(who: Member, trip: Trip, stay: HotelStay) -> None:
        names = (f"Hotel {stay.name}", f"Airport room, {stay.name}")
        for x in c.store.charges(who.id):
            if x.trip_id == trip.id and x.description in names:
                c.store.add_charge(Charge(member_id=who.id, trip_id=trip.id, description=f"Refund, {stay.name}",
                                          amount=-x.amount, covered=-x.covered, currency=x.currency))
                return

    @app.post("/api/flights/search")
    def search_flights(body: FlightSearch, who: Member = Depends(member)):
        found = c.bookings.search_flights(who, body.origin, body.destination, body.date)
        for r in found:
            r["airports"] = places({x for s in r["option"].segments for x in (s.origin, s.destination)})
        return found

    @app.post("/api/flights/book")
    def book_flights(body: Quote, who: Member = Depends(member)):
        return c.bookings.book_flights(who, body.quote_id)

    @app.post("/api/trips/{trip_id}/hotels/search")
    def search_hotels(trip_id: str, body: Nights, who: Member = Depends(member)):
        return c.bookings.search_hotels(who, own_trip(trip_id, who), body.nights)

    @app.post("/api/hotels/book")
    def book_hotel(body: Quote, who: Member = Depends(member)):
        return c.bookings.book_hotel(who, body.quote_id)

    @app.post("/api/cases/{case_id}/choose")
    def choose(case_id: str, choice: Choice, who: Member = Depends(member)):
        try:
            return c.agent.choose(case_id, choice.option_id, who.id)
        except KeyError:
            raise HTTPException(404, "No such case")
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    # ----- travel desk -----
    @app.get("/api/desk")
    def queue(_: User = Depends(desk)):
        members = {t.id: t for t in c.store.all("member", Member)}
        open_cases = [k for k in c.store.cases()
                      if k.status != CaseStatus.CLOSED and (k.status == CaseStatus.ESCALATED or k.follow_ups)]
        return {
            "cases": [{"case": k, "member": members.get(k.member_id)} for k in open_cases],
            "unconfirmed": [a for a in c.agent.journal.actions() if a.state == "unknown"],
            "members": list(members.values()), "modes": c.modes,
        }

    @app.post("/api/desk/members")
    def new_member(body: NewMember, _: User = Depends(desk)):
        record = Member(id=f"cm-{uuid.uuid4().hex[:12]}", name=f"{body.given_name} {body.family_name}",
                        given_name=body.given_name, family_name=body.family_name, tier=body.tier,
                        phone=body.phone, email=body.email.strip().lower(), home_airport=body.home_airport)
        c.accounts.create(body.email, body.password, Role.MEMBER, record)
        return record

    @app.post("/api/desk/cases/{case_id}/close")
    def close_case(case_id: str, body: Note, _: User = Depends(desk)):
        try:
            return c.agent.close(case_id, body.note)
        except KeyError:
            raise HTTPException(404, "No such case")

    @app.post("/api/desk/actions/reviewed")
    def reviewed(body: Choice, _: User = Depends(desk)):
        for action in c.agent.journal.actions():
            if f"{action.kind}:{action.key}" == body.option_id and action.state == "unknown":
                action.state = "reviewed"
                c.store.put("action", body.option_id, action, action.member_id or None)
                return {"ok": True}
        raise HTTPException(404, "Nothing to review")

    # ----- supplier webhooks -----
    @app.post("/api/webhooks/flight-status")
    def flight_status(status: FlightStatus, x_webhook_secret: str = Header(default="")):
        if secret:
            if not hmac.compare_digest(x_webhook_secret.encode(), secret.encode()):
                raise HTTPException(401, "Bad webhook secret")
        elif not c.scenarios_allowed:
            raise HTTPException(503, "Set CONCIERGE_WEBHOOK_SECRET to accept webhooks")
        if status.departs.tzinfo is None:
            raise HTTPException(422, "departs must include a time zone")
        return {"cases": [case.id for case in c.monitor.ingest(status)]}

    @app.post("/api/webhooks/duffel")
    async def duffel_events(request: Request, x_duffel_signature: str = Header(default="")):
        key = settings.duffel_webhook_secret
        if not key or c.modes["flights"] != "duffel":
            raise HTTPException(503, "Duffel webhooks are not configured")
        raw = await request.body()
        if len(raw) > 1_000_000 or not verify_signature(key, x_duffel_signature, raw):
            raise HTTPException(401, "Bad signature")
        return await asyncio.to_thread(handle_duffel_event, json.loads(raw))

    def handle_duffel_event(event: dict):
        if event.get("type") != "order.airline_initiated_change_detected":
            return {"ignored": True}
        data = event.get("data", {}).get("object", {})
        order_id = data.get("order_id") or data.get("id") or ""
        event_id = str(event.get("idempotency_key") or event.get("id"))
        try:
            c.store.insert("event", event_id, Seen())  # deliveries repeat
        except Conflict:
            return {"duplicate": True}
        try:
            updates = c.agent.flights.schedule_changes(order_id)
        except ProviderError:
            c.store.delete("event", event_id)  # let Duffel deliver it again
            raise HTTPException(503, "Could not read the order")
        cases = []
        for update in updates:
            opened = c.monitor.ingest(update)
            cases += [case.id for case in opened]
            earlier = (update.state == FlightState.DELAYED and update.estimated_departure
                       and update.departs - update.estimated_departure > timedelta(minutes=15))
            if earlier and not opened:
                for trip in c.store.trips():
                    if any(s.booking_ref == order_id and s.flight_no == update.flight_no for s in trip.segments):
                        when = airports.clock(update.estimated_departure, next(
                            s.origin for s in trip.segments if s.flight_no == update.flight_no))
                        c.agent.notifier.notice(trip, "Your flight now leaves earlier",
                                                f"The airline moved {update.flight_no} to leave {when}.")
        return {"cases": cases}

    # ----- demo mode -----
    @app.post("/api/demo/reset")
    def reset(who: Member = Depends(member)):
        if not c.scenarios_allowed:
            raise HTTPException(404)
        c.reset_demo(who.id)
        return {"ok": True}

    @app.post("/api/demo/{name}")
    def run_scenario(name: str, external: bool = False, who: Member = Depends(member)):
        if not c.scenarios_allowed or name not in SCENARIOS:
            raise HTTPException(404)
        c.reset_demo(who.id, external)
        status = scenario_status(name, c.store.trips(who.id)[0], c.world)
        return {"cases": [case.id for case in c.monitor.ingest(status)]}

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    app.mount("/static", StaticFiles(directory=WEB), name="static")
    return app
