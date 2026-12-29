from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
import hashlib
import logging
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from py_uconnect import (
    APIError,
    AuthenticationError,
    Command,
    CommandTimeoutError,
    UconnectConnectionError,
    UconnectError,
)
from py_uconnect.client import OPERATION_FAILED, OPERATION_SUCCEEDED

from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import UconnectDataUpdateCoordinator

_LOGGER = logging.getLogger(__name__)
EVENT_TYPE = "uconnect_remote_command"
COMMANDS = frozenset(
    {
        "REON",
        "REOFF",
        "RDL",
        "RDU",
        "HBLF",
        "ROLIGHTS",
        "VF",
        "VF_B",
        "ROLIFTGATELOCK",
        "ROLIFTGATEUNLOCK",
        "ROTRUNKLOCK",
        "ROTRUNKUNLOCK",
    }
)
MAX_SEEN = 512
MAX_PENDING = 16
MAX_HISTORY = 20
REJECTED_STATUSES = frozenset({400, 401, 403, 404, 409, 422, 429})
MAX_AGE_MS = 15 * 60 * 1000
PENDING_TTL_MS = 24 * 60 * 60 * 1000
type Outcome = Literal["success", "failure", "unconfirmed"]
type Source = Literal["uconnect", "home_assistant"]


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def history_store(hass: HomeAssistant, entry_id: str, vin: str) -> Store:
    return Store(
        hass,
        1,
        f"{DOMAIN}.remote_commands.{_digest(entry_id + vin)[:24]}",
        private=True,
    )


def _now_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)


@dataclass(frozen=True, slots=True)
class RemoteResult:
    command: str
    result: Outcome
    reason: str | None
    occurred_at: str
    late: bool
    source: Source


@dataclass(slots=True)
class Pending:
    submitted: int
    command: str = "REON"
    warned: bool = False
    source: Source = "home_assistant"


@dataclass(frozen=True, slots=True)
class Notice:
    key: str
    at: int
    data: RemoteResult


def _parse_item(item: Any, vin: str, now: int) -> Notice | None:
    if not isinstance(item, dict) or item.get("vin", vin) != vin:
        return None
    command = item.get("eventName")
    timestamp = item.get("timestamp")
    notification = item.get("notification")
    data = notification.get("data") if isinstance(notification, dict) else None
    if (
        not isinstance(command, str)
        or command not in COMMANDS
        or not isinstance(timestamp, int)
        or not 1_000_000_000_000 <= timestamp <= now + 60_000
        or not isinstance(data, dict)
    ):
        return None
    status = data.get("status")
    if not isinstance(status, str):
        return None
    status = status.lower()
    if status in OPERATION_SUCCEEDED:
        outcome, reason = "success", None
    elif status == "timeout":
        outcome, reason = "unconfirmed", "NO_CONFIRMATION"
    elif status in OPERATION_FAILED or status == "fail":
        outcome = "failure"
        reason = (
            "NOT_AUTHORIZED" if data.get("response") == "NOT_AUTHORIZED" else "FAILED"
        )
    else:
        return None
    cid = item.get("correlationId")
    if isinstance(cid, str) and cid:
        key = _digest(f"{command}:{cid}")
    else:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return None
        key = _digest(f"notice:{command}:{item_id}")
    occurred = datetime.fromtimestamp(timestamp / 1000, UTC).isoformat()
    return Notice(
        key,
        timestamp,
        RemoteResult(command, outcome, reason, occurred, False, "uconnect"),
    )


def _saved_result(data: Any) -> RemoteResult | None:
    if not isinstance(data, dict):
        return None
    try:
        result = RemoteResult(**data)
        if (
            result.command in COMMANDS
            and result.result in ("success", "failure", "unconfirmed")
            and result.reason
            in (None, "NOT_AUTHORIZED", "FAILED", "REJECTED", "NO_CONFIRMATION")
            and isinstance(result.late, bool)
            and result.source in ("home_assistant", "uconnect")
            and datetime.fromisoformat(result.occurred_at).tzinfo is not None
        ):
            return result
    except (TypeError, ValueError):
        return None
    return None


class RemoteCommandMonitor:
    def __init__(
        self, hass: HomeAssistant, coordinator: UconnectDataUpdateCoordinator, vin: str
    ) -> None:
        self.hass = hass
        self.coordinator = coordinator
        self.vin = vin
        entry = coordinator.config_entry
        self.store = history_store(hass, entry.entry_id, vin)
        self.last: RemoteResult | None = None
        self.last_success: str | None = None
        self.failure_reason: str | None = None
        self.failure_at: str | None = None
        self._last_key: str | None = None
        self._seen: dict[str, int] = {}
        self._pending: dict[str, Pending] = {}
        self._history: list[Notice] = []
        self._installed = _now_ms()
        self._baseline: int | None = None
        self._listeners: list[Callable[[RemoteResult], None]] = []
        self._write_lock = asyncio.Lock()
        self._reading = False
        self._active = 0
        self._unloaded = False
        self._retry: Callable[[], None] | None = None
        entry.async_on_unload(self._unload)

    @callback
    def _unload(self) -> None:
        self._unloaded = True
        if self._retry:
            self._retry()
            self._retry = None

    @callback
    def add_listener(
        self, listener: Callable[[RemoteResult], None]
    ) -> Callable[[], None]:
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    async def async_setup(self) -> None:
        try:
            saved = await self.store.async_load() or {}
            baseline = saved.get("baseline")
            self._baseline = baseline if isinstance(baseline, int) else None
            self._seen = dict(saved.get("seen", {}))
            self._pending = {
                key: Pending(**value)
                for key, value in saved.get("pending", {}).items()
                if isinstance(value, dict)
                and isinstance(value.get("submitted"), int)
                and value.get("command", "REON") in COMMANDS
                and value.get("source", "home_assistant")
                in ("home_assistant", "uconnect")
                and value["submitted"] >= _now_ms() - PENDING_TTL_MS
            }
            self._last_key = saved.get("last_key")
            self.last_success = saved.get("last_success")
            self.failure_reason = saved.get("failure_reason")
            self.failure_at = saved.get("failure_at")
            self.last = _saved_result(saved.get("last"))
            for item in saved.get("history", []):
                if not isinstance(item, dict):
                    continue
                if (
                    isinstance(item.get("key"), str)
                    and isinstance(item.get("at"), int)
                    and (restored := _saved_result(item.get("data")))
                ):
                    self._record(Notice(item["key"], item["at"], restored))
        except (OSError, TypeError, ValueError, AttributeError, HomeAssistantError):
            _LOGGER.warning("Remote command history could not be restored")
        await self.poll(startup=True)
        if self._pending or self._baseline is None:
            self._schedule_check()

    async def _save(self) -> None:
        payload = {
            "baseline": self._baseline,
            "seen": self._seen,
            "pending": {key: asdict(value) for key, value in self._pending.items()},
            "last_key": self._last_key,
            "last": asdict(self.last) if self.last else None,
            "last_success": self.last_success,
            "failure_reason": self.failure_reason,
            "failure_at": self.failure_at,
            "history": [asdict(item) for item in self._history],
        }
        try:
            await self.store.async_save(payload)
        except (OSError, HomeAssistantError, TypeError, ValueError):
            _LOGGER.warning("Could not save remote command history")

    def _schedule_check(self) -> None:
        if self._retry or self._unloaded:
            return

        async def check(_now: datetime) -> None:
            self._retry = None
            await self.poll()
            for key, pending in list(self._pending.items()):
                if self._unloaded or pending.warned:
                    continue
                age = _now_ms() - pending.submitted
                if age > MAX_AGE_MS:
                    continue
                if self._active or age < 60_000:
                    self._schedule_check()
                    continue
                await self._finish(
                    pending.command, key, "unconfirmed", "NO_CONFIRMATION"
                )

        self._retry = async_call_later(self.hass, 20, check)

    async def _feed(self) -> list[Notice] | None:
        try:
            async with asyncio.timeout(6):
                payload = await self.coordinator.client.api.get_vehicle_notifications(
                    self.vin
                )
        except (UconnectError, OSError, ValueError, TypeError, KeyError):
            return None
        page = payload.get("notifications") if isinstance(payload, dict) else None
        if not isinstance(page, dict) or page.get("vin", self.vin) != self.vin:
            return None
        items = page.get("items")
        if not isinstance(items, list):
            return None
        now = _now_ms()
        notices: dict[str, Notice] = {}
        for item in items:
            notice = _parse_item(item, self.vin, now)
            if not notice:
                continue
            previous = notices.get(notice.key)
            if previous is None or (notice.data.result != "unconfirmed", notice.at) > (
                previous.data.result != "unconfirmed",
                previous.at,
            ):
                notices[notice.key] = notice
        return sorted(notices.values(), key=lambda n: n.at)

    def _project(self, notice: Notice) -> bool:
        data = notice.data
        if data.command != "REON":
            return False
        changed = False
        if (
            self.last is None
            or notice.key == self._last_key
            or data.occurred_at >= self.last.occurred_at
        ):
            if self.last != data or self._last_key != notice.key:
                self.last = data
                self._last_key = notice.key
                changed = True
        if data.result == "success" and data.occurred_at >= (self.last_success or ""):
            if self.last_success != data.occurred_at:
                self.last_success = data.occurred_at
                changed = True
        if data.result == "failure" and data.occurred_at >= (self.failure_at or ""):
            if (
                self.failure_reason != data.reason
                or self.failure_at != data.occurred_at
            ):
                self.failure_reason = data.reason
                self.failure_at = data.occurred_at
                changed = True
        return changed

    def _enrich_failure(self, notice: Notice) -> bool:
        if (
            notice.data.result != "failure"
            or not notice.data.reason
            or notice.data.reason == "FAILED"
        ):
            return False
        changed = False
        enriched: Notice | None = None
        for index, current in enumerate(self._history):
            if current.key != notice.key:
                continue
            if current.data.result == "failure" and current.data.reason == "FAILED":
                enriched = replace(
                    current,
                    data=replace(current.data, reason=notice.data.reason),
                )
                self._history[index] = enriched
                changed = True
            break
        if (
            self._last_key == notice.key
            and self.last is not None
            and self.last.result == "failure"
            and self.last.reason == "FAILED"
        ):
            self.last = replace(self.last, reason=notice.data.reason)
            changed = True
        target = (
            enriched.data
            if enriched is not None
            else (self.last if self._last_key == notice.key else None)
        )
        if (
            target is not None
            and target.command == "REON"
            and target.result == "failure"
            and self.failure_reason == "FAILED"
            and self.failure_at == target.occurred_at
        ):
            self.failure_reason = notice.data.reason
            changed = True
        return changed

    @property
    def recent_commands(self) -> list[dict[str, Any]]:
        return [asdict(item.data) for item in self._history]

    def _record(self, notice: Notice) -> bool:
        for index, current in enumerate(self._history):
            if current.key != notice.key:
                continue
            if notice.data.source == "uconnect" and (
                current.data.source == "home_assistant"
                or current.data.late
                or (
                    current.data.result == notice.data.result
                    and (
                        current.data.reason == notice.data.reason
                        or notice.data.reason == "FAILED"
                    )
                )
            ):
                return False
            if current == notice:
                return False
            self._history[index] = notice
            self._history.sort(key=lambda item: item.at, reverse=True)
            return True
        if len(self._history) >= MAX_HISTORY and notice.at <= self._history[-1].at:
            return False
        self._history.append(notice)
        self._history.sort(key=lambda item: item.at, reverse=True)
        del self._history[MAX_HISTORY:]
        return True

    async def _commit(self, notices: list[Notice]) -> None:
        if self._unloaded:
            return
        self._seen = dict(list(self._seen.items())[-MAX_SEEN:])
        self._pending = dict(list(self._pending.items())[-MAX_PENDING:])
        await self._save()
        if self._unloaded:
            return
        self.coordinator.async_update_listeners()
        if not notices:
            return
        devices = dr.async_entries_for_config_entry(
            dr.async_get(self.hass), self.coordinator.config_entry.entry_id
        )
        device = next((d for d in devices if (DOMAIN, self.vin) in d.identifiers), None)
        for notice in notices:
            if device is not None:
                self.hass.bus.async_fire(
                    EVENT_TYPE, {"device_id": device.id, **asdict(notice.data)}
                )
            for listener in tuple(self._listeners):
                listener(notice.data)

    async def poll(self, *, startup: bool = False) -> None:
        if self._reading or self._active or self._unloaded:
            return
        self._reading = True
        try:
            feed = await self._feed()
            if feed is None:
                return
            async with self._write_lock:
                if self._unloaded or self._active:
                    return
                now = _now_ms()
                seed = self._baseline is None
                changed = seed
                if seed:
                    self._baseline = self._installed
                for key, pending in list(self._pending.items()):
                    if pending.submitted < now - PENDING_TTL_MS:
                        del self._pending[key]
                        changed = True
                fresh = []
                restore_summary = self.last is None
                for notice in feed:
                    key = notice.key
                    if key in self._seen:
                        if notice.data.result == "unconfirmed":
                            continue
                        changed |= self._enrich_failure(notice)
                        changed |= self._record(notice)
                        if restore_summary and notice.data.command == "REON":
                            changed |= self._project(notice)
                        continue
                    recovered = key in self._pending
                    if startup and (recovered or notice.at > self._installed):
                        self._schedule_check()
                        continue
                    if recovered:
                        if notice.data.result == "unconfirmed":
                            continue
                        pending = self._pending.pop(key)
                        notice = replace(
                            notice,
                            data=replace(
                                notice.data,
                                late=pending.warned,
                                source=pending.source,
                            ),
                        )
                    elif not seed and notice.at < max(self._baseline, now - MAX_AGE_MS):
                        updated = self._record(notice)
                        updated |= self._project(notice)
                        if updated:
                            if (
                                notice.data.result == "unconfirmed"
                                and notice.at >= now - PENDING_TTL_MS
                            ):
                                self._pending[key] = Pending(
                                    notice.at, notice.data.command, True, "uconnect"
                                )
                            else:
                                self._seen[key] = notice.at
                            changed = True
                        continue
                    self._record(notice)
                    if (
                        notice.data.result == "unconfirmed"
                        and notice.at >= now - PENDING_TTL_MS
                    ):
                        self._pending[key] = Pending(
                            notice.at, notice.data.command, True, "uconnect"
                        )
                    else:
                        self._seen[key] = notice.at
                    self._project(notice)
                    changed = True
                    if not startup and (
                        recovered or notice.at >= max(self._installed, now - MAX_AGE_MS)
                    ):
                        fresh.append(notice)
                if changed:
                    await self._commit(fresh)
        finally:
            self._reading = False

    async def _finish(
        self,
        command: str,
        key: str | None,
        outcome: Outcome,
        reason: str | None,
        match: Notice | None = None,
    ) -> None:
        async with self._write_lock:
            now = _now_ms()
            if match is not None:
                notice = replace(
                    match, data=replace(match.data, source="home_assistant")
                )
            else:
                data = RemoteResult(
                    command,
                    outcome,
                    reason,
                    datetime.now(UTC).isoformat(),
                    False,
                    "home_assistant",
                )
                notice = Notice(key or uuid4().hex, now, data)
            if key and outcome == "unconfirmed":
                pending = self._pending.get(key)
                if not pending or pending.warned:
                    return
                pending.warned = True
            elif key:
                self._pending.pop(key, None)
                self._seen[key] = notice.at
            self._project(notice)
            self._record(notice)
            await self._commit([notice])
            if key and outcome == "unconfirmed":
                self._schedule_check()

    async def verify(self, command: Command, params: dict[str, Any] | None) -> bool:
        self._active += 1
        try:
            return await self._verify(command, params)
        finally:
            self._active -= 1

    async def _operation_outcome(self, cid: str) -> Outcome | None:
        api = self.coordinator.client.api
        for endpoint in (
            api.get_remote_operation_last_status,
            api.get_remote_operation_status,
        ):
            try:
                async with asyncio.timeout(2):
                    reply = await endpoint(self.vin, cid)
            except (UconnectError, OSError, ValueError, TypeError, KeyError):
                continue
            if not isinstance(reply, dict):
                continue
            status = reply.get("status") or reply.get("responseStatus")
            if not isinstance(status, str):
                continue
            normalized = status.casefold()
            if normalized in OPERATION_SUCCEEDED:
                return "success"
            if normalized == "timeout":
                return "unconfirmed"
            if normalized in OPERATION_FAILED or normalized == "fail":
                return "failure"
        return None

    async def _verify(self, command: Command, params: dict[str, Any] | None) -> bool:
        client = self.coordinator.client
        try:
            async with asyncio.timeout(60):
                cid = await client.command(self.vin, command, params)
        except AuthenticationError:
            await self._finish(command.name, None, "failure", "NOT_AUTHORIZED")
            raise
        except APIError as exc:
            if exc.status in REJECTED_STATUSES:
                reason = "NOT_AUTHORIZED" if exc.status in {401, 403} else "REJECTED"
                await self._finish(command.name, None, "failure", reason)
            else:
                await self._finish(command.name, None, "unconfirmed", "NO_CONFIRMATION")
            raise
        except (UconnectError, ValueError):
            await self._finish(command.name, None, "unconfirmed", "NO_CONFIRMATION")
            raise
        except TimeoutError as exc:
            await self._finish(command.name, None, "unconfirmed", "NO_CONFIRMATION")
            raise CommandTimeoutError("No command receipt") from exc
        except OSError as exc:
            await self._finish(command.name, None, "unconfirmed", "NO_CONFIRMATION")
            raise UconnectConnectionError(str(exc) or type(exc).__name__) from exc
        if not isinstance(cid, str) or not cid:
            await self._finish(command.name, None, "unconfirmed", "NO_CONFIRMATION")
            raise CommandTimeoutError("No command receipt")

        key = _digest(f"{command.name}:{cid}")
        async with self._write_lock:
            if self._unloaded:
                raise CommandTimeoutError("Integration unloaded during command")
            self._pending[key] = Pending(_now_ms(), command.name)
            await self._save()

        try:
            async with asyncio.timeout(60):
                ok = await client.wait_for_operation(self.vin, cid, timeout=60)
        except (UconnectError, OSError, ValueError):
            ok = None
        if ok is True:
            await self._finish(command.name, key, "success", None)
            return True
        feed = await self._feed()
        match = next((item for item in reversed(feed or []) if item.key == key), None)
        if match is not None:
            await self._finish(
                command.name, key, match.data.result, match.data.reason, match
            )
            if match.data.result == "unconfirmed":
                raise CommandTimeoutError("No command result")
            return match.data.result == "success"
        if ok is False:
            outcome = await self._operation_outcome(cid)
            if outcome == "success":
                await self._finish(command.name, key, "success", None)
                return True
            if outcome == "failure":
                await self._finish(command.name, key, "failure", "FAILED")
                return False
        await self._finish(command.name, key, "unconfirmed", "NO_CONFIRMATION")
        raise CommandTimeoutError("No command result")
