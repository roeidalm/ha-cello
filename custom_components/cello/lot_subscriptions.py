"""Parking lot passes. Only execute() may submit a change, including the renewal GET."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal

from .api import AuthError, CelloClient, CelloError, _rows
from .checkout_models import Item, Offer
from .vehicles_api import normalize_vehicle

_ROOT = "ParkingLotSubscriptions/"
_TERMS = "https://www.cello-app.com/pl_sub/"
_INVALID = "פרטי המנוי שהתקבלו מ־Cello חסרים או אינם חד־משמעיים."
_STATE = {0: "ממתין לאישור", 1: "פעיל", 2: "ממתין לביטול"}


def _number(value, *, minimum=1) -> int:
    if type(value) is not int or not minimum <= value < 2**53:
        raise CelloError(_INVALID)
    return value


def _text(value) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 600:
        raise CelloError(_INVALID)
    value = value.strip().replace("\r\n", "\n").replace("\n", " ")
    if not value.isprintable():
        raise CelloError(_INVALID)
    return value


def _money(value) -> Decimal:
    if type(value) not in (int, float) or not 0 <= value < 1_000_000:
        raise CelloError(_INVALID)
    number = Decimal(str(value))
    if number != number.quantize(Decimal("0.01")):
        raise CelloError(_INVALID)
    return number


@dataclass(frozen=True, repr=False)
class _Pass:
    transaction: int
    lot: int
    plan: int
    vehicles: tuple[str, ...]
    status: int
    auto: bool | None
    remaining: int | None
    entries: int | None


def _parse(row: dict) -> _Pass:
    cars = row.get("Cars")
    if not isinstance(cars, list) or not cars:
        raise CelloError(_INVALID)
    members = tuple(sorted(normalize_vehicle(c) for c in cars))
    status = _number(row.get("Status"), minimum=0)
    if status not in _STATE or len(set(members)) != len(members):
        raise CelloError(_INVALID)
    auto = row.get("AutoRenewal")
    left, total = row.get("Remain"), row.get("Original")
    if left is not None or total is not None:
        if _number(left, minimum=0) > _number(total):
            raise CelloError(_INVALID)
    return _Pass(
        _number(row.get("ID")),
        _number(row.get("ParkingLotID")),
        _number(row.get("SubscriptionDefinitionID")),
        members,
        status,
        auto if type(auto) is bool else None,
        left,
        total,
    )


async def _passes(client: CelloClient) -> dict[int, tuple[_Pass, dict]]:
    doc = await client._request(_ROOT + "GetExistingSubscriptions", fresh=True)
    result = {}
    for row in _rows(doc, "Subscriptions"):
        current = _parse(row)
        if current.transaction in result:
            raise CelloError(_INVALID)
        result[current.transaction] = current, row
    return result


def _management(
    vehicle: str, current: _Pass, row: dict, busy: set[str], enrolled: set[int], before: tuple[int, ...]
) -> Item | None:
    cars = current.vehicles
    included = vehicle in cars
    if not included and (current.lot in enrolled or current.status != 1):
        return None
    title = f"{_text(row.get('ParkingLotName'))} · {_text(row.get('Name'))}"
    detail = f"{_STATE[current.status]} · " + ("רכב אחד" if len(cars) == 1 else f"{len(cars)} רכבים")
    if row.get("ParkingLotAddress"):
        detail += " · " + _text(row["ParkingLotAddress"])
    if not included:
        detail += " · הרכב שנבחר אינו במנוי"
    if row.get("ExpirationDate"):
        detail += " · בתוקף עד " + _text(row["ExpirationDate"])
    if current.remaining is not None:
        detail += f" · נותרו {current.remaining} מתוך {current.entries} כניסות"
    if current.auto is not None:
        detail += " · חידוש אוטומטי " + ("פעיל" if current.auto else "כבוי")
    vehicles = tuple(sorted({vehicle, *cars}))
    if busy.intersection(vehicles):
        return Item(title, detail + " · שינוי חסום בזמן חניה בחניון")
    if current.status != 1:
        return Item(title, detail)

    actions = []

    def add(action: str, label: str, note: str, old: str | None = None):
        payload = {
            "vehicles": vehicles,
            "selected": vehicle,
            "member": current,
            "old": old,
            "limit": row.get("MaxCars"),
            "before": before,
        }
        actions.append(
            Offer(action, label, title, f"{label}. {detail}. {note}", None, payload, terms_url=_TERMS)
        )

    if included:
        if current.auto is True:
            add("lot_auto_off", "כיבוי חידוש אוטומטי", "הבקשה חלה על החידוש הבא לכל רכבי המנוי.")
        if len(cars) > 1:
            add("lot_car_remove", "הסרת הרכב מהמנוי", "הרכב שנבחר יאבד את הזכאות במנוי הזה.")
        if row.get("EnableCancellation") is True:
            add(
                "lot_cancel",
                "בקשת ביטול המנוי",
                "הביטול חל על כל הרכבים במנוי וכפוף לאישור. אין החזר על כניסות שלא נוצלו.",
            )
    else:
        limit = row.get("MaxCars")
        if type(limit) is int and len(cars) <= limit:
            if len(cars) < limit:
                add("lot_car_add", "הוספת הרכב למנוי", "אפשר להחנות רק רכב אחד בכל פעם.")
            suffixes = Counter(car[-3:] for car in cars)
            for car in cars:
                if suffixes[car[-3:]] == 1:
                    add(
                        "lot_car_replace",
                        f"החלפת רכב …{car[-3:]}",
                        "הרכב שנבחר יקבל את מקומו של הרכב הקודם במנוי. הרכב הקודם יאבד את הזכאות.",
                        car,
                    )
    return Item(title, detail, tuple(actions))


def _purchase(vehicle: str, lot: dict, plan: dict, before: tuple[int, ...]) -> Item:
    key, definition = _number(lot.get("ID")), _number(plan.get("ID"))
    name, address = _text(lot.get("Name")), _text(lot.get("Address"))
    title = f"{name} · {_text(plan.get('Title'))}"
    desc, disclaimer = _text(plan.get("Desc")), _text(plan.get("Disclaimer"))
    price, fee = _money(plan.get("Price")), _money(plan.get("Commission"))
    entries = _number(plan.get("Entries"))
    limit = _number(plan.get("MaxCars"))
    if not price or _number(plan.get("Type"), minimum=0) != 0 or plan.get("EnableAutoRenewal") is not False:
        raise CelloError(_INVALID)
    total = price + fee
    detail = f"{address} · {entries} כניסות · עד {limit} רכבים · סה״כ {total:.2f} ₪"
    terms = (
        f"{detail}. {desc}. {disclaimer}. מחיר {price:.2f} ₪ ועמלה {fee:.2f} ₪. "
        "אין החזר על כניסות שלא נוצלו. אפשר להחנות רק רכב אחד בכל פעם."
    )
    payload = {"vehicles": (vehicle,), "lot": key, "plan": definition, "before": before, "entries": entries}
    offer = Offer(
        "lot_purchase", "רכישת מנוי", title, terms, float(total), payload, "ללא חידוש אוטומטי", _TERMS
    )
    return Item(title, detail, (offer,))


async def _catalog(client: CelloClient, vehicle: str, enrolled: set[int], before: tuple[int, ...]):
    settings = (await client._request("AccountSettings/GetServices", fresh=True)).get("Settings")
    if (
        not isinstance(settings, dict)
        or settings.get("ServiceStatus") is not True
        or settings.get("ParkingLotsService") is not True
    ):
        return [Item("מנויים לרכישה", "לא ניתן לאמת ששירות החניונים פעיל בחשבון.")]
    doc = await client._request(_ROOT + "Get", fresh=True)
    lots = _rows(doc, "ParkingLots")
    ids = [_number(row.get("ParkingLotID")) for row in lots]
    plans = [_rows(row, "Subscriptions") for row in lots]
    # The payment body carries a definition ID only. It must identify exactly one plan and lot.
    definitions = [_number(p.get("ID")) for group in plans for p in group]
    if len(set(definitions)) != len(definitions) or len(set(ids)) != len(ids) or len(ids) > 200:
        raise CelloError(_INVALID)
    if not ids:
        return []
    names = await client._request("ParkingLot/GetByIds", params={"ids": ",".join(map(str, ids))}, fresh=True)
    lookup = {_number(row.get("ID")): row for row in _rows(names, "ParkingLots")}
    if set(lookup) != set(ids) or len(lookup) != len(names["ParkingLots"]):
        raise CelloError(_INVALID)
    result = []
    for lot_id, group in zip(ids, plans, strict=True):
        if lot_id in enrolled:
            continue
        lot = lookup[lot_id]
        for plan in group:
            try:
                if lot.get("HasSubscriptions") is not True:
                    raise CelloError(_INVALID)
                result.append(_purchase(vehicle, lot, plan, before))
            except CelloError:
                result.append(Item(_text(lot.get("Name")), "תנאי המנוי לא אומתו. הרכישה אינה זמינה."))
    return result


async def options(client: CelloClient, vehicle: str, query: str = "") -> list[Item]:
    """Resolve exact vehicle coverage before offering any changes."""
    vehicle = normalize_vehicle(vehicle)
    existing = await _passes(client)
    status = await client._request("App/GetStatus", fresh=True)
    busy = {
        normalize_vehicle(row.get("CarNumber", row.get("VehicleNumber")))
        for row in _rows(status, "ActiveParkingLotSessions")
    }
    enrolled = {p.lot for p, _ in existing.values() if vehicle in p.vehicles}
    before = tuple(sorted(existing))
    items = [
        item
        for p, row in existing.values()
        if (item := _management(vehicle, p, row, busy, enrolled, before)) is not None
    ]
    if vehicle in busy:
        items.append(Item("רכישת מנוי", "הרכישה חסומה בזמן חניה בחניון."))
    else:
        try:
            items.extend(await _catalog(client, vehicle, enrolled, before))
        except AuthError:
            raise
        except (CelloError, OSError, TimeoutError):
            items.append(Item("מנויים לרכישה", "לא ניתן לאמת כרגע את רשימת החניונים."))
    # Opaque IDs do not help the user choose between visually identical passes.
    visible = Counter((item.title, item.detail) for item in items)
    key = query.strip().casefold()
    return [
        item
        if visible[item.title, item.detail] == 1
        else Item(item.title, item.detail + " · נמצאו מנויים זהים. יש לבדוק ב־Cello.")
        for item in items
        if key in f"{item.title} {item.detail}".casefold()
    ]


async def _submit(client: CelloClient, route: str, **params) -> dict[int, tuple[_Pass, dict]] | None:
    """After a transport failure only read the account, never repeat an uncertain submission."""
    acknowledged = False
    try:
        reply = await client._request(_ROOT + route, **params)
        acknowledged = reply.get("ConfirmCode") is None
    except AuthError:
        raise
    except (CelloError, OSError, TimeoutError):
        pass
    after = await _passes(client)
    return after if acknowledged else None


async def execute(client: CelloClient, vehicle: str, offer: Offer) -> bool:
    """Submit one approved change. A pending application is never reported as complete."""
    vehicle = normalize_vehicle(vehicle)
    data, action = offer.payload, offer.action
    if vehicle not in data["vehicles"]:
        raise CelloError(_INVALID)
    if action == "lot_purchase":
        if data["vehicles"] != (vehicle,) or not offer.amount:
            raise CelloError(_INVALID)
        body = {"SubscriptionDefinitionID": data["plan"], "Cars": [vehicle], "AutoRenewal": False}
        after = await _submit(client, "Purchase", body=body)
        if not after:
            return False
        new = after.keys() - set(data["before"])
        if len(new) != 1 or len(after) != len(data["before"]) + 1:
            return False
        p, _ = after[new.pop()]
        return (
            p.vehicles == (vehicle,)
            and p.lot == data["lot"]
            and p.plan == data["plan"]
            and p.entries == data["entries"]
            and p.remaining == data["entries"]
            and p.auto is False
            and p.status == 1
        )

    if data.get("selected") != vehicle:
        raise CelloError(_INVALID)
    old = data["member"]
    key = old.transaction
    cars = set(old.vehicles)
    auto = old.auto
    if action == "lot_cancel" and vehicle in cars:
        after = await _submit(client, "Cancel", body={"TransactionID": key})
        return after is not None and after.keys() == set(data["before"]) - {key}
    if action == "lot_auto_off" and vehicle in cars and auto is True:
        # Cello implements this mutation as a GET. Never use this route to read status.
        auto = False
        after = await _submit(
            client,
            "AutoRenewal",
            params={"subscriptionTransactionID": key, "autoRenewal": "false"},
            fresh=True,
        )
    else:
        body = {"SubscriptionTransactionID": key}
        if action == "lot_car_remove" and vehicle in cars and len(cars) > 1:
            body["DeletedCar"] = vehicle
            cars.remove(vehicle)
        elif action in ("lot_car_add", "lot_car_replace") and vehicle not in cars:
            if action == "lot_car_replace":
                if data["old"] not in cars:
                    raise CelloError(_INVALID)
                body["DeletedCar"] = data["old"]
                cars.remove(data["old"])
            if len(cars) >= _number(data["limit"]):
                raise CelloError(_INVALID)
            body["NewCar"] = vehicle
            cars.add(vehicle)
        else:
            raise CelloError(_INVALID)
        after = await _submit(client, "UpdateSubscriptionCar", body=body)
    if not after or after.keys() != set(data["before"]):
        return False
    p, _ = after[key]
    return (
        p.lot == old.lot
        and p.plan == old.plan
        and p.status == 1
        and p.auto is auto
        and set(p.vehicles) == cars
        and p.entries == old.entries
        and p.remaining == old.remaining
    )
