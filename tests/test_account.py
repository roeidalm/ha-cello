"""Synthetic read-only responses. No live requests or real documents."""

import base64
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import ClientConnectionError

from custom_components.cello.account import (
    MAX_PDF,
    account_report,
    download_document,
    period,
    search_lots,
)
from custom_components.cello.api import AuthError, CelloError

CAR = "00000001"
MONTH = "2024-05"
PDF = b"%PDF-1.4\nsynthetic document\n%%EOF"
URL = "https://backoffice.cellopark-il.com/Reports/ParkingHistoryPDFHtml?key=sample"
ROW = {
    "CarNumber": CAR,
    "Location": "Example",
    "DateIn": "10-05-2024 09:00:00",
    "DateOut": "10-05-2024 10:00:00",
    "DriverName": "private value",
    "PhoneNumber": "private value",
    "Price": 12,
}
INVOICE = {"Date": "13-05-2024", "Total": 45.55, "Paid": True, "ID": 6, "URL": URL}


@pytest.fixture
def client():
    data = {
        "Info/GetTransactionReport": {
            "PDF": URL,
            "List": [
                dict(ROW, Type=1),
                dict(ROW, Type=2),
                dict(ROW, Type=3, Price=3),
                dict(ROW, Type=3, CarNumber="00000002", Location="not-this-car"),
            ],
        },
        "Info/GetInvoices": {"List": [INVOICE.copy()]},
        "App/GetStatus": {"ActiveParkingLotSessions": [dict(ROW)]},
        "ParkingLotSubscriptions/GetExistingSubscriptions": {"Subscriptions": [{}]},
        "TollRoads/GetCars": {"Cars": [{"CarNumber": CAR, "FastLaneStatusDesc": "example"}]},
        "AccountSettings/GetServices": {"Settings": {"ParkingLotsService": True, "FastLaneServices": False}},
        "ParkingLot/Search": {
            "ParkingLots": [{"Name": "example", "Address": "street", "AutoApprovalPaymentSupported": True}],
            "TotalCount": 1,
        },
    }

    async def fetch(route, *, params=None, fresh=False):
        assert fresh
        result = data[route]
        if isinstance(result, Exception):
            raise result
        return result

    async def chunks(size):
        for pos in range(0, len(c.payload), size):
            yield c.payload[pos : pos + size]

    c = Mock(data=data, payload=PDF)
    c._request = AsyncMock(side_effect=fetch)
    c.response.status, c.response.content_type = 200, "application/pdf"
    c.response.content.iter_chunked = chunks
    c.session.get.return_value.__aenter__ = AsyncMock(return_value=c.response)
    c.session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    return c


async def test_lots_tolls_invoices_separated_by_vehicle_and_scrubbed(client):
    data = await account_report(client, CAR, MONTH)
    assert data["lot_service"] and data["lot_subscriptions"] == 1
    assert data["toll_registered"] is True and data["fast_lane_service"] is False
    assert data["roads"] == [{"name": "הנתיב המהיר", "status": "example"}]
    assert [entry["amount"] for entry in data["lots"]] == [12]
    assert [entry["amount"] for entry in data["tolls"]] == [3]
    assert data["active_lots"][0]["start"].startswith("2024-05-10T09")
    assert data["invoices"] == [
        {"index": 6, "date": "2024-05-13", "paid": True, "amount": 45.55, "available": True}
    ]
    assert data["pdf"]
    for private in (CAR, URL, "not-this-car", "private value", "DriverName", "PhoneNumber"):
        assert private not in str(data)
    client.session.get.assert_not_called()
    client.change.assert_not_called()


async def test_agreement_with_the_toll_registration_screen(client):
    client.data["TollRoads/GetCars"]["Cars"][0].update(
        Road6StatusDesc="north", Road6GeneralStatusDesc="general"
    )
    report = await account_report(client, CAR, MONTH)
    assert report["roads"][:2] == [
        {"name": "כביש 6", "status": "general"},
        {"name": "כביש 6 צפון", "status": "north"},
    ]


async def test_missing_data_unlike_empty_lists_and_expired_auth(client):
    client.data["Info/GetInvoices"] = {"List": []}
    client.data["TollRoads/GetCars"] = {"Cars": []}
    client.data["ParkingLotSubscriptions/GetExistingSubscriptions"] = CelloError()
    client.data["App/GetStatus"] = {"ActiveParkingLotSessions": [{}]}
    client.data["Info/GetTransactionReport"] = TimeoutError()
    data = await account_report(client, CAR, MONTH)
    assert data["lots"] is data["tolls"] is data["active_lots"] is data["lot_subscriptions"] is None
    assert data["invoices"] == [] and data["toll_registered"] is False and not data["pdf"]
    client.data["Info/GetInvoices"] = AuthError()
    with pytest.raises(AuthError):
        await account_report(client, CAR, MONTH)


@pytest.mark.parametrize("month", ["2001-2", "2026-13", "2024-00", "1999-05", "2099-01", "2000-01 ", ""])
def test_invalid_statements(month):
    with pytest.raises(CelloError):
        period(month)


async def test_search_reads_only_explicit_query(client):
    for invalid in ("a", "a" * 65, " \t ", "ab\ncd"):
        with pytest.raises(CelloError):
            await search_lots(client, invalid)
    client._request.assert_not_called()
    result = await search_lots(client, "  example  ")
    assert result["total"] == 1 and result["lots"][0]["auto_approval"] is True
    client._request.assert_awaited_once_with(
        "ParkingLot/Search", params={"freeText": "example", "offset": 0, "limit": 20}, fresh=True
    )


@pytest.mark.parametrize("kind,index", [("report", None), ("invoice", 6)])
async def test_download_only_from_account_no_auth_forwarding(client, kind, index):
    assert await download_document(client, MONTH, kind, index) == {"pdf": base64.b64encode(PDF).decode()}
    args, kw = client.session.get.call_args
    assert (
        args == (URL,) and kw["allow_redirects"] is False and kw["headers"] == {"Accept": "application/pdf"}
    )
    client.change.assert_not_called()


@pytest.mark.parametrize("kind,index", [("invoice", 5), ("invoice", None), ("report", 6), ("send", 6)])
async def test_reject_wrong_document(client, kind, index):
    with pytest.raises(CelloError):
        await download_document(client, MONTH, kind, index)
    client.session.get.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        None,
        "https://example.org/file",
        "http://backoffice.cellopark-il.com/f",
        "https://@backoffice.cellopark-il.com/f",
        URL + "#fragment",
        URL + "\n",
        URL.replace(".com/", ".com.example.org/"),
        URL.replace(".com/", ".com:80/"),
        "https://[",
    ],
)
async def test_never_fetch_untrusted_or_malformed_link(client, url):
    client.data["Info/GetInvoices"]["List"][0]["URL"] = url
    client.data["Info/GetTransactionReport"]["PDF"] = url
    for kind, index in (("report", None), ("invoice", 6)):
        with pytest.raises(CelloError):
            await download_document(client, MONTH, kind, index)
    client.session.get.assert_not_called()


@pytest.mark.parametrize("bad", [b"html", PDF[:-9], b"%PDF-" + b" " * MAX_PDF + b"%%EOF"])
async def test_reject_non_pdf_truncated_and_oversized(client, bad):
    client.payload = bad
    with pytest.raises(CelloError):
        await download_document(client, MONTH, "report")


async def test_redirect_error_and_private_link_never_disclosed(client):
    client.response.status = 302
    with pytest.raises(CelloError):
        await download_document(client, MONTH, "report")
    client.session.get.side_effect = ClientConnectionError(URL)
    with pytest.raises(CelloError) as exc:
        await download_document(client, MONTH, "report")
    assert URL not in str(exc.value) and exc.value.__suppress_context__
