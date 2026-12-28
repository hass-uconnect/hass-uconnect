"""Frontend (Lovelace) helpers for the Uconnect integration.

Provides:
- A websocket command returning discovered vehicles with entity mapping.
- Automatic registration of the card JS as a Lovelace resource.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

from homeassistant.components import websocket_api
from homeassistant.components.frontend import add_extra_js_url, remove_extra_js_url
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

_DATA_KEY = "_frontend_cards_setup"
_RESOURCE_SCHEDULED_KEY = "_frontend_cards_resource_scheduled"
_RESOURCE_ID_KEY = "_frontend_cards_resource_id"
_EXTRA_JS_KEY = "_frontend_cards_extra_js"

_STATIC_BASE_URL = "/uconnect/uconnect-vehicle-card.js"
_STATIC_RELATIVE_PATH = Path(__file__).parent / "frontend" / "uconnect-vehicle-card.js"


def _versioned_url() -> str:
    """Return the card URL with a hash of the JS, so browsers drop a cached old card.

    The static path is served with long-lived cache headers: without a query that
    changes with the content, an updated card would not load until the cache expires.
    """
    try:
        digest = hashlib.sha256(_STATIC_RELATIVE_PATH.read_bytes()).hexdigest()[:12]
    except OSError:
        return _STATIC_BASE_URL
    return f"{_STATIC_BASE_URL}?v={digest}"


async def _async_register_lovelace_resource(
    hass: HomeAssistant, url: str
) -> str | None:
    """Register the card JS as a Lovelace resource.

    Defers loading of the ResourceStorageCollection to avoid corrupting
    existing resources when the collection has not been loaded from disk yet.
    """
    try:
        lovelace_data = hass.data.get("lovelace")
        if lovelace_data is None:
            _LOGGER.debug("Lovelace data not available, skipping resource registration")
            return None

        resources = getattr(lovelace_data, "resources", None)
        if resources is None:
            _LOGGER.debug(
                "Lovelace resources not available, skipping resource registration"
            )
            return None

        # The resources of YAML mode dashboards are read-only
        if not hasattr(resources, "async_create_item"):
            _LOGGER.debug("Lovelace resources are read-only, skipping registration")
            return None

        # Mirror the lazy-load guard that ResourceStorageCollection uses
        # internally.  Calling async_create_item() on an unloaded collection
        # would overwrite the storage file, destroying all existing resources.
        if hasattr(resources, "loaded") and not resources.loaded:
            await resources.async_load()
            resources.loaded = True

        for item in resources.async_items():
            if item.get("url", "").split("?", 1)[0] != _STATIC_BASE_URL:
                continue
            if item.get("url") != url:
                await resources.async_update_item(
                    item["id"], {"res_type": "module", "url": url}
                )
            return item["id"]

        item = await resources.async_create_item({"res_type": "module", "url": url})
        return item["id"]
    except Exception as err:
        _LOGGER.warning("Unable to register Lovelace resource: %s", err)
        return None


async def _async_unregister_lovelace_resource(
    hass: HomeAssistant, resource_id: str
) -> None:
    """Remove the Lovelace resource entry."""
    try:
        lovelace_data = hass.data.get("lovelace")
        if lovelace_data is None:
            return
        resources = getattr(lovelace_data, "resources", None)
        if resources is None:
            return
        await resources.async_delete_item(resource_id)
    except Exception as err:
        _LOGGER.debug("Unable to remove Lovelace resource %s: %s", resource_id, err)


async def async_setup_frontend_cards(hass: HomeAssistant) -> None:
    """Set up websocket API and register the card JS as a Lovelace resource.

    Safe to call multiple times across multiple config entries. The websocket
    command and static path are registered once, the Lovelace resource again
    after it was removed by unloading the last entry (e.g. on a reload).
    """
    domain_data = hass.data.setdefault(DOMAIN, {})
    if not domain_data.get(_DATA_KEY):
        await _async_register_static(hass)
        domain_data[_DATA_KEY] = True

    if domain_data.get(_RESOURCE_SCHEDULED_KEY):
        return
    domain_data[_RESOURCE_SCHEDULED_KEY] = True

    # Defer Lovelace resource registration until HA is fully started.
    # During startup ResourceStorageCollection may not be loaded yet.
    async def _register_resource(_event: Any = None) -> None:
        url = await hass.async_add_executor_job(_versioned_url)
        resource_id = await _async_register_lovelace_resource(hass, url)
        if resource_id:
            domain_data[_RESOURCE_ID_KEY] = resource_id
            _LOGGER.debug("Registered Lovelace resource %s", resource_id)
        elif not domain_data.get(_EXTRA_JS_KEY):
            # No resource can be added e.g. in YAML mode: load the card JS on
            # every frontend page instead
            try:
                add_extra_js_url(hass, url)
            except Exception as err:
                _LOGGER.debug("Unable to add the card JS as extra module: %s", err)
                return
            domain_data[_EXTRA_JS_KEY] = url
            _LOGGER.info(
                "Lovelace resource not registered (YAML mode?), "
                "loading the vehicle card as an extra frontend module"
            )

    if hass.state is CoreState.running:
        _LOGGER.debug("HA running, registering Lovelace resource now")
        await _register_resource()
    else:
        _LOGGER.debug("HA starting, deferring Lovelace resource registration")
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _register_resource)


async def _async_register_static(hass: HomeAssistant) -> None:
    """Register the websocket command and the card JS static path."""

    try:
        websocket_api.async_register_command(hass, websocket_vehicle_cards)
    except Exception as err:
        _LOGGER.debug("Unable to register websocket command: %s", err)

    try:
        from homeassistant.components.http import StaticPathConfig

        if not _STATIC_RELATIVE_PATH.exists():
            _LOGGER.warning(
                "Frontend card JS missing at %s; vehicle card unavailable",
                _STATIC_RELATIVE_PATH,
            )
        else:
            await hass.http.async_register_static_paths(
                [StaticPathConfig(_STATIC_BASE_URL, str(_STATIC_RELATIVE_PATH), True)]
            )
            _LOGGER.debug("Registered static path %s", _STATIC_BASE_URL)
    except Exception as err:
        _LOGGER.debug("Unable to register static path: %s", err)


async def async_unload_frontend_cards_if_last_entry(
    hass: HomeAssistant,
) -> None:
    """Remove the Lovelace resource, called when no Uconnect entries remain."""
    domain_data: dict[str, Any] | None = hass.data.get(DOMAIN)
    if not domain_data:
        return

    domain_data.pop(_RESOURCE_SCHEDULED_KEY, None)
    resource_id = domain_data.pop(_RESOURCE_ID_KEY, None)
    if isinstance(resource_id, str) and resource_id:
        await _async_unregister_lovelace_resource(hass, resource_id)

    extra_js_url = domain_data.pop(_EXTRA_JS_KEY, None)
    if extra_js_url:
        try:
            remove_extra_js_url(hass, extra_js_url)
        except Exception as err:
            _LOGGER.debug("Unable to remove the card JS extra module: %s", err)


# ---- Websocket API ----


def _build_unique_id_map(hass: HomeAssistant) -> dict[str, str]:
    """Build a mapping from unique_id to entity_id for uconnect entities."""
    try:
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        mapping: dict[str, str] = {}
        for config_entry in hass.config_entries.async_entries(DOMAIN):
            for entry in er.async_entries_for_config_entry(
                registry, config_entry.entry_id
            ):
                if entry.platform != DOMAIN:
                    continue
                if entry.unique_id and entry.entity_id:
                    mapping[entry.unique_id] = entry.entity_id
        return mapping
    except Exception:
        return {}


def _normalize_vin_from_identifiers(
    identifiers: set[tuple[str, str]],
) -> str | None:
    for identifier in identifiers:
        if identifier[0] == DOMAIN and isinstance(identifier[1], str) and identifier[1]:
            return identifier[1]
    return None


def _build_vehicle_list(hass: HomeAssistant) -> list[dict[str, Any]]:
    from homeassistant.helpers import device_registry as dr

    dev_reg = dr.async_get(hass)
    unique_id_map = _build_unique_id_map(hass)

    devices = {
        device.id: device
        for config_entry in hass.config_entries.async_entries(DOMAIN)
        for device in dr.async_entries_for_config_entry(dev_reg, config_entry.entry_id)
    }

    vehicles: list[dict[str, Any]] = []
    for device in devices.values():
        vin = _normalize_vin_from_identifiers(device.identifiers)
        if not vin:
            continue

        name = device.name_by_user or device.name or vin
        device_id = getattr(device, "id", None)

        entities: dict[str, str] = {}

        # Simple key -> unique_id suffix mapping.
        # Unique IDs in hass-uconnect are "uconnect_{vin}_{key}".
        simple_mappings: list[tuple[str, str]] = [
            ("image", "image"),
            ("soc", "state_of_charge"),
            ("extrapolated_soc", "extrapolated_soc"),
            ("charging_rate", "charging_rate"),
            ("range", "distance_to_empty"),
            ("range_gas", "range_gas"),
            ("range_total", "range_total"),
            ("odometer", "odometer"),
            ("charging", "charging"),
            ("charging_fault", "charging_fault"),
            ("plugged_in", "plugged_in"),
            ("ignition", "ignition_on"),
            ("ev_running", "ev_running"),
            ("door_driver", "door_driver_locked"),
            ("door_passenger", "door_passenger_locked"),
            ("door_rear_left", "door_rear_left_locked"),
            ("door_rear_right", "door_rear_right_locked"),
            # The vehicles of the SSDP brands report one lock state
            ("doors", "doors_locked"),
            ("trunk", "trunk_locked"),
            ("window_driver", "window_driver_closed"),
            ("window_passenger", "window_passenger_closed"),
            ("window_rear_left", "window_rear_left_closed"),
            ("window_rear_right", "window_rear_right_closed"),
            ("sunroof", "sunroof_closed"),
            ("liftgate", "liftgate_locked"),
            ("tire_fl", "wheel_front_left_pressure"),
            ("tire_fr", "wheel_front_right_pressure"),
            ("tire_rl", "wheel_rear_left_pressure"),
            ("tire_rr", "wheel_rear_right_pressure"),
            ("tire_fl_warn", "wheel_front_left_pressure_warning"),
            ("tire_fr_warn", "wheel_front_right_pressure_warning"),
            ("tire_rl_warn", "wheel_rear_left_pressure_warning"),
            ("tire_rr_warn", "wheel_rear_right_pressure_warning"),
            ("fuel", "fuel_amount"),
            ("battery_voltage", "battery_voltage"),
            ("device_tracker", "location"),
            # Command entities, present when the "add command entities"
            # option is on: the card's action buttons
            ("lock_doors", "lock_doors"),
            ("trunk_lock", "switch_trunk"),
            ("precondition", "switch_precondition"),
            ("hvac", "switch_hvac"),
            ("engine", "switch_engine"),
            ("charge_now", "button_charge"),
            ("lights", "button_lights"),
            ("lights_horn", "button_lights_horn"),
            ("refresh_location", "button_location"),
            ("update", "update"),
            ("deep_refresh", "button_deep_refresh"),
            ("timestamp_status", "timestamp_status"),
            ("last_location", "last_location_update"),
            ("time_to_charge_l1", "time_to_fully_charge_l1"),
            ("time_to_charge_l2", "time_to_fully_charge_l2"),
            ("time_to_charge_l3", "time_to_fully_charge_l3"),
        ]

        for card_key, suffix in simple_mappings:
            unique_id = f"{DOMAIN}_{vin}_{suffix}"
            entity_id = unique_id_map.get(unique_id)
            if entity_id:
                entities[card_key] = entity_id

        vehicles.append(
            {
                "vin": vin,
                "device_id": device_id,
                "name": name,
                "entities": entities,
            }
        )

    vehicles.sort(key=lambda v: str(v.get("name") or v.get("vin") or ""))
    return vehicles


@websocket_api.websocket_command({"type": "uconnect/vehicle_cards"})
@websocket_api.async_response
async def websocket_vehicle_cards(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return vehicles and entity mapping for frontend cards."""
    payload = {"vehicles": _build_vehicle_list(hass)}
    connection.send_result(msg["id"], payload)
