"""Remote actions on the hub: which Pis allow them, the queue, and the log of what was done.

An action for several Pis at once that changes something goes to one Pi first. The others get it only once that Pi
says it worked; if it didn't, they're left alone. Reboot and Shut down go to one Pi at a time.

The rules (doc 16): a Pi takes part only after someone runs `remote on` at that Pi and the owner allows it on the
dashboard; every message is signed (engine/remote/signing.py); the dashboard has to be unlocked with the password
for each 15 minutes of use; Pis ask the hub, and the hub never connects to a Pi.
"""
import copy
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from pathlib import Path

from engine.remote import actions, signing

PENDING_SECONDS = 15 * 60  # How long a Pi's request waits for the owner to allow it.
PICKUP_SECONDS = 120  # An action nobody picked up by then is dropped, so a Pi never does old work when it comes back.
RESULT_SECONDS = 600  # After this without a result, the log says so.
LOG_SECONDS = 90 * 86400
MAX_LOG = 2000
MAX_QUEUE = 20  # Per Pi.
MAX_PENDING = 256
FIRST_WAIT = "Waits for the first Pi to finish."
FIRST_FAILED = "The first Pi didn't manage it, so this one wasn't touched."
_DEVICE = re.compile(r"[0-9a-f]{8,64}")


class RemoteError(Exception):
    """Something the owner should read. status is the HTTP answer to give."""

    def __init__(self, text, status=409):
        super().__init__(text)
        self.status = status


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:  # Made readable by this account only.
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


class Remote:
    def __init__(self, folder=None, clock=time.time, hub_id=None):
        self._hub_id = hub_id
        self._keys_path = Path(folder) / "remote.json" if folder else None
        self._log_path = Path(folder) / "remote-log.json" if folder else None
        self._clock = clock
        self._lock = threading.RLock()
        self._pending = {}  # device -> {"secret", "name", "until"}
        self._queue = {}  # device -> deque of log entries waiting to be picked up
        self._nonces = {}  # device -> the latest questions' nonces, so a copied question is refused
        self.broken = None
        self._secrets = self._load_secrets()
        self._log = self._load_log()

    def _load_secrets(self):
        if not self._keys_path:
            return {}
        try:
            saved = json.loads(self._keys_path.read_text(encoding="utf-8"))
            found = saved["devices"]
            if not isinstance(found, dict) or not all(_DEVICE.fullmatch(k) and signing.valid_secret(v) for k, v in found.items()):
                raise ValueError("unexpected contents")
            return dict(found)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError):
            # Fail closed: no remote action runs until the owner sorts it out.
            self.broken = (f"Remote actions are locked: the hub can't read {self._keys_path.name}. Move that file aside, restart "
                           "the hub, then turn remote on again at each Pi.")
            return {}

    def _load_log(self):
        try:
            saved = json.loads(self._log_path.read_text(encoding="utf-8")) if self._log_path else []
            log = [e for e in saved if isinstance(e, dict) and isinstance(e.get("when"), (int, float)) and "state" in e]
        except (OSError, ValueError, TypeError):
            return []
        for entry in log:  # The queue isn't kept across a restart, so nothing old can run by surprise.
            if entry["state"] in ("waiting", "sent", "held"):
                entry.update(state="lost", text="The hub restarted before this finished.")
        return log

    def _save_log(self):
        cutoff = self._clock() - LOG_SECONDS
        self._log = [e for e in self._log if e["when"] >= cutoff][-MAX_LOG:]
        if self._log_path:
            _write(self._log_path, self._log)

    def _check_usable(self):
        if self.broken:
            raise RemoteError(self.broken, 503)

    # ---------- joining ----------

    def ask_to_join(self, device, name, secret):
        """A Pi where someone ran `remote on`. Nothing changes until the owner allows it on the dashboard."""
        with self._lock:
            self._check_usable()
            if not isinstance(device, str) or not _DEVICE.fullmatch(device) or not signing.valid_secret(secret):
                raise RemoteError("bad request", 400)
            now = self._clock()
            self._pending = {k: v for k, v in self._pending.items() if v["until"] > now}
            if secrets.compare_digest(self._secrets.get(device, ""), secret):
                return "allowed"
            if device not in self._pending and len(self._pending) >= MAX_PENDING:
                raise RemoteError("Too many Pis are waiting to be allowed. Try again in 15 minutes.", 429)
            self._pending[device] = {"secret": secret, "name": name, "until": now + PENDING_SECONDS}
            return "waiting"

    def allow(self, device, code):
        """The owner compared the code on the Pi with the one on the dashboard. The code pins down which request
        they saw, so one that arrives in between can't slip through."""
        with self._lock:
            self._check_usable()
            asked = self._pending.get(device)
            if not asked or asked["until"] <= self._clock() or signing.pairing_code(asked["secret"]) != code:
                raise RemoteError("That request has changed or run out. On the Pi, run remote on again and compare the new code.")
            self._store({**self._secrets, device: asked["secret"]})
            del self._pending[device]
            self._drop_waiting(device, "Remote was set up again on this Pi.")
            self._nonces.pop(device, None)

    def forget(self, device):
        with self._lock:
            self._check_usable()
            self._pending.pop(device, None)
            if device in self._secrets:
                self._store({k: v for k, v in self._secrets.items() if k != device})
            self._drop_waiting(device, "Remote was turned off for this Pi.")

    def _store(self, devices):
        if self._keys_path:
            _write(self._keys_path, {"devices": devices})
        self._secrets = devices  # Only once it's safely saved.

    def _drop_waiting(self, device, why):
        dropped = list(self._queue.pop(device, None) or ())
        dropped += [e for e in self._log if e["device"] == device and e["state"] == "held"]
        for entry in dropped:
            entry.update(state="dropped", text=why)
            self._settle(entry)
        if dropped:
            self._save_log()

    def _settle(self, entry):
        """Once the first Pi of a group has finished, the rest of the group goes ahead or is left alone."""
        if not entry.get("first") or entry["state"] in ("waiting", "sent"):
            return
        worked, now = entry["state"] == "done", self._clock()
        for other in self._log:
            if other.get("group") == entry["group"] and other["state"] == "held":
                if worked and other["device"] in self._secrets:
                    other.update(state="waiting", when=now, text="")
                    self._queue.setdefault(other["device"], deque()).append(other)
                else:
                    other.update(state="dropped", text=FIRST_FAILED)

    # ---------- actions ----------

    def request(self, devices, action, args, names, who):
        """Queue an action. Returns the new log entries."""
        try:
            action, args = actions.checked(action, args)
        except ValueError as error:
            raise RemoteError(str(error), 400) from None
        with self._lock:
            self._check_usable()
            self._tidy()
            if not isinstance(devices, list) or not devices or not all(isinstance(d, str) for d in devices) \
                    or len(set(devices)) != len(devices):
                raise RemoteError("Pick at least one Pi.", 400)
            for device in devices:
                if device not in self._secrets:
                    raise RemoteError("Remote isn't on for one of those Pis.")
                if len(self._queue.get(device, ())) >= MAX_QUEUE:
                    raise RemoteError("That Pi already has a lot waiting. Try again in a minute.", 429)
            if len(devices) > 1 and action.name in actions.ONE_AT_A_TIME:
                raise RemoteError(f"{action.label} goes to one Pi at a time.", 400)
            now, group = self._clock(), secrets.token_hex(8)
            staged = action.changes and len(devices) > 1
            entries = [{"id": secrets.token_hex(8), "when": now, "device": device, "name": names.get(device, "a Pi"),
                        "action": action.name, "args": args, "who": who, "state": "waiting", "text": ""} for device in devices]
            if staged:
                for number, entry in enumerate(entries):
                    entry.update(group=group, first=number == 0)
                    if number:
                        entry.update(state="held", text=FIRST_WAIT)
            self._log.extend(entries)
            self._save_log()
            for entry in entries:
                if entry["state"] == "waiting":
                    self._queue.setdefault(entry["device"], deque()).append(entry)
            return copy.deepcopy(entries)

    def _tidy(self):
        now, changed = self._clock(), False
        for queue in self._queue.values():
            while queue and now - queue[0]["when"] > PICKUP_SECONDS:
                missed = queue.popleft()
                missed.update(state="missed", text="The Pi didn't pick this up in time, so it won't run.")
                self._settle(missed)
                changed = True
        for entry in self._log:
            if entry["state"] == "sent" and now - entry["when"] > RESULT_SECONDS:
                entry.update(state="unknown", text="The Pi took this but hasn't said how it went.")
                self._settle(entry)
                changed = True
        if changed:
            self._save_log()

    def answer(self, device, nonce, body, signature):
        """A Pi's question, straight from the network. Returns (body, signature), or raises signing.Refused."""
        with self._lock:
            secret = None if self.broken or not isinstance(device, str) else self._secrets.get(device)
            if secret is None or not isinstance(nonce, str):
                raise signing.Refused("remote isn't on for this device")
            asked = signing.unpack(secret, signing.QUESTION, device, nonce, body, signature)
            seen = self._nonces.setdefault(device, deque(maxlen=512))
            if nonce in seen:
                raise signing.Refused("this question was already answered")
            seen.append(nonce)
            self._take_results(device, asked.get("results"))
            self._tidy()
            queue, sending = self._queue.get(device), []
            while queue:
                entry = queue.popleft()
                entry["state"] = "sent"
                sending.append({"id": entry["id"], "action": entry["action"], "args": entry["args"]})
            if sending:
                self._save_log()
            return signing.pack(secret, signing.ANSWER, device, nonce, {"actions": sending})

    def _take_results(self, device, results):
        changed = False
        for result in results[:MAX_QUEUE] if isinstance(results, list) else ():
            if not isinstance(result, dict):
                continue
            for entry in self._log:
                late_no = entry["state"] == "done" and result.get("ok") is False and entry["action"] in actions.ONE_AT_A_TIME
                if entry.get("id") == result.get("id") and entry.get("device") == device and (entry["state"] in ("sent", "unknown")
                                                                                             or late_no):
                    # late_no: the Pi said "about to" and then couldn't reach the hub in time, so it didn't; the log says so.
                    settled = entry["state"] == "sent"  # An unknown first Pi already let its group go.
                    entry.update(state="done" if result.get("ok") is True else "failed", finished=self._clock(),
                                 text=clean_text(entry["action"], result.get("text")))
                    if settled:
                        self._settle(entry)
                    changed = True
        if changed:
            self._save_log()

    def status(self):
        """For the dashboard. Secrets never leave here."""
        with self._lock:
            self._tidy()
            now = self._clock()
            return {"problem": self.broken, "hub": self._hub_id, "on": sorted(self._secrets),
                    "waiting": [{"id": d, "name": p["name"], "code": signing.pairing_code(p["secret"])}
                                for d, p in sorted(self._pending.items()) if p["until"] > now],
                    "actions": [{"name": a.name, "label": a.label, "meaning": a.meaning, "changes": a.changes,
                                 "confirm": a.confirm, "args": {k: list(v) for k, v in a.args.items()},
                                 "all": a.name not in actions.ONE_AT_A_TIME}
                                for a in actions.ACTIONS.values()],
                    "log": [{**e, "text": e["text"] if number < 10 else e["text"][:actions.RESULT_LIMIT]}
                            for number, e in enumerate(copy.deepcopy(self._log[-50:][::-1]))]}


def clean_text(action, text):
    """What a Pi said, kept to its length, with nothing that isn't plain text. Only a log keeps its line breaks."""
    if not isinstance(text, str):
        return ""
    keep = "\n" if action in actions.MULTILINE else ""
    text = text[-actions.RESULT_LIMITS.get(action, actions.RESULT_LIMIT):] if keep else text[:actions.RESULT_LIMIT]
    return "".join(ch for ch in text if ch.isprintable() or ch in keep)
