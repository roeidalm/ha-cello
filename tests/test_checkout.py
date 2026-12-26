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


RENEWAL = replace(
    FEE,
    action="lot_auto_on",
    amount=None,
    recurring="מחיר עדכני כולל עמלה 45.00 ₪",
    payload={"vehicles": (CAR, OTHER), "plan": 19, "renew": True},
)
TICKET = "000-sample-admission-3198"


async def renewal_review(c):
    c.get.return_value = [Item("lot", "details", (RENEWAL,))]
    option = (await listing(c))["items"][0]["offers"][0]
    assert option["auto_renewal"] is True and option["amount"] is None
    data = await handle_dashboard(c, call("request_checkout", option_id=option["option_id"]))
    assert data["auto_renewal"] is True and data["recurring"] == RENEWAL.recurring
    c.submit.assert_not_called()
    return call(
        "confirm_checkout",
        checkout_id=data["checkout_id"],
        confirm=True,
        accept_terms=True,
        accept_renewal=True,
    )


@pytest.mark.parametrize("value", [None, False, 1, "true"])
async def test_recurring_billing_requires_separate_explicit_consent(c, value):
    confirm = await renewal_review(c)
    schema = vol.Schema(checkout.CHECKOUT_SERVICES["confirm_checkout"])
    assert schema(confirm.data)
    if value is None:
        confirm.data.pop("accept_renewal")
    else:
        confirm.data["accept_renewal"] = value
        with pytest.raises(vol.Invalid):
            schema(confirm.data)
    await denied(c, confirm)
    # Adding an approval after a rejected confirmation must not resurrect the old review.
    confirm.data["accept_renewal"] = True
    await denied(c, confirm)


async def test_recurring_approval_confirms_only_once_for_current_terms(c):
    confirm = await renewal_review(c)
    result = await handle_dashboard(c, confirm)
    assert result["verified"] and result["vehicle"] == CAR
    c.submit.assert_awaited_once_with(c.client, CAR, RENEWAL)
    c.fleet.authorize.assert_any_call(OTHER, USER)
    with pytest.raises(ServiceValidationError):
        await handle_dashboard(c, confirm)
    c.submit.assert_awaited_once()
    assert "internal" not in str(result)


@pytest.mark.parametrize("problem", ["fee", "terms", "disabled", "other_removed", "expired", "stale_account"])
async def test_renewal_preflight_blocks_changed_approval(c, problem):
    confirm = await renewal_review(c)
    if problem == "other_removed":
        c.client._request.return_value["Cars"].pop()
    elif problem == "expired":
        c.time += 90
    elif problem == "stale_account":
        c.hass.auth.async_get_user.return_value.is_active = False
    else:
        change = {
            "fee": {"recurring": "המחיר השתנה"},
            "terms": {"terms": "תנאים חדשים"},
            "disabled": {"action": "lot_auto_off"},
        }[problem]
        c.get.return_value = [Item("lot", "details", (replace(RENEWAL, **change),))]
    await denied(c, confirm)


async def test_recurring_consent_rejected_for_one_time_purchase(c):
    confirm = await review(c)
    confirm.data["accept_renewal"] = True
    await denied(c, confirm)


@pytest.mark.parametrize("field", ["code", "ticket", "ticket_code", "ticket_type", "ticket_suffix"])
def test_ticket_details_cannot_be_sent_through_service_events(field):
    for name, args in {
        "checkout_options": {"section": "payment", "query": "sample"},
        "request_checkout": {"option_id": "a" * 32},
        "confirm_checkout": {"checkout_id": "b" * 32, "confirm": True, "accept_terms": True},
        "cancel_checkout": {"checkout_id": "b" * 32},
    }.items():
        schema = vol.Schema(checkout.CHECKOUT_SERVICES[name])
        data = {"vehicle": CAR, **args}
        assert schema(data)
        with pytest.raises(vol.Invalid):
            schema(data | {field: TICKET})


@pytest.fixture
def tickets(c):
    """Run the actual lot flow through a closed, synthetic transport."""
    c.client.customer_id = "51"
    c.lot = {"ID": 21, "Name": "sample", "Address": "garage", "ConfirmationType": 3}
    c.billing = {
        "ServiceStatus": True,
        "ParkingLotsService": True,
        "BillingProgram": "sample",
        "PaymentType": 4,
    }
    c.permits = []
    c.automatic = {}
    c.writes = []
    c.fault = None
    cars = c.client._request.return_value

    async def request(route, *, fresh=False, params=None, body=None):
        if route == "ParkingLot/ApprovePayment":
            c.writes.append(body)
            if c.fault:
                raise c.fault
            c.permits.append(
                {
                    "CarNumber": CAR,
                    "ID": 52,
                    "CustomerID": 51,
                    "ParkingLotID": 21,
                    "Status": 1,
                    "DateIn": "01-01-2021 08:01:00",
                }
            )
            return {"Status": 200, "TransactionId": 52}
        assert fresh and body is None and TICKET not in str(params)
        return {
            "Car": cars,
            "App/GetStatus": {"ActiveParkingLotSessions": c.permits},
            "AccountSettings/GetServices": {"Settings": c.billing},
            "ParkingLot/GetAutoApprovalParkingLots": {"Data": c.automatic},
            "ParkingLot/Search": {"ParkingLots": [c.lot]},
        }[route]

    c.client._request = AsyncMock(side_effect=request)
    return c


async def payment_choice(c, owner=USER, vehicle=CAR):
    data = await handle_dashboard(
        c, call("checkout_options", owner, vehicle, section="payment", query="sample")
    )
    return data["items"][0]["offers"][0]["option_id"]


async def ticket_review(c, owner=USER, vehicle=CAR, code=TICKET):
    key = await payment_choice(c, owner, vehicle)
    data = await c.checkout.review_ticket(owner, vehicle, key, code)
    assert data["ticket_suffix"] == code[-4 if len(code) >= 8 else -2 :]
    assert data["ticket_type"] == ("qr" if c.lot["ConfirmationType"] == 3 else "barcode")
    assert "auto_renewal" not in data and "payload" not in data and code not in repr(data)
    assert code not in repr(c.checkout._reviews)
    return call(
        "confirm_checkout", owner, vehicle, checkout_id=data["checkout_id"], confirm=True, accept_terms=True
    )


@pytest.mark.parametrize(("method", "code"), [(3, TICKET), (7, "00X7")])
async def test_ticket_dispatched_once_only_after_personal_confirmation(tickets, method, code):
    c = tickets
    c.lot["ConfirmationType"] = method
    confirm = await ticket_review(c, code=code)
    assert not c.writes and code not in repr(c.client._request.await_args_list)
    assert code not in repr(confirm.data)
    result = await handle_dashboard(c, confirm)
    assert result["verified"] and code not in repr(result)
    assert c.writes == [{"ParkingLotID": 21, "Code": code, "CodeType": method, "Approved": True}]
    c.client._request.assert_awaited_with("App/GetStatus", fresh=True)
    c.journal.record.assert_called_once_with("payment_verified")
    assert not c.checkout._reviews and code not in repr(c.checkout._tickets)
    with pytest.raises(ServiceValidationError):
        await handle_dashboard(c, confirm)
    assert len(c.writes) == 1


@pytest.mark.parametrize("code", ["", "abc", "a" * 513, "abc\n", "hello world", None, 1234])
async def test_invalid_ticket_not_sent_or_reviewed(tickets, code):
    c = tickets
    key = await payment_choice(c)
    c.client._request.reset_mock()
    with pytest.raises(ServiceValidationError):
        await c.checkout.review_ticket(USER, CAR, key, code)
    c.client._request.assert_not_awaited()
    assert not c.checkout._reviews and not c.writes


@pytest.mark.parametrize(
    "problem", ["no_scan", "wrong_user", "wrong_vehicle", "wrong_method", "wrong_admin", "stale"]
)
async def test_ticket_bound_to_method_owner_and_one_lot(tickets, problem):
    c = tickets
    if problem == "wrong_method":
        c.lot["ConfirmationType"] = 9
    key = await payment_choice(c)
    if problem == "wrong_admin":
        c.hass.auth.async_get_user.return_value.is_admin = False
    if problem == "stale":
        c.time += 300
    with pytest.raises(ServiceValidationError):
        if problem == "no_scan":
            await handle_dashboard(c, call("request_checkout", option_id=key))
        else:
            await c.checkout.review_ticket(
                SECOND if problem == "wrong_user" else USER,
                OTHER if problem == "wrong_vehicle" else CAR,
                key,
                TICKET,
            )
    assert not c.writes and not c.checkout._reviews


@pytest.mark.parametrize(
    "problem",
    ["lot", "method", "billing", "active", "automatic", "terms", "renewal", "cancel", "expired", "shutdown"],
)
async def test_ticket_confirmation_revalidates_preflight(tickets, problem):
    c = tickets
    confirm = await ticket_review(c)
    if problem == "lot":
        c.lot["ID"] += 1
    elif problem == "method":
        c.lot["ConfirmationType"] = 7
    elif problem == "billing":
        c.billing["PaymentType"] += 1
    elif problem == "active":
        c.permits.append({"ID": 6, "CarNumber": CAR})
    elif problem == "automatic":
        c.automatic[CAR] = [21]
    elif problem == "terms":
        confirm.data["accept_terms"] = False
    elif problem == "renewal":
        confirm.data["accept_renewal"] = True
    elif problem == "cancel":
        await handle_dashboard(c, call("cancel_checkout", checkout_id=confirm.data["checkout_id"]))
    elif problem == "expired":
        c.time += 90
    elif problem == "shutdown":
        c.checkout.clear()
    await denied(c, confirm)
    assert not c.writes and not c.checkout._tickets


async def test_expiry_clears_only_the_corresponding_ticket(tickets):
    c = tickets
    first = await ticket_review(c)
    second = await ticket_review(c, code="second-sample")
    c.checkout._expire(USER, first.data["checkout_id"])
    assert c.checkout._reviews[USER][0] == second.data["checkout_id"]
    c.checkout._expire(USER, second.data["checkout_id"])
    assert not c.checkout._reviews
    await denied(c, second)
    assert not c.writes


@pytest.mark.parametrize("fault", [None, TimeoutError(), CelloError(TICKET)])
async def test_duplicate_ticket_across_admins_vehicles_and_methods_is_blocked(tickets, fault):
    c = tickets
    c.fault = fault
    first = await ticket_review(c)
    second = await ticket_review(c, SECOND, OTHER)
    results = await asyncio.gather(
        handle_dashboard(c, first),
        handle_dashboard(c, second),
        return_exceptions=True,
    )
    assert isinstance(results[0], dict) and results[0]["verified"] is (fault is None)
    assert isinstance(results[1], ServiceValidationError)
    assert TICKET not in repr(results) and TICKET not in repr(c.journal.record.call_args)
    assert TICKET not in repr(c.checkout._tickets)
    assert len(c.writes) == 1 and len(c.checkout._tickets) == 1
    c.lot["ConfirmationType"] = 7
    c.time += 299
    with pytest.raises(ServiceValidationError):
        await ticket_review(c, SECOND, OTHER)
    c.time += 1
    await ticket_review(c, SECOND, OTHER)
    assert len(c.writes) == 1
