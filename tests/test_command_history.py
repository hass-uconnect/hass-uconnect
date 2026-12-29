from __future__ import annotations

from unittest.mock import AsyncMock

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from py_uconnect import Command, CommandTimeoutError, PinAuthenticationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.uconnect.const import CONF_COMMAND_HISTORY
from custom_components.uconnect.remote_command import _now_ms

from .conftest import ICE_VIN, FakeClient
from .test_remote_command import notification, setup_monitor


async def test_backfills_seen_records_without_replaying(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    now = _now_ms()
    page = [
        notification("SUCCESS", cid="new", timestamp=now - 1_000),
        notification("FAIL", cid="old", timestamp=now - 60_000),
    ]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": page}
    }
    coordinator, events = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]
    monitor._history.clear()
    await monitor._save()

    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    monitor = config_entry.runtime_data.remote_command_monitors[ICE_VIN]

    assert [item["result"] for item in monitor.recent_commands] == [
        "success",
        "failure",
    ]
    assert not events


async def test_history_deduplicates_orders_and_bounds(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, _ = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]
    now = _now_ms()
    items = [
        notification("SUCCESS", cid=str(index), timestamp=now - index)
        for index in range(25)
    ]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": items + [items[5]]}
    }
    monitor._save = AsyncMock(wraps=monitor._save)

    await monitor.poll()
    first = monitor.recent_commands
    saves = monitor._save.await_count
    await monitor.poll()

    assert len(first) == 20
    assert monitor.recent_commands == first
    assert monitor._save.await_count == saves
    assert [item["occurred_at"] for item in first] == sorted(
        (item["occurred_at"] for item in first), reverse=True
    )


async def test_unconfirmed_is_replaced_by_late_reply_and_survives_reload(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, events = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]
    fake_client.command.return_value = "receipt"
    fake_client.wait_for_operation.side_effect = CommandTimeoutError("timeout")

    with pytest.raises(CommandTimeoutError):
        await monitor.verify(Command("REON"), None)
    assert [item["result"] for item in monitor.recent_commands] == ["unconfirmed"]

    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [notification("SUCCESS", cid="receipt", timestamp=_now_ms())]
        }
    }
    await monitor.poll()

    assert len(monitor.recent_commands) == 1
    assert monitor.recent_commands[0]["result"] == "success"
    assert monitor.recent_commands[0]["late"] is True
    assert monitor.recent_commands[0]["source"] == "home_assistant"
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert (
        config_entry.runtime_data.remote_command_monitors[ICE_VIN].recent_commands
        == monitor.recent_commands
    )
    assert [event.data["result"] for event in events] == ["unconfirmed", "success"]


async def test_ha_only_refusal_is_kept_and_private_data_is_absent(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, _ = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]

    fake_client.command.side_effect = PinAuthenticationError("sensitive")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_command(ICE_VIN, Command("REON"))

    assert monitor.recent_commands[-1] == {
        "command": "REON",
        "result": "failure",
        "reason": "NOT_AUTHORIZED",
        "occurred_at": monitor.recent_commands[-1]["occurred_at"],
        "late": False,
        "source": "home_assistant",
    }
    serialized = str(monitor.recent_commands)
    assert ICE_VIN not in serialized
    assert "correlationId" not in serialized
    assert set(monitor.recent_commands[0]) == {
        "command",
        "result",
        "reason",
        "occurred_at",
        "source",
        "late",
    }


async def test_malformed_feed_does_not_enter_history(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, _ = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]
    before = monitor.recent_commands
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [None, {"eventName": "REON"}, notification("PENDING")]
        }
    }

    await monitor.poll()

    assert monitor.recent_commands == before


async def test_history_requires_opt_in_and_supported_service(
    hass, config_entry, fake_client
):
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert not config_entry.runtime_data.remote_command_monitors
    fake_client.api.get_vehicle_notifications.assert_not_awaited()
    await config_entry.runtime_data.async_command(ICE_VIN, Command("REON"))
    fake_client.command_verify.assert_awaited_once()
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_COMMAND_HISTORY: True}
    )
    await hass.async_block_till_done()
    assert set(config_entry.runtime_data.remote_command_monitors) == {ICE_VIN}
    fake_client.api.get_vehicle_notifications.assert_awaited_once_with(ICE_VIN)


@pytest.mark.parametrize(
    ("command", "service"),
    [
        ("RDL", "doors_lock"),
        ("RDU", "doors_unlock"),
        ("REOFF", "engine_off"),
        ("HBLF", "lights_horn"),
        ("VF", "refresh_location"),
    ],
)
async def test_other_failures_reach_the_right_event_without_changing_start(
    hass, config_entry, fake_client, command, service
):
    coordinator, events = await setup_monitor(hass, config_entry)
    device = (
        er.async_get(hass).async_get("event.jeep_wrangler_remote_command").device_id
    )
    fake_client.command.side_effect = PinAuthenticationError("private error")
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "uconnect", service, {"device_id": device}, blocking=True
        )
    fake_client.command.assert_awaited_once()
    assert len(events) == 1 and events[0].data["command"] == command
    assert events[0].data["device_id"] == device
    assert events[0].data["result"] == "failure"
    state = hass.states.get("sensor.jeep_wrangler_last_remote_start_result")
    assert state.state == "unknown"
    row = state.attributes["recent_commands"][0]
    assert row["command"] == command and row["reason"] == "NOT_AUTHORIZED"
    assert "private error" not in str(row) and ICE_VIN not in str(row)
    assert len(coordinator.remote_command_monitors[ICE_VIN].recent_commands) == 1


async def test_remove_entry_clears_history(
    hass, config_entry, fake_client, hass_storage
):
    coordinator, _ = await setup_monitor(hass, config_entry)
    store = coordinator.remote_command_monitors[ICE_VIN].store
    assert store.key in hass_storage
    await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    assert store.key not in hass_storage
