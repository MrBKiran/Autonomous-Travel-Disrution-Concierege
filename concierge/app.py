"""Wires suppliers, agent and monitor together from environment settings."""

import logging
import secrets
from dataclasses import dataclass, field

from .advisor import ClaudeAdvisor
from .agent import ConciergeAgent
from .auth import Accounts
from .booking import Bookings
from .config import Settings, load
from .demo import demo_member, demo_trip
from .monitor import Monitor
from .notify import Notifier
from .providers.aeroapi import AeroApiStatus
from .providers.base import Unconfigured
from .providers.duffel import DuffelFlights
from .providers.liteapi import LiteApiHotels
from .providers.messaging import InApp, SimulatedSms, SmtpEmail, TwilioSms
from .providers.simulator import SimulatedHotels, SimulatedWorld
from .models import Role
from .store import Store

log = logging.getLogger(__name__)


@dataclass
class Concierge:
    settings: Settings
    store: Store
    world: SimulatedWorld | None
    agent: ConciergeAgent
    monitor: Monitor
    bookings: Bookings
    accounts: Accounts
    modes: dict = field(default_factory=dict)

    @property
    def scenarios_allowed(self) -> bool:
        """Disruption buttons change bookings, so they exist only when nothing real is connected."""
        return self.settings.demo and all(
            self.modes[k] in ("simulator", "simulated", "off") for k in ("flights", "status", "hotels", "sms", "email"))

    def reset_demo(self, member_id: str = "cm-1", external: bool = False) -> None:
        assert self.world is not None
        for kind in ("trip", "case", "notification", "charge", "action"):
            self.store.delete(kind, owner=member_id)
        self.store.delete("status")
        self.world.__dict__.pop("book", None)
        self.world.reset()
        self.monitor.next_poll.clear()
        member = self.store.find("member", member_id, type(demo_member())) or demo_member(member_id)
        self.store.save_trip(demo_trip(member=member, external=external))


def build(env: dict | None = None, db_url: str | None = None) -> Concierge:
    settings = load(env)
    demo = settings.demo
    currency = settings.concierge_currency or "USD"
    allow_live = settings.flag("CONCIERGE_ALLOW_LIVE")
    store = Store(db_url or settings.database_url or settings.concierge_db
                  or (":memory:" if demo else "concierge.db"))
    world = SimulatedWorld() if demo else None
    modes = {}

    def missing(what):
        modes[what] = "simulator" if demo else "not connected"
        return None

    if settings.duffel_access_token:
        flights = DuffelFlights(settings.duffel_access_token, allow_live=allow_live, currency=currency)
        modes["flights"] = "duffel"
    else:
        flights = missing("flights") or world or Unconfigured("flight")
    if settings.aeroapi_key:
        status, modes["status"] = AeroApiStatus(settings.aeroapi_key), "aeroapi"
    else:
        status = missing("status") or world or Unconfigured("flight status")
    if settings.liteapi_key:
        hotels = LiteApiHotels(settings.liteapi_key, allow_live=allow_live, currency=currency,
                               nationality=settings.liteapi_guest_nationality or "US",
                               payment_method=settings.liteapi_payment_method or "ACC_CREDIT_CARD")
        modes["hotels"] = "liteapi"
    else:
        hotels = missing("hotels") or (SimulatedHotels(world) if world else Unconfigured("hotel"))

    channels = [InApp()]
    modes["sms"] = modes["email"] = "off"
    if settings.twilio_account_sid:
        channels.append(TwilioSms(settings.twilio_account_sid, settings.twilio_auth_token,
                                  settings.twilio_from_number))
        modes["sms"] = "twilio"
    elif demo:
        channels.append(SimulatedSms())
        modes["sms"] = "simulated"
    if settings.smtp_host:
        channels.append(SmtpEmail(settings.smtp_host, int(settings.smtp_port or 587), settings.smtp_user,
                                  settings.smtp_password, settings.smtp_from))
        modes["email"] = "smtp"

    advisor, modes["advisor"] = None, "rules"
    if settings.concierge_advisor == "claude":
        advisor, modes["advisor"] = ClaudeAdvisor(), "claude"

    agent = ConciergeAgent(store, flights, hotels, Notifier(store, channels), advisor, currency)
    monitor = Monitor(store, status, agent, float(settings.concierge_poll_scale or 1))
    concierge = Concierge(settings, store, world, agent, monitor, Bookings(store, agent), Accounts(store), modes)
    if demo and not store.users():
        _seed_demo(concierge)
    return concierge


def _seed_demo(c: Concierge) -> None:
    password = c.settings.concierge_demo_password or secrets.token_urlsafe(9)
    c.accounts.create("asha@example.com", password, Role.MEMBER, demo_member())
    c.accounts.create("desk@example.com", password, Role.DESK)
    c.store.save_trip(demo_trip())
    if not c.settings.concierge_demo_password:
        log.warning("demo accounts asha@example.com and desk@example.com, password: %s", password)
