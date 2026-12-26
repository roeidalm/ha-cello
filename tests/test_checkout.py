"""Only a direct administrator can submit one current, vehicle-bound Cello offer."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import voluptuous as vol
from homeassistant.core import CoreState
from homeassistant.exceptions import ServiceValidationError

from custom_components.cello import checkout
from custom_components.cello.api import AuthError, CelloError
from custom_components.cello.checkout_models import Item, Offer
from custom_components.cello.dashboard_services import handle_dashboard

CAR, OTHER = "00000444", "00000445"
USER, SECOND = "alice", "bob"
FEE = Offer(
    "lot_purchase",
    "רכישה",
    "חניון",
    "כרטיסייה",
    40.0,
    {"vehicles": (CAR,), "plan": 19, "private": "internal"},
    "פעם אחת",
    "https://www.cello-app.com/pl_sub/",
)


def call(service, owner=USER, vehicle=CAR, **fields):
    return SimpleNamespace(
        service=service,
        context=SimpleNamespace(user_id=owner, parent_id=None),
        data={"vehicle": vehicle, **fields},
    )


@pytest.fixture
def c(monkeypatch):
    runtime = Mock(vehicles=[CAR, OTHER], vehicle_choices=[CAR, OTHER], last_update_success=True)
    runtime._changing = set()
    runtime.hass.state = CoreState.running
    runtime.hass.auth.async_get_user = AsyncMock(return_value=Mock(is_admin=True, is_active=True))
    runtime.client._request = AsyncMock(
        return_value={"Cars": [{"Number": CAR}, {"Number": OTHER}], "PendingCars": []}
    )
    runtime.journal.failed = AsyncMock()
    runtime.checkout = checkout.Checkout(runtime)
    runtime.get = AsyncMock(return_value=[Item("lot", "details", (FEE,))])
    runtime.submit = AsyncMock(return_value=True)
    monkeypatch.setattr(checkout.lot_subscriptions, "options", runtime.get)
    monkeypatch.setattr(checkout.lot_subscriptions, "execute", runtime.submit)
    runtime.time = 5
    monkeypatch.setattr(checkout, "monotonic", lambda: runtime.time)
    return runtime


async def listing(c, owner=USER):
    return await handle_dashboard(c, call("checkout_options", owner, section="subscriptions"))


async def review(c, owner=USER):
    rows = await listing(c, owner)
    option = rows["items"][0]["offers"][0]
    assert "internal" not in str(rows) and "payload" not in option
    args = call("request_checkout", owner, option_id=option["option_id"])
    result = await handle_dashboard(c, args)
    assert set(result) == set(FEE.public()) | {"checkout_id", "vehicle", "section", "expires_in"}
    assert "internal" not in repr(result) and result["amount"] == 40
    assert result["expires_in"] == 90 and len(result["checkout_id"]) == 32
    return call("confirm_checkout", owner, checkout_id=result["checkout_id"], confirm=True, accept_terms=True)


async def denied(c, request):
    with pytest.raises((ServiceValidationError, CelloError)):
        await c.checkout.action(request)
    c.submit.assert_not_called()


@pytest.mark.parametrize(
    "change",
    [
        {"plan": 123},
        {"amount": 0},
        {"payload": {}},
        {"terms": "different"},
        {"accept_terms": False},
        {"accept_terms": 1},
        {"confirm": False},
        {"checkout_id": "a" * 31},
    ],
)
def test_service_never_takes_provider_parameters(change):
    schema = vol.Schema(checkout.CHECKOUT_SERVICES["confirm_checkout"])
    data = {"vehicle": CAR, "checkout_id": "a" * 32, "confirm": True, "accept_terms": True}
    assert schema(data)
    with pytest.raises(vol.Invalid):
        schema(data | change)


@pytest.mark.parametrize("wrong", ["owner", "vehicle", "id", "consent", "indirect", "other_account"])
async def test_approval_bound_to_identity_and_consent(c, wrong):
    confirm = await review(c)
    args = call("confirm_checkout")
    args.data.update(confirm.data)
    if wrong == "owner":
        args.context.user_id = SECOND
    elif wrong == "vehicle":
        args.data["vehicle"] = OTHER
    elif wrong == "id":
        args.data["checkout_id"] = "b" * 32
    elif wrong == "indirect":
        args.context.parent_id = "parent"
    elif wrong == "other_account":
        with pytest.raises(ServiceValidationError):
            await checkout.Checkout(c).action(args)
        c.submit.assert_not_called()
        return
    else:
        args.data["accept_terms"] = False
    await denied(c, args)
    assert (await handle_dashboard(c, confirm))["verified"]
    c.submit.assert_awaited_once_with(c.client, CAR, FEE)


@pytest.mark.parametrize(
    "problem",
    [
        "loaded",
        "cancelled",
        "closed",
        "expired",
        "stopping",
        "changed_binding",
        "removed",
        "pending",
        "replaced",
        "duplicate",
        "absent",
        "account_unknown",
        "user_revoked",
        "changing",
        "delayed",
    ],
)
async def test_stale_approvals_blocked(c, problem):
    confirm = await review(c)
    cars = c.client._request.return_value
    if problem == "loaded":
        c.last_update_success = False
    elif problem == "closed":
        c.checkout.clear()
    elif problem == "cancelled":
        dismissed = call("cancel_checkout", checkout_id=confirm.data["checkout_id"])
        assert await c.checkout.action(dismissed) == {"cancelled": True}
    elif problem == "expired":
        c.time += 90
    elif problem == "stopping":
        c.hass.state = CoreState.stopping
    elif problem == "changed_binding":
        c.fleet.authorize.side_effect = ServiceValidationError("bound elsewhere")
    elif problem == "removed":
        cars["Cars"] = [{"Number": OTHER}]
    elif problem == "pending":
        cars["PendingCars"] = [{"NewCar": CAR, "Id": 11}]
    elif problem == "replaced":
        cars["PendingCars"] = [{"NewCar": OTHER, "ReplacingCar": CAR, "Id": 12}]
    elif problem == "account_unknown":
        cars.pop("PendingCars")
    elif problem == "duplicate":
        c.get.return_value *= 2
    elif problem == "absent":
        c.get.return_value = []
    elif problem == "user_revoked":
        c.hass.auth.async_get_user.return_value.is_admin = False
    elif problem == "changing":
        c._changing.add(CAR)
    elif problem == "delayed":

        async def delay(*args):
            c.time += 91
            return c.get.return_value

        c.get.side_effect = delay
    await denied(c, confirm)


@pytest.mark.parametrize(
    "change",
    [
        {"title": "new"},
        {"amount": 45.0},
        {"terms": "new"},
        {"terms_url": "https://www.cello-app.com/"},
        {"recurring": "monthly"},
        {"payload": {"plan": 22, "vehicles": (CAR,)}},
        {"action": "cancel"},
    ],
)
async def test_quoted_terms_cannot_change_in_flight(c, change):
    confirm = await review(c)
    c.get.return_value = [Item("lot", "details", (replace(FEE, **change),))]
    await denied(c, confirm)
    c.get.return_value = [Item("lot", "details", (FEE,))]
    await denied(c, confirm)


async def test_shared_membership_authorizes_every_car(c):
    shared = replace(FEE, payload={"vehicles": (CAR, OTHER)})
    c.get.return_value = [Item("lot", "details", (shared,))]
    confirm = await review(c)

    def block_other(vehicle, owner):
        if vehicle == OTHER:
            raise ServiceValidationError("wrong owner")

    c.fleet.authorize.side_effect = block_other
    await denied(c, confirm)
    assert (await listing(c))["items"][0]["offers"] == []


@pytest.mark.parametrize("same_user", [True, False])
async def test_simultaneous_submissions_and_replay(c, same_user):
    a = await review(c)
    b = a if same_user else await review(c, SECOND)
    results = await asyncio.gather(handle_dashboard(c, a), handle_dashboard(c, b), return_exceptions=True)
    assert sum(isinstance(r, ServiceValidationError) for r in results) == 1
    assert sum(isinstance(r, dict) and r["verified"] for r in results) == 1
    c.submit.assert_awaited_once()
    c.journal.record.assert_called_once_with("subscriptions_verified")
    assert not c._changing


@pytest.mark.parametrize("result", [False, None, TimeoutError(), CelloError("private")])
async def test_uncertain_response_is_never_replayed_or_exposed(c, result):
    confirm = await review(c)
    if isinstance(result, Exception):
        c.submit.side_effect = result
    else:
        c.submit.return_value = result
    out = await handle_dashboard(c, confirm)
    assert not out["verified"] and "private" not in str(out)
    assert not c._changing
    c.journal.record.assert_called_once_with("checkout_unknown")
    with pytest.raises(ServiceValidationError):
        await handle_dashboard(c, confirm)
    assert not (await listing(c))["items"][0]["offers"]
    c.submit.assert_awaited_once()


async def test_auth_problem_after_send_requires_reauth_and_invalidates_review(c):
    confirm = await review(c)
    c.submit.side_effect = AuthError("expired")
    from homeassistant.exceptions import HomeAssistantError

    with pytest.raises(HomeAssistantError):
        await handle_dashboard(c, confirm)
    c.journal.failed.assert_awaited_once_with(auth=True)
    c.entry.async_start_reauth.assert_called_once()
    assert not c._changing
    c.journal.record.assert_called_once_with("checkout_unknown")
