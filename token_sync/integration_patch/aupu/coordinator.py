"""Bridge bounded blocking I/O and MQTT push into the HA event loop.

One account config entry owns an AupuAccount manager and one
AupuCoordinator per discovered device (each with its own cloud shadow MQTT
session). Platforms create entities for every coordinator.
"""
import asyncio
from datetime import timedelta
import logging
import time

from homeassistant.core import callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryNotReady,
    HomeAssistantError,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import (
    AuthenticationError,
    CloudAPI,
    CloudError,
    ShadowSession,
    StateChannelDisconnected,
    token_expiry,
)
from .const import CONF_ACCESS_TOKEN, CONF_DEVICE_IDS, DOMAIN
from .device_profile import profile_for_pid

_LOGGER = logging.getLogger(__name__)

# Start the HA reauth prompt this long before the JWT exp claim.
REAUTH_ADVANCE_SECONDS = 24 * 3600


class AupuCoordinator(DataUpdateCoordinator):
    """Per-device coordinator backed by one cloud MQTT shadow channel."""

    def __init__(self, hass, entry, api, device, account=None):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{device['did']}",
            update_interval=timedelta(seconds=30),
        )
        self.entry = entry
        self.api = api
        self.device = device
        self.profile = profile_for_pid(device.get("pid"))
        self.account = account
        self.token_expires = token_expiry(entry.data.get(CONF_ACCESS_TOKEN))
        self.session = None
        self._closed = False
        self._session_generation = 0
        self._data_generation = 0
        self._io_lock = asyncio.Lock()

    def _push_from_thread(self, snapshot, generation=None):
        if not self._closed:
            self.hass.loop.call_soon_threadsafe(
                self._apply_push, snapshot, generation
            )

    @callback
    def _apply_push(self, snapshot, generation=None):
        generation = (
            self._session_generation if generation is None else generation
        )
        if self._closed or generation != self._session_generation:
            return
        old_version = (self.data or {}).get("version", -1)
        new_version = snapshot.get("version", -1)
        if (
            self._data_generation == generation
            and type(old_version) is int
            and type(new_version) is int
            and new_version < old_version
        ):
            return
        was_connected = self._data_generation == generation and bool(
            self.data and self.data.get("connected")
        )
        self._data_generation = generation
        self.async_set_updated_data(snapshot)
        if was_connected and snapshot.get("connected") is False:
            self.hass.async_create_task(self.async_request_refresh())

    def _start_session(self):
        if self.profile is None:
            raise CloudError("Unsupported AUPU product")
        if self.session:
            self.session.close()
        self._session_generation += 1
        generation = self._session_generation
        # Every new/reconnecting session fetches fresh getWssToken credentials.
        self.session = ShadowSession(
            self.api,
            self.device["did"],
            lambda snapshot: self._push_from_thread(snapshot, generation),
            profile=self.profile,
        )
        return self.session.start()

    def _read(self):
        if self.session is None or not self.session.connected:
            return self._start_session()
        try:
            return self.session.refresh()
        except StateChannelDisconnected:
            # Only a read is repeated, once.
            return self._start_session()

    async def _async_update_data(self):
        async with self._io_lock:
            if self._closed:
                raise UpdateFailed("Integration is shutting down")
            try:
                if self.account is not None:
                    self.token_expires = self.account.check_token_window()
                else:
                    exp = token_expiry(self.entry.data.get(CONF_ACCESS_TOKEN))
                    self.token_expires = exp
                    if exp is not None and exp - time.time() <= 0:
                        raise ConfigEntryAuthFailed(
                            "AUPU access token expired; please reauthenticate"
                        )
                snapshot = await self.hass.async_add_executor_job(self._read)
                if (
                    self._data_generation == self._session_generation
                    and self.data
                    and self.data.get("version", -1)
                    > snapshot.get("version", -1)
                ):
                    return self.data
                self._data_generation = self._session_generation
                return snapshot
            except ConfigEntryAuthFailed:
                raise
            except AuthenticationError as exc:
                raise ConfigEntryAuthFailed(
                    "Access token needs reauthorization"
                ) from exc
            except CloudError as exc:
                raise UpdateFailed(str(exc)) from exc

    async def async_set_light(self, enabled):
        return await self._async_command("set_light", enabled)

    async def async_set_mode(self, mode):
        return await self._async_command("set_mode", mode)

    async def async_set_night_light(self, enabled):
        return await self._async_command("set_night_light", enabled)

    async def async_set_external_light(self, enabled):
        return await self._async_command("set_external_light", enabled)

    async def async_set_target_temperature(self, temperature):
        return await self._async_command("set_target_temperature", temperature)

    async def async_set_ai_enabled(self, enabled):
        return await self._async_command("set_ai_enabled", enabled)

    async def async_set_ventilation_level(self, level):
        return await self._async_command("set_ventilation_level", level)

    async def async_set_blow_speed(self, level):
        return await self._async_command("set_blow_speed", level)

    async def async_set_human_scene_enabled(self, mode, enabled):
        return await self._async_command(
            "set_human_scene_enabled", (mode, enabled)
        )

    async def async_set_motion_night_light_enabled(self, enabled):
        return await self._async_command(
            "set_motion_night_light_enabled", enabled
        )

    async def async_set_unoccupied_standby(self, enabled):
        return await self._async_command("set_unoccupied_standby", enabled)

    async def async_set_holiday_mode(self, enabled):
        return await self._async_command("set_holiday_mode", enabled)

    async def async_set_schedule_enabled(self, warm, mode, enabled):
        return await self._async_command(
            "set_schedule_enabled", (warm, mode, enabled)
        )

    async def async_set_presence_parameter(self, key, value):
        return await self._async_command(
            "set_presence_parameter", (key, value)
        )

    async def async_configure_human_scene(self, mode, changes):
        return await self._async_command(
            "configure_human_scene", (mode, changes)
        )

    async def async_configure_motion_night_light(self, changes):
        return await self._async_command(
            "configure_motion_night_light", changes
        )

    async def async_configure_schedule(self, warm, mode, changes):
        return await self._async_command(
            "configure_schedule", (warm, mode, changes)
        )

    async def _async_command(self, operation, value):
        async with self._io_lock:
            if self._closed or self.session is None or not self.session.connected:
                raise HomeAssistantError("浴霸云状态连接不可用")
            try:
                snapshot = await self.hass.async_add_executor_job(
                    getattr(self.session, operation), value
                )
            except AuthenticationError as exc:
                self.entry.async_start_reauth(self.hass)
                raise HomeAssistantError("奥普账户需要重新授权") from exc
            except CloudError as exc:
                raise HomeAssistantError(str(exc)) from exc
            self._apply_push(snapshot, self._session_generation)

    async def async_shutdown(self):
        if self._closed:
            return
        self._closed = True
        await super().async_shutdown()
        async with self._io_lock:
            if self.session:
                await self.hass.async_add_executor_job(self.session.close)
                self.session = None


class AupuAccount:
    """Account-level manager: discover devices, apply the optional filter."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry
        self.api = None
        self.coordinators: list[AupuCoordinator] = []
        self.token_expires = token_expiry(
            entry.data.get(CONF_ACCESS_TOKEN)
        )
        self._reauth_requested = False
        self._closed = False

    def settings(self):
        return {**self.entry.data, **self.entry.options}

    def device_filter(self):
        raw = self.settings().get(CONF_DEVICE_IDS) or []
        if not isinstance(raw, list):
            return []
        return [str(x) for x in raw if str(x).isdigit()]

    def check_token_window(self):
        exp = token_expiry(self.entry.data.get(CONF_ACCESS_TOKEN))
        self.token_expires = exp
        for coordinator in self.coordinators:
            coordinator.token_expires = exp
        if exp is None:
            return exp
        remaining = exp - time.time()
        if remaining <= 0:
            raise ConfigEntryAuthFailed(
                "AUPU access token expired; please reauthenticate"
            )
        if remaining <= REAUTH_ADVANCE_SECONDS and not self._reauth_requested:
            self._reauth_requested = True
            _LOGGER.warning(
                "AUPU access token expires in %.0f hours; requesting reauthentication",
                remaining / 3600,
            )
            self.entry.async_start_reauth(self.hass)
        return exp

    async def async_setup(self):
        token = self.entry.data.get(CONF_ACCESS_TOKEN)
        wanted = set(self.device_filter())

        def _discover():
            api = CloudAPI(token)
            return api, api.discover()

        try:
            api, devices = await self.hass.async_add_executor_job(_discover)
        except AuthenticationError as exc:
            raise ConfigEntryAuthFailed(
                "Access token needs reauthorization"
            ) from exc
        except CloudError as exc:
            raise ConfigEntryNotReady(str(exc)) from exc
        if not devices:
            raise ConfigEntryNotReady("账号下没有受支持的奥普设备")
        selected = [
            d for d in devices if not wanted or d["did"] in wanted
        ]
        if not selected:
            raise ConfigEntryNotReady("筛选的设备当前不在这个账号下")
        removed = {d["did"] for d in devices} - {d["did"] for d in selected}
        if removed:
            registry = er.async_get(self.hass)
            for entity in list(registry.entities.values()):
                if entity.config_entry_id != self.entry.entry_id:
                    continue
                did = str(entity.unique_id).split("_", 1)[0]
                if did in removed:
                    registry.async_remove(entity.entity_id)
        self.api = api
        self.coordinators = [
            AupuCoordinator(self.hass, self.entry, api, device, self)
            for device in selected
        ]
        results = await asyncio.gather(
            *(
                coordinator.async_config_entry_first_refresh()
                for coordinator in self.coordinators
            ),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                await self.async_shutdown()
                raise result
        _LOGGER.info(
            "AUPU account entry loaded %s device(s): %s",
            len(self.coordinators),
            ", ".join(
                f"{c.device.get('name')}({c.device['did']})"
                for c in self.coordinators
            ),
        )
        return self

    async def async_shutdown(self):
        if self._closed:
            return
        self._closed = True
        for coordinator in self.coordinators:
            try:
                await coordinator.async_shutdown()
            except Exception:
                _LOGGER.exception("Error closing AUPU device session")
        self.coordinators = []

    async def async_handle_stop(self, event):
        await self.async_shutdown()
