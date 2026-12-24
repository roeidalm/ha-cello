"""Read-only account views. Do not store, log, publish or return signed document URLs."""

from __future__ import annotations

import asyncio
import base64
import math
import re
from datetime import date, datetime
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientTimeout

from .api import ISRAEL, AuthError, CelloClient, CelloError, _date, _id, _rows

MAX_PDF = 750_000
_UNAVAILABLE = "המסמך אינו זמין להורדה מ־Cello."
_REPORT_PATH = "/Reports/ParkingHistoryPDFHtml"
_HOSTS = {"backoffice.cellopark-il.com", "application.cellopark.co.il", "app.cellopark-il.com"}


def period(month: str) -> tuple[int, int]:
    if re.fullmatch(r"20[0-9]{2}-(0[1-9]|1[0-2])", month):
        parsed = date.fromisoformat(month + "-01")
        if parsed <= datetime.now(ISRAEL).date():
            return parsed.year, parsed.month
    raise CelloError("יש לבחור חודש תקין שאינו בעתיד.")


def _text(value) -> str:
    return value.strip()[:256] if isinstance(value, str) else ""


def _flag(value) -> bool | None:
    return value if type(value) is bool else None


def _price(value) -> float | None:
    return value if type(value) in (int, float) and -1e9 < value < 1e9 and math.isfinite(value) else None


def _timestamp(value) -> str | None:
    if isinstance(value, str):
        try:
            return _date(value).isoformat()
        except CelloError:
            pass
    return None


def _document_date(value) -> str | None:
    if stamp := _timestamp(value):
        return stamp[:10]
    if isinstance(value, str):
        for fmt in ("%d-%m-%Y", "%Y-%m-%d", "%d/%m/%Y"):
            try:
                return datetime.strptime(value, fmt).date().isoformat()
            except ValueError:
                continue
    return None


def _safe_url(value, kind: str) -> bool:
    """Allow only known Cello HTTPS origins. The browser never supplies a URL."""
    if not isinstance(value, str) or len(value) > 4096 or re.search(r"[\x00-\x20\\\x7f]", value):
        return False
    try:
        u = urlsplit(value)
    except ValueError:
        return False
    if u.scheme != "https" or u.netloc not in _HOSTS or u.fragment or not u.path.startswith("/"):
        return False
    if kind == "report":
        return u.netloc == "backoffice.cellopark-il.com" and u.path == _REPORT_PATH and bool(u.query)
    return kind == "invoice" and len(u.path) > 1


async def _statement(client: CelloClient, year: int, month: int) -> dict:
    return await client._request(
        "Info/GetTransactionReport", params={"year": year, "month": month, "byBill": "false"}, fresh=True
    )


async def _invoices(client: CelloClient, year: int) -> list[dict]:
    doc = await client._request("Info/GetInvoices", params={"year": year}, fresh=True)
    return _rows(doc, "List")


def _invoice_rows(items: list[dict]) -> list[dict]:
    rows = []
    ids = set()
    for item in items:
        key = _id(item.get("ID", item.get("Id")))
        if key in ids or key > 2**53 - 1:
            raise CelloError(_UNAVAILABLE)
        ids.add(key)
        rows.append(
            {
                "index": key,
                "date": _document_date(item.get("Date")),
                "amount": _price(item.get("Total", item.get("TotalPrice", item.get("Price")))),
                "paid": _flag(item.get("Paid", item.get("IsPaid"))),
                "available": _safe_url(item.get("Url", item.get("URL")), "invoice"),
            }
        )
    return sorted(rows, key=lambda row: row["date"] or "", reverse=True)


def _activity(rows: list[dict], vehicle: str, kind: int | None = None) -> list[dict]:
    result = []
    for row in rows:
        if kind is not None and _id(row.get("Type")) != kind:
            continue
        car = row.get("CarNumber", row.get("VehicleNumber"))
        if not isinstance(car, str) or not car.strip():
            raise CelloError("לא ניתן לשייך את הרשומה לרכב.")
        if car.strip() != vehicle:
            continue
        item = {
            "start": _timestamp(row.get("DateIn")),
            "location": _text(row.get("Location")) or _text(row.get("ParkingLotName")),
        }
        if kind is not None:
            item.update(end=_timestamp(row.get("DateOut")), amount=_price(row.get("Price")))
        result.append(item)
    return sorted(result, key=lambda row: row["start"] or "", reverse=True)


def _toll_status(cars: list[dict], vehicle: str) -> tuple[bool, list[dict]]:
    if any(not _text(car.get("CarNumber")) for car in cars):
        raise CelloError("לא ניתן לזהות רכב בשירותי האגרה.")
    selected = [car for car in cars if _text(car.get("CarNumber")) == vehicle]
    if len(selected) > 1:
        raise CelloError("נמצאה יותר מרשומת אגרה אחת לרכב.")
    if not selected:
        return False, []
    names = (
        ("Road6StatusDesc", "כביש 6"),
        ("Road6GeneralStatusDesc", "כביש 6 צפון"),
        ("FastLaneStatusDesc", "הנתיב המהיר"),
    )
    return True, [
        {"name": label, "status": desc} for k, label in names if (desc := _text(selected[0].get(k)))
    ]


async def _optional(fetch, transform):
    """One unavailable service must not look like zero transactions or hide other results."""
    try:
        return transform(await fetch)
    except AuthError:
        raise
    except (CelloError, OSError, TimeoutError):
        return None


async def account_report(client: CelloClient, vehicle: str, month: str) -> dict:
    year, number = period(month)
    statement, invoices, active, tolls, subscriptions, settings = await asyncio.gather(
        _optional(_statement(client, year, number), lambda doc: doc),
        _optional(_invoices(client, year), _invoice_rows),
        _optional(
            client._request("App/GetStatus", fresh=True),
            lambda doc: _activity(_rows(doc, "ActiveParkingLotSessions"), vehicle),
        ),
        _optional(
            client._request("TollRoads/GetCars", fresh=True),
            lambda doc: _toll_status(_rows(doc, "Cars"), vehicle),
        ),
        _optional(
            client._request("ParkingLotSubscriptions/GetExistingSubscriptions", fresh=True),
            lambda doc: len(_rows(doc, "Subscriptions")),
        ),
        _optional(
            client._request("AccountSettings/GetServices", fresh=True), lambda doc: doc.get("Settings")
        ),
    )
    settings = settings if isinstance(settings, dict) else {}
    result = {
        "lots": None,
        "tolls": None,
        "active_lots": active,
        "toll_registered": tolls[0] if tolls else None,
        "roads": tolls[1] if tolls else None,
        "lot_subscriptions": subscriptions,
        "lot_service": _flag(settings.get("ParkingLotsService")),
        "fast_lane_service": _flag(settings.get("FastLaneServices")),
        "invoices": invoices,
        "pdf": _safe_url((statement or {}).get("PDF"), "report"),
    }
    for key, kind in (("lots", 2), ("tolls", 3)):
        try:
            result[key] = _activity(_rows(statement or {}, "List"), vehicle, kind)
        except CelloError:
            pass
    return result


async def search_lots(client: CelloClient, query: str) -> dict:
    query = query.strip()
    if not 2 <= len(query) <= 64 or not query.isprintable():
        raise CelloError("יש להזין 2 עד 64 תווים לחיפוש חניון.")
    doc = await client._request(
        "ParkingLot/Search", params={"freeText": query, "offset": 0, "limit": 20}, fresh=True
    )
    lots = [
        {
            "name": _text(row.get("Name")),
            "address": _text(row.get("Address")),
            "status": _text(row.get("Status")),
            "subscriptions": _flag(row.get("HasSubscriptions")),
            "auto_approval": _flag(row.get("AutoApprovalPaymentSupported")),
        }
        for row in _rows(doc, "ParkingLots")[:20]
    ]
    return {"lots": lots, "total": _id(doc.get("TotalCount", len(lots)))}


async def download_document(client: CelloClient, month: str, kind: str, index: int | None = None) -> dict:
    """Resolve the document again in this account. Never forward credentials or follow redirects."""
    year, number = period(month)
    if kind == "report" and index is None:
        url = (await _statement(client, year, number)).get("PDF")
    elif kind == "invoice" and type(index) is int and 0 <= index < 2**53:
        items = await _invoices(client, year)
        rows = [item for item in items if _id(item.get("ID", item.get("Id"))) == index]
        if len(rows) != 1:
            raise CelloError(_UNAVAILABLE)
        url = rows[0].get("Url", rows[0].get("URL"))
    else:
        raise CelloError(_UNAVAILABLE)
    if not _safe_url(url, kind):
        raise CelloError(_UNAVAILABLE)
    data = bytearray()
    try:
        async with client.session.get(
            url, allow_redirects=False, timeout=ClientTimeout(total=15), headers={"Accept": "application/pdf"}
        ) as response:
            if response.status != 200 or response.content_type not in (
                "application/pdf",
                "application/octet-stream",
            ):
                raise CelloError(_UNAVAILABLE)
            async for chunk in response.content.iter_chunked(32768):
                if len(data) + len(chunk) > MAX_PDF:
                    raise CelloError("המסמך גדול מדי. יש להוריד אותו ישירות מ־Cello.")
                data.extend(chunk)
    except (ClientError, TimeoutError, OSError, ValueError):
        raise CelloError(_UNAVAILABLE) from None
    if not data.startswith(b"%PDF-") or b"%%EOF" not in data[-1024:]:
        raise CelloError(_UNAVAILABLE)
    return {"pdf": base64.b64encode(data).decode("ascii")}
