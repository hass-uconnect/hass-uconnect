"""Entity states and actions."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import hashlib
import io
import os
from pathlib import Path
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, STATE_UNKNOWN
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from PIL import Image
from py_uconnect import APIError, ChargingLevel, CommandTimeoutError
from py_uconnect.command import (
    COMMAND_CHARGE,
    COMMAND_DOORS_UNLOCK,
    COMMAND_HVAC_OFF,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from pytest_homeassistant_custom_component.typing import (
    ClientSessionGenerator,
    WebSocketGenerator,
)

from custom_components.uconnect.const import DOMAIN
from custom_components.uconnect.frontend_cards import (
    async_setup_frontend_cards,
    async_unload_frontend_cards_if_last_entry,
)
from custom_components.uconnect.image import BROWSER_HEADERS, square_marker

from .conftest import EV_VIN, ICE_VIN, IMAGE_URL, FakeClient

CARD_URL = (
    "/uconnect/uconnect-vehicle-card.js?v="
    + hashlib.sha256(
        (
            Path(__file__).parents[1]
            / "custom_components/uconnect/frontend/uconnect-vehicle-card.js"
        ).read_bytes()
    ).hexdigest()[:12]
)
PNG = b"\x89PNG\r\n\x1a\nimage"


def entity_id(hass: HomeAssistant, platform: str, vin: str, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        platform, DOMAIN, f"{DOMAIN}_{vin}_{key}"
    )
    assert entity_id is not None, key
    return entity_id


def state(hass: HomeAssistant, platform: str, vin: str, key: str) -> str:
    return hass.states.get(entity_id(hass, platform, vin, key)).state


async def test_binary_sensors(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    def bs(key: str) -> str:
        return state(hass, "binary_sensor", EV_VIN, key)

    # on = unlocked / open
    assert bs("door_driver_locked") == STATE_OFF
    assert bs("door_rear_left_locked") == STATE_ON
    assert bs("window_driver_closed") == STATE_OFF
    assert bs("window_passenger_closed") == STATE_ON
    assert bs("window_rear_left_closed") == STATE_OFF
    assert bs("liftgate_locked") == STATE_ON
    assert bs("trunk_locked") == STATE_OFF
    assert bs("hvac_on") == STATE_ON
    assert bs("charging") == STATE_ON
    assert bs("charging_fault") == STATE_OFF
    assert bs("svla") == STATE_OFF

    assert state(hass, "binary_sensor", ICE_VIN, "fuel_low") == STATE_OFF
    assert (
        state(hass, "binary_sensor", ICE_VIN, "wheel_rear_left_pressure_warning")
        == STATE_ON
    )


async def test_charging_fault(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    """Plugged in, but the vehicle could not charge"""

    battery = fake_client.info[EV_VIN]["evInfo"]["battery"]
    battery["chargingStatus"] = "CHARGE_FAULT"

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert state(hass, "binary_sensor", EV_VIN, "plugged_in") == STATE_ON
    assert state(hass, "binary_sensor", EV_VIN, "charging") == STATE_OFF
    assert state(hass, "binary_sensor", EV_VIN, "charging_fault") == STATE_ON
    assert state(hass, "sensor", EV_VIN, "charging_status") == "CHARGE_FAULT"

    # Unplugged, the vehicle still reports the fault
    battery["plugInStatus"] = False
    await config_entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert state(hass, "binary_sensor", EV_VIN, "charging_fault") == STATE_OFF
    assert state(hass, "sensor", EV_VIN, "charging_status") == "CHARGE_FAULT"

    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_sensors(hass: HomeAssistant, setup_integration: MockConfigEntry) -> None:
    temperature = hass.states.get(entity_id(hass, "sensor", EV_VIN, "hvac_temperature"))
    assert temperature.state == "21.5"
    assert temperature.attributes["unit_of_measurement"] == "°C"

    assert state(hass, "sensor", EV_VIN, "privacy_mode") == "INACTIVE"
    assert state(hass, "sensor", EV_VIN, "state_of_charge") == "63"
    assert state(hass, "sensor", EV_VIN, "charging_level") == "2"
    assert state(hass, "sensor", EV_VIN, "charging_status") == "CHARGING"
    assert state(hass, "sensor", EV_VIN, "fuel_type") == "E"
    assert state(hass, "sensor", EV_VIN, "timestamp_info") == (
        "2025-02-04T09:10:03+00:00"
    )

    pressure = hass.states.get(
        entity_id(hass, "sensor", EV_VIN, "wheel_front_left_pressure")
    )
    assert pressure.state == "250"
    assert pressure.attributes["unit_of_measurement"] == "kPa"

    vhr = hass.states.get(entity_id(hass, "sensor", EV_VIN, "vhr"))
    assert vhr.state == "2025-02-04T09:10:03+00:00"
    assert vhr.attributes["engine.oil"] == "OK"

    maintenance = hass.states.get(entity_id(hass, "sensor", EV_VIN, "maintenance"))
    assert maintenance.attributes["last_service_description"] == "Annual service"
    assert maintenance.attributes["total_records"] == 1


async def test_sensor_display_precision(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    registry = er.async_get(hass)

    def precision(key: str) -> int | None:
        entry = registry.async_get(entity_id(hass, "sensor", EV_VIN, key))
        return entry.options.get("sensor", {}).get("suggested_display_precision")

    # Tenths of a volt tell a weak 12 V battery from a good one
    assert precision("battery_voltage") == 1
    assert precision("distance_to_empty") == 0
    assert precision("state_of_charge") == 0
    assert precision("odometer") == 2
    # Not a number
    assert state(hass, "sensor", EV_VIN, "battery_state_of_charge") == "NORMAL"
    assert precision("battery_state_of_charge") is None


async def test_charge_schedule_sensor(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    schedule = hass.states.get(entity_id(hass, "sensor", EV_VIN, "charge_schedule"))

    assert schedule.state == "2"
    assert [s["scheduleType"] for s in schedule.attributes["schedules"]] == [
        "CHARGE",
        "CLIMATE",
    ]


async def test_device_tracker(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    tracker = hass.states.get(entity_id(hass, "device_tracker", EV_VIN, "location"))

    assert tracker.attributes["latitude"] == 45.0703
    assert tracker.attributes["longitude"] == 7.6869


async def test_device_tracker_picture(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    # Right from the first setup, not only once the images are in the registry
    for vin in (EV_VIN, ICE_VIN):
        tracker = hass.states.get(entity_id(hass, "device_tracker", vin, "location"))
        marker = entity_id(hass, "image", vin, "marker")

        assert tracker.attributes["entity_picture"].startswith(
            f"/api/image_proxy/{marker}?token="
        )


async def test_platforms_do_not_wait_for_the_image(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # Looking a picture up can be slow, only the tracker shows it
    looked_up = asyncio.Event()
    release = asyncio.Event()
    answer = fake_client.api.get_vehicle_image.return_value

    async def get_vehicle_image(vin: str) -> dict[str, Any]:
        looked_up.set()
        await release.wait()
        return answer

    fake_client.api.get_vehicle_image.side_effect = get_vehicle_image
    registry = er.async_get(hass)
    sensor_added = asyncio.Event()

    @callback
    def registry_updated(event: Event) -> None:
        if registry.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{ICE_VIN}_odometer"
        ):
            sensor_added.set()

    unsub = hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, registry_updated)
    setup = hass.async_create_task(
        hass.config_entries.async_setup(config_entry.entry_id)
    )

    try:
        async with asyncio.timeout(5):
            await looked_up.wait()
            await sensor_added.wait()
    finally:
        unsub()
        release.set()
    assert await setup
    await hass.async_block_till_done()

    tracker = hass.states.get(entity_id(hass, "device_tracker", ICE_VIN, "location"))
    assert tracker.attributes["entity_picture"].startswith(
        f"/api/image_proxy/{entity_id(hass, 'image', ICE_VIN, 'marker')}?token="
    )

    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_switch_states(
    hass: HomeAssistant, fake_client: FakeClient, config_entry: MockConfigEntry
) -> None:
    fake_client.add_services(EV_VIN, "ROHVACON", "ROHVACOFF")
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    # Previously unknown, now from the remote status
    assert state(hass, "switch", EV_VIN, "switch_hvac") == STATE_ON
    assert state(hass, "switch", EV_VIN, "switch_trunk") == STATE_ON
    assert state(hass, "switch", EV_VIN, "switch_charging") == STATE_ON
    # Not reported by the vehicle
    assert state(hass, "switch", EV_VIN, "switch_precondition") == STATE_UNKNOWN

    await hass.services.async_call(
        "switch",
        "turn_off",
        {ATTR_ENTITY_ID: entity_id(hass, "switch", EV_VIN, "switch_hvac")},
        blocking=True,
    )
    fake_client.command_verify.assert_awaited_once_with(EV_VIN, COMMAND_HVAC_OFF, None)

    await hass.config_entries.async_unload(config_entry.entry_id)


async def test_switch_without_command(
    hass: HomeAssistant, setup_integration: MockConfigEntry
) -> None:
    with pytest.raises(HomeAssistantError, match="cannot be turned off"):
        await hass.services.async_call(
            "switch",
            "turn_off",
            {ATTR_ENTITY_ID: entity_id(hass, "switch", EV_VIN, "switch_charging")},
            blocking=True,
        )


async def test_lock(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_client: FakeClient
) -> None:
    lock = entity_id(hass, "lock", EV_VIN, "lock_doors")
    assert hass.states.get(lock).state == "locked"

    await hass.services.async_call(
        "lock", "unlock", {ATTR_ENTITY_ID: lock}, blocking=True
    )

    fake_client.command_verify.assert_awaited_once_with(
        EV_VIN, COMMAND_DOORS_UNLOCK, None
    )


async def test_lock_failure(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_client: FakeClient
) -> None:
    fake_client.command_verify.return_value = False

    with pytest.raises(HomeAssistantError, match="Failed to unlock"):
        await hass.services.async_call(
            "lock",
            "unlock",
            {ATTR_ENTITY_ID: entity_id(hass, "lock", EV_VIN, "lock_doors")},
            blocking=True,
        )


@pytest.mark.parametrize(
    "result",
    [
        True,
        False,
        APIError("refused"),
        CommandTimeoutError("no result"),
    ],
)
async def test_command_refreshes_whatever_the_answer(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    fake_client: FakeClient,
    result: bool | Exception,
) -> None:
    if isinstance(result, Exception):
        fake_client.command_verify.side_effect = result
    else:
        fake_client.command_verify.return_value = result
    refreshes = fake_client.refresh.await_count

    try:
        await hass.services.async_call(
            "lock",
            "unlock",
            {ATTR_ENTITY_ID: entity_id(hass, "lock", EV_VIN, "lock_doors")},
            blocking=True,
        )
    except HomeAssistantError:
        assert result is not True

    assert fake_client.refresh.await_count == refreshes + 1


async def test_button(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_client: FakeClient
) -> None:
    await hass.services.async_call(
        "button",
        "press",
        {ATTR_ENTITY_ID: entity_id(hass, "button", EV_VIN, "button_charge")},
        blocking=True,
    )

    fake_client.command_verify.assert_awaited_once_with(EV_VIN, COMMAND_CHARGE, None)


async def test_charging_level_select(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_client: FakeClient
) -> None:
    select = entity_id(hass, "select", EV_VIN, "charging_level_preference")
    current = hass.states.get(select)
    assert current.state == "LEVEL_FIVE"
    assert current.attributes["options"] == [x.value for x in ChargingLevel]

    await hass.services.async_call(
        "select",
        "select_option",
        {ATTR_ENTITY_ID: select, "option": "LEVEL_TWO"},
        blocking=True,
    )

    fake_client.set_charging_level_verify.assert_awaited_once_with(
        EV_VIN, ChargingLevel.LEVEL_TWO
    )


def test_square_marker_keeps_the_whole_car() -> None:
    # A wide car on a transparent picture with room around it
    img = Image.new("RGBA", (600, 340), (0, 0, 0, 0))
    img.paste((200, 150, 150, 255), (50, 100, 550, 300))
    out = io.BytesIO()
    img.save(out, "PNG")

    with Image.open(io.BytesIO(square_marker(out.getvalue()))) as marker:
        assert marker.size == (256, 256)
        # the car spans the width, stands on the bottom edge
        left, top, right, bottom = marker.getchannel("A").getbbox()
        assert (left, right, bottom) == (0, 256, 256)
        # 500 x 200 scaled to 256 wide: about 102 high (resampling blurs the edge)
        assert 150 <= top <= 156


async def test_images(
    hass: HomeAssistant, setup_integration: MockConfigEntry, fake_client: FakeClient
) -> None:
    # The Fiat has an image URL in the vehicle list, the Jeep gets it from
    # the image endpoint
    fake_client.api.get_vehicle_image.assert_awaited_once_with(ICE_VIN)
    assert hass.states.get(entity_id(hass, "image", ICE_VIN, "image")) is not None


async def test_no_image_for_unsafe_vin(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    # The VIN names the cache files of the image
    vin = "../../www/jeep"
    item = next(x for x in fake_client.list_items if x["vin"] == ICE_VIN)
    item["vin"] = vin

    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    registry = er.async_get(hass)
    for key in ("image", "marker"):
        assert (
            registry.async_get_entity_id("image", DOMAIN, f"{DOMAIN}_{vin}_{key}")
            is None
        )
        assert entity_id(hass, "image", EV_VIN, key)
    fake_client.api.get_vehicle_image.assert_not_awaited()
    assert registry.async_get_entity_id("sensor", DOMAIN, f"{DOMAIN}_{vin}_odometer")

    await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.fixture
def image_cache(tmp_path: Path) -> Iterator[None]:
    """Keep the downloaded images out of the shared test config directory"""

    with patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)):
        yield


async def _get_image(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> tuple[int, str, bytes]:
    image = hass.states.get(entity_id(hass, "image", ICE_VIN, "image"))
    client = await hass_client()
    resp = await client.get(image.attributes["entity_picture"])
    return resp.status, resp.content_type, await resp.read()


async def test_image_user_agent_fallback(
    hass: HomeAssistant,
    image_cache: None,
    aioclient_mock: AiohttpClientMocker,
    setup_integration: MockConfigEntry,
    hass_client: ClientSessionGenerator,
) -> None:
    # Some image CDNs reject the browser User-Agent, without telling the
    # content type of the image once it is accepted
    async def respond(method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        if len(aioclient_mock.mock_calls) == 1:
            return AiohttpClientMockResponse(method, url, status=403)
        return AiohttpClientMockResponse(
            method,
            url,
            response=PNG,
            headers={"Content-Type": "application/octet-stream"},
        )

    aioclient_mock.get(IMAGE_URL, side_effect=respond)

    status, content_type, body = await _get_image(hass, hass_client)

    assert status == 200
    assert body == PNG
    assert content_type.startswith("image/")

    first, second = (call[3] for call in aioclient_mock.mock_calls)
    assert first["User-Agent"] == BROWSER_HEADERS["User-Agent"]
    assert "User-Agent" not in second


@pytest.mark.parametrize(
    ("url_file", "content_type"),
    [
        (f"{IMAGE_URL}\nimage/png", "image/png"),
        (f"{IMAGE_URL}\nimage/svg+xml", "image/jpeg"),
    ],
)
async def test_image_from_cache(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fake_client: FakeClient,
    hass_client: ClientSessionGenerator,
    url_file: str,
    content_type: str,
) -> None:
    (tmp_path / f"{ICE_VIN}.img").write_bytes(PNG)
    (tmp_path / f"{ICE_VIN}.url").write_text(url_file)

    with patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        assert await _get_image(hass, hass_client) == (200, content_type, PNG)
        assert aioclient_mock.call_count == 0

        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize("fetched", [True, False])
async def test_image_cached_without_type(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fake_client: FakeClient,
    hass_client: ClientSessionGenerator,
    fetched: bool,
) -> None:
    # Written by a version that did not keep the type: fetched again once
    (tmp_path / f"{ICE_VIN}.img").write_bytes(PNG)
    (tmp_path / f"{ICE_VIN}.url").write_text(IMAGE_URL)
    if fetched:
        aioclient_mock.get(
            IMAGE_URL, content=b"NEW", headers={"Content-Type": "image/png"}
        )
    else:
        aioclient_mock.get(IMAGE_URL, status=500)
    served = (200, "image/png", b"NEW") if fetched else (200, "image/jpeg", PNG)

    with patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        assert await _get_image(hass, hass_client) == served
        # Not tried again, from the cache
        assert await _get_image(hass, hass_client) == served
        assert aioclient_mock.call_count == 1

        await hass.config_entries.async_unload(config_entry.entry_id)


@pytest.mark.parametrize(
    ("sent", "served"),
    [
        ("image/png", "image/png"),
        # It can hold script, run on Home Assistant's origin
        ("image/svg+xml", "image/jpeg"),
    ],
)
async def test_image_cache_keeps_the_content_type(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fake_client: FakeClient,
    hass_client: ClientSessionGenerator,
    sent: str,
    served: str,
) -> None:
    aioclient_mock.get(IMAGE_URL, content=PNG, headers={"Content-Type": sent})

    with patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()
        assert await _get_image(hass, hass_client) == (200, served, PNG)

        # As after a restart
        await hass.config_entries.async_reload(config_entry.entry_id)
        await hass.async_block_till_done()

        assert await _get_image(hass, hass_client) == (200, served, PNG)
        assert aioclient_mock.call_count == 1

        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_image_url_changed(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fake_client: FakeClient,
    hass_client: ClientSessionGenerator,
) -> None:
    (tmp_path / f"{ICE_VIN}.img").write_bytes(PNG)
    (tmp_path / f"{ICE_VIN}.url").write_text("https://old.example/car\nimage/png")
    aioclient_mock.get(IMAGE_URL, status=500)

    with patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        # The new picture cannot be fetched: the old one, with its type
        assert await _get_image(hass, hass_client) == (200, "image/png", PNG)

        # The new picture does not get the type of the old one
        aioclient_mock.clear_requests()
        aioclient_mock.get(
            IMAGE_URL,
            content=b"NEW",
            headers={"Content-Type": "application/octet-stream"},
        )
        assert await _get_image(hass, hass_client) == (200, "image/jpeg", b"NEW")

        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_image_fallback_after_the_marker_fetched(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fake_client: FakeClient,
    hass_client: ClientSessionGenerator,
) -> None:
    # Both write the same files
    (tmp_path / f"{ICE_VIN}.img").write_bytes(b"GIF89a")
    (tmp_path / f"{ICE_VIN}.url").write_text("https://old.example/car\nimage/gif")
    out = io.BytesIO()
    Image.new("RGBA", (60, 34)).save(out, "PNG")
    png = out.getvalue()
    aioclient_mock.get(IMAGE_URL, content=png, headers={"Content-Type": "image/png"})

    with patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        marker = hass.states.get(entity_id(hass, "image", ICE_VIN, "marker"))
        client = await hass_client()
        resp = await client.get(marker.attributes["entity_picture"])
        assert resp.status == 200

        aioclient_mock.clear_requests()
        aioclient_mock.get(IMAGE_URL, status=500)
        assert await _get_image(hass, hass_client) == (200, "image/png", png)

        await hass.config_entries.async_unload(config_entry.entry_id)


async def test_image_cache_read_waits_for_a_write(
    hass: HomeAssistant, image_cache: None, setup_integration: MockConfigEntry
) -> None:
    # The photo and the marker use the same files from executor jobs that can
    # run at once: the new picture is not read with the type of the old one
    images = hass.data["image"]
    photo = images.get_entity(entity_id(hass, "image", ICE_VIN, "image"))
    marker = images.get_entity(entity_id(hass, "image", ICE_VIN, "marker"))
    await hass.async_add_executor_job(photo._write_cache, PNG, "image/png", IMAGE_URL)

    writing = threading.Event()
    release = threading.Event()

    class SlowPath(Path):
        def write_text(self, *args: Any, **kwargs: Any) -> int:
            writing.set()
            release.wait(5)
            return super().write_text(*args, **kwargs)

    # The picture is written, the type not yet
    photo._url_path = SlowPath(photo._url_path)
    read: list[tuple[bytes, str] | None] = []
    writer = threading.Thread(
        target=photo._write_cache, args=(b"GIF89a", "image/gif", IMAGE_URL)
    )
    reader = threading.Thread(
        target=lambda: read.append(marker._read_cache_with_type())
    )
    writer.start()
    try:
        assert writing.wait(5)
        reader.start()
        reader.join(0.2)
        assert reader.is_alive()
    finally:
        release.set()
        writer.join()
        if reader.is_alive():
            reader.join()

    assert read == [(b"GIF89a", "image/gif")]


async def test_image_error_not_retried(
    hass: HomeAssistant,
    image_cache: None,
    aioclient_mock: AiohttpClientMocker,
    setup_integration: MockConfigEntry,
    hass_client: ClientSessionGenerator,
) -> None:
    aioclient_mock.get(IMAGE_URL, status=500)

    status, _, _ = await _get_image(hass, hass_client)

    assert status != 200
    assert aioclient_mock.call_count == 1


async def test_image_too_large_not_kept(
    hass: HomeAssistant,
    image_cache: None,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    setup_integration: MockConfigEntry,
    hass_client: ClientSessionGenerator,
) -> None:
    aioclient_mock.get(IMAGE_URL, content=PNG, headers={"Content-Type": "image/png"})

    with patch("custom_components.uconnect.image.MAX_IMAGE_BYTES", len(PNG) - 1):
        status, _, _ = await _get_image(hass, hass_client)

    assert status != 200
    assert not await hass.async_add_executor_job(os.listdir, tmp_path)

    status, _, body = await _get_image(hass, hass_client)

    assert (status, body) == (200, PNG)


async def test_image_cache_too_large_not_read(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    config_entry: MockConfigEntry,
    fake_client: FakeClient,
    hass_client: ClientSessionGenerator,
) -> None:
    # Kept by a version without the limit, and the new one cannot be fetched
    (tmp_path / f"{ICE_VIN}.img").write_bytes(b"x" * 100)
    (tmp_path / f"{ICE_VIN}.url").write_text(IMAGE_URL)
    aioclient_mock.get(IMAGE_URL, status=500)

    with (
        patch("custom_components.uconnect.image.CACHE_DIR", str(tmp_path)),
        patch("custom_components.uconnect.image.MAX_IMAGE_BYTES", 99),
    ):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

        status, _, _ = await _get_image(hass, hass_client)
        assert status != 200
        assert aioclient_mock.call_count == 1

        await hass.config_entries.async_unload(config_entry.entry_id)


def test_square_marker_refuses_a_huge_picture() -> None:
    out = io.BytesIO()
    Image.new("RGBA", (600, 340)).save(out, "PNG")

    with (
        patch("custom_components.uconnect.image.MAX_IMAGE_PIXELS", 600 * 340 - 1),
        pytest.raises(ValueError),
    ):
        square_marker(out.getvalue())


def test_square_marker_refuses_other_formats() -> None:
    # Pillow reads EPS too, by running Ghostscript
    eps = b"%!PS-Adobe-3.0 EPSF-3.0\n%%BoundingBox: 0 0 10 10\nshowpage\n"

    with (
        patch("PIL.EpsImagePlugin.Ghostscript") as ghostscript,
        pytest.raises(OSError),
    ):
        square_marker(eps)

    ghostscript.assert_not_called()


def test_square_marker_of_a_thin_picture() -> None:
    # Within the pixel limit, a square as wide as the picture is not: nothing
    # larger than the picture or the marker is made
    out = io.BytesIO()
    Image.new("RGBA", (4100, 2), (200, 150, 150, 255)).save(out, "PNG")

    with patch.object(Image, "new", wraps=Image.new) as new:
        marker = square_marker(out.getvalue())

    for call in new.call_args_list:
        width, height = call.args[1] if len(call.args) > 1 else call.kwargs["size"]
        assert width * height <= max(4100 * 2, 256 * 256)
    with Image.open(io.BytesIO(marker)) as img:
        assert img.size == (256, 256)


async def test_marker_of_unreadable_picture(
    hass: HomeAssistant,
    image_cache: None,
    aioclient_mock: AiohttpClientMocker,
    setup_integration: MockConfigEntry,
    hass_client: ClientSessionGenerator,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # More pixels than Pillow accepts at all: not an OSError
    aioclient_mock.get(IMAGE_URL, content=PNG, headers={"Content-Type": "image/png"})
    marker = hass.states.get(entity_id(hass, "image", ICE_VIN, "marker"))
    client = await hass_client()

    with patch(
        "custom_components.uconnect.image.Image.open",
        side_effect=Image.DecompressionBombError("too large"),
    ):
        resp = await client.get(marker.attributes["entity_picture"])

    assert resp.status != 200
    assert "Cannot make the map marker picture: too large" in caplog.text


async def test_vehicle_card_websocket(
    hass: HomeAssistant,
    setup_integration: MockConfigEntry,
    hass_ws_client: WebSocketGenerator,
) -> None:
    client = await hass_ws_client(hass)
    await client.send_json({"id": 1, "type": "uconnect/vehicle_cards"})
    response = await client.receive_json()

    assert response["success"]
    vehicles = {v["vin"]: v for v in response["result"]["vehicles"]}
    assert set(vehicles) == {EV_VIN, ICE_VIN}

    entities = vehicles[EV_VIN]["entities"]
    assert entities["soc"] == entity_id(hass, "sensor", EV_VIN, "state_of_charge")
    assert entities["window_rear_left"] == entity_id(
        hass, "binary_sensor", EV_VIN, "window_rear_left_closed"
    )
    assert entities["liftgate"] == entity_id(
        hass, "binary_sensor", EV_VIN, "liftgate_locked"
    )
    assert "sunroof" not in entities
    # Command entities, for the card's action buttons
    assert entities["lock_doors"] == entity_id(hass, "lock", EV_VIN, "lock_doors")
    assert entities["charge_now"] == entity_id(hass, "button", EV_VIN, "button_charge")
    assert entities["update"] == entity_id(hass, "button", EV_VIN, "update")


async def test_vehicle_card_yaml_dashboards(hass: HomeAssistant) -> None:
    # Resources can't be added to dashboards in YAML mode, the card is
    # loaded as an extra frontend module instead
    hass.data["lovelace"] = SimpleNamespace(
        resources=SimpleNamespace(async_items=lambda: [])
    )

    with (
        patch("custom_components.uconnect.frontend_cards.add_extra_js_url") as add,
        patch(
            "custom_components.uconnect.frontend_cards.remove_extra_js_url"
        ) as remove,
    ):
        await async_setup_frontend_cards(hass)
        add.assert_called_once_with(hass, CARD_URL)

        await async_unload_frontend_cards_if_last_entry(hass)
        remove.assert_called_once_with(hass, CARD_URL)


async def test_vehicle_card_storage_dashboards(hass: HomeAssistant) -> None:
    resources = SimpleNamespace(
        loaded=True,
        async_items=lambda: [],
        async_create_item=AsyncMock(return_value={"id": "card"}),
        async_delete_item=AsyncMock(),
    )
    hass.data["lovelace"] = SimpleNamespace(resources=resources)

    with patch("custom_components.uconnect.frontend_cards.add_extra_js_url") as add:
        await async_setup_frontend_cards(hass)
        await async_unload_frontend_cards_if_last_entry(hass)

    resources.async_create_item.assert_awaited_once_with(
        {"res_type": "module", "url": CARD_URL}
    )
    resources.async_delete_item.assert_awaited_once_with("card")
    add.assert_not_called()


async def test_vehicle_card_resource_follows_the_card(hass: HomeAssistant) -> None:
    # A resource left by an earlier version gets the URL of the current card,
    # so browsers fetch the new JS instead of a cached copy
    resources = SimpleNamespace(
        loaded=True,
        async_items=lambda: [
            {"id": "card", "url": "/uconnect/uconnect-vehicle-card.js"}
        ],
        async_create_item=AsyncMock(),
        async_update_item=AsyncMock(),
    )
    hass.data["lovelace"] = SimpleNamespace(resources=resources)

    await async_setup_frontend_cards(hass)

    resources.async_update_item.assert_awaited_once_with(
        "card", {"res_type": "module", "url": CARD_URL}
    )
    resources.async_create_item.assert_not_called()
