"""Synthetic vehicle contracts. Both the host and all HTTP responses are fake."""

import aiohttp
import pytest
from aioresponses import aioresponses

from custom_components.cello.api import AuthError, CelloClient, CelloError
from custom_components.cello.vehicles_api import (
    change_vehicle,
    list_vehicles,
    normalize_nickname,
    normalize_vehicle,
    parse_vehicles,
)

HOST = "https://cello.invalid/"
URL = HOST + "Car"
FIRST = "00000001"
SECOND = "00000002"
CAR = {
    "Number": FIRST,
    "RowNumber": 3,
    "Nickname": "דוגמה",
    "CityID": 2,
    "PermitDescription": "",
    "State": None,
    "BTName": "synthetic device",
    "EnableParkingLotMessage": True,
    "FuelType": "ELECTRIC",
}
ANOTHER = {"Number": SECOND, "RowNumber": 4, "Nickname": "בדיקה"}
PENDING = {"Id": 9, "NewCar": SECOND, "ReplacingCar": FIRST}


def account(*cars, pending=()):
    return {"Status": 200, "Cars": list(cars), "PendingCars": list(pending)}


@pytest.fixture
def http(monkeypatch):
    monkeypatch.setattr("custom_components.cello.api.BASE_URL", HOST)
    with aioresponses() as mock:
        yield mock


@pytest.fixture
async def client(http):
    async with aiohttp.ClientSession() as session:
        yield CelloClient(session, token="fake", app_key="fake")


def calls(http):
    return [(method, str(url), req.kwargs) for (method, url), reqs in http.requests.items() for req in reqs]


def test_validation():
    assert normalize_vehicle(" 00-000-001 ") == FIRST
    assert normalize_vehicle("00 001") == "00001"
    assert normalize_nickname(" בדיקה ") == "בדיקה"
    assert normalize_nickname("") == ""
    for invalid in (None, 12345, "", "1234", "000000000", "00A01", "٠١٢٣٤", "00001\n", "00--001"):
        with pytest.raises(CelloError):
            normalize_vehicle(invalid)
    for invalid in (None, 12345, "a" * 33, "x\n", "x\u202e"):
        with pytest.raises(CelloError):
            normalize_nickname(invalid)


async def test_read_separates_pending_and_never_exposes_extra_metadata(client, http):
    http.get(URL, payload=account(CAR, pending=[PENDING]))
    assert await client.vehicles() == [FIRST]
    assert client.catalog == {
        "vehicles": [{"vehicle": FIRST, "nickname": "דוגמה"}],
        "pending": [{"vehicle": SECOND, "nickname": "", "replacing_vehicle": FIRST, "request_id": 9}],
    }
    assert calls(http)[0][2]["headers"]["Cache-Control"] == "no-cache"
    http.get(URL, payload=account())
    assert await list_vehicles(client) == {"vehicles": [], "pending": []}


@pytest.mark.parametrize(
    ("action", "name", "before", "after", "method", "body"),
    [
        (
            "add",
            "דוגמה",
            account(),
            account(CAR),
            "POST",
            {"Number": FIRST, "RowNumber": 0, "Nickname": "דוגמה"},
        ),
        (
            "rename",
            "",
            account(CAR, ANOTHER),
            account(ANOTHER, {**CAR, "Nickname": None}),
            "PUT",
            {"Number": FIRST, "RowNumber": 3, "Nickname": "", "CityID": 2, "PermitDescription": ""},
        ),
        ("delete", "", account(CAR), account(), "DELETE", None),
    ],
)
async def test_single_mutation_between_two_fresh_reads(
    client, http, action, name, before, after, method, body
):
    url = URL if action == "add" else f"{URL}?carNumber={FIRST}"
    http.get(URL, payload=before)
    http.add(url, method=method, payload={"Status": 200})
    http.get(URL, payload=after)
    actual = await change_vehicle(client, action, FIRST, name, expected=parse_vehicles(before))
    assert actual == parse_vehicles(after)
    reads = [kw for m, _, kw in calls(http) if m == "GET"]
    assert len(reads) == 2 and all(r["headers"]["Cache-Control"] == "no-cache" for r in reads)
    writes = [(m, path, kw["json"]) for m, path, kw in calls(http) if m != "GET"]
    assert writes == [(method, url, body)]
    assert all(not kw["allow_redirects"] and kw["headers"]["Authorization"] for _, _, kw in calls(http))


@pytest.mark.parametrize(
    ("doc", "action", "name"),
    [
        (account(CAR), "add", ""),
        (account(), "rename", "חדש"),
        (account(), "delete", ""),
        (account(CAR), "rename", CAR["Nickname"]),
        (account(CAR, CAR), "delete", ""),
        (account(CAR, pending=[PENDING]), "delete", ""),
        (account(pending=[{"Id": 1, "NewCar": FIRST}]), "add", ""),
        (account(CAR, pending=[{"Id": 2}]), "rename", "חדש"),
        ({"Status": 200, "Cars": [CAR]}, "delete", ""),
        (account({**CAR, "RowNumber": None}), "rename", "חדש"),
    ],
)
async def test_invalid_preflight_cannot_write(client, http, doc, action, name):
    http.get(URL, payload=doc)
    with pytest.raises(CelloError):
        await change_vehicle(client, action, FIRST, name)
    assert [m for m, _, _ in calls(http)] == ["GET"]


async def test_stale_review_blocks_change(client, http):
    http.get(URL, payload=account(CAR, ANOTHER))
    with pytest.raises(CelloError, match="changed"):
        await change_vehicle(client, "delete", FIRST, expected=parse_vehicles(account(CAR)))
    assert [m for m, _, _ in calls(http)] == ["GET"]


@pytest.mark.parametrize(
    "after",
    [
        account(CAR, ANOTHER),
        account({**CAR, "Nickname": "חדש"}),
        account({**CAR, "Nickname": "חדש", "BTName": None}, ANOTHER),
        account({**CAR, "Nickname": "חדש"}, {**ANOTHER, "Nickname": ""}),
        account({**CAR, "Nickname": "חדש"}, ANOTHER, pending=[PENDING]),
        {"Status": 200, "Cars": None},
    ],
)
async def test_success_response_alone_cannot_confirm_a_change(client, http, after):
    http.get(URL, payload=account(CAR, ANOTHER))
    http.put(f"{URL}?carNumber={FIRST}", payload={"Status": 200})
    http.get(URL, payload=after)
    with pytest.raises(CelloError, match="Could not verify"):
        await change_vehicle(client, "rename", FIRST, "חדש")
    assert [m for m, _, _ in calls(http)].count("PUT") == 1


async def test_provider_rejection_never_retries_or_requests_business_approval(client, http):
    http.get(URL, payload=account())
    http.post(URL, payload={"Status": 409, "Message": FIRST})
    http.get(URL, payload=account())
    with pytest.raises(CelloError, match="409") as err:
        await change_vehicle(client, "add", FIRST)
    assert FIRST not in str(err.value)
    assert sorted(m for m, _, _ in calls(http)) == ["GET", "GET", "POST"]


async def test_auth_failure_is_not_hidden(client, http):
    http.get(URL, payload=account(CAR))
    http.delete(f"{URL}?carNumber={FIRST}", status=401)
    with pytest.raises(AuthError):
        await change_vehicle(client, "delete", FIRST)
    assert sorted(m for m, _, _ in calls(http)) == ["DELETE", "GET"]


async def test_expired_approval_after_fresh_read_sends_nothing(client, http):
    http.get(URL, payload=account(CAR))

    def expire():
        assert len(calls(http)) == 1
        raise CelloError("Expired review")

    with pytest.raises(CelloError, match="Expired review"):
        await change_vehicle(client, "delete", FIRST, before_send=expire)
    assert [m for m, _, _ in calls(http)] == ["GET"]


async def test_pending_add_never_registers_or_contacts_an_approver(client, http):
    http.get(URL, payload=account(CAR))
    http.post(URL, payload={"Status": 200})
    http.get(URL, payload=account(CAR, pending=[{"Id": 1, "NewCar": SECOND}]))
    result = await change_vehicle(client, "add", SECOND)
    assert [car["vehicle"] for car in result["vehicles"]] == [FIRST]
    assert [car["vehicle"] for car in result["pending"]] == [SECOND]
    assert [(m, url) for m, url, _ in calls(http) if m != "GET"] == [("POST", URL)]


@pytest.mark.parametrize("pending", [[], [PENDING], [{"Id": 2, "NewCar": FIRST}]])
async def test_unexpected_add_result_is_not_confirmation(client, http, pending):
    http.get(URL, payload=account(CAR))
    http.post(URL, payload={"Status": 200})
    http.get(URL, payload=account(CAR, pending=pending))
    with pytest.raises(CelloError, match="Could not verify"):
        await change_vehicle(client, "add", SECOND)


async def test_timeout_followed_by_visible_change_does_not_replay_it(client, http):
    http.get(URL, payload=account(CAR))
    http.delete(f"{URL}?carNumber={FIRST}", exception=TimeoutError())
    http.get(URL, payload=account())
    with pytest.raises(CelloError, match="Could not verify"):
        await change_vehicle(client, "delete", FIRST)
    assert sorted(m for m, _, _ in calls(http)) == ["DELETE", "GET", "GET"]
