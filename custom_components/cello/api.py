"""Small Cello client. Never include HTTP bodies, URLs or credentials in errors."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from aiohttp import ClientError, ClientSession, ClientTimeout

from .const import APP_VERSION, BASE_URL

ISRAEL = ZoneInfo("Asia/Jerusalem")
DAYS = ("א׳", "ב׳", "ג׳", "ד׳", "ה׳", "ו׳", "שבת")
type Locations = dict[int, tuple[str, dict[int, str]]]


class CelloError(Exception):
    """The server could not provide a usable result."""


class AuthError(CelloError):
    """Reauthentication or another code is required."""


class ExtensionIssue(CelloError):
    """Keep only a bounded status code and an allowlisted category, never a response body."""

    def __init__(self, reason: str, code=None) -> None:
        self.reason = reason
        self.code = code if type(code) is int and -1 <= code <= 999 else None
        super().__init__("Cello did not confirm the extension")


class ConfirmationNeeded(CelloError):
    """An additional, transaction-specific consent is required."""

    def __init__(self, message: str, code: str | int) -> None:
        super().__init__(message)
        self.code = code


def _rows(doc: dict, key: str) -> list[dict]:
    rows = doc.get(key)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise CelloError(f"Unexpected {key} data")
    return rows


def _id(value) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value):
        return int(value)
    raise CelloError("Invalid numeric identifier")


def _required_str(value) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CelloError("Missing data in Cello response")
    return value.strip()


def _date(value) -> datetime:
    for fmt in ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M"):
        try:
            return datetime.strptime(_required_str(value), fmt).replace(tzinfo=ISRAEL)
        except ValueError:
            continue
    raise CelloError("Unrecognized parking timestamp")


def days_label(mask) -> str:
    if type(mask) is not int or not 1 <= mask <= 127:
        return ""
    return {31: "א׳–ה׳", 63: "א׳–ו׳", 127: "כל השבוע"}.get(
        mask, ", ".join(name for i, name in enumerate(DAYS) if mask & (1 << i))
    )


@dataclass(frozen=True, slots=True)
class Parking:
    """An open street parking transaction in the selected account."""

    id: int
    vehicle: str
    city_id: int
    zone_id: int
    zone: str
    start: datetime
    end: datetime
    server_time: datetime
    amount: float | None
    tariff_id: int | None

    @classmethod
    def parse(cls, row: dict) -> Parking:
        amount = row.get("Amount")
        if type(amount) not in (int, float) or not math.isfinite(amount):
            amount = None
        return cls(
            _id(row.get("ID")),
            _required_str(row.get("CarNumber")),
            _id(row.get("CityID")),
            _id(row.get("ZoneID")),
            str(row.get("ZoneName") or ""),
            _date(row.get("DateIn")),
            _date(row.get("DateOut")),
            _date(row.get("ServerDateTimeNow")),
            amount,
            _id(row["TariffID"]) if row.get("TariffID") is not None else None,
        )

    @property
    def minutes(self) -> int:
        return max(0, math.ceil((self.end.timestamp() - self.server_time.timestamp()) / 60))

    def summary(self) -> dict:
        return {
            "session_id": self.id,
            "vehicle": self.vehicle,
            "city_id": self.city_id,
            "zone_id": self.zone_id,
            "zone": self.zone,
            "starts": self.start.isoformat(),
            "ends": self.end.isoformat(),
            "minutes_remaining": self.minutes,
            "amount": self.amount,
            "tariff_id": self.tariff_id,
        }


class CelloClient:
    """Perform only explicit Cello operations against a fixed HTTPS origin."""

    def __init__(
        self,
        session: ClientSession,
        *,
        registration: str = "",
        app_key: str = "",
        token: str = "",
        session_id: str = "",
        customer_id: str = "",
    ) -> None:
        self.session = session
        self._registration = registration
        self._app_key = app_key
        self._session_id = session_id or str(uuid4()).upper()
        self._token = token
        self.customer_id = customer_id
        self.catalog: dict | None = None

    async def _request(
        self,
        route: str,
        *,
        body: dict | str | None = None,
        params: dict | None = None,
        public: bool = False,
        fresh: bool = False,
        method: str | None = None,
    ) -> dict:
        if method is not None and (route != "Car" or method not in {"DELETE", "PUT", "POST"}):
            raise CelloError("Unsupported Cello method")
        headers = {
            "Content-Type": "application/json",
            "Accept-Language": "he-IL",
            "SessionID": self._session_id,
            "Device-Name": "Home Assistant",
            "Device-OS": "iOS",
            "OS-Version": "26.6",
            "App-Version": APP_VERSION,
        }
        if fresh:
            headers["Cache-Control"] = "no-cache"
        if self._app_key:
            headers["App-Key"] = self._app_key
        if not public:
            if not self._token or not self._app_key:
                raise AuthError("Missing credentials")
            headers["Authorization"] = f"Basic {self._token}"
        try:
            async with self.session.request(
                method or ("GET" if body is None else "POST"),
                BASE_URL + route,
                headers=headers,
                params=params,
                json=body,
                allow_redirects=False,
                timeout=ClientTimeout(total=15),
            ) as response:
                if response.status in (401, 403):
                    raise AuthError("Cello authorization expired")
                if response.status != 200:
                    if route == "ParkingSession/ExtendParking":
                        raise ExtensionIssue("http", response.status)
                    raise CelloError(f"Cello HTTP status {response.status}")
                doc = await response.json()
        except (ClientError, TimeoutError, ValueError) as err:
            raise CelloError(f"Cello communication failed ({type(err).__name__})") from None
        if not isinstance(doc, dict):
            raise CelloError("Invalid Cello response")
        status = doc.get("Status")
        if status in (401, 403) or (route == "AccountV2/Login" and status != 200):
            raise AuthError("Cello authorization failed")
        if status != 200:
            if route == "ParkingSession/ExtendParking":
                raise ExtensionIssue("provider", status)
            raise CelloError(
                f"Cello request rejected (status {status if type(status) is int else 'unknown'})"
            )
        return doc

    async def register(self) -> None:
        if not self._registration:
            raise CelloError("Missing client registration")
        result = await self._request("App/RegisterApp", body=self._registration, public=True)
        self._app_key = _required_str(result.get("Key"))
        self._registration = ""

    async def request_sms(self, phone: str) -> None:
        if not self._app_key:
            await self.register()
        await self._request("Account/VerifyPhone", params={"userName": phone}, public=True)

    async def login(self, phone: str, code: str) -> list[dict[str, str]]:
        doc = await self._request(
            "AccountV2/Login", body={"UserName": phone, "SecretCode": code, "Password": ""}, public=True
        )
        if doc.get("UserTokenList") is None:
            return []
        return [
            {
                "customer_id": str(_id(account.get("CustomerID"))),
                "token": _required_str(account.get("AuthorizationToken")),
                "app_key": self._app_key,
                "session_id": self._session_id,
            }
            for account in _rows(doc, "UserTokenList")
        ]

    async def vehicles(self) -> list[str]:
        from .vehicles_api import parse_vehicles

        doc = await self._request("Car", fresh=True)
        try:
            self.catalog = parse_vehicles(doc)
        except CelloError:
            # Incomplete management metadata must not interrupt live parking monitoring.
            self.catalog = None
        return sorted({_required_str(row.get("Number")) for row in _rows(doc, "Cars")})

    async def locations(self) -> Locations:
        doc = await self._request("Location/GetLocations")
        result = {}
        for c in _rows(doc, "Cities"):
            zones = {}
            for z in _rows(c, "Zones"):
                code = str(z.get("Code") or "").strip()
                label = _required_str(z.get("Name"))
                zones[_id(z.get("ID"))] = f"{code} · {label}" if code else label
            if zones:
                result[_id(c.get("ID"))] = (_required_str(c.get("Name")), zones)
        if not result:
            raise CelloError("No locations received")
        return result

    async def geo_locations(self, latitude: float, longitude: float) -> dict:
        """Fetch fresh location candidates for the resolver without retaining the point."""
        if (
            type(latitude) not in (int, float)
            or type(longitude) not in (int, float)
            or not -90 <= latitude <= 90
            or not -180 <= longitude <= 180
            or (round(latitude, 6), round(longitude, 6)) == (0, 0)
        ):
            raise CelloError("Invalid geographic coordinates")
        return await self._request(
            "Location/GetLocationsByGeoLocation",
            params={"lat": f"{latitude:.6f}", "lng": f"{longitude:.6f}"},
            fresh=True,
        )

    async def active(self) -> list[Parking]:
        """Read current street parking from the dedicated sessions endpoint."""
        doc = await self._request("ParkingSession/GetActiveParkingSessions", fresh=True)
        return self._parse_active(_rows(doc, "ActiveParks"))

    async def app_active(self) -> list[Parking]:
        """Independently read the app's parking list and discard the rest of its status."""
        doc = await self._request("App/GetStatus", fresh=True)
        return self._parse_active(_rows(doc, "ActiveParkingSessions"))

    def _parse_active(self, rows: list[dict]) -> list[Parking]:
        """Apply the same account and street-parking checks to both views."""
        result = []
        for row in rows:
            if row.get("Close") is True:
                continue
            kind = row.get("TransactionType")
            if type(kind) is not int or kind not in (1, 2):
                raise CelloError("Unrecognized parking type")
            if kind == 2:
                continue
            if row.get("Close") is not False:
                raise CelloError("Missing session status")
            if not self.customer_id or str(row.get("CustomerID")) != self.customer_id:
                raise CelloError("Unexpected account in parking data")
            result.append(Parking.parse(row))
        return result

    async def tariffs(self, city_id: int, zone_id: int) -> list[dict]:
        doc = await self._request(
            "Info/GetTariffs", fresh=True, params={"cityId": city_id, "zoneId": zone_id}
        )
        schedules = _rows(doc, "List")
        for row in schedules:
            if row.get("CityID") != city_id or row.get("ZoneID") != zone_id:
                raise CelloError("Tariff location mismatch")
            row["days"] = days_label(row.get("DaysOfWeek"))
        return schedules

    async def extension_info(self, parking: Parking) -> dict:
        """Read renewal eligibility at the session's original end, without changing it."""
        if parking.end.utcoffset() is None:
            raise CelloError("Missing parking end time zone")
        doc = await self._request(
            "ParkingSession/GetParkingInfo",
            body={
                "CarNumber": parking.vehicle,
                "CityID": parking.city_id,
                "ZoneID": parking.zone_id,
                "CheckTime": parking.end.astimezone(ISRAEL).strftime("%d-%m-%Y %H:%M:%S"),
            },
            fresh=True,
        )
        kind = doc.get("ExtentionType")  # Server spelling. 0 is single, 1 also offers all-day.
        minutes = doc.get("MaxTime")
        closing = doc.get("EndOfDay")
        if (
            type(kind) is not int
            or not -3 <= kind <= 1
            or type(minutes) is not int
            or minutes <= 0
            or not isinstance(closing, str)
            or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]", closing)
        ):
            raise CelloError("Invalid Cello extension information")
        return {"type": kind, "max_minutes": minutes, "end_of_day": closing}

    async def change(
        self,
        action: str,
        vehicle: str,
        city_id: int,
        zone_id: int,
        parking: Parking | None,
        confirmation: str | int | None = None,
    ) -> int | None:
        """One request only. The optional status is diagnostic, never proof of parking."""
        if parking and (parking.vehicle, parking.city_id, parking.zone_id) != (vehicle, city_id, zone_id):
            raise CelloError("Parking context mismatch")
        if (action == "start_parking") != (parking is None):
            raise CelloError("Invalid session for parking action")
        if action == "stop_parking" and parking:
            route = "StopParking"
            payload = {"TransactionID": parking.id, "MethodClose": 1, "Source": 3}
        elif action in ("start_parking", "extend_parking"):
            route = "StartParking" if action == "start_parking" else "ExtendParking"
            payload = {"CarNumber": vehicle, "CityID": city_id, "ZoneID": zone_id, "Source": 3}
            if confirmation is not None:
                payload["ConfirmationCode"] = confirmation
        else:
            raise CelloError("Invalid parking action")
        response = await self._request("ParkingSession/" + route, body=payload)
        code = response.get("ConfirmCode")
        if action != "stop_parking" and response.get("StatusPark") == 5:
            if type(code) not in (int, str) or not str(code).strip():
                raise CelloError("Invalid Cello confirmation")
            message = response.get("Message")
            if not isinstance(message, str) or not message.strip():
                raise CelloError("Missing Cello confirmation text")
            if len(message) > 1200:
                raise CelloError("Check full confirmation in Cello")
            for secret in (self._token, self._app_key, self._session_id):
                if secret:
                    message = message.replace(secret, "[redacted]")
            if str(code) in message:
                if len(str(code)) < 4:
                    raise CelloError("Ambiguous Cello confirmation. Review it in Cello")
                message = message.replace(str(code), "[redacted]")
            raise ConfirmationNeeded(message, code)
        if action == "extend_parking":
            status = response.get("StatusPark")
            if type(status) is int:
                if status == 11:
                    raise ExtensionIssue("free", status)
                if status not in (1, 10):
                    raise ExtensionIssue("park", status)
                return status
            if response.get("Message") and not response.get("Session"):
                raise ExtensionIssue("no_session")
        if response.get("Message") and not response.get("Session"):
            raise CelloError("Cello did not confirm the parking action")
        return None
