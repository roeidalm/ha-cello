"""A private fake Cello account. No request ever goes to the network."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest

from custom_components.cello.api import AuthError, CelloError
from custom_components.cello.lot_subscriptions import execute, options

CAR, OTHER, THIRD = "00012345", "00003456", "00004567"
ROOT = "ParkingLotSubscriptions/"
PASS = {
    "ID": 678,
    "ParkingLotID": 9,
    "SubscriptionDefinitionID": 31,
    "Cars": [CAR],
    "Name": "כרטיסייה",
    "ParkingLotName": "חניון לדוגמה",
    "Status": 1,
    "AutoRenewal": False,
    "EnableCancellation": True,
    "MaxCars": 3,
    "Original": 20,
    "Remain": 20,
    "ExpirationDate": "01-01-2099",
    "PdfUrl": "https://example.invalid/private",
}
PLAN = {
    "ID": 31,
    "Title": "חבילה",
    "Desc": "מנוי מוגבל",
    "Entries": 20,
    "Price": 21.25,
    "Commission": 0.55,
    "Disclaimer": "לפי זמינות",
    "EnableAutoRenewal": False,
    "MaxCars": 3,
    "Type": 0,
}
LOT = {"ID": 9, "Name": "חניון לדוגמה", "Address": "רחוב לדוגמה", "HasSubscriptions": True}


@pytest.fixture
def client():
    c = Mock()
    c.active = []
    c.existing = []
    c.changes = []
    c.updated = []
    c.reply = {"Status": 200}
    c.settings = {"ServiceStatus": True, "ParkingLotsService": True}
    c.lots = [LOT.copy()]
    c.plans = [{"ParkingLotID": 9, "Subscriptions": [PLAN.copy()]}]

    async def request(route, *, body=None, params=None, fresh=False):
        if route == ROOT + "AutoRenewal" or body is not None:
            assert not c.changes
            c.changes.append((route, body, params))
            if isinstance(c.updated, Exception):
                raise c.updated
            c.existing = c.updated
            return c.reply
        assert fresh
        if route == ROOT + "GetExistingSubscriptions":
            return {"Subscriptions": deepcopy(c.existing)}
        if route == "App/GetStatus":
            return {"ActiveParkingLotSessions": c.active}
        if route == "AccountSettings/GetServices":
            return {"Settings": c.settings}
        if route == ROOT + "Get":
            if isinstance(c.plans, Exception):
                raise c.plans
            return {"ParkingLots": deepcopy(c.plans)}
        assert route == "ParkingLot/GetByIds" and params == {"ids": "9"}
        return {"ParkingLots": deepcopy(c.lots)}

    c._request = AsyncMock(side_effect=request)
    return c


async def actions(client, vehicle=CAR, query=""):
    items = await options(client, vehicle, query)
    assert not client.changes
    assert "private" not in repr(items)
    offers = [offer for item in items for offer in item.offers]
    for offer in offers:
        assert vehicle in offer.payload["vehicles"]
        for value in (CAR, OTHER, "TransactionID", "payload", "PdfUrl"):
            assert value not in str(offer.public())
    return {offer.action: offer for offer in offers}


async def test_purchase_requires_exact_price_commission_and_terms_then_verifies(client):
    assert await actions(client, query="absent") == {}
    offer = (await actions(client, query=LOT["Address"]))["lot_purchase"]
    assert offer.amount == 21.80
    assert all(text in offer.terms for text in ("21.25", "0.55", "21.80", "לפי זמינות", "20"))
    assert offer.terms_url == "https://www.cello-app.com/pl_sub/"
    assert offer.recurring == "ללא חידוש אוטומטי"
    client.updated = [PASS]
    assert await execute(client, CAR, offer)
    assert client.changes == [
        (ROOT + "Purchase", {"SubscriptionDefinitionID": 31, "Cars": [CAR], "AutoRenewal": False}, None)
    ]
    client._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


@pytest.mark.parametrize(
    "change",
    [
        dict(Price=0),
        dict(Commission=-0.01),
        dict(Price=True),
        dict(Price="1.25"),
        dict(Price=float("nan")),
        dict(Price=1.234),
        dict(Commission=None),
        dict(Disclaimer=""),
        dict(Title=""),
        dict(Desc=None),
        dict(EnableAutoRenewal=True),
        dict(EnableAutoRenewal=0),
        dict(Type=1),
        dict(Entries=False),
        dict(ID=0),
        dict(MaxCars=0),
        dict(Disclaimer="A" * 700),
    ],
)
async def test_missing_or_unsupported_plan_never_offered(client, change):
    client.plans[0]["Subscriptions"][0].update(change)
    assert not await actions(client)


@pytest.mark.parametrize("reason", ["duplicate", "missing", "wrong", "wrong_size", "unavailable", "bad_lot"])
async def test_lot_mapping_must_be_unambiguous(client, reason):
    if reason == "duplicate":
        client.plans[0]["Subscriptions"].append(PLAN)
    if reason == "missing":
        client.lots.clear()
    if reason == "wrong":
        client.lots[0]["ID"] += 1
    if reason == "wrong_size":
        client.lots.append(LOT)
    if reason == "unavailable":
        client.lots[0]["HasSubscriptions"] = False
    if reason == "bad_lot":
        client.plans[0]["ParkingLotID"] = True
    assert not await actions(client)


@pytest.mark.parametrize(
    "new",
    [
        [],
        [dict(PASS, Status=0)],
        [dict(PASS, Status=2)],
        [dict(PASS, Cars=[OTHER])],
        [dict(PASS, AutoRenewal=True)],
        [dict(PASS, AutoRenewal=None)],
        [dict(PASS, ParkingLotID=2)],
        [dict(PASS, SubscriptionDefinitionID=8)],
        [dict(PASS, Original=40)],
        [PASS, dict(PASS, ID=3)],
    ],
)
async def test_purchase_rejects_pending_or_mismatched_membership_without_replay(client, new):
    offer = (await actions(client))["lot_purchase"]
    client.updated = new
    assert not await execute(client, CAR, offer)
    assert len(client.changes) == 1


async def test_membership_added_without_losing_existing_ones(client):
    client.existing = [dict(PASS, ID=91, ParkingLotID=17, Cars=[OTHER])]
    offer = (await actions(client))["lot_purchase"]
    client.updated = [*client.existing, PASS]
    assert await execute(client, CAR, offer)


async def test_existing_enrollment_blocks_purchase_even_if_awaiting_approval(client):
    for status in (0, 2):
        client.existing = [dict(PASS, Status=status)]
        assert not await actions(client)
        assert "ממתין" in (await options(client, CAR))[0].detail
    client.existing = [dict(PASS, EnableCancellation=False)]
    assert not await actions(client)


@pytest.mark.parametrize(
    "change",
    [
        dict(ID=False),
        dict(Cars=[]),
        dict(Cars=[OTHER, OTHER]),
        dict(Cars=[None]),
        dict(Status=8),
        dict(Remain=-1),
        dict(Original=None),
        dict(Remain=21),
        dict(SubscriptionDefinitionID=None),
    ],
)
async def test_unknown_existing_status_cannot_be_treated_as_free_to_buy(client, change):
    client.existing = [dict(PASS, **change)]
    with pytest.raises(CelloError):
        await options(client, CAR)
    assert not client.changes


async def test_duplicate_transactions_are_ambiguous(client):
    client.existing = [PASS, PASS]
    with pytest.raises(CelloError):
        await options(client, CAR)
    assert not client.changes


async def test_indistinguishable_passes_are_not_actionable(client):
    client.existing = [PASS, dict(PASS, ID=96)]
    assert not await actions(client)


@pytest.mark.parametrize("setting", ["ParkingLotsService", "ServiceStatus"])
@pytest.mark.parametrize("value", [False, 1, None])
async def test_inactive_account_prevents_new_purchases_not_cancellation(client, setting, value):
    client.settings[setting] = value
    assert not await actions(client)
    client.existing = [PASS]
    assert set(await actions(client)) == {"lot_cancel"}


async def test_existing_membership_matches_address(client):
    client.existing = [dict(PASS, ParkingLotAddress="רחוב הבדיקה")]
    assert "lot_cancel" in await actions(client, query="הבדיקה")


async def test_challenge_cannot_confirm_or_trigger_another_post(client):
    offer = (await actions(client))["lot_purchase"]
    client.updated = [PASS]
    client.reply = {"Status": 200, "ConfirmCode": "challenge"}
    assert not await execute(client, CAR, offer)
    assert len(client.changes) == 1
    client._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


async def test_catalog_failure_preserves_existing_management_but_not_auth_failure(client):
    client.existing = [PASS]
    client.plans = CelloError()
    assert set(await actions(client)) == {"lot_cancel"}
    client.plans = AuthError()
    with pytest.raises(AuthError):
        await options(client, CAR)


@pytest.mark.parametrize("status", [None, 1, 2])
async def test_cancellation_is_verified_only_on_removal(client, status):
    client.existing = [PASS]
    offer = (await actions(client))["lot_cancel"]
    client.updated = [] if status is None else [dict(PASS, Status=status)]
    assert await execute(client, CAR, offer) is (status is None)
    assert client.changes == [(ROOT + "Cancel", {"TransactionID": PASS["ID"]}, None)]
    client._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


@pytest.mark.parametrize("disabled", [True, False])
async def test_auto_renewal_get_is_a_mutation_only_after_confirmation(client, disabled):
    client.existing = [dict(PASS, AutoRenewal=True)]
    offer = (await actions(client))["lot_auto_off"]
    client.updated = [dict(PASS, AutoRenewal=not disabled)]
    assert await execute(client, CAR, offer) is disabled
    assert client.changes == [
        (ROOT + "AutoRenewal", None, {"subscriptionTransactionID": PASS["ID"], "autoRenewal": "false"})
    ]
    client._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


@pytest.mark.parametrize(
    "action,previous,expected,body",
    [
        ("lot_car_remove", [CAR, OTHER], [OTHER], {"DeletedCar": CAR}),
        ("lot_car_add", [OTHER], [CAR, OTHER], {"NewCar": CAR}),
        ("lot_car_replace", [OTHER], [CAR], {"DeletedCar": OTHER, "NewCar": CAR}),
    ],
)
async def test_scoped_changes_verify_exact_remaining_vehicles(client, action, previous, expected, body):
    client.existing = [dict(PASS, Cars=previous)]
    offer = (await actions(client))[action]
    assert set(offer.payload["vehicles"]) == {CAR, OTHER}
    client.updated = [dict(PASS, Cars=expected)]
    assert await execute(client, CAR, offer)
    assert client.changes == [
        (ROOT + "UpdateSubscriptionCar", {"SubscriptionTransactionID": 678, **body}, None)
    ]
    client._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


async def test_no_last_car_removal_or_add_above_maximum(client):
    client.existing = [dict(PASS, Cars=[OTHER], MaxCars=1)]
    actions_for_car = await actions(client)
    assert "lot_car_replace" in actions_for_car
    assert "lot_car_add" not in actions_for_car
    assert "lot_car_remove" not in await actions(client, OTHER)
    assert "lot_cancel" not in actions_for_car


async def test_ambiguous_car_suffix_cannot_be_replaced(client):
    client.existing = [dict(PASS, Cars=[OTHER, "12345456"])]
    assert "lot_car_replace" not in await actions(client)


@pytest.mark.parametrize("busy", [CAR, OTHER])
async def test_active_parking_for_any_affected_car_blocks_shared_changes(client, busy):
    client.existing = [dict(PASS, Cars=[CAR, OTHER])]
    client.active = [{"CarNumber": busy}]
    assert not await actions(client)


async def test_unknown_active_parking_never_authorizes_any_change(client):
    client.active = [{}]
    with pytest.raises(CelloError):
        await options(client, CAR)
    assert not client.changes


async def test_rejects_wrong_car_and_action(client):
    client.existing = [PASS]
    offer = (await actions(client))["lot_cancel"]
    with pytest.raises(CelloError):
        await execute(client, OTHER, offer)
    with pytest.raises(CelloError):
        await execute(client, CAR, replace(offer, action="lot_car_remove"))
    assert not client.changes


@pytest.mark.parametrize(
    "change", [dict(Cars=[CAR, THIRD]), dict(Remain=10), dict(AutoRenewal=True), dict(ID=2)]
)
async def test_membership_change_rejects_unexpected_side_effects(client, change):
    client.existing = [dict(PASS, Cars=[OTHER])]
    offer = (await actions(client))["lot_car_add"]
    update = dict(PASS, Cars=[CAR, OTHER])
    update.update(change)
    client.updated = [update]
    assert not await execute(client, CAR, offer)
    assert len(client.changes) == 1


@pytest.mark.parametrize("error", [TimeoutError(), CelloError(), OSError()])
@pytest.mark.parametrize("action", ["lot_purchase", "lot_cancel", "lot_car_add", "lot_auto_off"])
async def test_timeout_only_repeats_the_read(client, action, error):
    if action != "lot_purchase":
        client.existing = [dict(PASS, AutoRenewal=True, Cars=[OTHER if action == "lot_car_add" else CAR])]
    offer = (await actions(client))[action]
    client.updated = error
    assert not await execute(client, CAR, offer)
    assert len(client.changes) == 1
    client._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


async def test_notification_for_other_member_cannot_approve_removal(client):
    client.existing = [dict(PASS, Cars=[CAR, OTHER])]
    offer = (await actions(client))["lot_car_remove"]
    with pytest.raises(CelloError):
        await execute(client, OTHER, offer)
    assert not client.changes


@pytest.fixture
def eligible(client):
    client.existing = [dict(PASS, Created="01-01-2020", Remain=5)]
    client.plans[0]["Subscriptions"][0]["EnableAutoRenewal"] = True
    return client


async def test_enable_renewal_is_a_separate_consent_with_current_total_not_due_now(eligible):
    offers = await actions(eligible)
    assert set(offers) == {"lot_cancel", "lot_auto_on"}
    offer = offers["lot_auto_on"]
    assert offer.public()["auto_renewal"] is True
    assert "auto_renewal" not in offers["lot_cancel"].public()
    assert offer.amount is None and offer.terms_url == "https://www.cello-app.com/pl_sub/"
    assert all(word in offer.terms for word in ("לפי זמינות", "מנוי מוגבל", "21.25", "0.55", "עד כיבוי"))
    assert all(word in offer.recurring for word in ("21.80", "חיוב חוזר", "בכל חידוש", "כיום"))
    eligible.updated = [dict(eligible.existing[0], AutoRenewal=True)]
    assert await execute(eligible, CAR, offer)
    assert eligible.changes == [
        (ROOT + "AutoRenewal", None, {"subscriptionTransactionID": PASS["ID"], "autoRenewal": "true"})
    ]
    eligible._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)


@pytest.mark.parametrize(
    "change",
    [
        dict(AutoRenewal=True),
        dict(AutoRenewal=None),
        dict(AutoRenewal="false"),
        dict(AutoRenewal=0),
        dict(Status=2),
        dict(Status=0),
        dict(Cars=[OTHER]),
        dict(SubscriptionDefinitionID=12),
        dict(ParkingLotID=50),
        dict(ParkingLotName="אחר"),
        dict(MaxCars=1),
        dict(Remain=0),
        dict(Original=21),
        dict(ExpirationDate="31-12-2019"),
        dict(ExpirationDate="bad"),
        dict(Created="31-12-2099"),
        dict(Created="bad"),
    ],
)
async def test_auto_renewal_requires_an_eligible_matching_active_pass(eligible, change):
    eligible.existing[0].update(change)
    assert "lot_auto_on" not in await actions(eligible)


@pytest.mark.parametrize(
    "change",
    [
        dict(EnableAutoRenewal=False),
        dict(EnableAutoRenewal=None),
        dict(EnableAutoRenewal=1),
        dict(EnableAutoRenewal="true"),
        dict(Entries=19),
        dict(Entries=True),
        dict(MaxCars=4),
        dict(Type=9),
        dict(Price=0),
        dict(Price=-12),
        dict(Price=True),
        dict(Commission=None),
        dict(Commission=0.333),
        dict(Disclaimer=""),
        dict(Title=""),
        dict(Desc=None),
        dict(ID=9),
    ],
)
async def test_missing_or_mismatched_renewal_quote_remains_read_only_for_enable(eligible, change):
    eligible.plans[0]["Subscriptions"][0].update(change)
    assert set(await actions(eligible)) == {"lot_cancel"}


@pytest.mark.parametrize(
    "reason", ["ambiguous", "active", "busy_member", "disabled", "missing", "unsupported"]
)
async def test_renewal_rechecks_eligibility_of_all_involved_vehicles(eligible, reason):
    eligible.existing[0]["Cars"] = [CAR, OTHER]
    assert set((await actions(eligible))["lot_auto_on"].payload["vehicles"]) == {CAR, OTHER}
    if reason == "ambiguous":
        eligible.plans[0]["Subscriptions"].append(dict(PLAN))
    elif reason == "active":
        eligible.active = [{"CarNumber": CAR}]
    elif reason == "busy_member":
        eligible.active = [{"CarNumber": OTHER}]
    elif reason == "disabled":
        eligible.settings["ServiceStatus"] = False
    elif reason == "missing":
        eligible.plans = CelloError()
    else:
        eligible.lots[0]["HasSubscriptions"] = False
    assert "lot_auto_on" not in await actions(eligible)


@pytest.mark.parametrize(
    "field,new", [("Price", 19.45), ("Commission", 1.05), ("Title", "אחר"), ("Disclaimer", "אחר")]
)
async def test_refreshed_quote_differs_when_renewal_terms_change(eligible, field, new):
    old = (await actions(eligible))["lot_auto_on"]
    eligible.plans[0]["Subscriptions"][0][field] = new
    assert (await actions(eligible))["lot_auto_on"] != old


@pytest.mark.parametrize(
    "change",
    [
        dict(AutoRenewal=False),
        dict(AutoRenewal=None),
        dict(AutoRenewal=1),
        dict(Cars=[OTHER]),
        dict(Status=2),
        dict(SubscriptionDefinitionID=12),
        dict(ParkingLotID=8),
        dict(ID=500),
        dict(ExpirationDate="01-06-2099"),
        dict(Created="01-01-2024"),
        dict(MaxCars=4),
        dict(Remain=20),
    ],
)
async def test_renewal_must_be_confirmed_on_same_unchanged_pass(eligible, change):
    offer = (await actions(eligible))["lot_auto_on"]
    after = dict(eligible.existing[0], AutoRenewal=True)
    after.update(change)
    eligible.updated = [after]
    assert not await execute(eligible, CAR, offer)
    assert len(eligible.changes) == 1


async def test_renewal_never_replays_a_lost_acknowledgement(eligible):
    offer = (await actions(eligible))["lot_auto_on"]
    eligible.updated = TimeoutError()
    assert not await execute(eligible, CAR, offer)
    eligible._request.assert_awaited_with(ROOT + "GetExistingSubscriptions", fresh=True)
    assert len(eligible.changes) == 1


async def test_renewal_cannot_reuse_another_choice_or_bypass_charge_disclosure(eligible):
    options_by_action = await actions(eligible)
    on = options_by_action["lot_auto_on"]
    cancel = options_by_action["lot_cancel"]
    for invalid in (
        replace(cancel, action="lot_auto_on"),
        replace(on, action="lot_auto_off"),
        replace(on, recurring=""),
        replace(on, terms_url=""),
        replace(on, amount=5),
    ):
        with pytest.raises(CelloError):
            await execute(eligible, CAR, invalid)
    assert not eligible.changes


async def test_unknown_expiry_does_not_invent_a_renewal_date(eligible):
    eligible.existing[0].pop("ExpirationDate")
    offer = (await actions(eligible))["lot_auto_on"]
    assert "2099" not in offer.terms and "2099" not in offer.recurring


async def test_a_new_pass_with_optional_future_charges_cannot_auto_enroll(eligible):
    eligible.existing = []
    assert not await actions(eligible)


async def test_conflicting_membership_for_shared_vehicle_cannot_auto_renew(eligible):
    eligible.existing[0]["Cars"] = [CAR, OTHER]
    eligible.existing.append(dict(PASS, ID=89, Cars=[OTHER], AutoRenewal=True))
    assert "lot_auto_on" not in await actions(eligible)


async def test_lost_feature_flag_does_not_prevent_switching_an_existing_renewal_off(eligible):
    eligible.existing[0]["AutoRenewal"] = True
    eligible.plans = CelloError()
    offers = await actions(eligible)
    assert "lot_auto_off" in offers and "lot_auto_on" not in offers
    assert "auto_renewal" not in offers["lot_auto_off"].public()


async def test_reconfirming_terms_from_provider_is_never_automatic(eligible):
    offer = (await actions(eligible))["lot_auto_on"]
    eligible.reply = {"Status": 200, "ConfirmCode": "sample"}
    eligible.updated = [dict(eligible.existing[0], AutoRenewal=True)]
    assert not await execute(eligible, CAR, offer)
    assert len(eligible.changes) == 1
