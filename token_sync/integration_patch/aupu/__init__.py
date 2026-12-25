"""AUPU (奥普智能) cloud integration."""
import logging

import voluptuous as vol
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, ServiceCall

from .client import (
    AuthenticationError,
    CloudAPI,
    CloudError,
    normalize_token,
    token_subject,
)
from .const import (
    ATTR_ENTRY_ID,
    ATTR_RELOAD,
    ATTR_TOKEN,
    CONF_ACCESS_TOKEN,
    CONF_DEVICE_ID,
    CONF_DEVICE_IDS,
    DOMAIN,
    SERVICE_SET_TOKEN,
)
from .coordinator import AupuAccount

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [
    Platform.LIGHT,
    Platform.SENSOR,
    Platform.SELECT,
    Platform.CLIMATE,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
]


async def async_migrate_entry(hass, entry):
    """Migrate v1 (single-device) entries to account-level entries loading all devices."""
    if entry.version == 1:
        data = dict(entry.data)
        token = data.get(CONF_ACCESS_TOKEN)
        new_data = {CONF_ACCESS_TOKEN: token, CONF_DEVICE_IDS: []}
        kwargs = {"data": new_data, "version": 2, "title": "奥普智能"}
        sub = token_subject(token) if token else None
        if sub:
            duplicate = next(
                (
                    e
                    for e in hass.config_entries.async_entries(DOMAIN)
                    if e.entry_id != entry.entry_id
                    and e.unique_id == f"account_{sub}"
                ),
                None,
            )
            if duplicate is None:
                kwargs["unique_id"] = f"account_{sub}"
        hass.config_entries.async_update_entry(entry, **kwargs)
        _LOGGER.info(
            "Migrated AUPU config entry %s to account-level (all devices)",
            entry.entry_id,
        )
    return True


def _discover_devices(token):
    return CloudAPI(token).discover()


async def _async_set_token(hass: HomeAssistant, call: ServiceCall) -> None:
    """Update the AUPU account token on one or all config entries and reload."""
    try:
        token = normalize_token(call.data.get(ATTR_TOKEN))
    except AuthenticationError as exc:
        raise ValueError("访问令牌格式无效") from exc
    entry_id = call.data.get(ATTR_ENTRY_ID)
    reload = bool(call.data.get(ATTR_RELOAD, True))
    entries = hass.config_entries.async_entries(DOMAIN)
    if entry_id:
        entries = [e for e in entries if e.entry_id == entry_id]
    if not entries:
        raise ValueError("未找到奥普智能配置项")
    try:
        devices = await hass.async_add_executor_job(_discover_devices, token)
    except AuthenticationError as exc:
        raise ValueError("访问令牌无效或已过期") from exc
    except CloudError as exc:
        raise ValueError(f"校验访问令牌失败: {exc}") from exc
    dids = {str(d["did"]) for d in devices}
    new_sub = token_subject(token)
    for target in entries:
        old_sub = token_subject(target.data.get(CONF_ACCESS_TOKEN))
        if old_sub and new_sub and old_sub != new_sub:
            raise ValueError("该访问令牌属于另一个奥普账户")
        settings = {**target.data, **target.options}
        required = [
            str(x)
            for x in (settings.get(CONF_DEVICE_IDS) or [])
            if str(x).isdigit()
        ]
        if not required and settings.get(CONF_DEVICE_ID):
            required = [str(settings[CONF_DEVICE_ID])]
        if not dids or (required and not all(x in dids for x in required)):
            raise ValueError("该访问令牌对应的账户无法访问原来的设备")
    for target in entries:
        data = dict(target.data)
        data[CONF_ACCESS_TOKEN] = token
        data.setdefault(CONF_DEVICE_IDS, [])
        hass.config_entries.async_update_entry(target, data=data)
        _LOGGER.info("AUPU token updated for config entry %s", target.entry_id)
        if reload:
            await hass.config_entries.async_reload(target.entry_id)


def _register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_SET_TOKEN):
        return

    async def async_set_token(call: ServiceCall) -> None:
        await _async_set_token(hass, call)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SET_TOKEN,
        async_set_token,
        schema=vol.Schema(
            {
                vol.Required(ATTR_TOKEN): str,
                vol.Optional(ATTR_ENTRY_ID): str,
                vol.Optional(ATTR_RELOAD, default=True): bool,
            }
        ),
    )


async def _async_update_listener(hass: HomeAssistant, entry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup_entry(hass, entry):
    account = AupuAccount(hass, entry)
    try:
        await account.async_setup()
    except Exception:
        await account.async_shutdown()
        raise
    entry.runtime_data = account
    entry.async_on_unload(
        hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, account.async_handle_stop
        )
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    except Exception:
        await account.async_shutdown()
        raise
    _register_services(hass)
    return True


async def async_unload_entry(hass, entry):
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_shutdown()
    if not hass.config_entries.async_entries(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_SET_TOKEN)
    return True
