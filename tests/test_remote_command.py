from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from py_uconnect import (
    APIError,
    AuthenticationError,
    Command,
    CommandTimeoutError,
    PinAuthenticationError,
    UconnectConnectionError,
)
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.uconnect.const import CONF_COMMAND_HISTORY
from custom_components.uconnect.coordinator import (
    UconnectCommandTimeout,
    UconnectDataUpdateCoordinator,
)
from custom_components.uconnect.remote_command import EVENT_TYPE, _now_ms

from .conftest import ICE_VIN, FakeClient


def notification(
    status: str,
    *,
    cid: str = "CID",
    timestamp: int | None = None,
    response: str | None = None,
    command: str = "REON",
) -> dict:
    return {
        "eventName": command,
        "timestamp": _now_ms() if timestamp is None else timestamp,
        "correlationId": cid,
        "notification": {"data": {"status": status, "response": response or status}},
    }


async def setup_monitor(
    hass: HomeAssistant, config_entry: MockConfigEntry
) -> tuple[UconnectDataUpdateCoordinator, list[Event]]:
    hass.config_entries.async_update_entry(
        config_entry, options={**config_entry.options, CONF_COMMAND_HISTORY: True}
    )
    events: list[Event] = []

    @callback
    def record_event(event: Event) -> None:
        events.append(event)

    hass.bus.async_listen(EVENT_TYPE, record_event)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    return config_entry.runtime_data, events


async def test_history_seeds_silently_and_entities_attach(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [
                notification("SUCCESS"),
                notification(
                    "FAIL",
                    cid="OLD",
                    timestamp=_now_ms() - 90_000,
                    response="NOT_AUTHORIZED",
                ),
            ]
        }
    }
    _, events = await setup_monitor(hass, config_entry)

    assert not events
    assert (
        hass.states.get("sensor.jeep_wrangler_last_remote_start_result").state
        == "success"
    )
    assert (
        hass.states.get("sensor.jeep_wrangler_last_remote_start_failure_reason").state
        == "NOT_AUTHORIZED"
    )
    assert hass.states.get("event.jeep_wrangler_remote_command") is not None


async def test_fresh_feed_emits_safe_event_once_and_failure_survives_success(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, events = await setup_monitor(hass, config_entry)
    failure = notification("FAIL", response="NOT_AUTHORIZED")
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [failure]}
    }

    await coordinator.remote_command_monitors[ICE_VIN].poll()
    await coordinator.remote_command_monitors[ICE_VIN].poll()
    assert len(events) == 1
    assert events[0].data == {
        "device_id": er.async_get(hass)
        .async_get("event.jeep_wrangler_remote_command")
        .device_id,
        "command": "REON",
        "result": "failure",
        "reason": "NOT_AUTHORIZED",
        "occurred_at": datetime.fromtimestamp(
            failure["timestamp"] / 1000, UTC
        ).isoformat(),
        "late": False,
        "source": "uconnect",
    }

    fake_client.command.return_value = "SUCCESS-CID"
    fake_client.wait_for_operation.return_value = True
    await coordinator.remote_command_monitors[ICE_VIN].verify(Command("REON"), None)
    assert (
        coordinator.remote_command_monitors[ICE_VIN].failure_reason == "NOT_AUTHORIZED"
    )
    count = len(events)
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [
                notification("SUCCESS", cid="SUCCESS-CID", timestamp=_now_ms() + 1)
            ]
        }
    }
    await coordinator.remote_command_monitors[ICE_VIN].poll()
    assert len(events) == count


async def test_timeout_gets_one_precisely_correlated_late_correction(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, events = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]
    fake_client.command.return_value = "LATE-CID"
    fake_client.wait_for_operation.side_effect = CommandTimeoutError("timeout")

    with pytest.raises(CommandTimeoutError):
        await monitor.verify(Command("REON"), None)
    assert [event.data["result"] for event in events] == ["unconfirmed"]

    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [notification("FAIL", cid="OTHER", response="FAILED")]
        }
    }
    await monitor.poll()
    assert len(events) == 2 and events[-1].data["source"] == "uconnect"
    assert events[-1].data["late"] is False

    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [notification("SUCCESS", cid="LATE-CID", timestamp=_now_ms() + 2)]
        }
    }
    await monitor.poll()
    await monitor.poll()
    assert [event.data["result"] for event in events].count("success") == 1
    assert events[-1].data["late"] is True


async def test_malformed_and_unrelated_feed_is_ignored(
    hass: HomeAssistant, config_entry: MockConfigEntry, fake_client: FakeClient
) -> None:
    coordinator, events = await setup_monitor(hass, config_entry)
    monitor = coordinator.remote_command_monitors[ICE_VIN]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [
                None,
                {"eventName": "REON", "timestamp": float("inf")},
                {
                    "eventName": "REON",
                    "timestamp": 10**30,
                    "notification": {},
                },
                {
                    "eventName": "UNKNOWN",
                    "timestamp": 1,
                    "notification": {"data": {"status": "SUCCESS"}},
                },
                {
                    "eventName": "RDL",
                    "timestamp": _now_ms(),
                    "notification": {"data": {"status": "PENDING"}},
                },
            ]
        }
    }

    await monitor.poll()
    assert events == []
    assert monitor.last is None


@pytest.mark.parametrize(
    ("error", "result"),
    [
        (PinAuthenticationError("do not disclose"), "failure"),
        (APIError("do not disclose", status=403), "failure"),
        (APIError("do not disclose", status=500), "unconfirmed"),
        (APIError("do not disclose"), "unconfirmed"),
        (UconnectConnectionError("do not disclose"), "unconfirmed"),
        (None, "unconfirmed"),
    ],
)
async def test_pre_submission_errors_from_service(
    hass, config_entry, fake_client, error, result
):
    _, events = await setup_monitor(hass, config_entry)
    device_id = (
        er.async_get(hass).async_get("event.jeep_wrangler_remote_command").device_id
    )
    fake_client.command.side_effect = error
    fake_client.command.return_value = None
    refreshes = fake_client.refresh.await_count
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "uconnect", "engine_on", {"device_id": device_id}, blocking=True
        )
    await hass.async_block_till_done()
    assert len(events) == 1 and events[0].data["result"] == result
    assert "do not disclose" not in str(events[0].data)
    assert ICE_VIN not in str(events[0].data)
    fake_client.command.assert_awaited_once()
    fake_client.wait_for_operation.assert_not_awaited()
    assert fake_client.refresh.await_count == refreshes + 1


async def test_rejection_and_wrong_receipt_do_not_become_success(
    hass, config_entry, fake_client
):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.wait_for_operation.side_effect = CommandTimeoutError("timeout")
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [
                notification("SUCCESS", cid="unrelated"),
                notification("FAIL", response="NOT_AUTHORIZED"),
                notification("SUCCESS", cid="CID", command="RDL"),
            ]
        }
    }
    with pytest.raises(HomeAssistantError):
        await c.async_command(ICE_VIN, Command("REON"))
    await hass.async_block_till_done()
    direct = [e.data for e in events if e.data["source"] == "home_assistant"]
    assert len(direct) == 1
    assert direct[0]["result"] == "failure" and direct[0]["reason"] == "NOT_AUTHORIZED"
    assert not direct[0]["late"]
    fake_client.command.assert_awaited_once()
    fake_client.wait_for_operation.assert_awaited_once_with(ICE_VIN, "CID", timeout=60)


async def test_no_feed_replay_after_failed_initial_read(
    hass, config_entry, fake_client
):
    fake_client.api.get_vehicle_notifications.side_effect = UconnectConnectionError(
        "offline"
    )
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    fake_client.api.get_vehicle_notifications.side_effect = None
    previous = [
        notification("SUCCESS", cid=str(i), timestamp=_now_ms() - 7200000 - i)
        for i in range(620)
    ]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": previous}
    }
    await monitor.poll()
    await monitor.poll()
    assert not events
    assert monitor.last.result == "success"
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    await config_entry.runtime_data.remote_command_monitors[ICE_VIN].poll()
    assert not events


async def test_pending_correction_survives_reload(hass, config_entry, fake_client):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.wait_for_operation.side_effect = CommandTimeoutError("timeout")
    with pytest.raises(HomeAssistantError):
        await c.async_command(ICE_VIN, Command("REON"))
    assert [e.data["result"] for e in events] == ["unconfirmed"]
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    monitor = config_entry.runtime_data.remote_command_monitors[ICE_VIN]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [notification("SUCCESS")]}
    }
    await monitor.poll()
    await monitor.poll()
    assert [e.data["result"] for e in events] == ["unconfirmed", "success"]
    assert events[-1].data["late"] and events[-1].data["source"] == "home_assistant"


async def test_concurrent_poll_does_not_double_count(hass, config_entry, fake_client):
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    ready, release = asyncio.Event(), asyncio.Event()

    async def blocked_wait(*args, **kwargs):
        ready.set()
        await release.wait()
        return True

    fake_client.wait_for_operation = AsyncMock(side_effect=blocked_wait)
    running = asyncio.create_task(c.async_command(ICE_VIN, Command("REON")))
    await ready.wait()
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [notification("SUCCESS")]}
    }
    await monitor.poll()
    release.set()
    await running
    await monitor.poll()
    assert len(events) == 1 and events[0].data["source"] == "home_assistant"
    assert not events[0].data["late"]
    fake_client.command.assert_awaited_once()


async def test_wrong_vehicle_and_malformed_history(hass, config_entry, fake_client):
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    for page in [
        None,
        [],
        True,
        {"items": True},
        {
            "items": [
                {"eventName": []},
                {"notification": False},
                {**notification("SUCCESS"), "vin": "wrong"},
                {**notification("SUCCESS"), "timestamp": 10**30},
                {**notification("SUCCESS"), "timestamp": True},
                {**notification("SUCCESS"), "eventName": {}},
                {**notification("FAIL"), "notification": None},
            ]
        },
    ]:
        fake_client.api.get_vehicle_notifications.return_value = {"notifications": page}
        await monitor.poll()
    assert monitor.last is None
    assert not events


async def test_delayed_exact_reply_bypasses_history_cutoff(
    hass, config_entry, fake_client, monkeypatch
):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.wait_for_operation.side_effect = CommandTimeoutError("timeout")
    with pytest.raises(HomeAssistantError):
        await c.async_command(ICE_VIN, Command("REON"))
    now = _now_ms()
    monkeypatch.setattr(
        "custom_components.uconnect.remote_command._now_ms", lambda: now + 3600_000
    )
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [
                notification("SUCCESS", timestamp=now),
                notification("FAIL", cid="OTHER", timestamp=now),
            ]
        }
    }
    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    assert [e.data["result"] for e in events] == ["unconfirmed"]
    monitor = config_entry.runtime_data.remote_command_monitors[ICE_VIN]
    await monitor.poll()
    await monitor.poll()
    assert [e.data["result"] for e in events] == ["unconfirmed", "success"]
    assert events[-1].data["late"] and events[-1].data["source"] == "home_assistant"
    assert monitor.last.result == "success"
    assert monitor.failure_reason == "FAILED"


async def test_old_receipt_expires(hass, config_entry, fake_client, monkeypatch):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.wait_for_operation.side_effect = CommandTimeoutError("timeout")
    with pytest.raises(HomeAssistantError):
        await c.async_command(ICE_VIN, Command("REON"))
    now = _now_ms()
    monkeypatch.setattr(
        "custom_components.uconnect.remote_command._now_ms", lambda: now + 25 * 3600_000
    )
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [notification("FAIL", timestamp=now)]}
    }
    monitor = c.remote_command_monitors[ICE_VIN]
    await monitor.poll()
    assert [e.data["result"] for e in events] == ["unconfirmed"]
    assert not monitor._pending


async def test_start_during_first_download_is_deferred_not_lost(
    hass, config_entry, fake_client
):
    async def download(vin):
        fake_client.api.get_vehicle_notifications.side_effect = None
        page = {
            "notifications": {
                "items": [notification("SUCCESS", timestamp=_now_ms() + 5)]
            }
        }
        fake_client.api.get_vehicle_notifications.return_value = page
        return page

    fake_client.api.get_vehicle_notifications.side_effect = download
    c, events = await setup_monitor(hass, config_entry)
    assert not events
    monitor = c.remote_command_monitors[ICE_VIN]
    await monitor.poll()
    await monitor.poll()
    assert [e.data["result"] for e in events] == ["success"]
    assert events[0].data["source"] == "uconnect"


@pytest.mark.parametrize(
    ("status", "outcome"), [("TIMEOUT", "unconfirmed"), ("failed", "failure")]
)
async def test_server_timeout_distinct_from_rejection(
    hass, config_entry, fake_client, status, outcome
):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.wait_for_operation.return_value = False
    fake_client.api.get_remote_operation_last_status = AsyncMock(return_value={})
    fake_client.api.get_remote_operation_status = AsyncMock(
        return_value={"responseStatus": status}
    )
    with pytest.raises(HomeAssistantError):
        await c.async_command(ICE_VIN, Command("REON"))
    assert [event.data["result"] for event in events] == [outcome]
    fake_client.command.assert_awaited_once()
    fake_client.api.get_remote_operation_status.assert_awaited_once_with(ICE_VIN, "CID")
    if outcome == "unconfirmed":
        fake_client.api.get_vehicle_notifications.return_value = {
            "notifications": {"items": [notification("SUCCESS")]}
        }
        await c.remote_command_monitors[ICE_VIN].poll()
        assert [event.data["result"] for event in events] == ["unconfirmed", "success"]
        assert events[-1].data["late"]


async def test_exact_success_receipt_resolves_negative_wait(
    hass, config_entry, fake_client
):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.wait_for_operation.return_value = False
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [notification("SUCCESS")]}
    }
    await c.async_command(ICE_VIN, Command("REON"))
    assert [event.data["result"] for event in events] == ["success"]
    fake_client.command.assert_awaited_once()


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("success", "success"),
        ("Succeeded", "success"),
        ("COMPLETE", "success"),
        ("completed", "success"),
        ("Fail", "failure"),
        ("ReJeCted", "failure"),
        ("error", "failure"),
        ("failure", "failure"),
    ],
)
async def test_notification_status_variants(
    hass, config_entry, fake_client, status, expected
):
    c, events = await setup_monitor(hass, config_entry)
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [notification(status)]}
    }
    monitor = c.remote_command_monitors[ICE_VIN]
    await monitor.poll()
    assert [event.data["result"] for event in events] == [expected]
    assert monitor.last.result == expected


@pytest.mark.parametrize("source", ["uconnect", "home_assistant"])
async def test_timeout_notice_can_be_corrected_once(
    hass, config_entry, fake_client, source
):
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    items = [notification("Timeout")]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": items}
    }
    if source == "home_assistant":
        fake_client.wait_for_operation.return_value = False
        with pytest.raises(CommandTimeoutError):
            await monitor.verify(Command("REON"), None)
    await monitor.poll()
    await monitor.poll()
    assert [event.data["result"] for event in events] == ["unconfirmed"]
    assert monitor.failure_reason is None
    items.insert(0, notification("completed"))
    await monitor.poll()
    await monitor.poll()
    assert [event.data["result"] for event in events] == ["unconfirmed", "success"]
    assert events[-1].data["late"]
    assert len(monitor.recent_commands) == 1
    assert monitor.last.result == "success"
    assert monitor.last.source == source
    assert monitor.recent_commands[0]["result"] == "success"
    assert monitor.recent_commands[0]["late"]


async def test_later_notification_enriches_confirmed_failure_reason(
    hass, config_entry, fake_client
):
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    fake_client.wait_for_operation.return_value = False
    fake_client.api.get_remote_operation_last_status = AsyncMock(
        return_value={"status": "FAILED"}
    )
    fake_client.api.get_remote_operation_status = AsyncMock(return_value={})

    with pytest.raises(HomeAssistantError):
        await c.async_command(ICE_VIN, Command("REON"))

    assert [e.data["result"] for e in events] == ["failure"]
    assert monitor.last is not None
    assert monitor.last.reason == "FAILED"
    assert monitor.failure_reason == "FAILED"
    occurred_at = monitor.last.occurred_at

    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [
                notification(
                    "FAIL",
                    cid="CID",
                    timestamp=_now_ms() + 5_000,
                    response="NOT_AUTHORIZED",
                )
            ]
        }
    }
    monitor._save = AsyncMock(wraps=monitor._save)
    await monitor.poll()
    saves = monitor._save.await_count
    await monitor.poll()

    assert len(events) == 1
    assert monitor._save.await_count == saves
    assert monitor.last.result == "failure"
    assert monitor.last.reason == "NOT_AUTHORIZED"
    assert monitor.last.source == "home_assistant"
    assert monitor.last.occurred_at == occurred_at
    assert monitor.last.late is False
    assert monitor.failure_reason == "NOT_AUTHORIZED"
    assert monitor.failure_at == occurred_at
    assert monitor.recent_commands[0]["reason"] == "NOT_AUTHORIZED"
    assert monitor.recent_commands[0]["source"] == "home_assistant"
    assert monitor.recent_commands[0]["occurred_at"] == occurred_at

    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    reloaded = config_entry.runtime_data.remote_command_monitors[ICE_VIN]
    assert reloaded.failure_reason == "NOT_AUTHORIZED"
    assert reloaded.recent_commands[0]["reason"] == "NOT_AUTHORIZED"


async def test_historical_result_updates_summary_without_replaying_event(
    hass, config_entry, fake_client, monkeypatch
):
    now = _now_ms()
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [notification("FAIL", cid="OLD", timestamp=now - 3600_000)]
        }
    }
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    assert monitor.last is not None and monitor.last.result == "failure"
    assert monitor.last_success is None

    success_ts = now + 1_000
    monkeypatch.setattr(
        "custom_components.uconnect.remote_command._now_ms", lambda: now + 1_800_000
    )
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {
            "items": [notification("SUCCESS", cid="OUTAGE", timestamp=success_ts)]
        }
    }
    monitor._save = AsyncMock(wraps=monitor._save)
    await monitor.poll()
    saves = monitor._save.await_count
    await monitor.poll()

    expected_at = datetime.fromtimestamp(success_ts / 1000, UTC).isoformat()
    assert not events
    assert monitor._save.await_count == saves
    assert monitor.last.result == "success"
    assert monitor.last_success == expected_at
    assert monitor.recent_commands[0]["result"] == "success"

    await hass.config_entries.async_reload(config_entry.entry_id)
    await hass.async_block_till_done()
    reloaded = config_entry.runtime_data.remote_command_monitors[ICE_VIN]
    assert reloaded.last is not None and reloaded.last.result == "success"
    assert reloaded.last_success == expected_at


async def test_seeded_timeout_stays_pending_for_late_terminal_reply(
    hass, config_entry, fake_client
):
    now = _now_ms()
    items = [notification("Timeout", cid="SEEDED", timestamp=now - 60_000)]
    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": items}
    }
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]

    assert not events
    assert monitor.last is not None and monitor.last.result == "unconfirmed"
    assert (
        hass.states.get("sensor.jeep_wrangler_last_remote_start_result").state
        == "unconfirmed"
    )

    items.insert(0, notification("SUCCESS", cid="SEEDED", timestamp=now))
    await monitor.poll()
    await monitor.poll()

    assert [e.data["result"] for e in events] == ["success"]
    assert events[0].data["late"] is True
    assert events[0].data["source"] == "uconnect"
    assert monitor.last.result == "success"
    assert monitor.last_success is not None
    assert (
        hass.states.get("sensor.jeep_wrangler_last_remote_start_result").state
        == "success"
    )
    assert len(monitor.recent_commands) == 1
    assert monitor.recent_commands[0]["result"] == "success"
    assert monitor.recent_commands[0]["late"] is True


async def test_pre_submission_errors_preserve_original_cause(
    hass, config_entry, fake_client
):
    c, events = await setup_monitor(hass, config_entry)

    account_err = AuthenticationError("account locked")
    fake_client.command.side_effect = account_err
    with pytest.raises(HomeAssistantError) as exc_info:
        await c.async_command(ICE_VIN, Command("REON"))
    assert not isinstance(exc_info.value, UconnectCommandTimeout)
    assert "PIN missing or rejected" not in str(exc_info.value)
    assert "account locked" in str(exc_info.value)
    assert exc_info.value.__cause__ is account_err
    assert events[-1].data["result"] == "failure"
    assert events[-1].data["reason"] == "NOT_AUTHORIZED"
    assert "account locked" not in str(events[-1].data)

    pin_err = PinAuthenticationError("wrong pin")
    fake_client.command.side_effect = pin_err
    with pytest.raises(HomeAssistantError) as exc_info:
        await c.async_command(ICE_VIN, Command("REON"))
    assert "PIN missing or rejected" in str(exc_info.value)
    assert "wrong pin" in str(exc_info.value)
    assert exc_info.value.__cause__ is pin_err

    api_403 = APIError("POST /remote: HTTP 403: door open", status=403)
    fake_client.command.side_effect = api_403
    with pytest.raises(HomeAssistantError) as exc_info:
        await c.async_command(ICE_VIN, Command("REON"))
    assert "door open" in str(exc_info.value)
    assert exc_info.value.__cause__ is api_403
    assert events[-1].data["result"] == "failure"
    assert events[-1].data["reason"] == "NOT_AUTHORIZED"

    for err in (
        APIError("HTTP 500: backend error", status=500),
        UconnectConnectionError("dns failure"),
    ):
        fake_client.command.side_effect = err
        with pytest.raises(HomeAssistantError) as exc_info:
            await c.async_command(ICE_VIN, Command("REON"))
        assert not isinstance(exc_info.value, UconnectCommandTimeout)
        assert exc_info.value.__cause__ is err
        assert events[-1].data["result"] == "unconfirmed"
        assert events[-1].data["reason"] == "NO_CONFIRMATION"

    timeout_err = TimeoutError("submit timed out")
    fake_client.command.side_effect = timeout_err
    with pytest.raises(UconnectCommandTimeout) as exc_info:
        await c.async_command(ICE_VIN, Command("REON"))
    assert isinstance(exc_info.value.__cause__, CommandTimeoutError)
    assert exc_info.value.__cause__.__cause__ is timeout_err


@pytest.mark.parametrize(
    "status_mock",
    [
        AsyncMock(return_value={}),
        AsyncMock(side_effect=UconnectConnectionError("offline")),
        AsyncMock(return_value={"status": "PENDING"}),
    ],
)
async def test_unreadable_status_after_negative_wait_stays_unconfirmed(
    hass, config_entry, fake_client, status_mock
):
    c, events = await setup_monitor(hass, config_entry)
    monitor = c.remote_command_monitors[ICE_VIN]
    fake_client.wait_for_operation.return_value = False
    fake_client.api.get_remote_operation_last_status = status_mock
    fake_client.api.get_remote_operation_status = status_mock

    with pytest.raises(UconnectCommandTimeout):
        await c.async_command(ICE_VIN, Command("REON"))

    assert [e.data["result"] for e in events] == ["unconfirmed"]
    assert monitor.failure_reason is None

    fake_client.api.get_vehicle_notifications.return_value = {
        "notifications": {"items": [notification("SUCCESS")]}
    }
    await monitor.poll()

    assert [e.data["result"] for e in events] == ["unconfirmed", "success"]
    assert events[-1].data["late"] is True
    assert monitor.last is not None and monitor.last.result == "success"
