"""Actionable Companion notifications. Tests use HA event objects and no external clients."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, Event, EventOrigin

from custom_components.cello.automatic import valid_mobile_reply

USER = "synthetic-user"
APP = "synthetic-app"
DEVICE = "synthetic-device"


def reply(*, owner=USER, parent=None, origin=EventOrigin.remote, **fields):
    return Event(
        "mobile_app_notification_action",
        {"action": "synthetic-action", **fields},
        origin=origin,
        context=Context(user_id=owner, parent_id=parent),
    )


@pytest.fixture(params=["iOS", "Android"])
def endpoint(request):
    hass = Mock()
    app = SimpleNamespace(
        entry_id=APP,
        state=ConfigEntryState.LOADED,
        disabled_by=None,
        data={
            "user_id": USER,
            "os_name": request.param,
            "model": "iPhone" if request.param == "iOS" else "Synthetic",
            "device_name": "Phone",
            "device_id": DEVICE,
        },
    )
    hass.config_entries.async_entries.return_value = [app]
    hass.services.has_service.return_value = True
    return hass, app


def test_registration_id_is_mandatory_on_android_and_checked_if_sent_on_ios(endpoint):
    hass, app = endpoint
    assert valid_mobile_reply(hass, reply(), USER, APP) is (app.data["os_name"] == "iOS")
    assert valid_mobile_reply(hass, reply(device_id=DEVICE), USER, APP)
    for other in (APP, "another-device", None, "", 1, [DEVICE]):
        assert not valid_mobile_reply(hass, reply(device_id=other), USER, APP)


@pytest.mark.parametrize(
    "change",
    [
        {"origin": EventOrigin.local},
        {"owner": "other-owner"},
        {"owner": None},
        {"parent": "automation"},
    ],
)
def test_remote_direct_authenticated_user_is_required(endpoint, change):
    hass, _ = endpoint
    assert not valid_mobile_reply(hass, reply(device_id=DEVICE, **change), USER, APP)


@pytest.mark.parametrize("problem", ["disabled", "unloaded", "changed", "missing", "collision", "renamed"])
def test_invalid_registration_cannot_reuse_notification(endpoint, problem):
    hass, app = endpoint
    event = reply(device_id=DEVICE)
    assert valid_mobile_reply(hass, event, USER, APP)
    if problem == "disabled":
        app.disabled_by = "user"
    elif problem == "unloaded":
        app.state = ConfigEntryState.NOT_LOADED
    elif problem == "changed":
        app.data["user_id"] = "someone-else"
    elif problem == "missing":
        hass.services.has_service.return_value = False
    elif problem == "collision":
        other = deepcopy(app)
        other.entry_id = "new-app"
        other.data.update(device_id="other-device", user_id="someone-else")
        hass.config_entries.async_entries.return_value.append(other)
    elif problem == "renamed":
        app.entry_id = "replacement-app"
    assert not valid_mobile_reply(hass, event, USER, APP)
