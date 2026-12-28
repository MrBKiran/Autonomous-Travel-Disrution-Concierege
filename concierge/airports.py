"""Airport data: local times and minimum connection times."""

import math
from datetime import datetime
from functools import lru_cache
from zoneinfo import ZoneInfo

import airportsdata

# Minimum connection times in minutes where we know better than the default.
MCT = {"BLR": 60, "BOM": 75, "DEL": 75, "DXB": 75, "DOH": 60, "FRA": 60, "LHR": 90, "JFK": 90, "SIN": 60}
DEFAULT_MCT = 75


@lru_cache(maxsize=1)
def _table() -> dict:
    return airportsdata.load("IATA")


def known(code: str) -> bool:
    return code in _table()


def city(code: str) -> str:
    row = _table().get(code)
    return (row["city"] or row["name"]) if row else code


def coords(code: str) -> tuple[float, float]:
    row = _table()[code]
    return row["lat"], row["lon"]


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    (la1, lo1), (la2, lo2) = ((math.radians(x), math.radians(y)) for x, y in (a, b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 12742 * math.asin(math.sqrt(h))


def tz_name(code: str) -> str:
    row = _table().get(code)
    return row["tz"] if row and row["tz"] else "UTC"


def tz(code: str) -> ZoneInfo:
    return ZoneInfo(tz_name(code))


def mct_minutes(code: str) -> int:
    return MCT.get(code, DEFAULT_MCT)


def local(dt: datetime, code: str) -> datetime:
    return dt.astimezone(tz(code))


def clock(dt: datetime, code: str) -> str:
    """'Mon 5 Jan, 14:30' in the airport's own time zone."""
    d = local(dt, code)
    return f"{d:%a} {d.day} {d:%b}, {d:%H:%M}"
