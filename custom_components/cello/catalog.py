"""Cello's public municipal tariffs, independent of account and parking state."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from time import monotonic
from weakref import WeakKeyDictionary

from aiohttp import ClientError, ClientSession, ClientTimeout

CATALOG_URL = "https://www.cello-app.com/prices/"
_MAX_BYTES = 8 * 1024 * 1024
_CACHE_SECONDS = 6 * 3600
_FIELDS = {"q", "name", "name-st", "time", "right-side", "left-side"}
_CLOCK = re.compile(r"(?:[01]\d|2[0-3]):[0-5]\d")
_DURATION = re.compile(r"(\d{2}:[0-5]\d) שעות")

type Catalog = dict[str, dict[str, list[dict]]]


class CatalogError(ValueError):
    """The tariff page could not be fetched or its format was not recognized."""


class _Tariffs(HTMLParser):
    """Read the city accordion, preserving separate schedules per zone."""

    def __init__(self) -> None:
        super().__init__()
        self.catalog: Catalog = {}
        self.stack: list[str] = []
        self.city = ""
        self.zone = ""
        self.schedule: dict = {}
        self.text: list[str] = []
        self.label = ""
        self.value = ""

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        attributes = dict(attrs)
        classes = (attributes.get("class") or "").split()
        role = next((c for c in classes if c in _FIELDS or c in ("zone-group", "row-this")), "")
        if "data-city" in attributes:
            self.city = (attributes["data-city"] or "").strip()
            role = "city"
        elif role == "zone-group" and self.city:
            self.zone = ""
            self.schedule = {"days": [], "rates": [], "notes": [], "max_duration": None}
        elif role == "row-this":
            self.label = self.value = ""
        elif role == "name-st":
            # Days are nested inside the zone title.
            self.zone = " ".join(self.text)
        if role in _FIELDS:
            self.text = []
        self.stack.append(role)

    def handle_data(self, data):
        if self.city and (value := " ".join(data.split())):
            self.text.append(value)

    def handle_endtag(self, tag):
        if tag != "div" or not self.stack:
            return
        role = self.stack.pop()
        if not self.city:
            return
        if role == "city":
            self.city = ""
        elif role == "q" and self.text:
            # A quote in the visible name can truncate the data-city attribute.
            self.city = " ".join(self.text)
        elif self.schedule:
            self._finish_field(role)

    def _finish_field(self, role: str) -> None:
        if role == "name-st":
            self.schedule["days"] = self.text.copy()
        elif role == "time":
            label, _, clock = " ".join(self.text).partition(":")
            key = {"שעת התחלה": "start", "שעת סיום": "end"}.get(label.strip())
            if key and _CLOCK.fullmatch(clock.strip()):
                self.schedule[key] = clock.strip()
        elif role == "right-side":
            self.label = " ".join(self.text)
        elif role == "left-side":
            self.value = " ".join(self.text)
        elif role == "row-this":
            if not self.label:
                raise CatalogError("Missing tariff description")
            if self.label == "זמן חניה מקסימלי" and (match := _DURATION.fullmatch(self.value)):
                self.schedule["max_duration"] = match[1]
            elif self.value:
                # The site can show several different prices with the same label.
                self.schedule["rates"].append({"label": self.label, "value": self.value})
            else:
                self.schedule["notes"].append(self.label)
        elif role == "zone-group":
            if not self.zone or not all(self.schedule.get(k) for k in ("days", "start", "end", "rates")):
                raise CatalogError("Incomplete tariff schedule")
            self.catalog.setdefault(self.city, {}).setdefault(self.zone, []).append(self.schedule)
            self.schedule = {}


def parse_catalog(html: str) -> Catalog:
    """Return city → zone → published schedules, without guessing eligibility or total cost."""
    parser = _Tariffs()
    parser.feed(html)
    parser.close()
    if not parser.catalog or parser.schedule or parser.city:
        raise CatalogError("Missing or truncated municipal tariffs")
    return parser.catalog


@dataclass
class _Cache:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    expires: float = 0
    data: Catalog | None = None


_caches: WeakKeyDictionary[ClientSession, _Cache] = WeakKeyDictionary()


async def fetch_catalog(session: ClientSession) -> Catalog:
    """Get shared, read-only tariff data using an unauthenticated web session."""
    cache = _caches.setdefault(session, _Cache())
    async with cache.lock:
        if cache.data is not None and monotonic() < cache.expires:
            return cache.data
        body = bytearray()
        try:
            async with session.get(
                CATALOG_URL, allow_redirects=False, timeout=ClientTimeout(total=25)
            ) as response:
                if response.status != 200:
                    raise CatalogError(f"Municipal tariffs returned HTTP {response.status}")
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(body) + len(chunk) > _MAX_BYTES:
                        raise CatalogError("Municipal tariff page too large")
                    body.extend(chunk)
            cache.data = await asyncio.to_thread(parse_catalog, body.decode("utf-8"))
        except (ClientError, TimeoutError, UnicodeError) as exc:
            raise CatalogError("Could not fetch municipal tariffs") from exc
        cache.expires = monotonic() + _CACHE_SECONDS
        return cache.data
