"""Exercise Cello setup, reauthentication and warning options entirely offline."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol
from homeassistant.data_entry_flow import AbortFlow

from custom_components.cello import config_flow
from custom_components.cello.api import AuthError, CelloError

PHONE = "0500000000"
CODE = "012345"
REGISTRATION = "synthetic-registration"
FORM = {"phone": PHONE, "registration": REGISTRATION}
ACCOUNT = {
    "customer_id": "100001",
    "token": "synthetic-token",
    "app_key": "synthetic-app-key",
    "session_id": "synthetic-session",
}
OTHER = {**ACCOUNT, "customer_id": "100002", "token": "synthetic-other-token"}


@pytest.fixture
def setup_flow(monkeypatch, tmp_path):
    flow = config_flow.CelloConfigFlow()
    flow.hass = MagicMock()
    flow.hass.config.path.side_effect = lambda name: str(tmp_path / name)
    flow.hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
    flow.context = {"source": "user"}
    flow.handler = "cello"
    entries = flow.hass.config_entries
    entries.async_entry_for_domain_unique_id.return_value = None
    entries.flow.async_progress_by_handler.return_value = []
    client = SimpleNamespace(request_sms=AsyncMock(), login=AsyncMock(return_value=[ACCOUNT]))
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(config_flow, "CelloClient", factory)
    monkeypatch.setattr(config_flow, "async_get_clientsession", lambda hass: "mock-session")
    return flow, client, factory


async def test_phone_and_registration_are_validated_before_sending_sms(setup_flow):
    flow, client, factory = setup_flow
    form = await flow.async_step_user()
    assert form["step_id"] == "user"
    assert form["data_schema"].schema["registration"].config["type"] == "password"
    for bad in ("", "0200000000", "05000", "+14155550123", "0501234567a", "05012345678"):
        result = await flow.async_step_user({"phone": bad})
        assert result["errors"] == {"phone": "invalid_phone"}
    flow.hass.async_add_executor_job.assert_not_called()
    result = await flow.async_step_user({"phone": PHONE})
    assert result["errors"] == {"registration": "registration_required"}
    factory.assert_not_called()
    client.request_sms.assert_not_awaited()


async def test_local_registration_file_and_login(setup_flow, tmp_path):
    flow, client, factory = setup_flow
    (tmp_path / "cello_registration.txt").write_text(f" {REGISTRATION}\n")
    result = await flow.async_step_user({"phone": "+972 50-000-0000", "registration": "  "})
    assert result["step_id"] == "code"
    assert result["data_schema"].schema["code"].config["type"] == "password"
    assert PHONE not in repr(result) and REGISTRATION not in repr(result)
    flow.hass.async_add_executor_job.assert_awaited_once()
    factory.assert_called_once_with("mock-session", registration=REGISTRATION)
    client.request_sms.assert_awaited_once_with(PHONE)
    result = await flow.async_step_code({"code": CODE})
    client.login.assert_awaited_once_with(PHONE, CODE)
    assert result["type"] == "create_entry"
    assert result["data"] == ACCOUNT
    assert json.loads(json.dumps(result["data"])) == ACCOUNT
    assert result["context"]["unique_id"] == ACCOUNT["customer_id"]
    assert all(secret not in repr(result) for secret in (PHONE, CODE, REGISTRATION))
    assert all(ACCOUNT[key] not in repr(result) for key in ("token", "session_id", "app_key"))
    assert all(secret not in repr(flow) for secret in ACCOUNT.values())


async def test_bad_credentials_can_retry_without_duplicate_sms_or_sensitive_errors(setup_flow, caplog):
    flow, client, factory = setup_flow
    client.request_sms.side_effect = CelloError(REGISTRATION)
    result = await flow.async_step_user(FORM)
    assert result["errors"] == {"base": "sms_failed"}
    assert REGISTRATION not in repr(result)
    client.request_sms.side_effect = None
    result = await flow.async_step_user({**FORM, "registration": f" {REGISTRATION} "})
    assert result["step_id"] == "code"
    factory.assert_called_with("mock-session", registration=REGISTRATION)
    flow.hass.async_add_executor_job.assert_not_called()
    for bad in ("", "12345", "1234567", "abcdef", "０１２３４５"):
        result = await flow.async_step_code({"code": bad})
        assert result["errors"] == {"code": "invalid_code"}
    client.login.assert_not_awaited()
    client.login.side_effect = [AuthError(CODE), CelloError(PHONE), [ACCOUNT]]
    for errors in ({"code": "invalid_auth"}, {"base": "cannot_connect"}):
        result = await flow.async_step_code({"code": CODE})
        assert result["step_id"] == "code"
        assert result["errors"] == errors
        assert CODE not in repr(result) and PHONE not in repr(result)
    assert (await flow.async_step_code({"code": CODE}))["type"] == "create_entry"
    assert client.request_sms.await_count == 2
    assert all(secret not in caplog.text for secret in (CODE, PHONE, REGISTRATION))


async def test_account_choice_is_limited_to_returned_ids(setup_flow):
    flow, client, _ = setup_flow
    client.login.return_value = [ACCOUNT, OTHER]
    await flow.async_step_user(FORM)
    form = await flow.async_step_code({"code": CODE})
    assert form["step_id"] == "account"
    assert form["data_schema"].schema["customer_id"].config["options"] == ["100001", "100002"]
    assert "synthetic" not in repr(form)
    with pytest.raises(vol.Invalid):
        form["data_schema"]({"customer_id": "not-linked"})
    result = await flow.async_step_account({"customer_id": OTHER["customer_id"]})
    assert result["data"] == OTHER
    assert flow.unique_id == OTHER["customer_id"]
    client.login.assert_awaited_once()


async def test_no_accounts_and_duplicate_account_are_not_added(setup_flow):
    flow, client, _ = setup_flow
    client.login.return_value = []
    await flow.async_step_user(FORM)
    assert (await flow.async_step_code({"code": CODE}))["reason"] == "no_accounts"
    client.login.return_value = [ACCOUNT]
    flow.hass.config_entries.async_entry_for_domain_unique_id.return_value = SimpleNamespace(source="user")
    await flow.async_step_user(FORM)
    with pytest.raises(AbortFlow) as raised:
        await flow.async_step_code({"code": CODE})
    assert raised.value.reason == "already_configured"


@pytest.mark.parametrize("matched", [False, True])
async def test_reauth_is_bound_to_original_customer_even_if_account_order_changes(setup_flow, matched):
    flow, client, factory = setup_flow
    entries = flow.hass.config_entries
    old = {**ACCOUNT, "token": "old-token", "app_key": "old-key"}
    entry = SimpleNamespace(entry_id="entry", title="Cello", data=old, unique_id=old["customer_id"])
    entries.async_get_known_entry.return_value = entry
    flow.context = {"source": "reauth", "entry_id": entry.entry_id}
    assert (await flow.async_step_reauth(old))["step_id"] == "user"
    client.request_sms.assert_not_awaited()
    await flow.async_step_user({"phone": PHONE})
    factory.assert_called_once_with("mock-session", app_key=old["app_key"])
    client.login.return_value = [OTHER, ACCOUNT] if matched else [OTHER]
    result = await flow.async_step_code({"code": CODE})
    assert result["type"] == "abort"
    if matched:
        assert result["reason"] == "reauth_successful"
        assert entries.async_update_entry.call_args.kwargs["data"] == ACCOUNT
        entries.async_schedule_reload.assert_called_once_with(entry.entry_id)
    else:
        assert result["reason"] == "wrong_account"
        entries.async_update_entry.assert_not_called()
        entries.async_schedule_reload.assert_not_called()


async def test_warning_minutes_are_whole_and_bounded(setup_flow):
    flow, _, _ = setup_flow
    entry = SimpleNamespace(options={})
    options = flow.async_get_options_flow(entry)
    options.hass = flow.hass
    options.handler = "entry"
    options.hass.config_entries.async_get_known_entry.return_value = entry
    assert (await options.async_step_init())["data_schema"]({}) == {"warning_minutes": 15}
    entry.options["warning_minutes"] = 20
    schema = (await options.async_step_init())["data_schema"]
    assert schema({}) == {"warning_minutes": 20}
    for invalid in (0, 61, 2.5, float("nan")):
        result = await options.async_step_init({"warning_minutes": invalid})
        assert result["errors"] == {"warning_minutes": "invalid_minutes"}
    for valid in (1, 15, 60):
        result = await options.async_step_init(schema({"warning_minutes": valid}))
        assert result["data"] == {"warning_minutes": valid}
        assert isinstance(result["data"]["warning_minutes"], int)
