# SPDX-License-Identifier: MIT
"""How a device knows a command came from its own hub, and the hub knows a result came from that device.

Each device that switches remote actions on makes its own 32-byte secret and shares it with its hub once.
After that the device asks "anything for me?" and nothing ever connects in to it:

  1. The device's question carries a fresh random number (a nonce) and a signature made with the secret.
  2. The hub's answer is signed too, over that same nonce. A copied or older answer has another nonce, so
     it's refused without anyone's clock having to be right (small boards often start with the wrong time).

Signatures are HMAC-SHA256 and cover the direction, so a question can't be passed off as an answer. They are
checked on the raw bytes, before anything in the message is read.
"""

import hashlib
import hmac
import json
import re
import secrets

SECRET_BYTES = 32
MAX_MESSAGE_BYTES = 16 * 1024
_HEX32 = re.compile(r"[0-9a-f]{64}")
_NONCE = re.compile(r"[0-9a-f]{32}")
_DEVICE = re.compile(r"[0-9a-f]{8,64}")
QUESTION, ANSWER = "device-to-hub", "hub-to-device"


class Refused(ValueError):
    """The message isn't genuine, or isn't for this question. Never act on it."""


def new_secret():
    return secrets.token_hex(SECRET_BYTES)


def new_nonce():
    return secrets.token_hex(16)


def valid_secret(text):
    return isinstance(text, str) and bool(_HEX32.fullmatch(text))


def pairing_code(secret):
    """Six digits the owner compares on the device and on the dashboard. It gives nothing away about the secret."""
    digest = hashlib.sha256(b"pairing-code\n" + bytes.fromhex(secret)).digest()
    number = int.from_bytes(digest[:8], "big") % 1_000_000
    return f"{number:06d}"[:3] + " " + f"{number:06d}"[3:]


def sign(secret, direction, device, nonce, body):
    if not valid_secret(secret) or direction not in (QUESTION, ANSWER) or not _DEVICE.fullmatch(device) \
            or not _NONCE.fullmatch(nonce):
        raise ValueError("can't sign that")
    message = f"{direction}\n{device}\n{nonce}\n".encode() + body
    return hmac.new(bytes.fromhex(secret), message, hashlib.sha256).hexdigest()


def pack(secret, direction, device, nonce, data):
    """Returns (body, signature) ready to send."""
    body = json.dumps(data, separators=(",", ":")).encode()
    return body, sign(secret, direction, device, nonce, body)


def unpack(secret, direction, device, nonce, body, signature):
    """The message's contents, or Refused. The signature is checked before the contents are read."""
    if not isinstance(body, bytes) or len(body) > MAX_MESSAGE_BYTES or not isinstance(signature, str) \
            or not signature.isascii():
        raise Refused("the message is malformed")
    try:
        expected = sign(secret, direction, device, nonce, body)
    except (TypeError, ValueError):
        raise Refused("the message is malformed") from None
    if not hmac.compare_digest(expected, signature):
        raise Refused("the signature doesn't match")
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise Refused("the message can't be read") from None
    if not isinstance(data, dict):
        raise Refused("the message can't be read")
    return data
