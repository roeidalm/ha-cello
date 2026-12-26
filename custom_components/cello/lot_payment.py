"""One-time Cello lot authorization by vehicle number. No recurring approval or gate control."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import datetime, timedelta

from .api import ISRAEL, AuthError, CelloClient, CelloError, _date, _id, _required_str, _rows
from .checkout_models import Item, Offer
from .vehicles_api import normalize_vehicle

_PLATE = 9
_INVALID = "לא ניתן לאמת את פרטי התשלום בחניון."
_TERMS = "https://www.cello-app.com/parks/"


def _positive(value) -> int:
    number = _id(value)
    if not 0 < number < 2**53:
        raise CelloError(_INVALID)
    return number


async def _active(client: CelloClient, vehicle: str) -> list[dict]:
    try:
        status = await client._request("App/GetStatus", fresh=True)
    except OSError as exc:
        raise CelloError(_INVALID) from exc
    rows = _rows(status, "ActiveParkingLotSessions")
    if len({_positive(r.get("ID")) for r in rows}) != len(rows):
        raise CelloError(_INVALID)
    return [
        row for row in rows if normalize_vehicle(row.get("CarNumber", row.get("VehicleNumber"))) == vehicle
    ]


def _automatic(doc: dict, vehicle: str) -> set[int]:
    data = doc.get("Data")
    if not isinstance(data, dict):
        raise CelloError(_INVALID)
    result = set()
    for plate, ids in data.items():
        if normalize_vehicle(plate) != plate or not isinstance(ids, list):
            raise CelloError(_INVALID)
        if plate == vehicle:
            result.update(_positive(key) for key in ids)
    return result


def _item(row: dict, vehicle: str, automatic: set[int], billing: tuple) -> Item:
    name = _required_str(row.get("Name"))
    address = _required_str(row.get("Address"))
    key = _positive(row.get("ID"))
    if not (name + address).isprintable():
        raise CelloError(_INVALID)
    if key in automatic:
        return Item(name, f"{address} · כבר קיים אישור תשלום אוטומטי לרכב. בדקו את מצב החניה.")
    if row.get("Status") not in (None, ""):
        return Item(name, f"{address} · מצב החניון דורש בדיקה ב־Cello.")
    if type(row.get("ConfirmationType")) is not int or row["ConfirmationType"] != _PLATE:
        return Item(name, f"{address} · החניון דורש אמצעי זיהוי אחר. יש לשלם באפליקציה או בחניון.")
    return Item(
        name,
        f"{address} · לפי מספר רכב",
        (
            Offer(
                "lot_payment",
                "אישור תשלום בחניון",
                f"{name} · {address}",
                "יש לאשר רק אם הרכב נמצא בחניון הזה. החיוב יחול על החניה הנוכחית בלבד "
                "באמצעי התשלום השמור ב־Cello. הסכום ייקבע לפי משך החניה ותעריף החניון. "
                "לפי מחירון Cello עמלת ההפעלה במסלול BASIC היא 1.90 ₪ ובמסלולי PRO ו־GOLD יש פטור. "
                "יש לבדוק את התעריף בחניון ואת המסלול לפני האישור.",
                None,
                {"lot": key, "vehicle": vehicle, "type": _PLATE, "billing": billing},
                "חיוב חד־פעמי לפי תעריף החניון ביציאה",
                _TERMS,
            ),
        ),
    )


async def options(client: CelloClient, vehicle: str, query: str = "") -> list[Item]:
    """Do not submit tickets to a scanner API merely to check the cost."""
    vehicle = normalize_vehicle(vehicle)
    active = await _active(client, vehicle)
    if active:
        return [
            Item(
                "חניה פעילה בחניון",
                "כבר מופיעה חניה לרכב ב־Cello. בדקו את אישור התשלום לפני היציאה. תשלום נוסף חסום.",
            )
        ]
    if not query:
        return []
    query = query.strip()
    if not 2 <= len(query) <= 64 or not query.isprintable():
        raise CelloError("יש להזין שם חניון או כתובת.")
    settings, auto, search = await asyncio.gather(
        client._request("AccountSettings/GetServices", fresh=True),
        client._request("ParkingLot/GetAutoApprovalParkingLots", fresh=True),
        client._request(
            "ParkingLot/Search", params={"freeText": query, "offset": 0, "limit": 20}, fresh=True
        ),
    )
    services = settings.get("Settings")
    if (
        not isinstance(services, dict)
        or services.get("ServiceStatus") is not True
        or services.get("ParkingLotsService") is not True
    ):
        return [Item("שירות חניונים", "לא ניתן לאמת ששירות התשלום בחניונים פעיל בחשבון.")]
    automatic = _automatic(auto, vehicle)
    billing = services.get("BillingProgram"), services.get("PaymentType")
    rows = _rows(search, "ParkingLots")
    if len({_positive(row.get("ID")) for row in rows}) != len(rows):
        raise CelloError(_INVALID)
    result = []
    for row in rows[:20]:
        try:
            result.append(_item(row, vehicle, automatic, billing))
        except CelloError:
            result.append(Item("חניון ללא זיהוי מלא", "אין אפשרות לאשר תשלום ללא שם וכתובת תקינים."))
    visible = Counter((item.title, item.detail) for item in result)
    return [
        item
        if visible[item.title, item.detail] == 1
        else Item(item.title, item.detail + " · לא ניתן להבדיל בין החניונים. יש לבדוק ב־Cello.")
        for item in result
    ]


async def execute(client: CelloClient, vehicle: str, offer: Offer) -> bool:
    """Require the returned transaction in the account's active lots. This is not a final receipt."""
    lot = _positive(offer.payload.get("lot"))
    customer = _positive(client.customer_id)
    if (
        offer.action != "lot_payment"
        or normalize_vehicle(vehicle) != vehicle
        or offer.payload.get("vehicle") != vehicle
        or offer.payload.get("type") != _PLATE
        or offer.amount is not None
    ):
        raise CelloError(_INVALID)
    # In Cello's plate flow the number is the Code. CarNumber is not a separate DTO field here.
    body = {"ParkingLotID": lot, "Code": vehicle, "CodeType": _PLATE, "Approved": True}
    try:
        reply = await client._request("ParkingLot/ApprovePayment", body=body)
    except AuthError:
        raise
    except (CelloError, OSError, TimeoutError):
        await _active(client, vehicle)
        return False
    active = await _active(client, vehicle)
    if len(active) != 1 or reply.get("ConfirmCode") is not None:
        return False
    row = active[0]
    return (
        _positive(reply.get("TransactionId")) == _positive(row.get("ID"))
        and _positive(row.get("ParkingLotID")) == lot
        and _positive(row.get("CustomerID")) == customer
        and type(row.get("Status")) is int
        and row["Status"] >= 0
        and _date(row.get("DateIn")) <= datetime.now(ISRAEL) + timedelta(minutes=1)
    )
