"""Cello's selected-lot ticket flow with a strict offline account and synthetic scans."""

from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock, Mock, call

import pytest

from custom_components.cello.api import ISRAEL, CelloClient, CelloError
from custom_components.cello.lot_payment import execute, options

CAR, OTHER = "00000073", "00000074"
ACCOUNT, TX = 21, 230
QR, BAR = "https://scan.example.invalid/p/0004?t=a%2Fb+01&b=%2B#x", "00000123456789"
STATUS, PAY = "App/GetStatus", "ParkingLot/ApprovePayment"
SEARCH, AUTO = "ParkingLot/Search", "ParkingLot/GetAutoApprovalParkingLots"
QUERY = "חניון בדיקה"


def lot(key, method):
    return {"ID": key, "Name": QUERY, "Address": f"כתובת {key}", "ConfirmationType": method}


def session(lot_id, **changes):
    return {
        "ID": TX,
        "ParkingLotID": lot_id,
        "CustomerID": ACCOUNT,
        "CarNumber": CAR,
        "Status": 1,
        "DateIn": datetime.now(ISRAEL).strftime("%d-%m-%Y %H:%M:%S"),
    } | changes


@pytest.fixture
def client():
    c = Mock(spec=CelloClient, customer_id=str(ACCOUNT))
    c.lots = [lot(42, 7), lot(45, 4), lot(43, 3), lot(46, 9)]
    c.active = []
    c.automatic = {}
    c.reply = {"Status": 200, "TransactionId": TX}
    c.charges = []

    async def request(route, *, body=None, params=None, fresh=False):
        if route == PAY:
            assert not c.charges and params is None
            assert body["Approved"] is True
            c.charges.append(body.copy())
            if isinstance(c.reply, Exception):
                raise c.reply
            return c.reply
        # Generic CheckScannedData and ProcessTicketImage can themselves approve a payment.
        assert fresh and body is None
        if route == STATUS:
            return {"ActiveParkingLotSessions": c.active}
        if route == AUTO:
            return {"Data": c.automatic}
        if route == "AccountSettings/GetServices":
            return {"Settings": {"ServiceStatus": True, "ParkingLotsService": True}}
        assert route == SEARCH and params == {"freeText": QUERY, "offset": 0, "limit": 20}
        return {"ParkingLots": c.lots}

    c._request = AsyncMock(side_effect=request)
    return c


async def preview(client):
    items = await options(client, CAR, QUERY)
    assert not client.charges
    return [offer for item in items for offer in item.offers]


async def test_mixed_lots_expose_only_their_supported_scan_method(client):
    client.lots.extend([lot(47, "7"), lot(48, 3.0), lot(49, True)])
    offers = await preview(client)
    assert [(o.payload["lot"], o.action, o.public().get("ticket_type")) for o in offers] == [
        (42, "lot_barcode", "barcode"),
        (43, "lot_qr", "qr"),
        (46, "lot_payment", None),
    ]
    for offer in offers[:2]:
        assert offer.amount is None and "כרטיס" in offer.terms
        assert CAR not in repr(offer.public()) and "payload" not in offer.public()


async def test_active_and_automatic_approvals_block_duplicate_ticket_payment(client):
    client.active = [session(42)]
    assert await preview(client) == []
    client.active = [session(42, CarNumber=OTHER)]
    client.automatic = {CAR: [42, 46], OTHER: [43]}
    [offer] = await preview(client)
    assert offer.action == "lot_qr" and offer.payload["lot"] == 43


@pytest.mark.parametrize(
    ("action", "key", "method", "scan"),
    [("lot_barcode", 42, 7, BAR), ("lot_qr", 43, 3, QR)],
)
async def test_approve_literal_scan_once_then_verify_fresh_session(client, action, key, method, scan):
    offer = next(o for o in await preview(client) if o.action == action)
    client._request.reset_mock()
    client.active = [session(key, CarNumber=OTHER, ID=TX + 1), session(key)]
    assert await execute(client, CAR, offer, ticket_code=scan) is True
    body = {"ParkingLotID": key, "Code": scan, "CodeType": method, "Approved": True}
    assert client.charges == [body]
    assert client._request.await_args_list == [call(PAY, body=body), call(STATUS, fresh=True)]


@pytest.mark.parametrize(
    "scan",
    [None, False, 12345, b"1234", "", "123", "0" * 513, " 1234", "1234 ", "a\nbcd", "a\x00bcd", "a\u202ebcd"],
)
async def test_invalid_ticket_never_reaches_provider(client, scan):
    barcode, qr, _ = await preview(client)
    client._request.reset_mock()
    for offer in (barcode, qr):
        with pytest.raises(CelloError):
            await execute(client, CAR, offer, ticket_code=scan)
    client._request.assert_not_called()


async def test_cannot_swap_method_plate_vehicle_or_amount_before_charge(client):
    barcode, qr, plate = await preview(client)
    client._request.reset_mock()
    for car, offer in (
        (CAR, plate),
        (OTHER, barcode),
        (CAR, replace(barcode, amount=0)),
        (CAR, replace(barcode, action=qr.action)),
        (CAR, replace(qr, action=barcode.action)),
        (CAR, replace(barcode, payload=barcode.payload | {"type": 4})),
        (CAR, replace(barcode, payload=barcode.payload | {"type": 7.0})),
        (CAR, replace(barcode, payload=barcode.payload | {"lot": 0})),
    ):
        with pytest.raises(CelloError):
            await execute(client, car, offer, ticket_code=BAR)
    client._request.assert_not_called()


@pytest.mark.parametrize(
    "reply",
    [
        TimeoutError(),
        CelloError("Cello request rejected (status 404)"),
        {"Status": 200},
        {"TransactionID": TX},
        {"TransactionId": TX + 1},
        {"TransactionId": TX, "ConfirmCode": "challenge"},
    ],
)
async def test_no_retry_or_guessed_entry_time_on_ambiguous_barcode_result(client, reply):
    barcode, *_ = await preview(client)
    client.reply = reply
    client.active = [session(42)]
    try:
        assert await execute(client, CAR, barcode, ticket_code=BAR) is False
    except CelloError:
        pass
    assert client.charges == [{"ParkingLotID": 42, "Code": BAR, "CodeType": 7, "Approved": True}]
    client._request.assert_awaited_with(STATUS, fresh=True)


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [session(42)],
        [session(43, CarNumber=OTHER)],
        [session(43, CarNumber=None)],
        [session(43, CustomerID=ACCOUNT + 1)],
        [session(43), session(42, ID=TX + 1)],
        [session(43, CarNumber=OTHER), session(43, ID=TX + 1)],
    ],
)
async def test_qr_ack_requires_one_matching_transaction_for_vehicle_and_lot(client, rows):
    _, qr, _ = await preview(client)
    client.active = rows
    try:
        assert await execute(client, CAR, qr, ticket_code=QR) is False
    except CelloError:
        pass
    assert len(client.charges) == 1
    client._request.assert_awaited_with(STATUS, fresh=True)
