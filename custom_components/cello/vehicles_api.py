"""Cello's account vehicle list and verified, single-vehicle operations."""

from __future__ import annotations

import re
from collections.abc import Callable

from .api import AuthError, CelloClient, CelloError, _id, _required_str, _rows

# Fields unrelated to a nickname must survive a change. Cello may reorder RowNumber.
_SETTINGS = (
    "State",
    "CityID",
    "PermitDescription",
    "BTName",
    "BtName",
    "EnableParkingLotMessage",
    "FuelType",
)
_UNVERIFIED = "Could not verify the vehicle change. Refresh Cello before trying again"


def normalize_vehicle(value: str) -> str:
    """Apply Cello's five-to-eight digit check without losing leading zeroes."""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9](?:[ -]?[0-9]){4,7}", value.strip(" ")):
        raise CelloError("Enter a vehicle number with 5 to 8 digits")
    return value.replace("-", "").replace(" ", "")


def normalize_nickname(value: str) -> str:
    """Allow an empty nickname to clear the label."""
    if not isinstance(value, str) or not value.isprintable() or len(value.strip()) > 32:
        raise CelloError("Enter a nickname of up to 32 printable characters")
    return value.strip()


def _pending(doc: dict) -> list[dict] | None:
    """Keep business requests read-only and separate from registered cars."""
    if doc.get("PendingCars") is None:
        return None
    pending = []
    for row in _rows(doc, "PendingCars"):
        replacing = row.get("ReplacingCar")
        pending.append(
            {
                "vehicle": _required_str(row.get("NewCar")),
                "nickname": "",
                "replacing_vehicle": _required_str(replacing) if replacing not in ("", None) else None,
                "request_id": _id(row.get("Id")),
            }
        )
    if len({item["request_id"] for item in pending}) != len(pending):
        raise CelloError("Duplicate pending request")
    return sorted(pending, key=lambda item: item["request_id"])


def parse_vehicles(doc: dict) -> dict:
    """Expose only the fields used by the dashboard. Never retain raw account data."""
    cars = {}
    for row in _rows(doc, "Cars"):
        number = _required_str(row.get("Number"))
        nickname = row.get("Nickname")
        if nickname is not None and not isinstance(nickname, str):
            raise CelloError("Unexpected vehicle nickname")
        cars[number] = nickname or ""
    try:
        pending = _pending(doc)
    except CelloError:
        # A change to business requests must not hide the user's registered vehicles.
        pending = None
    return {
        "vehicles": [{"vehicle": key, "nickname": cars[key]} for key in sorted(cars)],
        "pending": pending,
    }


async def list_vehicles(client: CelloClient) -> dict:
    """Get a fresh account snapshot for review."""
    return parse_vehicles(await client._request("Car", fresh=True))


def _snapshot(doc: dict) -> tuple[dict, dict[str, dict]]:
    """Require an unambiguous account list for both preflight and verification."""
    catalog = parse_vehicles(doc)
    if catalog["pending"] is None or len(catalog["vehicles"]) != len(doc["Cars"]):
        raise CelloError("Cannot verify the complete vehicle list")
    rows = {row["Number"]: row for row in doc["Cars"]}
    if any(number != number.strip() for number in rows):
        raise CelloError("Ambiguous vehicle number")
    return catalog, rows


def _car_body(vehicle: str, nickname: str, row: dict | None) -> dict:
    """Mirror Car.toDTO. An added car starts at row 0 and nil keys are omitted."""
    body = {"Number": vehicle, "RowNumber": 0, "Nickname": nickname}
    if row is not None:
        body["RowNumber"] = _id(row.get("RowNumber"))
        if row.get("CityID") is not None:
            body["CityID"] = _id(row["CityID"])
        for key in ("State", "PermitDescription"):
            if row.get(key) is not None:
                if not isinstance(row[key], str):
                    raise CelloError("Unexpected vehicle settings")
                body[key] = row[key]
    return body


async def change_vehicle(
    client: CelloClient,
    action: str,
    vehicle: str,
    nickname: str = "",
    *,
    expected: dict | None = None,
    before_send: Callable[[], None] | None = None,
) -> dict:
    """Apply a change after HA approval, then verify it against a fresh Car read."""
    vehicle = normalize_vehicle(vehicle)
    nickname = normalize_nickname(nickname)
    if action not in ("add", "rename", "delete") or (action == "delete" and nickname):
        raise CelloError("Invalid vehicle action")
    before, rows = _snapshot(await client._request("Car", fresh=True))
    if expected is not None and before != expected:
        raise CelloError("The vehicle list changed. Review it again")
    if any(vehicle in (item["vehicle"], item["replacing_vehicle"]) for item in before["pending"]):
        raise CelloError("There is a pending request for this vehicle")
    if action == "add" and vehicle in rows:
        raise CelloError("The vehicle is already registered")
    if action != "add" and vehicle not in rows:
        raise CelloError("Unknown vehicle")
    if action == "rename" and (rows[vehicle].get("Nickname") or "") == nickname:
        raise CelloError("The vehicle already has this nickname")

    desired = {item["vehicle"]: item["nickname"] for item in before["vehicles"]}
    if action == "delete":
        del desired[vehicle]
        body = None
    else:
        desired[vehicle] = nickname
        body = _car_body(vehicle, nickname, rows.get(vehicle))
    method = {"add": "POST", "rename": "PUT", "delete": "DELETE"}[action]
    params = None if action == "add" else {"carNumber": vehicle}
    if before_send is not None:
        before_send()
    try:
        await client._request("Car", method=method, params=params, body=body)
    except AuthError:
        raise
    except CelloError:
        # The provider may have applied the change even if the response was lost.
        # Never replay a write or turn a Cello rejection into a successful result.
        if await list_vehicles(client) != before:
            raise CelloError(_UNVERIFIED) from None
        raise
    try:
        verified, current = _snapshot(await client._request("Car", fresh=True))
    except AuthError:
        raise
    except CelloError:
        raise CelloError(_UNVERIFIED) from None
    observed = {item["vehicle"]: item["nickname"] for item in verified["vehicles"]}
    pending = verified["pending"]
    if action == "add" and vehicle not in current:
        # A pending vehicle is never available for parking. Accept only a single
        # matching addition with no replacement and no changes to other requests.
        matches = [p for p in pending if p["vehicle"] == vehicle and p["replacing_vehicle"] is None]
        if len(matches) != 1:
            raise CelloError(_UNVERIFIED)
        pending = [p for p in pending if p != matches[0]]
        del desired[vehicle]
    if desired != observed or before["pending"] != pending:
        raise CelloError(_UNVERIFIED)
    for key in rows.keys() & current.keys():
        if any(rows[key].get(field) != current[key].get(field) for field in _SETTINGS):
            raise CelloError(_UNVERIFIED)
    return verified
