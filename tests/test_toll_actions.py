"""Simulated toll actions. No remote calls or changes to account vehicles."""

from dataclasses import replace
from unittest.mock import AsyncMock, Mock, call

import pytest

from custom_components.cello.api import AuthError, CelloClient, CelloError
from custom_components.cello.const import BASE_URL
from custom_components.cello.toll_actions import execute, options

CAR = "00000001"
OTHER = "00000002"
LIST = "TollRoads/GetCars"
SERVICES = "AccountSettings/GetServices"
JOIN = "TollRoads/PostCar"
LEAVE = "TollRoads/DeleteCar"
ENABLED = {"Settings": {"ServiceStatus": True, "FastLaneServices": False}}


def registered(number=CAR, general=3, north=3, fast=3):
    return {
        "CarNumber": number,
        "Road6GeneralStatus": general,
        "Road6Status": north,
        "FastLaneStatus": fast,
    }


def fake(*responses):
    client = Mock(spec=CelloClient)
    client._request = AsyncMock(side_effect=responses)
    return client


async def preview(joining=True):
    client = fake({"Cars": []}, ENABLED) if joining else fake({"Cars": [registered()]})
    [item] = await options(client, CAR)
    [offer] = item.offers
    return offer


async def test_join_requires_consent_to_variable_fees_and_vehicle_is_private():
    other = dict(registered(OTHER), Note="private")
    client = fake({"Cars": [other]}, ENABLED)
    [item] = await options(client, CAR)
    [offer] = item.offers
    assert offer.action == "toll_join"
    assert offer.amount is None
    assert "משתנה" in offer.recurring
    assert "להמתין" in offer.terms and "חמישה" in offer.terms
    assert "אין לרכב מנוי" in offer.terms
    assert offer.terms_url == "https://www.cello-app.com/toll-roads-terms/"
    for value in (CAR, OTHER, "private"):
        assert value not in str((item, offer.public()))
    assert client._request.await_args_list == [call(LIST, fresh=True), call(SERVICES, fresh=True)]


@pytest.mark.parametrize("settings", [None, [], {}, {"ServiceStatus": False}, {"ServiceStatus": 1}])
async def test_disabled_or_unknown_account_does_not_offer_join(settings):
    client = fake({"Cars": []}, {"Settings": settings})
    [item] = await options(client, CAR)
    assert item.offers == ()


async def test_one_service_across_roads_and_no_second_join_while_pending():
    client = fake({"Cars": [registered(general=3, north=2, fast=4)]})
    [item] = await options(client, CAR)
    assert "כביש 6 · רשום" in item.detail
    assert "כביש 6 צפון · ממתין לאישור" in item.detail
    assert "הנתיב המהיר · קיים מנוי עצמאי" in item.detail
    [offer] = item.offers
    assert offer.action == "toll_leave" and offer.amount is None
    assert "בכל הכבישים" in offer.terms
    client._request.assert_awaited_once_with(LIST, fresh=True)


@pytest.mark.parametrize("status", [0, 1, 4, 5, 6])
async def test_existing_unavailable_record_is_read_only(status):
    [item] = await options(fake({"Cars": [registered(CAR, status, status, status)]}), CAR)
    assert not item.offers


@pytest.mark.parametrize(
    "cars",
    [
        None,
        {},
        [None],
        [{}],
        [{"CarNumber": CAR}],
        [registered(), registered()],
        [registered(OTHER), registered(OTHER)],
        [registered(CAR + " ")],
        [registered("12-345")],
        [registered(fast=True)],
        [registered(general=7)],
        [registered(north=-1)],
        [registered(north="3")],
    ],
)
async def test_uncertain_listing_cannot_enable_registration(cars):
    client = fake({"Cars": cars})
    with pytest.raises(CelloError):
        await options(client, CAR)
    client._request.assert_awaited_once_with(LIST, fresh=True)


@pytest.mark.parametrize("joining", [True, False])
async def test_confirmed_operation_has_exactly_one_post_with_json_string_and_fresh_read(joining):
    session = Mock()
    reply = {"Status": 200, "Car": registered()} if joining else {"Status": 200}
    after = {"Status": 200, "Cars": [registered()] if joining else []}
    requests = []
    for value in (reply, after):
        ctx = AsyncMock()
        ctx.__aenter__.return_value = Mock(status=200, json=AsyncMock(return_value=value))
        requests.append(ctx)
    session.request.side_effect = requests
    client = CelloClient(session, app_key="unit-test", token="unit-test")
    assert await execute(client, CAR, await preview(joining))
    write, read = session.request.call_args_list
    assert write.args == ("POST", BASE_URL + (JOIN if joining else LEAVE))
    assert write.kwargs["json"] == CAR and write.kwargs["params"] is None
    assert not write.kwargs["allow_redirects"]
    assert read.args == ("GET", BASE_URL + LIST)
    assert read.kwargs["headers"]["Cache-Control"] == "no-cache"


@pytest.mark.parametrize(
    ("reply", "cars"),
    [
        ({}, [registered()]),
        ({"Car": registered(OTHER)}, [registered()]),
        ({"Car": registered(fast=2)}, [registered()]),
        ({"Car": registered()}, []),
        ({"Car": registered()}, [registered(OTHER)]),
        ({"Car": registered()}, [registered(general=2)]),
        ({"Car": registered()}, [registered(fast=4)]),
        ({"Car": registered()}, [registered(north=6)]),
    ],
)
async def test_join_requires_acknowledgement_and_three_current_registrations(reply, cars):
    client = fake(reply, {"Cars": cars})
    assert not await execute(client, CAR, await preview())
    assert client._request.await_args_list == [call(JOIN, body=CAR), call(LIST, fresh=True)]


async def test_leave_requires_absence_from_fresh_snapshot():
    client = fake({}, {"Cars": [registered(), registered(OTHER)]})
    assert not await execute(client, CAR, await preview(False))
    assert client._request.await_args_list == [call(LEAVE, body=CAR), call(LIST, fresh=True)]


@pytest.mark.parametrize("joining", [True, False])
@pytest.mark.parametrize("confirmation", ["extra", "", 0])
async def test_additional_confirmation_is_never_accepted_or_replayed(joining, confirmation):
    reply = {"ConfirmCode": confirmation}
    if joining:
        reply["Car"] = registered()
    client = fake(reply, {"Cars": [registered()] if joining else []})
    assert await execute(client, CAR, await preview(joining)) is False
    assert client._request.await_args_list == [
        call(JOIN if joining else LEAVE, body=CAR),
        call(LIST, fresh=True),
    ]


@pytest.mark.parametrize("keep_other", [True, False])
async def test_removal_is_verified_only_if_other_enrolments_remain(keep_other):
    client = fake(
        {"Cars": [registered(), registered(OTHER)]},
        {},
        {"Cars": [registered(OTHER)] if keep_other else []},
    )
    [item] = await options(client, CAR)
    [offer] = item.offers
    assert OTHER not in str(offer.public())
    assert await execute(client, CAR, offer) is keep_other
    assert client._request.await_args_list == [
        call(LIST, fresh=True),
        call(LEAVE, body=CAR),
        call(LIST, fresh=True),
    ]


@pytest.mark.parametrize("joining", [True, False])
@pytest.mark.parametrize("error", [TimeoutError(), CelloError("failed")])
async def test_uncertain_operation_is_not_replayed_or_accepted(joining, error):
    client = fake(error, {"Cars": [registered()] if joining else []})
    assert not await execute(client, CAR, await preview(joining))
    assert client._request.await_args_list == [
        call(JOIN if joining else LEAVE, body=CAR),
        call(LIST, fresh=True),
    ]


async def test_only_an_exact_vehicle_bound_offer_can_be_submitted():
    client = fake()
    offer = await preview()
    for vehicle, proposal in (
        (OTHER, offer),
        (CAR, replace(offer, action="toll_leave")),
        (CAR, replace(offer, amount=0)),
        (CAR, replace(offer, terms="changed")),
        (CAR, replace(offer, payload={"vehicle": CAR, "codes": [3, 3, 3]})),
    ):
        with pytest.raises(CelloError):
            await execute(client, vehicle, proposal)
    with pytest.raises(CelloError):
        await options(client, CAR, "unexpected query")
    client._request.assert_not_called()


async def test_unauthorized_verification_is_not_successful():
    client = fake({"Car": registered()}, AuthError())
    with pytest.raises(AuthError):
        await execute(client, CAR, await preview())
    assert client._request.await_count == 2
