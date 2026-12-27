"""Map a Cello driver to an HA user, Person, Companion phone and optional return signal."""

from __future__ import annotations

import re
from hashlib import sha256

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import valid_entity_id
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import slugify

SOURCES = ("off", "ios", "bluetooth", "android_auto")
_SENSOR_TYPES = {
    "bluetooth": ("sensor", "bluetooth_connection"),
    "android_auto": ("binary_sensor", "android_auto"),
}
_MAC = r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}"
_PAIRED = re.compile(rf"({_MAC})(?: \((.*)\))?")
_OPAQUE = re.compile("[0-9a-f]{32}")


def platform(app) -> str | None:
    if app.data.get("os_name") == "iOS" and str(app.data.get("model", "")).startswith("iPhone"):
        return "ios"
    if app.data.get("os_name") == "Android":
        return "android"
    return None


def mobile_phone(hass, owner, phone=None):
    """Identify one loaded phone by exact user, config entry and unambiguous notify service."""
    if not owner:
        return None
    apps = [p for p in hass.config_entries.async_entries("mobile_app") if not p.disabled_by]
    matches = [
        p
        for p in apps
        if p.data.get("user_id") == owner
        and (phone is None or phone == p.entry_id)
        and p.state is ConfigEntryState.LOADED
        and platform(p)
    ]
    if len(matches) != 1:
        return None
    app = matches[0]
    device = app.data.get("device_id")
    if platform(app) == "android" and (not isinstance(device, str) or not device.strip()):
        return None
    if device and sum(p.data.get("device_id") == device for p in apps) != 1:
        return None
    name = app.data.get("device_name")
    if not isinstance(name, str) or not name.strip():
        return None
    service = slugify("mobile_app_" + name)
    names = [slugify("mobile_app_" + str(p.data.get("device_name") or "")) for p in apps]
    if names.count(service) != 1 or not hass.services.has_service("notify", service):
        return None
    return app, service


def person_matches(hass, owner: str, person_id: str) -> bool:
    """A real Person is authoritative only for its linked user. GPS availability is irrelevant."""
    if (
        not owner
        or not isinstance(person_id, str)
        or not person_id.startswith("person.")
        or not valid_entity_id(person_id)
    ):
        return False
    state = hass.states.get(person_id)
    if (
        not state
        or state.state == "unavailable"
        or state.attributes.get("restored")
        or state.attributes.get("user_id") != owner
    ):
        return False
    entry = er.async_get(hass).async_get(person_id)
    return bool(entry and entry.platform == "person" and not entry.disabled_by)


def valid_binding(link: dict) -> bool:
    """Accept legacy phone-only bindings. A missing source is always off."""
    if not isinstance(link, dict) or not {"owner", "phone"}.issubset(link):
        return False
    if link.keys() - {"owner", "phone", "person", "source", "bluetooth"}:
        return False
    if not all(isinstance(value, str) and value.strip() for value in link.values()):
        return False
    source, person = link.get("source", "off"), link.get("person")
    if person and (not person.startswith("person.") or not valid_entity_id(person)):
        return False
    if source not in SOURCES or (source != "off" and not person):
        return False
    if source == "bluetooth":
        return bool(_OPAQUE.fullmatch(link.get("bluetooth", "")))
    return "bluetooth" not in link


def _registry_id(hass, app) -> str | None:
    device_id = app.data.get("device_id")
    if not isinstance(device_id, str) or not device_id:
        return None
    devices = [
        device.id
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), app.entry_id)
        if not device.disabled_by and ("mobile_app", device_id) in device.identifiers
    ]
    return devices[0] if len(devices) == 1 else None


def _sensors(hass, app, registry_id: str) -> dict[str, str]:
    """Match Companion sensor IDs, even when the user has renamed the entities."""
    prefix = app.data.get("webhook_id")
    if not isinstance(prefix, str) or not prefix:
        return {}
    rows = er.async_entries_for_config_entry(er.async_get(hass), app.entry_id)
    result = {}
    for source, (domain, suffix) in _SENSOR_TYPES.items():
        matches = [
            row.entity_id
            for row in rows
            if row.platform == "mobile_app"
            and row.domain == domain
            and row.config_entry_id == app.entry_id
            and row.device_id == registry_id
            and not row.disabled_by
            and row.unique_id == f"{prefix}_{suffix}"
        ]
        if len(matches) == 1:
            result[source] = matches[0]
    return result


def _devices(values, phone: str) -> dict[str, str] | None:
    """Companion reports 'address (name)' or the address alone. Never publish either address."""
    if not isinstance(values, (list, tuple)):
        return None
    devices = {}
    for raw in values:
        if not isinstance(raw, str) or not (match := _PAIRED.fullmatch(raw)):
            return None
        mac = match[1].upper()
        if mac in {"00:00:00:00:00:00", "02:00:00:00:00:00", "FF:FF:FF:FF:FF:FF"}:
            return None
        key = sha256(f"cello:bt:{phone}:{mac}".encode()).hexdigest()[:32]
        name = (match[2] or "").strip()
        if not name.isprintable() or re.search(r"(?:[0-9a-f]{2}[:-]?){6}", name, re.I):
            name = ""
        devices[key] = name[:64] or "Bluetooth"
    return devices


def _usable(state) -> bool:
    return bool(
        state
        and state.state not in ("unknown", "unavailable", "", None)
        and not state.attributes.get("restored")
    )


def phone_options(hass, app) -> dict:
    """Only source availability and safe paired-device labels go to the dashboard."""
    kind = platform(app)
    sensors = {}
    if kind == "android" and (registry_id := _registry_id(hass, app)):
        sensors = _sensors(hass, app, registry_id)
    choices = []
    if entity_id := sensors.get("bluetooth"):
        state = hass.states.get(entity_id)
        if _usable(state):
            paired = _devices(state.attributes.get("paired_devices"), app.entry_id)
            choices = [{"id": key, "name": f"{label} · {key[:6]}"} for key, label in (paired or {}).items()]
    return {
        "platform": kind,
        "bluetooth_devices": choices,
        "bluetooth_available": "bluetooth" in sensors,
        "android_auto_available": "android_auto" in sensors,
    }


def connected(state, binding: dict) -> bool | None:
    """A missing or malformed sample is never a disconnection or a new connection."""
    if not _usable(state):
        return None
    if binding.get("source") == "android_auto":
        return {"on": True, "off": False}.get(state.state)
    if binding.get("source") != "bluetooth":
        return None
    phone, key = binding.get("phone"), binding.get("bluetooth")
    if not phone or not key:
        return None
    paired = _devices(state.attributes.get("paired_devices"), phone)
    online = _devices(state.attributes.get("connected_paired_devices"), phone)
    if not paired or key not in paired or online is None or not online.keys() <= paired.keys():
        return None
    return key in online


async def resolve_link(hass, binding: dict) -> dict | None:
    """Recheck the driver, handset and source ownership before using a return signal."""
    if not valid_binding(binding) or binding.get("source", "off") == "off":
        return None
    user = await hass.auth.async_get_user(binding["owner"])
    if not user or not user.is_active or not user.is_admin:
        return None
    if not person_matches(hass, binding["owner"], binding["person"]):
        return None
    pair = mobile_phone(hass, binding["owner"], binding["phone"])
    if not pair:
        return None
    app, service = pair
    registry_id = _registry_id(hass, app)
    if not registry_id:
        return None
    kind = platform(app)
    source = binding["source"]
    entity_id = None
    if source in _SENSOR_TYPES:
        if kind != "android" or not (entity_id := _sensors(hass, app, registry_id).get(source)):
            return None
    elif kind != "ios":
        return None
    return {
        "service": service,
        "device_id": app.data["device_id"],
        "registry_id": registry_id,
        "entity_id": entity_id,
        "platform": kind,
    }
