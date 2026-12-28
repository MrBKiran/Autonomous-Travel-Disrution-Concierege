"""Wires providers, agent and monitor together from environment settings."""

import os
from dataclasses import dataclass

from .advisor import ClaudeAdvisor
from .agent import ConciergeAgent
from .demo import demo_trip
from .monitor import Monitor
from .notify import Notifier
from .providers.aeroapi import AeroApiStatus
from .providers.duffel import DuffelFlights
from .providers.messaging import InApp, SimulatedSms, SmtpEmail, TwilioSms
from .providers.simulator import SimulatedHotels, SimulatedWorld
from .store import Store


@dataclass
class Concierge:
    store: Store
    world: SimulatedWorld
    agent: ConciergeAgent
    monitor: Monitor
    modes: dict

    def reset_demo(self) -> None:
        with self.agent.lock:
            self.store.clear()
            self.world.__dict__.pop("book", None)
            self.world.reset()
            self.monitor.next_poll.clear()
            self.store.save_trip(demo_trip())


def build(env: dict | None = None, db_path: str | None = None) -> Concierge:
    env = os.environ if env is None else env
    store = Store(db_path or env.get("CONCIERGE_DB", ":memory:"))
    world = SimulatedWorld()
    modes = {"flights": "simulator", "status": "simulator", "hotels": "simulator",
             "sms": "simulated", "email": "off", "advisor": "rules"}

    flights, status = world, world
    if env.get("DUFFEL_ACCESS_TOKEN"):
        flights = DuffelFlights(env["DUFFEL_ACCESS_TOKEN"], allow_live=env.get("CONCIERGE_ALLOW_LIVE") == "1")
        modes["flights"] = "duffel"
    if env.get("AEROAPI_KEY"):
        status, modes["status"] = AeroApiStatus(env["AEROAPI_KEY"]), "aeroapi"

    channels = [InApp()]
    if env.get("TWILIO_ACCOUNT_SID"):
        channels.append(TwilioSms(env["TWILIO_ACCOUNT_SID"], env["TWILIO_AUTH_TOKEN"], env["TWILIO_FROM_NUMBER"]))
        modes["sms"] = "twilio"
    else:
        channels.append(SimulatedSms())
    if env.get("SMTP_HOST"):
        channels.append(SmtpEmail(env["SMTP_HOST"], int(env.get("SMTP_PORT", "587")), env.get("SMTP_USER", ""),
                                  env.get("SMTP_PASSWORD", ""), env["SMTP_FROM"]))
        modes["email"] = "smtp"

    advisor = None
    if env.get("CONCIERGE_ADVISOR") == "claude":
        advisor, modes["advisor"] = ClaudeAdvisor(), "claude"

    agent = ConciergeAgent(store, flights, SimulatedHotels(world), Notifier(store, channels), advisor)
    concierge = Concierge(store, world, agent, Monitor(store, status, agent), modes)
    if not store.trips():
        store.save_trip(demo_trip())
    return concierge
