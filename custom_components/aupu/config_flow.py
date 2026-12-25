"""UI configuration, reauthorization and token renewal for AUPU.

One config entry represents the whole account and automatically loads every
supported device under it. An optional multi-select filter limits which
devices are loaded; an empty list means "all devices (including future ones)".
"""
import logging
from time import monotonic

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .auth import (
    SMSAuthClient,
    SMSDeliveryUncertain,
    normalize_code,
    normalize_phone,
    SMS_COOLDOWN_SECONDS,
    SMS_FLOW_TTL_SECONDS,
)
from .client import AuthenticationError, CloudAPI, CloudError, token_subject
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_DEVICE_ID,
    CONF_DEVICE_IDS,
    CONF_DEVICE_NAME,
    CONF_PID,
    CONF_PRODUCT_NAME,
    CONF_ROOM_NAME,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


def _discover(token):
    return CloudAPI(token).discover()


def _device_label(device):
    return f"{device.get('room') or '未分房间'} · {device['name']} ({device['did']})"


def _device_selector(devices):
    return SelectSelector(
        SelectSelectorConfig(
            options=[
                SelectOptionDict(value=d["did"], label=_device_label(d))
                for d in devices
            ],
            multiple=True,
        )
    )


def _filter_ids_for_entry(entry):
    settings = {**entry.data, **entry.options}
    result = [
        str(x)
        for x in (settings.get(CONF_DEVICE_IDS) or [])
        if str(x).isdigit()
    ]
    if not result and settings.get(CONF_DEVICE_ID):
        result = [str(settings[CONF_DEVICE_ID])]
    return result


def _token_error_for_entry(entry, token, devices):
    old_sub = token_subject(entry.data.get(CONF_ACCESS_TOKEN))
    new_sub = token_subject(token)
    if old_sub and new_sub and old_sub != new_sub:
        return "wrong_account"
    required = _filter_ids_for_entry(entry)
    dids = {d["did"] for d in devices}
    if required and not all(x in dids for x in required):
        return "wrong_account"
    if not required and not dids:
        return "wrong_account"
    return None


TOKEN_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ACCESS_TOKEN): TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
    }
)


class AupuConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 2

    async def async_step_user(self, user_input=None):
        if user_input is not None:
            return await self.async_step_token(user_input)
        return self.async_show_menu(
            step_id="user", menu_options=["sms", "token"]
        )

    async def async_step_token(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                devices = await self.hass.async_add_executor_job(
                    _discover, user_input[CONF_ACCESS_TOKEN]
                )
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except CloudError:
                errors["base"] = "cannot_connect"
            else:
                if not devices:
                    return self.async_abort(reason="no_devices")
                self._token = user_input[CONF_ACCESS_TOKEN].strip()
                self._devices = devices
                self._sms_reauth_entry = None
                if len(devices) == 1:
                    self._filter_ids = []
                    return await self._create()
                return await self.async_step_devices()
        return self.async_show_form(
            step_id="token", data_schema=TOKEN_SCHEMA, errors=errors
        )

    async def async_step_devices(self, user_input=None):
        errors = {}
        all_ids = [d["did"] for d in self._devices]
        if user_input is not None:
            selected = [
                str(x)
                for x in (user_input.get(CONF_DEVICE_IDS) or [])
                if str(x) in all_ids
            ]
            if not selected:
                errors["base"] = "no_selected_device"
            else:
                self._filter_ids = (
                    [] if set(selected) == set(all_ids) else selected
                )
                return await self._create()
        return self.async_show_form(
            step_id="devices",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DEVICE_IDS, default=all_ids
                    ): _device_selector(self._devices)
                }
            ),
            errors=errors,
        )

    async def async_step_sms(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                phone = normalize_phone(user_input.get("phone"))
            except ValueError:
                errors["base"] = "invalid_phone"
            else:
                now = monotonic()
                attempts = self.hass.data.setdefault(
                    DOMAIN + "_sms_requests", {}
                )
                if (
                    now - attempts.get(phone, -SMS_COOLDOWN_SECONDS)
                    < SMS_COOLDOWN_SECONDS
                ):
                    errors["base"] = "sms_cooldown"
                else:
                    attempts.update({phone: now})
                    for key, requested in list(attempts.items()):
                        if now - requested > SMS_FLOW_TTL_SECONDS:
                            attempts.pop(key, None)
                    self._sms_phone = phone
                    self._sms_started = now
                    self._sms_login_attempts = 0
                    try:
                        await self.hass.async_add_executor_job(
                            SMSAuthClient().request_code, phone
                        )
                    except SMSDeliveryUncertain:
                        self._sms_uncertain = True
                        return await self.async_step_sms_code()
                    except CloudError:
                        errors["base"] = "cannot_send_sms"
                    else:
                        self._sms_uncertain = False
                        return await self.async_step_sms_code()
        return self.async_show_form(
            step_id="sms",
            data_schema=vol.Schema(
                {
                    vol.Required("phone"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT)
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_sms_code(self, user_input=None):
        if (
            not getattr(self, "_sms_phone", None)
            or monotonic() - self._sms_started > SMS_FLOW_TTL_SECONDS
        ):
            self._sms_phone = None
            return self.async_abort(reason="sms_flow_expired")
        errors = (
            {"base": "sms_delivery_uncertain"}
            if getattr(self, "_sms_uncertain", False)
            else {}
        )
        if user_input is not None:
            try:
                code = normalize_code(user_input.get("verification_code"))
            except ValueError:
                errors["base"] = "invalid_sms_code"
            else:
                self._sms_login_attempts += 1
                if self._sms_login_attempts > 5:
                    self._sms_phone = None
                    return self.async_abort(reason="sms_attempts_exhausted")
                try:
                    token = await self.hass.async_add_executor_job(
                        SMSAuthClient().login, self._sms_phone, code
                    )
                except AuthenticationError:
                    errors["base"] = "sms_login_rejected"
                except CloudError:
                    errors["base"] = "cannot_connect"
                else:
                    try:
                        devices = await self.hass.async_add_executor_job(
                            _discover, token
                        )
                    except AuthenticationError:
                        errors["base"] = "invalid_auth"
                    except CloudError:
                        errors["base"] = "cannot_connect"
                    else:
                        entry = getattr(self, "_sms_reauth_entry", None)
                        self._sms_phone = None
                        if entry is not None:
                            error = _token_error_for_entry(
                                entry, token, devices
                            )
                            if error:
                                errors["base"] = error
                            else:
                                self._token = token
                                return self._update_existing(entry, token)
                        else:
                            if not devices:
                                return self.async_abort(
                                    reason="no_devices"
                                )
                            self._token = token
                            self._devices = devices
                            if len(devices) == 1:
                                self._filter_ids = []
                                return await self._create()
                            return await self.async_step_devices()
        return self.async_show_form(
            step_id="sms_code",
            data_schema=vol.Schema(
                {
                    vol.Required("verification_code"): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
        )

    async def _create(self):
        token = self._token
        sub = token_subject(token)
        uid = (
            f"account_{sub}"
            if sub
            else f"account_{self._devices[0]['did']}"
        )
        await self.async_set_unique_id(uid)
        self._abort_if_unique_id_configured()
        data = {
            CONF_ACCESS_TOKEN: token,
            CONF_DEVICE_IDS: list(getattr(self, "_filter_ids", []) or []),
        }
        return self.async_create_entry(title="奥普智能", data=data)

    def _update_existing(self, entry, token):
        filter_ids = _filter_ids_for_entry(entry)
        data = dict(entry.data)
        data[CONF_ACCESS_TOKEN] = token
        data[CONF_DEVICE_IDS] = filter_ids
        for legacy in (
            CONF_DEVICE_ID,
            CONF_DEVICE_NAME,
            CONF_PRODUCT_NAME,
            CONF_PID,
            CONF_ROOM_NAME,
        ):
            data.pop(legacy, None)
        return self.async_update_reload_and_abort(entry, data=data)

    async def async_step_reauth(self, entry_data):
        return self.async_show_menu(
            step_id="reauth",
            menu_options=["reauth_sms", "reauth_confirm"],
        )

    async def async_step_reauth_sms(self, user_input=None):
        self._sms_reauth_entry = self._get_reauth_entry()
        return await self.async_step_sms(user_input)

    async def async_step_reauth_confirm(self, user_input=None):
        return await self._replace_token(
            "reauth_confirm", self._get_reauth_entry(), user_input
        )

    async def async_step_reconfigure(self, user_input=None):
        return await self._replace_token(
            "reconfigure", self._get_reconfigure_entry(), user_input
        )

    async def _replace_token(self, step, entry, user_input):
        errors = {}
        if user_input is not None:
            try:
                devices = await self.hass.async_add_executor_job(
                    _discover, user_input[CONF_ACCESS_TOKEN]
                )
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except CloudError:
                errors["base"] = "cannot_connect"
            else:
                error = _token_error_for_entry(
                    entry, user_input[CONF_ACCESS_TOKEN], devices
                )
                if error:
                    errors["base"] = error
                else:
                    return self._update_existing(
                        entry, user_input[CONF_ACCESS_TOKEN].strip()
                    )
        return self.async_show_form(
            step_id=step, data_schema=TOKEN_SCHEMA, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return AupuOptionsFlow()


class AupuOptionsFlow(OptionsFlow):
    """Choose which account devices are loaded (all selected = no filter)."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        token = entry.data.get(CONF_ACCESS_TOKEN)
        try:
            devices = await self.hass.async_add_executor_job(
                _discover, token
            )
        except AuthenticationError:
            return self.async_abort(reason="invalid_auth")
        except CloudError:
            return self.async_abort(reason="cannot_connect")
        if not devices:
            return self.async_abort(reason="no_devices")
        all_ids = [d["did"] for d in devices]
        current = _filter_ids_for_entry(entry)
        default = all_ids if not current else [x for x in all_ids if x in current]
        if not default:
            default = all_ids
        errors = {}
        if user_input is not None:
            selected = [
                str(x)
                for x in (user_input.get(CONF_DEVICE_IDS) or [])
                if str(x) in all_ids
            ]
            if not selected:
                errors["base"] = "no_selected_device"
            else:
                filter_ids = (
                    [] if set(selected) == set(all_ids) else selected
                )
                return self.async_create_entry(
                    title="", data={CONF_DEVICE_IDS: filter_ids}
                )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DEVICE_IDS, default=default
                    ): _device_selector(devices)
                }
            ),
            errors=errors,
        )
