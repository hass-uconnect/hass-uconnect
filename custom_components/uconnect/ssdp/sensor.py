"""Sensors of the SSDP vehicles"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    Platform,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfLength,
    UnitOfSpeed,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from stellantis_ssdp import Vehicle

from ..const import DOMAIN
from ..coordinator import UconnectConfigEntry
from ..entity import should_add
from .coordinator import SsdpDataUpdateCoordinator
from .entity import SsdpEntity
from .vehicle import has_battery


def _raw(v: Vehicle, *keys: str) -> Any:
    """A value of the telemetry as received"""

    value: Any = v.raw_telemetry
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _privacy(v: Vehicle) -> str | None:
    """The privacy state as reported, "None" when privacy mode is off"""

    state = _raw(v, "privacy", "state")
    return state if isinstance(state, str) else None


def _range_total(v: Vehicle) -> int | None:
    if v.range_electric is None or v.range_fuel is None:
        return None
    return v.range_electric + v.range_fuel


_ISO_TIME = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def hhmm(value: str | None) -> str | None:
    """A time of day given as an ISO 8601 duration from midnight (``PT22H30M``)
    as ``22:30``, or as is if it is something else"""

    if value is None:
        return None

    match = _ISO_TIME.fullmatch(value)
    if not match or not any(match.groups()):
        return value

    h, m, s = (int(x or 0) for x in match.groups())
    # Components can overflow, e.g. PT90M
    total = h * 3600 + m * 60 + s
    if total >= 24 * 3600:
        return value

    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h:02}:{m:02}" + (f":{s:02}" if s else "")


def _has_programs(v: Vehicle) -> bool:
    """Whether the telemetry lists the preconditioning programs (the library
    gives an empty list both for none and when the list is missing)"""

    programs = _raw(v, "vehicle", "preconditioning", "airConditioning", "programs")
    return isinstance(programs, list)


def _preconditioning_programs(v: Vehicle) -> int | None:
    return len(v.preconditioning_programs) if _has_programs(v) else None


def _gps(attribute: str, prop: str) -> Callable[[Vehicle], str | None]:
    """A GPS property, also when the telemetry has no coordinates (the library
    then gives no location)"""

    def value(v: Vehicle) -> str | None:
        if v.location is not None:
            return getattr(v.location, attribute)
        raw = _raw(v, "vehicle", "location", "properties", prop)
        return raw if isinstance(raw, str) else None

    return value


@dataclass(frozen=True, kw_only=True)
class SsdpSensorEntityDescription(SensorEntityDescription):
    """A sensor of an SSDP vehicle"""

    value: Callable[[Vehicle], Any]
    attributes: Callable[[Vehicle], dict[str, Any] | None] | None = None


# The keys of values that mean the same as for Uconnect vehicles are the same
# (translations, vehicle card)
SENSORS: tuple[SsdpSensorEntityDescription, ...] = (
    SsdpSensorEntityDescription(
        key="state_of_charge",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.BATTERY,
        suggested_display_precision=0,
        value=lambda v: v.state_of_charge,
    ),
    SsdpSensorEntityDescription(
        key="distance_to_empty",
        icon="mdi:road-variant",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        # The electric range of vehicles with a battery, like for Uconnect
        value=lambda v: v.range_electric if has_battery(v) else v.range_fuel,
    ),
    SsdpSensorEntityDescription(
        key="range_gas",
        icon="mdi:road-variant",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        value=lambda v: v.range_fuel if has_battery(v) else None,
    ),
    SsdpSensorEntityDescription(
        key="range_total",
        icon="mdi:road-variant",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        value=_range_total,
    ),
    SsdpSensorEntityDescription(
        key="fuel_amount",
        icon="mdi:fuel",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.fuel_level,
    ),
    SsdpSensorEntityDescription(
        key="odometer",
        icon="mdi:counter",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=1,
        value=lambda v: v.odometer,
    ),
    SsdpSensorEntityDescription(
        key="days_to_service",
        icon="mdi:car-wrench",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfTime.DAYS,
        suggested_display_precision=0,
        value=lambda v: v.days_to_service,
    ),
    SsdpSensorEntityDescription(
        key="distance_to_service",
        icon="mdi:car-wrench",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        value=lambda v: v.distance_to_service,
    ),
    SsdpSensorEntityDescription(
        key="battery_voltage",
        icon="mdi:car-battery",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        device_class=SensorDeviceClass.VOLTAGE,
        suggested_display_precision=1,
        # The API's 12V "residual" is the voltage, its "voltage" a level
        value=lambda v: v.aux_battery_residual,
    ),
    SsdpSensorEntityDescription(
        key="battery_12v_level",
        icon="mdi:car-battery",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.aux_battery_voltage,
    ),
    SsdpSensorEntityDescription(
        key="battery_health",
        icon="mdi:battery-heart-variant",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.battery_health,
    ),
    SsdpSensorEntityDescription(
        key="battery_health_resistance",
        icon="mdi:battery-heart-variant",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.battery_resistance,
    ),
    SsdpSensorEntityDescription(
        key="battery_temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.battery_temperature,
    ),
    SsdpSensorEntityDescription(
        key="battery_residual_energy",
        icon="mdi:battery-plus-outline",
        native_unit_of_measurement=UnitOfEnergy.WATT_HOUR,
        suggested_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=lambda v: v.battery_residual_energy,
    ),
    SsdpSensorEntityDescription(
        key="charging_status",
        icon="mdi:ev-station",
        value=lambda v: v.charging_status,
    ),
    SsdpSensorEntityDescription(
        key="charging_mode",
        icon="mdi:ev-station",
        value=lambda v: v.charging_mode,
    ),
    SsdpSensorEntityDescription(
        key="charging_speed",
        icon="mdi:speedometer",
        # The range gained per hour: km/h, or mph with imperial units
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.charging_speed,
    ),
    SsdpSensorEntityDescription(
        key="charge_limit",
        icon="mdi:battery-lock",
        value=lambda v: v.charge_limit,
    ),
    SsdpSensorEntityDescription(
        key="charging_settings_mode",
        icon="mdi:ev-station",
        value=lambda v: v.charging_settings_mode,
    ),
    SsdpSensorEntityDescription(
        key="charging_settings_speed",
        icon="mdi:speedometer",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.charging_settings_speed,
    ),
    SsdpSensorEntityDescription(
        key="charging_schedule_start",
        icon="mdi:clock-start",
        value=lambda v: hhmm(v.charging_schedule_start),
    ),
    SsdpSensorEntityDescription(
        key="preconditioning_programs",
        icon="mdi:calendar-clock",
        state_class=SensorStateClass.MEASUREMENT,
        value=_preconditioning_programs,
        # Not "no programs" when they are not reported
        attributes=lambda v: (
            {"programs": v.preconditioning_programs} if _has_programs(v) else None
        ),
    ),
    SsdpSensorEntityDescription(
        key="speed",
        device_class=SensorDeviceClass.SPEED,
        native_unit_of_measurement=UnitOfSpeed.KILOMETERS_PER_HOUR,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value=lambda v: v.speed,
    ),
    SsdpSensorEntityDescription(
        key="acceleration",
        icon="mdi:car-speed-limiter",
        native_unit_of_measurement="m/s²",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value=lambda v: v.acceleration,
    ),
    SsdpSensorEntityDescription(
        key="powertrain_status",
        icon="mdi:engine",
        value=lambda v: v.powertrain_status,
    ),
    SsdpSensorEntityDescription(
        key="gps_acquisition_type",
        icon="mdi:crosshairs-gps",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=_gps("acquisition_type", "type"),
    ),
    SsdpSensorEntityDescription(
        key="gps_fix_status",
        icon="mdi:crosshairs-gps",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=_gps("fix_status", "fixStatus"),
    ),
    SsdpSensorEntityDescription(
        key="fuel_type",
        icon="mdi:gas-station",
        value=lambda v: v.fuel_type,
    ),
    SsdpSensorEntityDescription(
        key="privacy_mode",
        icon="mdi:incognito",
        value=_privacy,
    ),
    SsdpSensorEntityDescription(
        key="timestamp_status",
        icon="mdi:update",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda v: v.timestamp,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: UconnectConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: SsdpDataUpdateCoordinator = config_entry.runtime_data  # type: ignore[assignment]

    async_add_entities(
        SsdpSensor(coordinator, vehicle, description)
        for vehicle in coordinator.vehicles.values()
        for description in SENSORS
        if should_add(
            hass,
            Platform.SENSOR,
            f"{DOMAIN}_{vehicle.vin}_{description.key}",
            description.value(vehicle) is not None,
        )
    )


class SsdpSensor(SsdpEntity, SensorEntity):
    entity_description: SsdpSensorEntityDescription

    def __init__(
        self,
        coordinator: SsdpDataUpdateCoordinator,
        vehicle: Vehicle,
        description: SsdpSensorEntityDescription,
    ) -> None:
        super().__init__(coordinator, vehicle, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        return self.entity_description.value(self.vehicle)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attributes = self.entity_description.attributes
        return attributes(self.vehicle) if attributes else None
