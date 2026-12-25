#!/usr/bin/env python3
"""Core unit checks (no HA framework, no network, no device commands).

Run inside the Home Assistant container (paho-mqtt is available there):
    docker exec -i homeassistant python3 - < tests/test_core.py
"""
import base64
import json
import os
import sys

# Make custom_components/aupu importable even when the integration is not
# installed in the interpreter's path (the test is piped via stdin).
ROOT = os.environ.get("AUPU_ROOT", "/tmp/aupu_test")
sys.path.insert(0, ROOT)

from custom_components.aupu import client as client_mod  # noqa: E402
from custom_components.aupu.client import (  # noqa: E402
    AuthenticationError,
    CloudAPI,
    CloudError,
    ShadowSession,
    token_expiry,
)
from custom_components.aupu.device_profile import (  # noqa: E402
    profile_for_pid,
    read_device_temperature,
)
from custom_components.aupu import scene_settings as ss  # noqa: E402

PASS = 0


def check(cond, name):
    global PASS
    if not cond:
        raise AssertionError(name)
    PASS += 1
    print("PASS", name)


def make_jwt(exp):
    def enc(obj):
        return base64.urlsafe_b64encode(
            json.dumps(obj, separators=(",", ":")).encode()
        ).rstrip(b"=").decode()

    return enc({"alg": "HS512"}) + "." + enc(
        {"sub": "x", "exp": exp}
    ) + ".sig"


# --- token expiry -----------------------------------------------------
check(token_expiry(make_jwt(2_000_000_000)) == 2_000_000_000.0, "jwt exp parsed")
check(token_expiry("not-a-jwt") is None, "non-jwt has no expiry")
check(
    token_expiry("Bearer " + make_jwt(2_000_000_000)) == 2_000_000_000.0,
    "bearer prefix stripped",
)
expired = CloudAPI(make_jwt(1))
try:
    expired._request("GET", client_mod.FAMILY)
except AuthenticationError:
    check(True, "expired token rejected before network")
else:
    raise AssertionError("expired token accepted")

# --- control payloads match the HAR capture ----------------------------
api = CloudAPI(make_jwt(2_000_000_000))
api._owned_devices = {"100000001"}
sent = []
api._request = lambda method, path, payload=None, family_id=None: sent.append(
    (method, path, payload)
)

api.set_light("100000001", True)
check(
    sent[-1][1] == client_mod.CONTROL
    and sent[-1][2]
    == {
        "did": 100000001,
        "tag": "propertiesTag",
        "topicName": "$aws/things/100000001/shadow/update",
        "sendBody": {
            "state": {"desired": {"100000001": {"2": {"properties": {"1": True}}}}}
        },
    },
    "light payload matches HAR",
)
api.set_mode("100000001", 18)
check(
    sent[-1][2]["sendBody"]["state"]["desired"]["100000001"]["3"]["properties"]["2"]
    == 18,
    "AI mode payload matches HAR",
)
api.set_night_light("100000001", False)
check(
    sent[-1][2]["sendBody"]["state"]["desired"]["100000001"]["6"]["properties"]["4"]
    is False,
    "night light payload matches HAR",
)
api.set_external_light("100000001", True)
check(
    sent[-1][2]["sendBody"]["state"]["desired"]["100000001"]["6"]["properties"]["3"]
    is True,
    "external light payload matches HAR",
)
api.set_target_temperature("100000001", 35)
check(
    sent[-1][2]["sendBody"]["state"]["desired"]["100000001"]["3"]["properties"]["3"]
    == 35,
    "target temperature payload",
)
api.set_ventilation_level("100000001", 5)
check(
    sent[-1][2]["sendBody"]["state"]["desired"]["100000001"]["6"]["properties"]["5"]
    == 5,
    "ventilation level payload",
)
api.set_blow_speed("100000001", 2)
check(
    sent[-1][2]["sendBody"]["state"]["desired"]["100000001"]["5"]["properties"]["2"]
    == 2,
    "blow speed payload",
)

# --- profiles ----------------------------------------------------------
s5 = profile_for_pid(10412)
q360 = profile_for_pid(10363)
check(s5 is not None and s5.operating_functions == {0: "关闭", 18: "AI恒温暖", 7: "换气", 2: "吹风", 4: "恒温干燥"}, "S5 profile functions")
check(not s5.supports_human_scenes and not s5.supports_regular_schedules, "S5 hidden layouts excluded")
check(s5.supports_warm_schedule, "S5 warm schedule enabled")
check(q360 is not None and 21 in q360.operating_functions, "Q360T5-Pro profile retained")
check(profile_for_pid(99999) is None, "unknown pid ignored")

check(read_device_temperature(25, 0) == 25, "temperature read")
check(read_device_temperature(25, 1) is None, "probe fault hides temperature")
check(read_device_temperature(True, 0) is None, "bool is not temperature")

# --- S5 shadow decoding (values from read-only live shadow 2026-12-25) --
p6 = {
    "6": "03010000001e0000020000000000000000173b000005001e0200000005000200000a00120000000a001e0700000500000000000a001200",
    "10": "010008070080121e002300000000000000",
    "11": "020008060080070000050000020000001e00080a00800400000000000200000078",
    "14": "000812000600001e7f",
    "7": 50,
}
try:
    ss.decode_human_scenes(p6["6"])
    human_ok = True
except ValueError:
    human_ok = False
check(not human_ok, "S5 human scene blob not decoded by T5-Pro codec")
warm = ss.decode_schedules(p6["10"], warm=True)
check(warm[0]["mode_identifier"] == 18 and warm[0]["start"] == "07:00", "S5 warm schedule decodes")
check(warm[0]["duration_minutes"] == 60 and warm[0]["target_temperature"] == 35, "S5 warm schedule fields")
try:
    ss.decode_schedules(p6["11"])
    sched_ok = True
except ValueError:
    sched_ok = False
check(not sched_ok, "S5 regular schedule layout excluded")
night = ss.decode_motion_night_light(p6["14"])
check(night["enabled"] is False and night["start"] == "18:00" and night["end"] == "06:00", "S5 night light settings decode")
check(night["absence_delay_seconds"] == 30 and night["repeat"] == "每天", "S5 night light delay/repeat")
pres = ss.decode_presence_parameters(p6["7"])
check(pres == {"sensitivity": "低", "distance_meters": 2}, "S5 presence params decode")

# --- ShadowSession confirm logic with a fake transport ------------------
class FakeAPI:
    def __init__(self, profile):
        self.profile = profile
        self.calls = []

    def require_owned(self, did):
        if did != "100000001":
            raise CloudError("unknown device")

    def set_light(self, did, enabled):
        self.calls.append(("light", did, enabled))

    def set_target_temperature(self, did, temperature):
        self.calls.append(("temp", did, temperature))


session_holder = {}

def make_session():
    fake = FakeAPI(s5)
    sess = ShadowSession(fake, "100000001")
    sess._connected = True
    sess._device_online = True
    sess._reported = {
        "2": {"properties": {"1": False}},
        "3": {"properties": {"2": 0, "3": 35}},
    }
    sess._version = 5
    sess._refresh_locked = lambda: sess.snapshot()

    def apply_light(did, enabled):
        sess._reported["2"]["properties"]["1"] = enabled
        sess._version += 1

    fake.set_light = apply_light
    fake.calls = []
    return fake, sess


fake, sess = make_session()
snap = sess.set_light(True)
check(snap["reported"]["2"]["properties"]["1"] is True, "light confirmed by shadow report")
check(sess._version == 6, "shadow version advanced")

fake, sess = make_session()
sess._reported["2"]["properties"]["1"] = True
sent_versions = [sess._version]
sess.set_light(True)
check(sess._version == sent_versions[0], "no-op skips send")

fake, sess = make_session()
try:
    sess.set_target_temperature(35)
except CloudError:
    check(True, "temperature requires AI mode")
else:
    raise AssertionError("temperature without AI mode accepted")

fake, sess = make_session()
sess._device_online = False
try:
    sess.set_light(True)
except CloudError:
    check(True, "offline device rejects control")
else:
    raise AssertionError("offline control accepted")

# ShadowSession.set_mode rejects modes outside the S5 profile
fake, sess = make_session()
try:
    sess.set_mode(21)
except CloudError:
    check(True, "S5 rejects unobserved mode 21")
else:
    raise AssertionError("unobserved mode accepted")

print("\nALL PASS (%d checks)" % PASS)
