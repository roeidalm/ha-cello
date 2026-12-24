"""Resolve Cello's geographic suggestions against the current street-parking catalog."""

from collections.abc import Iterator

from .api import CelloError, Locations, _rows


def _pairs(doc: dict) -> Iterator[tuple[int, int]]:
    if not isinstance(doc, dict) or doc.get("Status", 200) != 200:
        raise CelloError("Invalid location response")
    for city in _rows(doc, "Cities"):
        zones = _rows(city, "Zones")
        if not zones:
            raise CelloError("Missing location zones")
        for zone in zones:
            # Zone codes on signs and nearby landmarks do not identify the billable zone.
            yield city.get("ID"), zone.get("ID")


def _known(key: object, locations: Locations) -> bool:
    return (
        isinstance(key, tuple)
        and len(key) == 2
        and all(type(value) is int and value >= 0 for value in key)
        and key[0] in locations
        and key[1] in locations[key[0]][1]
    )


def resolve_geo(
    doc: dict,
    locations: Locations,
    *,
    active: tuple[int, int] | None = None,
) -> dict:
    """Resolve catalog IDs only. A current parking never breaks ties between zones."""
    pairs = set()
    complete = True
    try:
        for key in _pairs(doc):
            if _known(key, locations):
                pairs.add(key)
            else:
                # A stale catalog must not turn several choices into one apparent match.
                complete = False
    except CelloError:
        pairs.clear()
        complete = False

    candidates = []
    groups = {}
    for city_id, zone_id in sorted(pairs):
        city, zones = locations[city_id]
        label = {"city_id": city_id, "city": city}
        zone = {"zone_id": zone_id, "zone": zones[zone_id]}
        candidates.append({**label, **zone})
        groups.setdefault(city_id, {**label, "zones": []})["zones"].append(zone)

    status = "unknown"
    if complete and candidates:
        status = "matched" if len(candidates) == 1 else "ambiguous"
    match = candidates[0] if status == "matched" else None
    return {
        "status": status,
        "match": match,
        "active_match": active in pairs if match and _known(active, locations) else None,
        "candidates": candidates,
        "groups": list(groups.values()),
    }
