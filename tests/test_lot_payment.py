"""Plate-based garage payment using only a synthetic Cello client."""

from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.cello.api import ISRAEL, CelloClient, CelloError
from custom_components.cello.lot_payment import execute, options

CAR, OTHER = "00000012", "00000034"
ACCOUNT, LOT_ID, TX = 53, 25, 407
QUERY = "חניון לדוגמה"
SEARCH = "ParkingLot/Search"
LOOKUP = "ParkingLot/GetByIds"
AUTO = "ParkingLot/GetAutoApprovalParkingLots"
SERVICES = "AccountSettings/GetServices"
APP = "App/GetStatus"
PAY = "ParkingLot/ApprovePayment"
LOT = {
    "ID": LOT_ID,
    "Name": QUERY,
    "Address": "כתובת לדוגמה",
    "ConfirmationType": 9,
    "Status": None,
    "AutoApprovalPaymentSupported": True,
}
BODY = {"ParkingLotID": LOT_ID, "Code": CAR, "CodeType": 9, "Approved": True}


def stamp(minutes=0):
    return (datetime.now(ISRAEL) + timedelta(minutes=minutes)).strftime("%d-%m-%Y %H:%M:%S")


def session(**changes):
    row = {
        "ID": TX,
        "ParkingLotID": LOT_ID,
        "CarNumber": CAR,
        "CustomerID": ACCOUNT,
        "DateIn": stamp(),
        "Status": 1,
    }
    row.update(changes)
    return row


@pytest.fixture
def client():
    c = Mock(spec=CelloClient, customer_id=str(ACCOUNT))
    c.reads = {
        SEARCH: {"ParkingLots": [LOT.copy()], "TotalCount": 1},
        SERVICES: {"Settings": {"ServiceStatus": True, "ParkingLotsService": True}},
        AUTO: {"Data": {}},
        APP: {"ActiveParkingLotSessions": []},
    }
    c.reads[LOOKUP] = c.reads[SEARCH]
    c.reply = {"Status": 200, "TransactionId": TX}
    c.after = {"ActiveParkingLotSessions": [session()]}
    c.writes = []
    c.checked = 0

    async def request(route, *, params=None, body=None, fresh=False):
        if route == PAY or body is not None:
            assert not c.writes, "Never repeat a payment, including after a timeout"
            assert route == PAY and body == BODY and params is None
            assert body["Approved"] is True
            c.writes.append((route, deepcopy(body)))
            response = c.reply
        else:
            assert fresh
            if route == SEARCH:
                assert params == {"freeText": QUERY, "offset": 0, "limit": 20}
            if route == LOOKUP:
                assert params == {"ids": str(LOT_ID)}
            if route == APP and c.writes:
                c.checked += 1
                response = c.after
            else:
                response = c.reads[route]
        if isinstance(response, Exception):
            raise response
        return deepcopy(response)

    c._request = AsyncMock(side_effect=request)
    return c


async def preview(client, query=QUERY):
    items = await options(client, CAR, query)
    assert not client.writes
    return [offer for item in items for offer in item.offers]


async def blocked(client):
    try:
        assert not await preview(client)
    except CelloError:
        pass
    assert not client.writes


async def unconfirmed(client):
    [offer] = await preview(client)
    try:
        assert await execute(client, CAR, offer) is False
    except CelloError:
        pass
    assert client.writes == [(PAY, BODY)]


async def test_requires_explicit_search_and_discloses_variable_payment(client):
    assert not await preview(client, "")
    [offer] = await preview(client)
    assert offer.amount is None
    assert "עמלת ההפעלה" in offer.terms and "תעריף" in offer.recurring
    assert "BASIC" in offer.terms and "1.90 ₪" in offer.terms
    assert LOT["Name"] in offer.title and LOT["Address"] in offer.title
    for private in (CAR, OTHER, "CustomerID", "TransactionId", "payload"):
        assert private not in str(offer.public())
    assert {SEARCH, APP, SERVICES, AUTO} <= {args.args[0] for args in client._request.await_args_list}


async def test_lookalike_lots_and_changed_billing(client):
    [old] = await preview(client)
    client.reads[SERVICES]["Settings"]["BillingProgram"] = 10
    [new] = await preview(client)
    assert old != new
    client.reads[SEARCH]["ParkingLots"].append(dict(LOT, ID=LOT_ID + 1))
    await blocked(client)


@pytest.mark.parametrize("query", ["x", "x" * 65, "xn\nx"])
async def test_invalid_search_never_reaches_lot_catalogue(client, query):
    with pytest.raises(CelloError):
        await preview(client, query)
    assert all(args.args[0] != SEARCH for args in client._request.await_args_list)
    assert not client.writes


async def test_one_approved_plate_payment_and_independent_read_back(client):
    [offer] = await preview(client)
    assert await execute(client, CAR, offer) is True
    assert client.writes == [(PAY, BODY)]
    assert client.checked == 1


async def test_payment_must_not_displace_or_match_another_vehicle_session(client):
    other = session(CarNumber=OTHER, ID=TX + 1)
    client.reads[APP] = {"ActiveParkingLotSessions": [other]}
    client.after = {"ActiveParkingLotSessions": [other, session()]}
    [offer] = await preview(client)
    assert await execute(client, CAR, offer) is True
    assert client.writes == [(PAY, BODY)]


async def test_mismatched_or_incomplete_offer_fails_before_submission(client):
    [offer] = await preview(client)
    for vehicle, changed in (
        (OTHER, offer),
        (CAR, replace(offer, action="other")),
        (CAR, replace(offer, amount=0)),
        (CAR, replace(offer, payload={})),
        (CAR, replace(offer, payload=dict(offer.payload, type=1))),
    ):
        with pytest.raises(CelloError):
            await execute(client, vehicle, changed)
    assert not client.writes


@pytest.mark.parametrize(
    "change",
    [
        {"ID": 0},
        {"ID": True},
        {"Name": ""},
        {"Address": None},
        {"Name": "invalid\nname"},
        {"Status": "closed"},
        {"ConfirmationType": None},
        {"ConfirmationType": "9"},
        {"ConfirmationType": 1},
        {"ConfirmationType": 9.0},
    ],
)
async def test_unsupported_or_malformed_lot_has_no_payment_offer(client, change):
    client.reads[SEARCH]["ParkingLots"][0].update(change)
    await blocked(client)


@pytest.mark.parametrize("lots", [None, [], [None], [LOT, LOT], [LOT, dict(LOT, Name="חניון אחר")]])
async def test_rejects_missing_or_ambiguous_lot(client, lots):
    client.reads[SEARCH] = {"ParkingLots": lots}
    await blocked(client)


@pytest.mark.parametrize(
    ("route", "data"),
    [
        (APP, {}),
        (APP, {"ActiveParkingLotSessions": None}),
        (APP, {"ActiveParkingLotSessions": [{}]}),
        (APP, {"ActiveParkingLotSessions": [session()]}),
        (APP, {"ActiveParkingLotSessions": [session(ParkingLotID=LOT_ID + 1)]}),
        (SERVICES, {}),
        (SERVICES, {"Settings": {"ParkingLotsService": False, "ServiceStatus": True}}),
        (SERVICES, {"Settings": {"ParkingLotsService": True, "ServiceStatus": False}}),
        (SERVICES, {"Settings": {"ParkingLotsService": True, "ServiceStatus": 1}}),
        (AUTO, {}),
        (AUTO, {"Data": None}),
        (AUTO, {"Data": []}),
        (AUTO, {"Data": {CAR: [LOT_ID]}}),
        (AUTO, {"Data": {CAR: "invalid"}}),
        (AUTO, {"Data": {CAR: [True]}}),
        (AUTO, CelloError("unavailable")),
    ],
)
async def test_unavailable_or_conflicting_account_state_blocks_payment(client, route, data):
    client.reads[route] = data
    await blocked(client)


async def test_autoapproval_is_bound_to_the_vehicle_and_lot(client):
    client.reads[AUTO] = {"Data": {CAR: [LOT_ID + 1], OTHER: [LOT_ID]}}
    [offer] = await preview(client)
    assert offer.amount is None


@pytest.mark.parametrize(
    "ack",
    [
        {"Status": 200},
        {"Status": 200, "TransactionId": None},
        {"Status": 200, "TransactionId": False},
        {"Status": 200, "TransactionId": 0},
        {"Status": 200, "TransactionId": TX + 1},
        {"Status": 200, "TransactionId": TX, "ConfirmCode": "sample"},
        TimeoutError(),
        CelloError("declined"),
    ],
)
async def test_new_session_without_matching_acknowledgement_is_not_success(client, ack):
    client.reply = ack
    await unconfirmed(client)


@pytest.mark.parametrize(
    "change",
    [
        {"ID": TX + 1},
        {"ID": None},
        {"CarNumber": OTHER},
        {"CarNumber": None},
        {"CustomerID": ACCOUNT + 1},
        {"CustomerID": None},
        {"ParkingLotID": LOT_ID + 1},
        {"ParkingLotID": None},
        {"DateIn": None},
        {"DateIn": "malformed"},
        {"DateIn": stamp(10)},
        {"Status": None},
        {"Status": True},
        {"Status": "1"},
    ],
)
async def test_read_back_must_match_the_operation_vehicle_account_and_lot(client, change):
    client.after = {"ActiveParkingLotSessions": [session(**change)]}
    await unconfirmed(client)
    assert client.checked


@pytest.mark.parametrize(
    "after",
    [
        {},
        {"ActiveParkingLotSessions": None},
        {"ActiveParkingLotSessions": []},
        {"ActiveParkingLotSessions": [session(), session()]},
        {"ActiveParkingLotSessions": [session(), session(ID=TX + 1)]},
        {"ActiveParkingLotSessions": [session(), session(CarNumber=OTHER)]},
        TimeoutError(),
        CelloError("offline"),
    ],
)
async def test_missing_duplicate_or_unavailable_independent_read_never_replays_charge(client, after):
    client.after = after
    await unconfirmed(client)
    assert client.checked
