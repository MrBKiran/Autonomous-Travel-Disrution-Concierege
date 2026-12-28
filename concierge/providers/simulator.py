"""An in-memory airline and hotel world, so the whole product runs with no accounts.

Schedules are generated deterministically around the requested time, and
failures (sold-out fares, provider outages) can be injected for testing.
"""

import random
import threading
from datetime import date, datetime, timedelta
from typing import Optional

from ..models import FlightOption, FlightStatus, HotelOffer, HotelStay, Member, Segment
from .base import ProviderError, SoldOut

# origin, destination: block time in hours
ROUTES = {
    ("BLR", "DXB"): 4.0, ("BLR", "DOH"): 4.5, ("BLR", "LHR"): 10.5, ("BLR", "BOM"): 1.75,
    ("BLR", "FRA"): 9.75, ("BOM", "DXB"): 3.25, ("BOM", "LHR"): 9.75, ("DXB", "LHR"): 7.75,
    ("DXB", "FRA"): 7.0, ("DOH", "LHR"): 7.5, ("FRA", "LHR"): 1.75, ("DXB", "JFK"): 14.0,
    ("LHR", "JFK"): 8.0,
}
CARRIERS = {"EK": "Emirates", "QR": "Qatar Airways", "BA": "British Airways", "LH": "Lufthansa", "AI": "Air India"}


class SimulatedWorld:
    """Implements StatusProvider, FlightProvider and HotelProvider."""

    def __init__(self, seed: int = 7):
        self.seed = seed
        self.reset()

    def reset(self) -> None:
        self.lock = threading.RLock()
        self.statuses: dict[str, FlightStatus] = {}
        self.sold_out: set[str] = set()
        self.bookings: dict[str, list[Segment]] = {}
        self.cancelled_refs: set[str] = set()
        self.hotel_bookings: dict[str, HotelStay] = {}
        self.failures: dict[str, int] = {}  # operation -> remaining forced failures
        self.price_surcharge = 0
        self.no_inventory = False
        self._n = 0

    def _ref(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n:05d}"

    def _maybe_fail(self, op: str) -> None:
        if self.failures.get(op, 0) > 0:
            self.failures[op] -= 1
            raise ProviderError(f"simulated {op} outage")

    # ----- flight status -----
    def set_status(self, status: FlightStatus) -> None:
        self.statuses[f"{status.flight_no}|{status.departs.isoformat()}"] = status

    def status(self, segment: Segment) -> Optional[FlightStatus]:
        self._maybe_fail("status")
        return self.statuses.get(f"{segment.flight_no}|{segment.departs.isoformat()}")

    # ----- flights -----
    def _fly(self, origin: str, destination: str, departs: datetime, carrier: str, rng) -> Segment:
        hours = ROUTES[(origin, destination)]
        return Segment(flight_no=f"{carrier}{rng.randint(100, 989)}", carrier=carrier, origin=origin,
                       destination=destination, departs=departs, arrives=departs + timedelta(hours=hours))

    def search(self, origin: str, destination: str, after: datetime, member: Member) -> list[FlightOption]:
        self._maybe_fail("search")
        if self.no_inventory:
            return []
        rng = random.Random(f"{self.seed}:{origin}:{destination}:{after.date()}:{after.hour}")
        base = after.replace(second=0, microsecond=0) + timedelta(minutes=60 - after.minute % 15)
        hubs = [h for (o, h) in ROUTES if o == origin and (h, destination) in ROUTES]
        paths = ([[origin, destination]] if (origin, destination) in ROUTES else []) + \
                [[origin, h, destination] for h in hubs]
        options = []
        for wave, offset in enumerate((1.5, 5, 11, 22)):
            for path in paths:
                if rng.random() < 0.3:
                    continue
                carrier = rng.choice(list(CARRIERS))
                departs = base + timedelta(hours=offset, minutes=15 * rng.randint(0, 6))
                segments = [self._fly(path[0], path[1], departs, carrier, rng)]
                if len(path) == 3:
                    onward = segments[0].arrives + timedelta(minutes=105 + 15 * rng.randint(0, 8))
                    segments.append(self._fly(path[1], path[2], onward, carrier, rng))
                price = rng.randint(0, 420) + 90 * wave * rng.random() + self.price_surcharge
                option = FlightOption(id=f"OPT-{wave}-{'-'.join(path)}-{segments[0].flight_no}",
                                      segments=segments, price=round(price), seats=rng.randint(1, 9))
                options.append(option)
        return options

    def book(self, option: FlightOption, member: Member, idempotency_key: str) -> list[Segment]:
        with self.lock:
            if idempotency_key in self.bookings:
                return self.bookings[idempotency_key]
            self._maybe_fail("book")
            if option.id in self.sold_out:
                raise SoldOut(f"{option.segments[0].flight_no} just sold out")
            ref = self._ref("PNR")
            booked = [s.model_copy(update={"booking_ref": ref, "managed": True}) for s in option.segments]
            self.bookings[idempotency_key] = booked
            return booked

    def cancel(self, segments: list[Segment]) -> None:
        self._maybe_fail("cancel")
        self.cancelled_refs.update(f"{s.booking_ref}:{s.flight_no}" for s in segments)

    # ----- hotels -----
    def change_dates(self, stay: HotelStay, check_in: date, check_out: date, member: Member = None) -> HotelStay:
        self._maybe_fail("hotel")
        return stay.model_copy(update={"check_in": check_in, "check_out": check_out})

    def cancel_hotel(self, stay: HotelStay) -> None:
        self._maybe_fail("hotel")
        self.cancelled_refs.add(stay.booking_ref)

    def notify_late_arrival(self, stay: HotelStay, eta: Optional[datetime]) -> HotelStay:
        self._maybe_fail("hotel")
        return stay.model_copy(update={"late_arrival": eta})

    def search_hotels(self, airport: str, night: date, nights: int = 1,
                      near_airport: bool = False) -> list[HotelOffer]:
        self._maybe_fail("hotel")
        return [
            HotelOffer(id=f"{airport}-T", name=f"{airport} Terminal Hotel", airport=airport,
                       nightly_rate=145, distance_km=0.3),
            HotelOffer(id=f"{airport}-G", name=f"{airport} Gateway Suites", airport=airport,
                       nightly_rate=210, distance_km=2.1),
            HotelOffer(id=f"{airport}-P", name=f"{airport} Palace", airport=airport,
                       nightly_rate=420, distance_km=6.0),
        ]

    def book_hotel(self, offer: HotelOffer, night: date, member: Member, idempotency_key: str,
                   nights: int = 1) -> HotelStay:
        with self.lock:
            if idempotency_key in self.hotel_bookings:
                return self.hotel_bookings[idempotency_key]
            self._maybe_fail("hotel")
            stay = HotelStay(booking_ref=self._ref("HTL"), name=offer.name, airport=offer.airport,
                             check_in=night, check_out=night + timedelta(days=nights),
                             nightly_rate=offer.nightly_rate, managed=True)
            self.hotel_bookings[idempotency_key] = stay
            return stay


class SimulatedHotels:
    """HotelProvider view over the simulated world."""

    can_notify_hotel = True

    def __init__(self, world: SimulatedWorld):
        self.world = world
        self.change_dates = world.change_dates
        self.notify_late_arrival = world.notify_late_arrival
        self.search = world.search_hotels
        self.book = world.book_hotel
        self.cancel = world.cancel_hotel
