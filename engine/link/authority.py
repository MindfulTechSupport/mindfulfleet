# SPDX-License-Identifier: MIT
"""The fleet's own certificate authority. It lives on the hub and nowhere else.

ca.key signs every certificate. It's readable by the hub's account only, it never leaves this folder, and no function here
returns it. Each computer makes its own key and sends only the public half. Removing a device blocks its certificate.

If the folder can't be read or doesn't add up, the Link locks with a plain message: nothing is signed and nothing is made afresh.
"""

import base64
import binascii
import ipaddress
import json
import os
import re
import secrets
import subprocess  # nosec B404 - the pinned program only, never a shell
import tempfile
import threading
import time
from pathlib import Path

from engine.link import network

CA_HOURS = 10 * 365 * 24
MEMBER_HOURS = 365 * 24
JOINING_MINUTES = 15
_ID = re.compile(r"[0-9a-f]{16}")
_PRINT = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
_PUBLIC = re.compile(r"-----BEGIN NEBULA X25519 PUBLIC KEY-----\n([A-Za-z0-9+/]{43}=)\n-----END NEBULA X25519 PUBLIC KEY-----\n?")
_PEM = "-----BEGIN NEBULA X25519 PUBLIC KEY-----\n{}\n-----END NEBULA X25519 PUBLIC KEY-----\n"


class LinkError(Exception):
    """Something the owner should read."""


def checked_public_key(text):
    """The same key, written out afresh, or LinkError. Only a public key is ever taken from another computer."""
    found = _PUBLIC.fullmatch(text) if isinstance(text, str) else None
    try:
        raw = base64.b64decode(found[1], validate=True) if found else b""
    except binascii.Error:
        raw = b""
    if len(raw) != 32:
        raise LinkError("That isn't a Link public key.")
    return _PEM.format(base64.b64encode(raw).decode())


def checked_name(text):
    if not isinstance(text, str) or not _NAME.fullmatch(text):
        raise LinkError("A computer's name may use letters, digits and dashes, up to 63.")
    return text


def run_tool(args):
    """Run nebula-cert. Returns what it printed; its own words never reach an owner because they can hold file paths."""
    try:
        done = subprocess.run([str(a) for a in args], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603 - pinned program
    except (OSError, subprocess.TimeoutExpired) as error:
        raise LinkError(f"The Link's certificate program didn't run ({type(error).__name__}). Update this computer, then"
                        " try again.") from None
    if done.returncode != 0:
        raise LinkError("The Link's certificate program refused that. Nothing was changed.")
    return done.stdout


def make_key(tool, folder, run=run_tool):
    """Make this computer's own key in folder (host.key, readable by its owner only). Returns the public half."""
    folder = Path(folder)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".key-") as work:
        key, public = Path(work) / "host.key", Path(work) / "host.pub"
        run([tool, "keygen", "-out-key", key, "-out-pub", public])
        key.chmod(0o600)
        text = checked_public_key(public.read_text(encoding="ascii"))
        os.replace(key, folder / "host.key")
    return text


def _write(path, text):
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}-")  # Readable by this account only.
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporary, path)


class Authority:
    def __init__(self, folder, tool, clock=time.time, run=run_tool):
        self._folder, self._tool, self._clock, self._run = Path(folder), tool, clock, run
        self._lock = threading.RLock()
        self._book = None  # {"network", "members": {id: member}, "blocked": {fingerprint: until}}
        self.broken = None
        self._load()

    # ---------- the folder ----------

    def _load(self):
        names = ("ca.key", "ca.crt", "link.json")
        there = [(self._folder / n).exists() for n in names]
        if not any(there):
            return  # Not set up yet.
        try:
            if not all(there):
                raise ValueError("files are missing")
            if (self._folder / "ca.key").stat().st_mode & 0o077:
                raise ValueError("ca.key can be read by others")
            self._book = self._checked_book(json.loads((self._folder / "link.json").read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self._book = None
            self.broken = (f"The Link is locked: the hub can't use the files in {self._folder}. Put that folder back from a backup, or "
                           "move it aside and set the Link up again (every computer then joins again).")

    @staticmethod
    def _checked_book(book):
        net = ipaddress.ip_network(book["network"])
        members, blocked = book["members"], book["blocked"]
        addresses = [m["address"] for m in members.values()]
        good = (net.prefixlen == network.PREFIX and net.is_private and len(set(addresses)) == len(addresses)
                and all(_ID.fullmatch(i) and _NAME.fullmatch(m["name"]) and m["role"] in network.ROLES
                        and ipaddress.ip_address(m["address"]) in net and _PRINT.fullmatch(m["fingerprint"])
                        and checked_public_key(m["public_key"]) and isinstance(m["until"], (int, float))
                        and all(_PRINT.fullmatch(f) and isinstance(t, (int, float)) for f, t in m.get("earlier", {}).items())
                        and [network.checked_place(p) for p in m["places"]] == m["places"] for i, m in members.items())
                and all(_PRINT.fullmatch(f) and isinstance(t, (int, float)) for f, t in blocked.items()))
        if not good:
            raise ValueError("unexpected contents")
        return {"network": str(net), "members": members, "blocked": blocked}

    def _save(self, members, blocked):
        now = self._clock()  # A certificate that has run out is refused anyway, so its block isn't needed any more.
        book = {"network": self._book["network"], "members": members, "blocked": {f: t for f, t in blocked.items() if t > now}}
        _write(self._folder / "link.json", json.dumps(book, indent=1))
        self._book = book  # Only once it's safely saved.

    def _need(self):
        if self.broken:
            raise LinkError(self.broken)
        if self._book is None:
            raise LinkError("The Link isn't set up on this hub yet.")
        return self._book

    @property
    def ready(self):
        return self._book is not None and not self.broken

    # ---------- setting up ----------

    def create(self, name, avoid=()):
        """Make this fleet's authority. Refuses if there's already one, working or not."""
        with self._lock:
            if self.broken:
                raise LinkError(self.broken)
            if self._book is not None:
                raise LinkError("The Link is already set up on this hub.")
            net = network.choose_network(avoid)
            self._folder.mkdir(parents=True, exist_ok=True)
            self._folder.chmod(0o700)
            with tempfile.TemporaryDirectory(dir=self._folder, prefix=".ca-") as work:
                key, cert = Path(work) / "ca.key", Path(work) / "ca.crt"
                # The authority itself can only ever vouch for this fleet's own range and these four roles.
                self._run([self._tool, "ca", "-name", checked_name(name), "-networks", net, "-groups", ",".join(network.ROLES),
                           "-duration", f"{CA_HOURS}h", "-out-key", key, "-out-crt", cert])
                key.chmod(0o600)
                os.replace(key, self._folder / "ca.key")
                os.replace(cert, self._folder / "ca.crt")
            self._book = {"network": net, "members": {}, "blocked": {}}
            self._save({}, {})

    # ---------- certificates ----------

    def _sign(self, name, role, address, public_key, minutes):
        """Returns (certificate, fingerprint, runs out at), read back from the certificate itself."""
        with tempfile.TemporaryDirectory(dir=self._folder, prefix=".sign-") as work:
            public, cert = Path(work) / "in.pub", Path(work) / "out.crt"
            public.write_text(public_key, encoding="ascii")
            self._run([self._tool, "sign", "-ca-key", self._folder / "ca.key", "-ca-crt", self._folder / "ca.crt", "-in-pub", public,
                       "-name", name, "-networks", f"{address}/{network.PREFIX}", "-groups", role, "-duration", f"{minutes}m",
                       "-out-crt", cert])
            try:
                shown = json.loads(self._run([self._tool, "print", "-json", "-path", cert]))
                found, text = shown[0], cert.read_text(encoding="ascii")
                details, mark = found["details"], found["fingerprint"]
                if not _PRINT.fullmatch(mark) or details["groups"] != [role] or details["isCa"] \
                        or details["networks"] != [f"{address}/{network.PREFIX}"]:
                    raise ValueError("not what was asked for")
            except (OSError, ValueError, KeyError, IndexError, TypeError):
                raise LinkError("The Link's certificate didn't come out as asked, so it wasn't used.") from None
        return text, mark, self._clock() + minutes * 60

    def add(self, name, role, public_key, places=()):
        """Give a hub, device or relay its certificate. Returns (id, certificate)."""
        with self._lock:
            book = self._need()
            name, public_key = checked_name(name), checked_public_key(public_key)
            if role not in (network.HUB, network.DEVICE, network.RELAY):
                raise LinkError("That role can't be added.")
            try:
                places = [network.checked_place(p) for p in places]
            except ValueError as error:
                raise LinkError(f"That won't work: {error}.") from None
            if (role == network.RELAY) != bool(places):
                raise LinkError("A relay needs its address on the internet, and only a relay has one.")
            if any(m["public_key"] == public_key for m in book["members"].values()):
                raise LinkError("That computer is already in the Link.")
            taken = {m["address"] for m in book["members"].values()}
            if role == network.HUB:
                address = network.hub_address(book["network"])
                if address in taken:
                    raise LinkError("This fleet already has its hub.")
            else:
                address = next((a for a in network.member_addresses(book["network"]) if a not in taken), None)
                if address is None:
                    raise LinkError("The Link is full. Remove a computer you no longer use, then try again.")
            cert, mark, until = self._sign(name, role, address, public_key, MEMBER_HOURS * 60)
            member = secrets.token_hex(8)
            self._save({**book["members"], member: {"name": name, "role": role, "address": address, "fingerprint": mark,
                                                    "public_key": public_key, "until": until, "places": places}}, book["blocked"])
            return member, cert

    def renew(self, member):
        """A fresh certificate for the same key, name and address. The old one keeps working until it runs out."""
        with self._lock:
            book = self._need()
            old = book["members"].get(member)
            if old is None:
                raise LinkError("That computer isn't in the Link.")
            cert, mark, until = self._sign(old["name"], old["role"], old["address"], old["public_key"], MEMBER_HOURS * 60)
            # Both marks are remembered, so removing the computer later blocks the older certificate too.
            earlier = {**{f: t for f, t in old.get("earlier", {}).items() if t > self._clock()}, old["fingerprint"]: old["until"]}
            self._save({**book["members"], member: {**old, "fingerprint": mark, "until": until, "earlier": earlier}}, book["blocked"])
            return cert

    def remove(self, member):
        """Block a computer's certificates. The hub's settings have to be written and loaded again for it to take effect."""
        with self._lock:
            book = self._need()
            old = book["members"].get(member)
            if old is None:
                raise LinkError("That computer isn't in the Link.")
            if old["role"] == network.HUB:
                raise LinkError("The hub can't be removed from its own Link. Turn the Link off instead.")
            self._save({k: v for k, v in book["members"].items() if k != member},
                       {**book["blocked"], **old.get("earlier", {}), old["fingerprint"]: old["until"]})

    def joining_pass(self, slot):
        """A certificate and key for a device that's joining: 15 minutes, and it opens only the hub's port. This is the one key
        made for another computer, because that computer has nothing yet; it's thrown away once the device has its own."""
        with self._lock:
            address = network.joining_addresses(self._need()["network"])[slot]
            with tempfile.TemporaryDirectory(dir=self._folder, prefix=".pass-") as work:
                public = make_key(self._tool, work, self._run)
                key = (Path(work) / "host.key").read_text(encoding="ascii")
            cert, _mark, until = self._sign("joining", network.JOINING, address, public, JOINING_MINUTES)
            return cert, key, until

    # ---------- what others may know ----------

    def certificate(self):
        self._need()
        return (self._folder / "ca.crt").read_text(encoding="ascii")

    def network(self):
        return self._need()["network"]

    def relays(self):
        return {m["address"]: list(m["places"]) for m in self._need()["members"].values() if m["role"] == network.RELAY}

    def blocked(self):
        now = self._clock()
        return sorted(f for f, t in self._need()["blocked"].items() if t > now)

    def members(self):
        """For the dashboard: who's in the Link. No keys."""
        return [{"id": i, **{k: m[k] for k in ("name", "role", "address", "until")}} for i, m in sorted(self._need()["members"].items())]
