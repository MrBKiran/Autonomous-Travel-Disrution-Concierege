"""Small airport table used for local times and minimum connection times."""

from datetime import datetime
from zoneinfo import ZoneInfo

# code: (city, IANA time zone, minimum connection time in minutes)
AIRPORTS = {
    "BLR": ("Bengaluru", "Asia/Kolkata", 60),
    "BOM": ("Mumbai", "Asia/Kolkata", 75),
    "DEL": ("Delhi", "Asia/Kolkata", 75),
    "DXB": ("Dubai", "Asia/Dubai", 75),
    "DOH": ("Doha", "Asia/Qatar", 60),
    "FRA": ("Frankfurt", "Europe/Berlin", 60),
    "LHR": ("London", "Europe/London", 90),
    "JFK": ("New York", "America/New_York", 90),
    "SIN": ("Singapore", "Asia/Singapore", 60),
}
DEFAULT_MCT = 90


def city(code: str) -> str:
    return AIRPORTS.get(code, (code, "UTC", DEFAULT_MCT))[0]


def tz(code: str) -> ZoneInfo:
    return ZoneInfo(AIRPORTS.get(code, (code, "UTC", DEFAULT_MCT))[1])


def mct_minutes(code: str) -> int:
    return AIRPORTS.get(code, (code, "UTC", DEFAULT_MCT))[2]


def local(dt: datetime, code: str) -> datetime:
    return dt.astimezone(tz(code))


def clock(dt: datetime, code: str) -> str:
    """'Mon 5 Jan, 14:30' in the airport's own time zone."""
    d = local(dt, code)
    return f"{d:%a} {d.day} {d:%b}, {d:%H:%M}"
