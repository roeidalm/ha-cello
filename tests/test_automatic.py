"""Advance an offline HA clock and test decisions without sending notifications or payments."""

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import EventOrigin
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.cello import automatic
from custom_components.cello.api import ISRAEL, CelloClient, CelloError, Parking
from custom_components.cello.automatic import AutoParking

OWNER = "owner"
CAR = "00000001"
PHONE = "mobile_app_test_phone"
MINUTE = timedelta(minutes=1)
NOON = datetime(2030, 2, 7, 12, tzinfo=ISRAEL)
END = NOON.replace(hour=15)
PROMPT = END - 30 * MINUTE
EXTEND = END - 5 * MINUTE
CLOSE = NOON.replace(hour=18)
MORNING = NOON.replace(hour=9) + timedelta(days=1)
SESSION = Parking(41, CAR, 7, 5, "אזור בדיקה", NOON, END, NOON, 18.0, 13)
FINAL = replace(SESSION, end=CLOSE)
TOMORROW = replace(SESSION, id=42, tariff_id=14, start=MORNING, end=MORNING + 180 * MINUTE)
WEEK = dict(
    CityID=7,
    ZoneID=5,
    TypeID=1,
    CategoryTypeID=4,
    ID=13,
    DaysOfWeek=31,
    BeginAt="07:30",
    EndAt="18:00",
    HourPrice=6.0,
    ParkingMaxTime=180,
)
FRIDAY = {**WEEK, "ID": 14, "DaysOfWeek": 32, "BeginAt": "09:00", "EndAt": "15:30", "HourPrice": 4.5}


class Simulation:
    def __init__(self, monkeypatch):
        self.now = NOON
        self.saved = {}
        self.writes = []
        self.before_send = lambda row: row
        self.reply = {"verified": True, "app_verified": True}
        self.notifications = Mock()
        self.timer = Mock()
        self.store = Mock(
            async_load=AsyncMock(side_effect=lambda: self.saved.copy()),
            async_save=AsyncMock(side_effect=self.save),
        )
        monkeypatch.setattr(automatic, "Store", Mock(return_value=self.store))
        monkeypatch.setattr(automatic, "async_at_started", Mock())
        monkeypatch.setattr(automatic, "_now", lambda: self.now)
        monkeypatch.setattr(automatic, "async_track_point_in_utc_time", self.timer)
        monkeypatch.setattr(automatic, "persistent_notification", self.notifications)
        self.c = Mock(
            vehicle=CAR,
            vehicles=[CAR],
            data=[],
            last_update_success=True,
            stop_request=None,
            offer_active=False,
            client=Mock(spec=CelloClient),
        )
        self.c.entry.entry_id = "test-account"
        self.c.planner.conflicts.return_value = False
        self.c.location_name.return_value = "אזור בדיקה"
        self.c.stats.rates.return_value = [WEEK, FRIDAY]
        self.c.client.tariffs.return_value = [WEEK, FRIDAY]
        self.c.client.vehicles.return_value = [CAR]
        self.c.client.extension_info.side_effect = lambda p: {
            "type": 0,
            "max_minutes": 180,
            "end_of_day": "15:30:00" if p.tariff_id == FRIDAY["ID"] else "18:00:00",
        }
        self.c.change = AsyncMock(side_effect=self.change)
        self.c.renewal.from_phone = AsyncMock(side_effect=self.renew)
        self.c.async_refresh = AsyncMock()
        self.phone = SimpleNamespace(
            entry_id="test-phone",
            disabled_by=None,
            state=ConfigEntryState.LOADED,
            data={"user_id": OWNER, "device_name": "Test phone", "os_name": "iOS", "model": "iPhone"},
        )
        self.c.hass.config_entries.async_entries.return_value = [self.phone]
        self.c.hass.services.has_service.side_effect = lambda d, s: (d, s) == ("notify", PHONE)
        self.send = self.c.hass.services.async_call = AsyncMock()

    def save(self, state):
        self.saved = state.copy()

    def assert_no_attempts(self):
        self.c.change.assert_not_awaited()
        self.c.renewal.from_phone.assert_not_awaited()
        assert not self.writes

    async def approve(self):
        await self.press(self.actions()["restart"])
        assert self.auto.status == "approved"

    async def renew(self, p, owner, price, closes, minutes, *, guard):
        assert p == self.c.data[0] and owner == OWNER
        rate = FRIDAY if p.tariff_id == FRIDAY["ID"] else WEEK
        assert price == rate["HourPrice"] and minutes == rate["ParkingMaxTime"]
        assert closes == (MORNING.replace(hour=15, minute=30) if rate is FRIDAY else CLOSE)
        return self.record("renewal", {"session_id": p.id, "vehicle": p.vehicle}, guard)

    async def change(self, action, params, *, guard, user_id, notification_source):
        assert user_id == OWNER
        assert notification_source == "renewal"
        assert action == "start_parking"
        return self.record(action, params, guard)

    def record(self, action, params, guard):
        assert self.saved["status"] == "checking"
        row = next((p for p in self.c.data if p.vehicle == CAR), None)
        if not guard(self.before_send(row)):
            raise ServiceValidationError("Fresh preflight check failed")
        self.writes.append((action, params))
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    async def boot(self):
        self.auto = AutoParking(self.c)
        await self.auto.load()
        self.auto.setup()
        self.auto._calendar = AsyncMock(return_value=frozenset())
        if not self.auto.enabled:
            await self.auto.enable(OWNER)
        self.auto._started = True

    async def at(self, now, *sessions):
        self.now = now
        self.c.data = [replace(p, server_time=now) for p in sessions]
        await self.auto._run()

    def actions(self):
        domain, phone, payload = self.send.await_args.args
        assert (domain, phone) == ("notify", PHONE)
        assert self.send.await_args.kwargs["blocking"]
        actions = payload["data"].get("actions", [])
        assert all(a["authenticationRequired"] for a in actions)
        return {a["action"].rsplit("_", 1)[-1]: a["action"] for a in actions}

    async def press(self, action, user=OWNER, parent=None, **fields):
        await self.auto.mobile(
            SimpleNamespace(
                data={"action": action, **fields},
                context=SimpleNamespace(user_id=user, parent_id=parent),
                origin=EventOrigin.remote,
            )
        )

    async def offer(self):
        await self.at(CLOSE - 30 * MINUTE, FINAL)
        assert self.auto.status == "final" and not self.auto.can_skip
        assert self.actions() == {}
        await self.at(CLOSE - 5 * MINUTE, FINAL)
        assert not self.writes
        await self.at(CLOSE)
        assert self.auto.status == "offer" and not self.writes
        assert self.auto.attributes["tomorrow_at"] == MORNING.isoformat()
        assert self.auto.attributes["tomorrow_price"] == FRIDAY["HourPrice"]
        assert set(self.actions()) == {"tomorrow", "cancel"}
        return self.actions()


@pytest.fixture
async def sim(monkeypatch):
    s = Simulation(monkeypatch)
    await s.boot()
    yield s
    s.auto.close()


async def test_prompt_then_exactly_one_checked_renewal(sim):
    await sim.at(NOON)
    await sim.at(PROMPT - MINUTE, SESSION)
    assert sim.auto.status == "monitoring"
    assert sim.auto.attributes["prompt_at"] == PROMPT.isoformat()
    assert sim.auto.attributes["extends_at"] == EXTEND.isoformat()
    sim.send.assert_not_awaited()
    await sim.at(PROMPT, SESSION)
    assert sim.auto.status == "asking"
    actions = sim.actions()
    assert set(actions) == {"restart", "skip"}
    sim.c.client.extension_info.assert_awaited_once_with(sim.c.data[0])
    prompt = sim.send.await_args.args[2]
    assert "סיום והפעלה מחדש" in prompt["title"]
    assert all(term in prompt["message"] for term in ("14:55", "6.00", "180", "18:00", "תזכורת בלבד"))
    assert sim.auto.state["nonce"] not in repr(sim.auto.attributes)
    assert sim.auto.state["nonce"] not in repr(sim.notifications.async_create.call_args)
    await sim.at(PROMPT + MINUTE, SESSION)
    sim.send.assert_awaited_once()
    await sim.approve()
    await sim.press(actions["restart"])
    sim.send.assert_awaited_once()
    await sim.at(EXTEND - MINUTE, SESSION)
    assert not sim.writes
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "monitoring"
    assert sim.writes == [("renewal", {"session_id": SESSION.id, "vehicle": CAR})]
    await sim.at(EXTEND + MINUTE, FINAL)
    await sim.press(actions["skip"])
    assert sim.auto.status == "monitoring"
    sim.c.renewal.from_phone.assert_awaited_once()
    sim.c.change.assert_not_awaited()
    assert sim.send.await_count == 2


async def test_android_only_bound_companion_can_respond_to_renewal(sim):
    sim.phone.data.update(os_name="Android", model="Synthetic", device_id="registered-device")
    await sim.at(PROMPT, SESSION)
    restart = sim.actions()["restart"]
    data = sim.send.await_args.args[2]["data"]
    assert data["url"] == data["clickAction"] == automatic.DASHBOARD
    for fields in ({}, {"device_id": "other-device"}, {"device_id": sim.phone.entry_id}):
        await sim.press(restart, **fields)
        assert sim.auto.status == "asking"
    await sim.press(restart, device_id="registered-device")
    assert sim.auto.status == "approved"
    sim.assert_no_attempts()
    await sim.at(EXTEND, SESSION)
    sim.c.renewal.from_phone.assert_awaited_once()


async def test_no_answer_sends_only_one_reminder_and_ignores_late_approval(sim):
    await sim.at(PROMPT, SESSION)
    actions = sim.actions()
    await sim.at(EXTEND - MINUTE, SESSION)
    sim.send.assert_awaited_once()
    sim.now = EXTEND  # A tap arriving before the timer callback has still missed the deadline.
    await sim.press(actions["restart"])
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "reminded" and not sim.auto.can_skip
    assert sim.actions() == {} and sim.send.await_count == 2
    assert "15:00" in sim.send.await_args.args[2]["message"]
    assert sim.auto.manages(CAR, SESSION) and not sim.auto.manages(CAR, replace(SESSION, id=777))
    await sim.press(actions["restart"])
    await sim.press(actions["skip"])
    sim.auto.close()
    await sim.boot()
    await sim.at(EXTEND + MINUTE, SESSION)
    assert sim.auto.status == "reminded" and sim.send.await_count == 2
    await sim.at(END)
    assert sim.send.await_count == 2
    sim.assert_no_attempts()


async def test_failed_reminder_preserves_the_expiry_warning_without_a_retry(sim):
    await sim.at(PROMPT, SESSION)
    sim.send.side_effect = HomeAssistantError("offline")
    await sim.at(EXTEND, SESSION)
    sim.c.update_warnings.assert_called_once_with(sim.c.data)
    assert not sim.auto.manages(CAR, SESSION)
    await sim.at(EXTEND + MINUTE, SESSION)
    assert sim.send.await_count == 2
    sim.assert_no_attempts()


async def test_legacy_approval_cannot_authorize_stop_and_restart_after_reboot(sim):
    await sim.at(PROMPT, SESSION)
    sim.auto.close()
    sim.saved.update(status="approved")
    sim.saved.pop("restart_max", None)
    sim.saved.pop("restart_approved", None)
    await sim.boot()
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "reminded" and not sim.actions()
    sim.assert_no_attempts()


async def test_approval_does_not_follow_a_replacement_session(sim):
    await sim.at(PROMPT, SESSION)
    first = sim.actions()
    await sim.approve()
    replacement = replace(SESSION, id=777)
    await sim.at(PROMPT + MINUTE, replacement)
    assert sim.auto.status == "asking" and sim.actions()["restart"] != first["restart"]
    await sim.press(first["restart"])
    await sim.at(EXTEND, replacement)
    assert sim.auto.status == "reminded"
    sim.assert_no_attempts()


async def test_dashboard_skip_revokes_phone_approval(sim):
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    await sim.auto.respond("skip", OWNER)
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "skipped"
    sim.assert_no_attempts()


@pytest.mark.parametrize("approved", [True, False])
async def test_decline_or_revoke_never_stops_and_resets_at_next_session(sim, approved):
    await sim.at(PROMPT, SESSION)
    if approved:
        await sim.press(sim.actions()["restart"])
    await sim.press(sim.actions()["skip"])
    await sim.at(PROMPT + MINUTE)
    await sim.at(PROMPT + 2 * MINUTE, SESSION)
    await sim.at(EXTEND, SESSION)
    assert sim.auto.enabled and sim.auto.status == "skipped"
    await sim.at(END)
    assert sim.auto.status == "monitoring"
    await sim.at(CLOSE - 30 * MINUTE, replace(FINAL, id=850))
    assert sim.auto.status == "final"
    sim.assert_no_attempts()


async def test_no_current_parking_never_renews_or_generates_a_new_session(sim):
    await sim.at(PROMPT, replace(SESSION, vehicle="00000002"))
    sim.send.assert_not_awaited()
    await sim.at(PROMPT, SESSION)
    stale = sim.actions()
    await sim.at(EXTEND)
    await sim.press(stale["restart"])
    await sim.at(MORNING)
    assert sim.auto.enabled and sim.auto.status == "monitoring"
    sim.assert_no_attempts()


async def test_ignore_untrusted_and_stale_decisions(sim):
    await sim.at(PROMPT, SESSION)
    first = sim.actions()
    await sim.press(first["restart"].replace("_restart", "_other_restart"))
    await sim.press(first["restart"].replace("_restart", "_tomorrow"))
    await sim.press(first["restart"].replace("_restart", "_yes"))
    with pytest.raises(ServiceValidationError):
        await sim.auto.respond("restart", OWNER)
    for user, parent in [(None, None), ("other", None), (OWNER, "automation")]:
        await sim.press(first["skip"], user, parent)
        await sim.press(first["restart"], user, parent)
    assert sim.auto.status == "asking"
    with pytest.raises(ServiceValidationError):
        await sim.auto.disable("other")
    await sim.at(PROMPT + MINUTE, replace(SESSION, id=777))
    assert sim.actions()["restart"] != first["restart"]
    await sim.press(first["restart"])
    await sim.press(first["skip"])
    assert sim.auto.status == "asking"
    await sim.auto.disable(OWNER)
    assert sim.saved == {}
    await sim.press(first["restart"])
    sim.assert_no_attempts()


@pytest.mark.parametrize("decision", ["no_reply", "reject", "revoke"])
async def test_next_morning_impossible_without_explicit_current_approval(sim, decision):
    actions = await sim.offer()
    await sim.press(actions["tomorrow"], "other")
    await sim.press(actions["tomorrow"], OWNER, "script")
    assert sim.auto.status == "offer"
    if decision == "reject":
        await sim.press(actions["cancel"])
    elif decision == "revoke":
        await sim.press(actions["tomorrow"])
        assert sim.auto.status == "scheduled"
        await sim.press(sim.actions()["cancel"])
    await sim.at(MORNING)
    await sim.press(actions["tomorrow"])
    await sim.at(MORNING + MINUTE)
    sim.assert_no_attempts()


async def test_morning_restart_is_one_use_and_resumes_renewals_after_ha_restart(sim):
    actions = await sim.offer()
    await sim.press(actions["tomorrow"])
    await sim.press(actions["cancel"])
    assert sim.auto.status == "scheduled"
    sim.auto.close()
    await sim.boot()
    await sim.at(MORNING - MINUTE)
    sim.assert_no_attempts()
    await sim.at(MORNING)
    assert sim.writes == [
        (
            "start_parking",
            {
                "confirm": True,
                "vehicle": CAR,
                "city_id": 7,
                "zone_id": 5,
                "expected_tariff": FRIDAY["ID"],
                "expected_price": FRIDAY["HourPrice"],
                "expected_close": MORNING.replace(hour=15, minute=30).isoformat(),
            },
        )
    ]
    await sim.press(actions["tomorrow"])
    await sim.at(MORNING + MINUTE)
    sim.c.change.assert_awaited_once()
    await sim.at(TOMORROW.end - 30 * MINUTE, TOMORROW)
    assert set(sim.actions()) == {"restart", "skip"}
    await sim.approve()
    await sim.at(TOMORROW.end - 5 * MINUTE, TOMORROW)
    assert [name for name, _ in sim.writes] == ["start_parking", "renewal"]
    assert sim.writes[-1][1]["session_id"] == TOMORROW.id


@pytest.mark.parametrize("problem", ["late", "new_session", "price", "vehicle", "holiday", "unavailable"])
async def test_fail_closed_at_next_day_preflight(sim, problem):
    await sim.press((await sim.offer())["tomorrow"])
    if problem == "price":
        sim.c.client.tariffs.return_value = [WEEK, {**FRIDAY, "HourPrice": 9}]
    elif problem == "vehicle":
        sim.c.client.vehicles.return_value = []
    elif problem == "holiday":
        sim.auto._calendar.return_value = {MORNING.date()}
    elif problem == "unavailable":
        sim.c.last_update_success = False
    await sim.at(
        MORNING + (3 * MINUTE if problem == "late" else timedelta()),
        *([TOMORROW] if problem == "new_session" else []),
    )
    assert sim.auto.status != "scheduled"
    sim.assert_no_attempts()


async def test_no_consent_prompt_if_tomorrow_has_no_paid_hours(sim):
    sim.c.stats.rates.return_value = [WEEK]
    await sim.at(CLOSE - 30 * MINUTE, FINAL)
    await sim.at(CLOSE)
    assert sim.actions() == {}
    assert sim.auto.status != "offer"
    await sim.at(MORNING)
    sim.assert_no_attempts()


@pytest.mark.parametrize("problem", ["rate", "delivery", "late", "two_sessions", "ineligible", "offline"])
async def test_missing_advance_notice_prevents_auto_charge(sim, problem):
    if problem == "rate":
        sim.c.stats.rates.return_value = []
    elif problem == "delivery":
        sim.send.side_effect = HomeAssistantError("offline")
    elif problem == "ineligible":
        sim.c.client.extension_info.side_effect = None
        sim.c.client.extension_info.return_value = {"type": -2, "max_minutes": 180, "end_of_day": "18:00:00"}
    elif problem == "offline":
        sim.c.client.extension_info.side_effect = CelloError("offline")
    if problem == "two_sessions":
        await sim.at(PROMPT, SESSION, replace(SESSION, id=222))
    else:
        await sim.at(EXTEND - 4 * MINUTE if problem == "late" else PROMPT, SESSION)
    assert sim.auto.status == "blocked"
    await sim.at(EXTEND + MINUTE, SESSION)
    sim.assert_no_attempts()


@pytest.mark.parametrize("problem", ["network", "refresh", "stop", "terms", "changed_tariff", "phone"])
async def test_no_action_when_preflight_fails(sim, problem):
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    if problem == "network":
        sim.c.client.tariffs.side_effect = CelloError("offline")
    elif problem == "refresh":
        sim.c.last_update_success = False
    elif problem == "stop":
        sim.c.stop_request = object()
    elif problem == "terms":
        sim.c.offer_active = True
    elif problem == "changed_tariff":
        sim.c.client.tariffs.return_value = [{**WEEK, "HourPrice": 9}]
    elif problem == "phone":
        sim.phone.disabled_by = "user"
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "blocked"
    sim.assert_no_attempts()


@pytest.mark.parametrize("fresh", [None, replace(SESSION, id=123), replace(SESSION, end=CLOSE), SESSION])
async def test_guard_rechecks_the_final_session_and_clock_before_post(sim, fresh):
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    sim.before_send = lambda row: fresh
    await sim.at(EXTEND, SESSION)
    assert not sim.writes
    assert sim.auto.status == "blocked"
    sim.c.renewal.from_phone.assert_awaited_once()


@pytest.mark.parametrize(
    "result",
    [HomeAssistantError("charge uncertain"), TimeoutError(), CelloError("limit"), {"verified": True}],
)
async def test_unknown_payment_outcome_never_retries(sim, result):
    sim.reply = result
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "blocked" and not sim.auto.can_skip
    assert len(sim.writes) == 1
    await sim.at(EXTEND + MINUTE, SESSION)
    sim.c.renewal.from_phone.assert_awaited_once()


async def test_interrupted_claim_is_never_retried(sim):
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    sim.auto.close()
    sim.saved.update(status="checking")
    await sim.boot()
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "blocked"
    sim.assert_no_attempts()


async def test_timer_refreshes_and_only_one_job_can_run(sim):
    await sim.at(NOON, SESSION)
    assert sim.timer.call_args.args[-1] == PROMPT
    sim.now = PROMPT
    sim.c.data = [replace(SESSION, server_time=PROMPT)]
    jobs = []
    sim.c.entry.async_create_background_task.side_effect = lambda hass, task, name: jobs.append(task)
    await sim.auto._wake(PROMPT)
    sim.auto.queue()
    sim.c.async_refresh.assert_awaited_once()
    assert len(jobs) == 1
    await jobs.pop()
    assert sim.auto.status == "asking"
    assert sim.timer.call_args.args[-1] == EXTEND
    await sim.auto.disable(OWNER)
    assert sim.auto.status == "off" and not sim.auto.enabled
    await sim.auto._wake(EXTEND)
    assert not jobs
    sim.assert_no_attempts()


async def test_skip_during_fresh_tariff_check_vetoes_post(sim):
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    skip = sim.actions()["skip"]
    checking, proceed = asyncio.Event(), asyncio.Event()

    async def delayed(*args):
        checking.set()
        await proceed.wait()
        return [WEEK, FRIDAY]

    sim.c.client.tariffs.side_effect = delayed
    async with asyncio.timeout(2):
        job = asyncio.create_task(sim.at(EXTEND, SESSION))
        await checking.wait()
        decline = asyncio.create_task(sim.press(skip))
        await asyncio.sleep(0)
        proceed.set()
        await asyncio.gather(job, decline)
    sim.assert_no_attempts()


@pytest.mark.parametrize("kind", ["skip", "cancel", "disable"])
async def test_owner_can_veto_until_the_final_guard(sim, kind):
    if kind == "cancel":
        await sim.press((await sim.offer())["tomorrow"])
        when, rows, action = MORNING, [], sim.actions()["cancel"]
    else:
        await sim.at(PROMPT, SESSION)
        await sim.approve()
        when, rows, action = EXTEND, [SESSION], sim.actions()["skip"]
    checking, proceed = asyncio.Event(), asyncio.Event()

    async def paused(*args, **kwargs):
        assert sim.auto.status == "checking"
        checking.set()
        await proceed.wait()
        return await original(*args, **kwargs)

    operation = sim.c.change if kind == "cancel" else sim.c.renewal.from_phone
    original = operation.side_effect
    operation.side_effect = paused
    async with asyncio.timeout(2):
        job = asyncio.create_task(sim.at(when, *rows))
        await checking.wait()
        veto = asyncio.create_task(sim.auto.disable(OWNER) if kind == "disable" else sim.press(action))
        await asyncio.sleep(0)
        proceed.set()
        await asyncio.gather(job, veto)
    assert not sim.writes


async def test_end_of_day_offer_survives_seconds_of_provider_rounding(sim):
    late = replace(FINAL, end=CLOSE + timedelta(seconds=37))
    await sim.at(CLOSE - 30 * MINUTE, late)
    await sim.at(CLOSE, late)
    await sim.press(sim.actions()["tomorrow"])
    sent = sim.send.await_count
    await sim.at(CLOSE + timedelta(seconds=15), late)
    await sim.at(CLOSE + MINUTE)
    assert sim.auto.status == "scheduled"
    assert sim.send.await_count == sent
    sim.assert_no_attempts()


async def test_early_rounding_preserves_end_of_day_notice(sim):
    early = replace(FINAL, end=CLOSE - timedelta(seconds=30))
    await sim.at(CLOSE - 30 * MINUTE, early)
    await sim.at(early.end)
    await sim.at(CLOSE)
    assert set(sim.actions()) == {"tomorrow", "cancel"}
    sim.assert_no_attempts()


async def test_failed_durable_claim_cannot_be_followed_by_a_post(sim):
    await sim.at(PROMPT, SESSION)
    await sim.approve()

    def failed_claim(state):
        if state["status"] == "checking":
            raise OSError("storage failure")
        sim.save(state)

    sim.store.async_save.side_effect = failed_claim
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "blocked"
    sim.assert_no_attempts()


@pytest.mark.parametrize("problem", ["other_user", "two_devices", "unregistered_car", "stale_data"])
async def test_enabling_requires_owned_phone_and_car(sim, problem):
    await sim.auto.disable(OWNER)
    if problem == "other_user":
        sim.phone.data["user_id"] = "other"
    elif problem == "two_devices":
        other = SimpleNamespace(
            entry_id="other-phone", disabled_by=None, state=ConfigEntryState.LOADED, data=sim.phone.data
        )
        sim.c.hass.config_entries.async_entries.return_value = [sim.phone, other]
    elif problem == "unregistered_car":
        sim.c.vehicles = []
    elif problem == "stale_data":
        sim.c.last_update_success = False
    with pytest.raises(ServiceValidationError):
        await sim.auto.enable(OWNER)
    assert not sim.auto.enabled
    sim.assert_no_attempts()


async def planned(sim, auto_extend, *, session=SESSION, guard=lambda p: True, fail=False):
    """Replace only the scheduled start. Renewal attempts continue through Simulation.renew."""
    params = {
        "vehicle": session.vehicle,
        "city_id": session.city_id,
        "zone_id": session.zone_id,
        "confirm": True,
    }

    async def start(action, data, *, guard, user_id, notification_source):
        assert (action, data, user_id) == ("start_parking", params, OWNER)
        assert notification_source == "plan"
        if not guard(None):
            raise ServiceValidationError("vetoed")
        if sim.auto.state.get("vehicle") == session.vehicle:
            assert sim.saved.get("pending_skip")
        sim.c.data = [session]
        if fail:
            raise HomeAssistantError("uncertain result")
        return {"verified": True, "app_verified": True, "parking": session.summary()}

    sim.c.change.side_effect = start
    try:
        return await sim.auto.start_planned(OWNER, sim.phone.entry_id, params, auto_extend, guard)
    finally:
        sim.c.change.side_effect = sim.change


async def test_plan_skip_binds_to_transaction_through_reboot_and_manual_extension(sim):
    result = await planned(sim, False)
    assert result["app_verified"] and sim.auto.enabled
    assert sim.auto.attributes["plan_auto_extend"] is False
    assert not sim.auto.manages(CAR)
    sim.auto.close()
    await sim.boot()
    await sim.at(PROMPT, SESSION)
    await sim.at(EXTEND, SESSION)
    await sim.at(END, FINAL)
    await sim.at(CLOSE - 30 * MINUTE, FINAL)
    assert sim.auto.status == "skipped"
    assert not sim.writes
    sim.send.assert_not_awaited()
    await sim.at(CLOSE)
    assert sim.auto.enabled and sim.auto.attributes["plan_auto_extend"] is None
    await sim.at(TOMORROW.end - 30 * MINUTE, TOMORROW)
    assert set(sim.actions()) == {"restart", "skip"}


async def test_temporary_renewal_matches_one_session_and_restores_off_after_extension(sim):
    await sim.auto.disable(OWNER)
    await planned(sim, True)
    assert sim.auto.enabled and sim.auto.attributes["plan_auto_extend"] is True
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    sim.auto.close()
    await sim.boot()
    await sim.at(EXTEND, SESSION)
    assert [action for action, _ in sim.writes] == ["renewal"]
    await sim.at(CLOSE - 30 * MINUTE, FINAL)
    assert sim.auto.status == "final"
    await sim.at(CLOSE)
    assert not sim.auto.enabled and sim.saved == {}
    assert sim.actions() == {}
    await sim.at(TOMORROW.end - 30 * MINUTE, TOMORROW)
    assert sim.auto.status == "off"


@pytest.mark.parametrize("parked", [[], [replace(SESSION, id=123)], [replace(SESSION, zone_id=123)]])
async def test_temporary_renewal_does_not_transfer_to_another_transaction(sim, parked):
    await sim.auto.disable(OWNER)
    await planned(sim, True)
    await sim.at(PROMPT, *parked)
    assert not sim.auto.enabled and not sim.writes
    sim.send.assert_not_awaited()


async def test_consecutive_plans_never_turn_a_temporary_setting_into_a_standing_one(sim):
    await sim.auto.disable(OWNER)
    await planned(sim, True)
    sim.c.data = []
    await planned(sim, False, session=replace(SESSION, id=42))
    assert sim.saved == {}
    await sim.at(PROMPT, SESSION)
    assert not sim.auto.enabled and not sim.writes


async def test_plan_matching_standing_preference_keeps_it(sim):
    await planned(sim, True)
    await sim.at(PROMPT, SESSION)
    assert sim.auto.status == "asking" and sim.auto.attributes["plan_auto_extend"] is None
    await sim.approve()
    await sim.at(EXTEND, SESSION)
    assert len(sim.writes) == 1
    await sim.at(CLOSE)
    assert sim.auto.enabled


async def test_plan_cannot_move_an_existing_preference_or_replace_another_owner(sim):
    car2 = replace(SESSION, vehicle="00000002")
    with pytest.raises(ServiceValidationError):
        await planned(sim, True, session=car2)
    sim.assert_no_attempts()
    previous = sim.saved.copy()
    await planned(sim, False, session=car2)
    assert sim.saved == previous
    sim.phone.data["user_id"] = "another"
    with pytest.raises(ServiceValidationError):
        sim.auto.check_plan("another", sim.phone.entry_id, CAR, False)
    assert sim.saved == previous


async def test_interrupted_plan_skip_still_suppresses_renewal(sim):
    with pytest.raises(HomeAssistantError):
        await planned(sim, False, fail=True)
    assert "pending_skip" in sim.saved
    sim.auto.close()
    await sim.boot()
    await sim.at(PROMPT, SESSION)
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "skipped" and not sim.writes
    await sim.at(END)
    assert sim.auto.enabled and sim.auto.attributes["plan_auto_extend"] is None
    sim.send.assert_not_awaited()


async def test_vetoed_plan_preserves_original_preferences(sim):
    previous = sim.saved.copy()
    with pytest.raises(ServiceValidationError):
        await planned(sim, False, guard=lambda p: False)
    assert sim.saved == previous
    await sim.at(PROMPT, SESSION)
    assert sim.auto.status == "asking"


async def test_plan_memory_must_be_durable_before_starting(sim):
    sim.store.async_save.side_effect = OSError()
    with pytest.raises(OSError):
        await planned(sim, False)
    sim.assert_no_attempts()


async def test_pending_plan_reconciles_before_a_concurrent_renewal_job(sim):
    jobs = []
    sim.c.entry.async_create_background_task.side_effect = lambda hass, task, name: jobs.append(
        asyncio.create_task(task)
    )
    sim.c.async_update_listeners.side_effect = sim.auto.queue
    sim.now = PROMPT
    await planned(sim, False)
    assert jobs
    await asyncio.gather(*jobs)
    assert sim.auto.status == "skipped" and not sim.writes
    sim.send.assert_not_awaited()


async def test_plan_for_tomorrow_avoids_duplicate_end_of_day_offer(sim):
    sim.c.planner.conflicts.return_value = True
    await sim.at(CLOSE - 30 * MINUTE, FINAL)
    await sim.at(CLOSE)
    sim.c.planner.conflicts.assert_called_once_with(CAR, MORNING.date())
    assert sim.actions() == {} and sim.auto.status != "offer"
    await sim.at(MORNING)
    assert not sim.writes


@pytest.mark.parametrize("refresh_first", [True, False])
async def test_plan_that_arrived_after_offer_blocks_duplicate_morning_approval(sim, refresh_first):
    actions = await sim.offer()
    sim.c.planner.conflicts.return_value = True
    if refresh_first:
        await sim.at(CLOSE + MINUTE)
    await sim.press(actions["tomorrow"])
    assert sim.actions() == {} and sim.auto.status != "offer"
    await sim.at(MORNING)
    assert not sim.writes


async def test_unverified_plan_never_turns_on_a_disabled_switch(sim):
    await sim.auto.disable(OWNER)
    with pytest.raises(HomeAssistantError):
        await planned(sim, True, fail=True)
    await sim.at(PROMPT, SESSION)
    assert not sim.auto.enabled and sim.saved == {}
    sim.send.assert_not_awaited()


async def test_extension_respects_budget_and_reports_specific_reason(sim):
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    sim.c.renewal.from_phone = AsyncMock(side_effect=automatic.SpendingBlocked("מגבלה חודשית"))
    await sim.at(EXTEND, SESSION)
    assert not sim.writes and sim.auto.status == "blocked"
    assert "מגבלה חודשית" in sim.send.await_args.args[2]["message"]
    await sim.at(EXTEND + MINUTE, SESSION)
    sim.c.renewal.from_phone.assert_awaited_once()


async def _fail_extension(sim):
    sim.reply = HomeAssistantError("provider details must stay private")
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    await sim.at(EXTEND, SESSION)
    assert sim.auto.status == "blocked"
    assert sim.send.await_count == 2
    assert sim.send.await_args.args[2]["title"] == "Cello · נדרשת בדיקה"
    assert "15:00" in sim.send.await_args.args[2]["message"]
    assert "provider details" not in repr(sim.send.await_args)


async def test_alert_suppression_is_per_session_durable_and_only_after_success(sim):
    await _fail_extension(sim)
    assert sim.auto.manages(CAR, SESSION)
    assert not sim.auto.manages(CAR, replace(SESSION, id=999))
    assert not sim.auto.manages(CAR, FINAL)
    assert not sim.auto.manages("other", SESSION)
    await sim.boot()
    await sim.at(EXTEND + MINUTE, SESSION)
    assert sim.auto.manages(CAR, SESSION)
    assert sim.send.await_count == 2 and len(sim.writes) == 1


async def test_failed_push_leaves_fallback_warning_enabled(sim):
    sim.send.side_effect = [None, HomeAssistantError("offline")]
    await _fail_extension(sim)
    assert not sim.auto.manages(CAR, SESSION)
    sim.c.update_warnings.assert_called_once_with(sim.c.data)
    await sim.boot()
    assert not sim.auto.manages(CAR, SESSION)


async def test_early_alert_keeps_expiry_fallback(sim):
    sim.c.stats.rates.return_value = []
    await sim.at(PROMPT, SESSION)
    assert sim.auto.status == "blocked"
    assert not sim.auto.manages(CAR, SESSION)
    sim.assert_no_attempts()


async def test_verified_renewal_sends_one_success_with_same_tag(sim):
    sim.reply = {"verified": True, "app_verified": True, "vehicle": CAR, "parking": FINAL.summary()}
    await sim.at(PROMPT, SESSION)
    await sim.approve()
    tag = sim.send.await_args.args[2]["data"]["tag"]
    await sim.at(EXTEND, SESSION)
    await sim.at(EXTEND + MINUTE, FINAL)
    assert sim.send.await_count == 2
    success = sim.send.await_args.args[2]
    assert success["title"] == "Cello"
    assert success["message"] == "החניה הוארכה" and success["data"]["tag"] == tag
    assert "actions" not in success["data"]
    sim.c.client.active.assert_not_awaited()
    sim.c.client.app_active.assert_not_awaited()


@pytest.mark.parametrize("same", [False, True])
async def test_verified_later_coverage_is_accurate_once_and_never_retries(sim, same):
    await _fail_extension(sim)
    tag = sim.send.await_args.args[2]["data"]["tag"]
    await sim.at(EXTEND + MINUTE, SESSION)
    await sim.at(END)
    updated = FINAL if same else replace(FINAL, id=123, start=END + timedelta(seconds=3))
    if not same:
        await sim.at(END, updated)
        sim.c.client.app_active.assert_not_awaited()
    check = END + MINUTE
    sim.c.client.active.side_effect = lambda: list(sim.c.data)
    sim.c.client.app_active.side_effect = [
        CelloError("offline"),
        [],
        [SESSION],
        [replace(updated, server_time=check)],
    ]
    for _ in range(3):
        await sim.at(check, updated)
        sim.c.observe_coverage.assert_not_called()
        assert sim.send.await_count == 2
    await sim.at(check, updated)
    sim.c.observe_coverage.assert_called_once_with(sim.c.data[0], same_session=same)
    sim.c.journal.record.assert_called_with("auto_extended_late" if same else "auto_follow_on")
    message = sim.send.await_args.args[2]
    assert ("נמצאה חניה חדשה" in message["title"]) is not same
    assert "18:00" in message["message"] and message["data"]["tag"] == tag
    assert "אוטומטית" not in repr(message)
    await sim.at(check + MINUTE, updated)
    assert sim.send.await_count == 3
    assert sim.c.client.app_active.await_count == sim.c.client.active.await_count == 4
    assert len(sim.writes) == 1


@pytest.mark.parametrize(
    "candidate",
    [
        replace(FINAL, id=43, start=EXTEND - MINUTE),
        replace(FINAL, id=43, start=END, city_id=100),
        replace(FINAL, id=43, start=END, zone_id=100),
        replace(FINAL, id=43, start=END, tariff_id=100),
        replace(FINAL, id=43, start=END, vehicle="other"),
        replace(FINAL, id=43, start=END, end=END + MINUTE),
        replace(FINAL, start=END),
    ],
)
async def test_later_unrelated_coverage_does_not_replace_block_notice(sim, candidate):
    await _fail_extension(sim)
    await sim.at(END + MINUTE, candidate)
    sim.c.client.active.assert_not_awaited()
    sim.c.client.app_active.assert_not_awaited()
    sim.c.observe_coverage.assert_not_called()
    assert sim.send.await_count == 2 and len(sim.writes) == 1


async def test_expired_followup_or_verified_manual_action_keeps_its_own_status(sim):
    await _fail_extension(sim)
    sim.c.client.active.side_effect = sim.c.client.app_active.side_effect = lambda: list(sim.c.data)
    sim.c.observe_coverage.return_value = False
    await sim.at(END, FINAL)
    assert sim.send.await_count == 2
    sim.c.observe_coverage.assert_called_once_with(sim.c.data[0], same_session=True)
    sim.c.observe_coverage.return_value = True
    await sim.at(END + MINUTE, FINAL)
    assert sim.send.await_count == 2 and len(sim.writes) == 1


async def test_followup_expires_without_reactivation(sim):
    await _fail_extension(sim)
    await sim.at(END + 6 * MINUTE, FINAL)
    sim.c.client.active.assert_not_awaited()
    sim.c.client.app_active.assert_not_awaited()
    assert sim.send.await_count == 2 and len(sim.writes) == 1


FRIDAY_CLOSE = MORNING.replace(hour=15, minute=30)
FRIDAY_FINAL = replace(TOMORROW, end=FRIDAY_CLOSE)
SUNDAY = MORNING.replace(hour=7, minute=30) + timedelta(days=2)


@pytest.mark.parametrize("mode", ["final", "reminded", "skipped", "late_wake"])
async def test_weekend_closing_offer_once_without_payment(sim, mode):
    if mode == "final":
        await sim.at(FRIDAY_CLOSE - 30 * MINUTE, FRIDAY_FINAL)
    else:
        early = replace(FRIDAY_FINAL, end=FRIDAY_CLOSE - 30 * MINUTE + timedelta(seconds=35))
        await sim.at(early.end - 30 * MINUTE, early)
        actions = sim.actions()
        if mode == "skipped":
            await sim.approve()
            await sim.press(actions["skip"])
        await sim.at(early.end - 5 * MINUTE, early)
        assert sim.auto.status == ("skipped" if mode == "skipped" else "reminded")
        assert "restart_approved" not in sim.saved
        assert sim.timer.call_args.args[-1] == FRIDAY_CLOSE
        await sim.press(actions["restart"])
        if mode != "late_wake":
            await sim.at(early.end)
            assert sim.auto.status == "final"
        sim.auto.close()
        await sim.boot()
    count = sim.send.await_count
    await sim.at(FRIDAY_CLOSE)
    assert sim.auto.status == "offer"
    assert sim.timer.call_args.args[-1] == SUNDAY
    assert sim.auto.attributes["tomorrow_at"] == SUNDAY.isoformat()
    assert sim.auto.attributes["tomorrow_price"] == WEEK["HourPrice"]
    assert sim.saved["tomorrow_id"] == WEEK["ID"]
    assert set(sim.actions()) == {"tomorrow", "cancel"}
    notice = sim.send.await_args.args[2]
    assert all(text in notice["message"] for text in ("יום ראשון", "10.02", "07:30", "6.00", "ללא אישור"))
    assert "ראשון" in notice["data"]["actions"][0]["title"] and "מחר" not in str(notice)
    sim.c.journal.record.assert_called_with("auto_offer")
    sim.c.planner.conflicts.assert_called_with(CAR, SUNDAY.date())
    await sim.at(FRIDAY_CLOSE + MINUTE)
    sim.auto.close()
    await sim.boot()
    await sim.at(SUNDAY - timedelta(days=1))
    assert sim.send.await_count == count + 1
    assert sim.auto.status == "offer"
    await sim.at(SUNDAY)
    sim.assert_no_attempts()


@pytest.mark.parametrize("change", ["none", "earlier", "price", "conflict", "cancel"])
async def test_explicit_sunday_consent_is_separate_from_skip_and_rechecked(sim, change):
    early = replace(FRIDAY_FINAL, end=FRIDAY_CLOSE - 30 * MINUTE)
    await sim.at(early.end - 30 * MINUTE, early)
    await sim.press(sim.actions()["skip"])
    await sim.at(early.end)
    await sim.at(FRIDAY_CLOSE)
    await sim.press(sim.actions()["tomorrow"])
    assert sim.auto.status == "scheduled"
    await sim.at(SUNDAY - timedelta(days=1))
    sim.assert_no_attempts()
    if change == "earlier":
        sim.c.client.tariffs.return_value = [FRIDAY, {**WEEK, "BeginAt": "07:29"}]
    elif change == "price":
        sim.c.client.tariffs.return_value = [FRIDAY, {**WEEK, "HourPrice": 9}]
    elif change == "conflict":
        sim.c.planner.conflicts.return_value = True
    elif change == "cancel":
        await sim.press(sim.actions()["cancel"])
    await sim.at(SUNDAY)
    await sim.at(SUNDAY + MINUTE)
    if change == "none":
        assert sim.writes == [
            (
                "start_parking",
                {
                    "confirm": True,
                    "vehicle": CAR,
                    "city_id": 7,
                    "zone_id": 5,
                    "expected_tariff": WEEK["ID"],
                    "expected_price": WEEK["HourPrice"],
                    "expected_close": SUNDAY.replace(hour=18, minute=0).isoformat(),
                },
            )
        ]
    else:
        sim.assert_no_attempts()


@pytest.mark.parametrize("mode", ["departed", "already_planned", "disabled", "missing_rate", "holiday"])
async def test_no_stale_or_conflicting_sunday_offer(sim, mode):
    early = replace(FRIDAY_FINAL, end=FRIDAY_CLOSE - 28 * MINUTE)
    await sim.at(early.end - 30 * MINUTE, early)
    await sim.at(early.end - 5 * MINUTE, early)
    if mode == "departed":
        await sim.at(early.end - 2 * MINUTE)
    elif mode == "disabled":
        await sim.auto.disable(OWNER)
    elif mode == "already_planned":
        sim.c.planner.conflicts.side_effect = lambda vehicle, day: vehicle == CAR and day == SUNDAY.date()
    elif mode == "missing_rate":
        sim.c.client.tariffs.return_value = [FRIDAY]
    elif mode == "holiday":
        sim.auto._calendar.return_value = {SUNDAY.date()}
    await sim.at(early.end)
    await sim.at(FRIDAY_CLOSE)
    count = sim.send.await_count
    await sim.at(FRIDAY_CLOSE + MINUTE)
    assert not sim.actions() and sim.auto.status not in ("offer", "scheduled")
    assert sim.send.await_count == count
    if mode == "already_planned":
        sim.c.journal.record.assert_called_with("auto_covered")
    sim.assert_no_attempts()


async def test_failed_offer_push_leaves_dashboard_offer_without_resending(sim):
    await sim.at(FRIDAY_CLOSE - 30 * MINUTE, FRIDAY_FINAL)
    sim.send.side_effect = HomeAssistantError("offline")
    await sim.at(FRIDAY_CLOSE)
    assert sim.auto.status == "offer"
    sim.c.journal.record.assert_called_with("auto_offer_failed")
    await sim.at(FRIDAY_CLOSE + MINUTE)
    assert sim.send.await_count == 2
    sim.assert_no_attempts()
