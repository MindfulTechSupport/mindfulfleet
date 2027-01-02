# SPDX-License-Identifier: MIT
"""Adding a device from anywhere with a one-time code.

The code holds everything a new device needs to reach its own hub once: where the relays are, a 15-minute pass that opens only
the hub's port, and a secret. The device makes its own key, then asks for its real certificate with a message signed with that
secret. So neither a relay nor anyone watching can take the code's place, and the device's own key never leaves it.

A code works for one device. If the answer gets lost on the way, the same device may ask again until the code runs out.
Codes are kept in memory only: restarting the hub cancels them. Whoever holds a code can use it, so it's shown once.
"""

import base64
import binascii
import json
import re
import secrets
import threading
import time
import zlib

from engine.link import network
from engine.link.authority import JOINING_MINUTES, LinkError, checked_name, checked_public_key
from engine.remote import signing

CODE_START = "LINK1-"
MAX_CODE = 8 * 1024
MAX_OPENED = 32 * 1024
CODE_GONE = "That code has run out, was used or isn't from this hub. Make a new one on the dashboard."
_ID = re.compile(r"[0-9a-f]{16}")
_TEXTS = ("id", "secret", "hub", "ca", "cert", "key")


class Joining:
    def __init__(self, authority, hub_port, clock=time.time):
        self._authority, self._hub_port, self._clock = authority, hub_port, clock
        self._lock = threading.Lock()
        self._codes = {}  # id -> {"secret", "slot", "until", "used": None or {"public_key", "member", "cert"}}

    def _tidy(self):
        now = self._clock()
        self._codes = {k: v for k, v in self._codes.items() if v["until"] > now}

    def new_code(self):
        """Returns (id, code, runs out at). Show the code once; it isn't kept in a form that can be shown again."""
        with self._lock:
            self._tidy()
            relays = self._authority.relays()
            if not relays:
                raise LinkError("The Link needs a relay before a device can join from away.")
            used = {c["slot"] for c in self._codes.values()}
            slot = next((n for n in range(network.JOINING_SLOTS) if n not in used), None)
            if slot is None:
                raise LinkError(f"{network.JOINING_SLOTS} codes are already waiting. Use one, or wait {JOINING_MINUTES} minutes.")
            cert, key, until = self._authority.joining_pass(slot)
            code_id, secret = secrets.token_hex(8), signing.new_secret()
            self._codes[code_id] = {"secret": secret, "slot": slot, "until": until, "used": None}
            inside = {"id": code_id, "secret": secret, "hub": network.hub_address(self._authority.network()), "port": self._hub_port,
                      "ca": self._authority.certificate(), "cert": cert, "key": key, "relays": relays}
            packed = zlib.compress(json.dumps(inside, separators=(",", ":")).encode(), 9)
            return code_id, CODE_START + base64.urlsafe_b64encode(packed).decode().rstrip("="), until

    def cancel(self, code_id):
        with self._lock:
            self._codes.pop(code_id, None)

    def answer(self, code_id, nonce, body, signature):
        """A joining device's question, straight from the network. Returns (body, signature), or raises signing.Refused (say
        nothing more) or LinkError (the device is genuine; tell it)."""
        with self._lock:
            self._tidy()
            code = self._codes.get(code_id) if isinstance(code_id, str) else None
            if code is None or not isinstance(nonce, str):
                raise signing.Refused("no such code")
            asked = signing.unpack(code["secret"], signing.QUESTION, code_id, nonce, body, signature)
            public_key = checked_public_key(asked.get("public_key"))
            if code["used"] is None:
                member, cert = self._authority.add(checked_name(asked.get("name")), network.DEVICE, public_key)
                code["used"] = {"public_key": public_key, "member": member, "cert": cert}
            elif code["used"]["public_key"] != public_key:
                raise signing.Refused("the code was already used")
            return signing.pack(code["secret"], signing.ANSWER, code_id, nonce,
                                {"cert": code["used"]["cert"], "member": code["used"]["member"]})


# ---------- on the new device ----------

def read_code(text):
    """What's inside a code, checked field by field, or LinkError."""
    bad = LinkError("That isn't a whole code. Copy the whole line from the dashboard and try again.")
    text = "".join(text.split()) if isinstance(text, str) else ""
    if not text.startswith(CODE_START) or len(text) > MAX_CODE:
        raise bad
    packed = text[len(CODE_START):]
    try:
        opener = zlib.decompressobj()
        raw = opener.decompress(base64.b64decode(packed + "=" * (-len(packed) % 4), altchars=b"-_", validate=True), MAX_OPENED)
        if not opener.eof:
            raise bad
        inside = json.loads(raw)
        if not isinstance(inside, dict) or not all(isinstance(inside.get(k), str) for k in _TEXTS) \
                or not _ID.fullmatch(inside["id"]) or not signing.valid_secret(inside["secret"]) \
                or type(inside["port"]) is not int or not 1 <= inside["port"] <= 65535:
            raise bad
        network.settings(network.JOINING, "/", inside["relays"], inside["port"], listen="::")  # Checks every relay address.
        network.settings(network.JOINING, "/", {inside["hub"]: ["hub.example.com:1"]}, inside["port"], listen="::")
    except (ValueError, KeyError, TypeError, AttributeError, zlib.error, binascii.Error, RecursionError):
        raise bad from None
    return inside


def question(inside, name, public_key):
    """Returns (nonce, body, signature) to send to the hub."""
    nonce = signing.new_nonce()
    body, signature = signing.pack(inside["secret"], signing.QUESTION, inside["id"], nonce,
                                   {"name": checked_name(name), "public_key": checked_public_key(public_key)})
    return nonce, body, signature


def certificate_from(inside, nonce, body, signature):
    """This device's certificate from the hub's signed answer. Raises signing.Refused when it isn't genuine."""
    cert = signing.unpack(inside["secret"], signing.ANSWER, inside["id"], nonce, body, signature).get("cert")
    if not isinstance(cert, str) or not cert.startswith("-----BEGIN NEBULA CERTIFICATE"):
        raise signing.Refused("the answer holds no certificate")
    return cert
