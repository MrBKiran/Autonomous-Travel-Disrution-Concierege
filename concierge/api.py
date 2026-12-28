"""HTTP API and card-member web app."""

import asyncio
import hmac
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import airports
from .app import Concierge, build
from .demo import SCENARIOS, scenario_status
from .models import FlightStatus

log = logging.getLogger(__name__)
WEB = Path(__file__).parent / "web"


class Choice(BaseModel):
    option_id: str


def create_app(concierge: Concierge | None = None, env: dict | None = None, poll: bool = True) -> FastAPI:
    env = os.environ if env is None else env
    c = concierge or build(env)
    secret = env.get("CONCIERGE_WEBHOOK_SECRET", "")
    # Demo controls change bookings, so they exist only when nothing real is connected.
    demo = c.modes["flights"] == "simulator" and c.modes["status"] == "simulator"

    async def loop():
        while True:
            try:
                await asyncio.to_thread(c.monitor.tick)
            except Exception:
                log.exception("monitor tick failed")
            await asyncio.sleep(2)

    @asynccontextmanager
    async def lifespan(_):
        task = asyncio.create_task(loop()) if poll else None
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Travel disruption concierge", lifespan=lifespan)

    def airport_codes():
        codes = set(airports.AIRPORTS)
        return {k: {"city": airports.city(k), "tz": airports.AIRPORTS[k][1]} for k in codes}

    @app.get("/api/state")
    def state():
        return {
            "trips": c.store.trips(), "cases": c.store.cases(), "notifications": c.store.notifications(),
            "statuses": c.store.statuses(), "modes": c.modes, "airports": airport_codes(),
            "scenarios": SCENARIOS if demo else {},
        }

    @app.post("/api/cases/{case_id}/choose")
    def choose(case_id: str, choice: Choice):
        try:
            return c.agent.choose(case_id, choice.option_id)
        except KeyError:
            raise HTTPException(404, "No such case")
        except ValueError as exc:
            raise HTTPException(409, str(exc))

    @app.post("/api/webhooks/flight-status")
    def webhook(status: FlightStatus, x_webhook_secret: str = Header(default="")):
        if secret:
            if not hmac.compare_digest(x_webhook_secret.encode(), secret.encode()):
                raise HTTPException(401, "Bad webhook secret")
        elif not demo:
            raise HTTPException(503, "Set CONCIERGE_WEBHOOK_SECRET to accept webhooks")
        if status.departs.tzinfo is None:
            raise HTTPException(422, "departs must include a time zone")
        return {"cases": [case.id for case in c.monitor.ingest(status)]}

    @app.post("/api/demo/reset")
    def reset():
        if not demo:
            raise HTTPException(404)
        c.reset_demo()
        return {"ok": True}

    @app.post("/api/demo/{name}")
    def run_scenario(name: str):
        if not demo or name not in SCENARIOS:
            raise HTTPException(404)
        with c.agent.lock:
            c.reset_demo()
            status = scenario_status(name, c.store.trips()[0], c.world)
            cases = c.monitor.ingest(status)
        return {"cases": [case.id for case in cases]}

    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    app.mount("/static", StaticFiles(directory=WEB), name="static")
    return app
