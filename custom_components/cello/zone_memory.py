"""Local, advisory zone preferences for the current detection profile."""

from __future__ import annotations

import math
from dataclasses import dataclass
from hashlib import sha256
from uuid import uuid4

# Small cells in the area served by Cello in Israel. Search across cell boundaries.
CELL_M = 5
RADIUS_M = 20
MAX_PLACES = 50
MAX_ERROR_M = 20


def _cell(latitude, longitude):
    # One degree of longitude at 32°N spans approximately 94.3 km.
    return round(latitude * 111_195 / CELL_M), round(longitude * 94_300 / CELL_M)


def _key(salt, x, y):
    return sha256(f"{salt}:{x}:{y}".encode()).hexdigest()


def _nearby(salt, cell):
    x, y = cell
    limit = RADIUS_M // CELL_M
    steps = range(-limit, limit + 1)
    return {
        _key(salt, x + dx, y + dy)
        for dx in steps
        for dy in steps
        if dx * dx + dy * dy <= limit * limit
    }


def _zone(candidate):
    # Bind IDs to their description so that a changed sign/rule needs a new choice.
    return sha256(
        f"{candidate['city_id']}:{candidate['zone_id']}:{candidate['city']}:{candidate['zone']}".encode()
    ).hexdigest()


def suggest(profile, latitude, longitude, accuracy, result):
    """Never promote a remembered choice to a geographical match."""
    memory = profile.get("zone_memory")
    if not memory or accuracy > MAX_ERROR_M or result["status"] not in ("matched", "ambiguous"):
        return None
    nearby = _nearby(memory["salt"], _cell(latitude, longitude))
    zones = {zone for place, zone in memory["places"] if place in nearby}
    if len(zones) != 1:
        return None
    return next((c for c in result["candidates"] if _zone(c) in zones), None)


@dataclass(frozen=True, repr=False)
class ZoneCheck:
    """Short-lived link between the options shown to one user and a fresh HA fix."""

    token: str
    deadline: float
    cell: tuple[int, int]
    options: dict[tuple[int, int], str]

    @classmethod
    def create(cls, fix, result, deadline):
        if fix["accuracy"] > MAX_ERROR_M or result["status"] not in ("matched", "ambiguous"):
            return None
        options = {(c["city_id"], c["zone_id"]): _zone(c) for c in result["candidates"]}
        return cls(uuid4().hex, deadline, _cell(fix["latitude"], fix["longitude"]), options)

    def valid(self, fix, now):
        return (
            fix is not None
            and fix["accuracy"] <= MAX_ERROR_M
            and now < self.deadline
            and math.dist(self.cell, _cell(fix["latitude"], fix["longitude"])) * CELL_M <= RADIUS_M
        )

    def remember(self, profile, pair):
        """Replace previous choices here. Keep no raw points, visit times or travel history."""
        memory = profile.get("zone_memory") or {"salt": uuid4().hex, "places": []}
        salt = memory["salt"]
        nearby = _nearby(salt, self.cell)
        places = [row for row in memory["places"] if row[0] not in nearby]
        places.append([_key(salt, *self.cell), self.options[pair]])
        return {**profile, "zone_memory": {"salt": salt, "places": places[-MAX_PLACES:]}}
