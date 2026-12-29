from __future__ import annotations

from dataclasses import asdict

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from py_uconnect import Vehicle

from .const import DOMAIN
from .coordinator import UconnectConfigEntry, UconnectDataUpdateCoordinator
from .entity import UconnectEntity
from .remote_command import RemoteResult
from .ssdp.coordinator import SsdpDataUpdateCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: UconnectConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = config_entry.runtime_data
    if isinstance(coordinator, SsdpDataUpdateCoordinator):
        return
    async_add_entities(
        UconnectRemoteCommandEvent(coordinator, coordinator.client.vehicles[vin])
        for vin in coordinator.remote_command_monitors
    )


class UconnectRemoteCommandEvent(EventEntity, UconnectEntity):
    _attr_event_types = ["success", "failure", "unconfirmed"]
    _attr_translation_key = "remote_command"
    _attr_icon = "mdi:car-connected"

    def __init__(
        self, coordinator: UconnectDataUpdateCoordinator, vehicle: Vehicle
    ) -> None:
        super().__init__(coordinator, vehicle)
        self._attr_unique_id = f"{DOMAIN}_{vehicle.vin}_remote_command"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.remote_command_monitors[self._vin].add_listener(
                self._handle_result
            )
        )

    @callback
    def _handle_result(self, result: RemoteResult) -> None:
        self._trigger_event(result.result, asdict(result))
        self.async_write_ha_state()
