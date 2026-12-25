#!/usr/bin/env python3
"""Token-expiry coordinator logic checks (run inside the HA container)."""
import base64
import json
import os
import sys
import time

ROOT = os.environ.get("AUPU_ROOT", "/tmp/aupu_test")
sys.path.insert(0, ROOT)

from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402
from custom_components.aupu.coordinator import AupuAccount  # noqa: E402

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

    return enc({"alg": "HS512"}) + "." + enc({"sub": "x", "exp": exp}) + ".sig"


class FakeEntry:
    def __init__(self, token):
        self.data = {"access_token": token}
        self.reauth_calls = 0

    def async_start_reauth(self, hass):
        self.reauth_calls += 1


def make_coord(token):
    coord = object.__new__(AupuAccount)
    coord.entry = FakeEntry(token)
    coord.hass = object()
    coord._reauth_requested = False
    coord.token_expires = None
    coord.coordinators = []
    return coord


# expired -> ConfigEntryAuthFailed
c = make_coord(make_jwt(int(time.time()) - 10))
try:
    c.check_token_window()
except ConfigEntryAuthFailed:
    check(True, "expired token raises ConfigEntryAuthFailed")
else:
    raise AssertionError("expired token accepted")

# within 24h -> reauth triggered once, no exception
c = make_coord(make_jwt(int(time.time()) + 2 * 3600))
c.check_token_window()
check(c.entry.reauth_calls == 1, "reauth requested inside 24h window")
c.check_token_window()
check(c.entry.reauth_calls == 1, "reauth requested only once per coordinator")

# >24h -> no reauth
c = make_coord(make_jwt(int(time.time()) + 2 * 86400))
c.check_token_window()
check(c.entry.reauth_calls == 0, "no reauth when far from expiry")
check(c.token_expires is not None, "expiry exposed for diagnostics sensor")

# non-JWT -> no exception, no reauth
c = make_coord("opaque-token")
c.check_token_window()
check(c.entry.reauth_calls == 0 and c.token_expires is None, "opaque token tolerated")

print("\nALL PASS (%d checks)" % PASS)
