"""Only verified reported fields plus token expiry diagnostics are exposed."""
import math
from datetime import datetime, timezone

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTemperature

from .const import CONF_ACCESS_TOKEN
from .entity import AupuEntity


async def async_setup_entry(hass, entry, async_add_entities):
    entities = []
    for coordinator in entry.runtime_data.coordinators:
        entities.extend(
            [
                AupuTargetTemperature(coordinator),
                AupuDeviceTemperature(coordinator),
                AupuLastReported(coordinator),
                AupuTokenExpiry(coordinator),
                AupuTokenStatus(coordinator),
            ]
        )
    async_add_entities(entities)


class AupuDeviceTemperature(AupuEntity, SensorEntity):
    _attr_name = "设备温度"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator):
        super().__init__(coordinator, "device_temperature")

    @property
    def available(self):
        return super().available and self.reported_temperature is not None

    @property
    def native_value(self):
        return self.reported_temperature


class AupuTargetTemperature(AupuEntity, SensorEntity):
    _attr_name = "设定温度"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS

    def __init__(self, coordinator):
        super().__init__(coordinator, "target_temperature")

    @property
    def native_value(self):
        value = self.property_value("3", "3")
        return (
            value
            if type(value) in (int, float) and math.isfinite(value)
            else None
        )


class AupuLastReported(AupuEntity, SensorEntity):
    _attr_name = "状态更新时间"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator):
        super().__init__(coordinator, "last_reported")

    @property
    def available(self):
        return self.cloud_available

    @property
    def native_value(self):
        value = (self.coordinator.data or {}).get("reported_updated_at")
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not 0 < value < 253402300799
        ):
            return None
        return datetime.fromtimestamp(value, timezone.utc)


class AupuTokenExpiry(AupuEntity, SensorEntity):
    """Account JWT expiry; reauth is requested automatically before it passes."""

    _attr_name = "令牌到期时间"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator):
        super().__init__(coordinator, "token_expires")

    @property
    def available(self):
        return self.coordinator.token_expires is not None

    @property
    def native_value(self):
        value = self.coordinator.token_expires
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not 0 < value < 253402300799
        ):
            return None
        return datetime.fromtimestamp(value, timezone.utc)


class AupuTokenStatus(AupuEntity, SensorEntity):
    """Friendly token validity state mirrored from the token sync workflow."""

    _attr_name = "令牌有效性"
    _attr_icon = "mdi:key-chain"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator):
        super().__init__(coordinator, "token_status")

    @property
    def available(self):
        return True

    def _state(self):
        import time

        token = str(
            self.coordinator.entry.data.get(CONF_ACCESS_TOKEN) or ""
        )
        exp = self.coordinator.token_expires
        now = time.time()
        if not token:
            return "无效", None, None
        if not exp:
            return "未知", None, None
        remaining = exp - now
        if remaining <= 0:
            return "已过期", exp, remaining
        if remaining <= 3 * 86400:
            return "即将过期", exp, remaining
        return "有效", exp, remaining

    @property
    def native_value(self):
        return self._state()[0]

    @property
    def extra_state_attributes(self):
        status, exp, remaining = self._state()
        token = str(
            self.coordinator.entry.data.get(CONF_ACCESS_TOKEN) or ""
        )
        hint = (
            token[:12] + "..." + token[-6:]
            if len(token) > 24
            else "***"
        )
        expires_at = (
            datetime.fromtimestamp(exp, timezone.utc).isoformat()
            if exp
            else None
        )
        return {
            "status": status,
            "valid": status in ("有效", "即将过期"),
            "expires_at": expires_at,
            "expires_in_days": (
                round(remaining / 86400, 2) if remaining is not None else None
            ),
            "token_hint": hint,
        }
