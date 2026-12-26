"""A single vehicle joins or leaves Cello's combined toll service after HA approval."""

from __future__ import annotations

from .api import AuthError, CelloClient, CelloError, _rows
from .checkout_models import Item, Offer
from .vehicles_api import normalize_vehicle

_TERMS = "https://www.cello-app.com/toll-roads-terms/"
_TITLE = "תשלום אוטומטי בכבישי אגרה"
_ROADS = (
    ("Road6GeneralStatus", "כביש 6"),
    ("Road6Status", "כביש 6 צפון"),
    ("FastLaneStatus", "הנתיב המהיר"),
)
_STATUS = (
    "לא ניתן לצרף",
    "לא רשום",
    "ממתין לאישור",
    "רשום",
    "קיים מנוי עצמאי",
    "רשום אצל בעלים אחר",
    "שגיאה ברישום",
)
_PENDING, _REGISTERED = 2, 3
_UNCLEAR = "לא ניתן לאמת את פרטי הרכב בשירות האגרות."
_JOIN = "toll_join"
_LEAVE = "toll_leave"
type Status = tuple[int, ...]


def _vehicle(value: str) -> str:
    if normalize_vehicle(value) != value:
        raise CelloError(_UNCLEAR)
    return value


def _codes(codes: Status) -> Status:
    if (
        not isinstance(codes, tuple)
        or len(codes) != len(_ROADS)
        or any(type(code) is not int or code not in range(len(_STATUS)) for code in codes)
    ):
        raise CelloError(_UNCLEAR)
    return codes


async def _membership(client: CelloClient, vehicle: str) -> tuple[Status | None, tuple[str, ...]]:
    """Only absence from a complete list means the vehicle is not enrolled."""
    doc = await client._request("TollRoads/GetCars", fresh=True)
    seen = set()
    found = None
    for row in _rows(doc, "Cars"):
        number = _vehicle(row.get("CarNumber"))
        if number in seen:
            raise CelloError(_UNCLEAR)
        seen.add(number)
        if number == vehicle:
            found = _codes(tuple(row.get(key) for key, _ in _ROADS))
    return found, tuple(sorted(seen - {vehicle}))


def _item(vehicle: str, codes: Status | None, others: tuple[str, ...]) -> Item:
    payload = {"vehicle": vehicle, "codes": codes, "others": others}
    if codes is None:
        return Item(
            _TITLE,
            "הרכב אינו מופיע בשירות. ההצטרפות כוללת את כביש 6, כביש 6 צפון והנתיב המהיר.",
            (
                Offer(
                    _JOIN,
                    "בקשת הצטרפות",
                    _TITLE,
                    "אפשר להצטרף רק אם אין לרכב מנוי קיים אצל המפעילים. "
                    "הבקשה כוללת את כביש 6, כביש 6 צפון והנתיב המהיר. "
                    "יש להמתין לאישור ההפעלה בדוא״ל בתוך חמישה ימים. "
                    "נסיעות קודמות ונסיעה שכבר החלה אינן כלולות. "
                    "לאחר ההפעלה Cello תחייב אוטומטית לפי הנסיעות ותנאי השירות.",
                    None,
                    payload,
                    recurring="חיוב משתנה לפי שימוש",
                    terms_url=_TERMS,
                ),
            ),
        )
    detail = "\n".join(f"{name} · {_STATUS[code]}" for (_, name), code in zip(_ROADS, codes, strict=True))
    if not any(code in (_PENDING, _REGISTERED) for code in codes):
        return Item(_TITLE, detail + "\nיש לברר את מצב המנוי מול Cello לפני שינוי.")
    return Item(
        _TITLE,
        detail,
        (
            Offer(
                _LEAVE,
                "ניתוק הרכב מהשירות",
                _TITLE,
                "הבקשה מנתקת את הרכב משירות האגרות של Cello בכל הכבישים. "
                "חיובים על נסיעות קודמות עשויים להופיע בהמשך. "
                "יש לבדוק את מועד הניתוק ואת אמצעי התשלום מול המפעילים.",
                None,
                payload,
                recurring="חיובים קודמים נשארים בתוקף",
                terms_url=_TERMS,
            ),
        ),
    )


async def options(client: CelloClient, vehicle: str, query: str = "") -> list[Item]:
    """Read only. A global FastLaneServices flag cannot establish per-car registration."""
    if query:
        raise CelloError("אין חיפוש בשירות האגרות.")
    codes, others = await _membership(client, _vehicle(vehicle))
    if codes is None:
        settings = (await client._request("AccountSettings/GetServices", fresh=True)).get("Settings")
        if not isinstance(settings, dict) or settings.get("ServiceStatus") is not True:
            return [Item(_TITLE, "לא ניתן לאמת שהחשבון פעיל להצטרפות לשירות.")]
    return [_item(vehicle, codes, others)]


async def execute(client: CelloClient, vehicle: str, offer: Offer) -> bool:
    """The caller refreshed this exact offer and consumed its single-use confirmation."""
    codes = offer.payload.get("codes")
    if codes is not None:
        _codes(codes)
    others = offer.payload.get("others")
    if not isinstance(others, tuple) or offer not in _item(_vehicle(vehicle), codes, others).offers:
        raise CelloError(_UNCLEAR)
    joining = offer.action == _JOIN
    route = "TollRoads/PostCar" if joining else "TollRoads/DeleteCar"
    try:
        # Both operations use a POST with a single JSON string. Never delete the account vehicle.
        reply = await client._request(route, body=vehicle)
    except AuthError:
        raise
    except (CelloError, OSError, TimeoutError):
        # A timeout can follow a committed request. Read once, never resubmit or claim success.
        await _membership(client, vehicle)
        return False
    after, remaining = await _membership(client, vehicle)
    # A suddenly empty or partial list could otherwise be mistaken for successful cancellation.
    if remaining != others or reply.get("ConfirmCode") is not None:
        return False
    car = reply.get("Car")
    if not joining:
        return after is None and (car is None or isinstance(car, dict) and car.get("CarNumber") == vehicle)
    # Registration is asynchronous. Pending, partial or ambiguous is not active.
    return (
        isinstance(car, dict)
        and car.get("CarNumber") == vehicle
        and _codes(tuple(car.get(key) for key, _ in _ROADS)) == after == (_REGISTERED,) * len(_ROADS)
    )
