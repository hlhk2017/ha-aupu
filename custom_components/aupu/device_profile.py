"""Per-product field profiles for AUPU bathroom heaters.

S5 / S52 (pid 10412) profile comes from the 2026-12-25 mini-program HAR capture
and a read-only cloud shadow query. Q360T5-Pro (pid 10363) profile is carried
over from the aupu-cloud project (MIT, @akachenyyds).
"""
from __future__ import annotations

from dataclasses import dataclass

VENTILATION_LEVELS = (1, 2, 3, 4, 5)
MIN_TEMPERATURE = 30
MAX_TEMPERATURE = 42
TEMPERATURE_STEP = 1

VENTILATION_ASSOCIATED_VALUES = {1: 480, 2: 300, 3: 180, 4: 60, 5: 30}
SCHEDULE_BASE_MINUTES = {18: 90, 4: 120, 21: 60}

ALL_FUNCTIONS = {
    0: "关闭",
    18: "AI恒温暖",
    21: "除臭除菌",
    7: "换气",
    2: "吹风",
    9: "普通干燥",
    4: "恒温干燥",
}

# Only function values actually observed in the S5 capture are exposed.
S5_FUNCTIONS = {
    0: "关闭",
    18: "AI恒温暖",
    7: "换气",
    2: "吹风",
    4: "恒温干燥",
}


@dataclass(frozen=True)
class DeviceProfile:
    pid: int
    model: str
    operating_functions: dict[int, str]
    supports_human_scenes: bool
    supports_regular_schedules: bool
    supports_warm_schedule: bool


PROFILES: dict[int, DeviceProfile] = {
    10412: DeviceProfile(
        pid=10412,
        model="奥普浴霸 S5",
        operating_functions=S5_FUNCTIONS,
        supports_human_scenes=False,
        supports_regular_schedules=False,
        supports_warm_schedule=True,
    ),
    10363: DeviceProfile(
        pid=10363,
        model="奥普 Q360T5-Pro",
        operating_functions=ALL_FUNCTIONS,
        supports_human_scenes=True,
        supports_regular_schedules=True,
        supports_warm_schedule=True,
    ),
}


def profile_for_pid(pid) -> DeviceProfile | None:
    if type(pid) is not int:
        try:
            pid = int(pid)
        except (TypeError, ValueError):
            return None
    return PROFILES.get(pid)


def read_device_temperature(value, fault):
    """Device sensor temperature (prop 4.1), suppressed on probe fault bit."""
    if (
        type(value) is not int
        or not 0 <= value <= 255
        or type(fault) is not int
        or not 0 <= fault <= 255
        or fault & 1
    ):
        return None
    return value
