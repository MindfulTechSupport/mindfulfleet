"""Update all (D-061): one Pi first, then the rest, and the hub's own computer last.

The hub can only say "now". What gets installed is always the official release, fetched by each computer's own updater,
so this can't be used to install anything else. That's why it reaches every Pi without `remote on`.

A Pi hears "update" in the hub's answer to its usual report. Its reporter leaves a request file, and a small systemd
unit running as root starts the updater. A computer whose owner put updates on hold stays as it is.
"""
import hashlib
import json
import os
import re
import socket
import tempfile
import threading
import time
from pathlib import Path

FIRST_SECONDS = 15 * 60  # The first Pi has this long to come back on the new version, or everything stops.
SETTLE_SECONDS = 60  # It has to keep reporting for this long before the others start.
REST_SECONDS = 20 * 60
ONLINE_SECONDS = 90
_VERSION_RE = re.compile(r"\d{1,4}(\.\d{1,4}){1,3}")


def parts(version):
    """(0, 3, 0) for "0.3.0", or None when it isn't a version."""
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        return None
    numbers = [int(n) for n in version.split(".")]
    return tuple(numbers + [0] * (4 - len(numbers)))


def below(version, target):
    have, want = parts(version), parts(target)
    return have is not None and want is not None and have < want


def own_id(root="/"):
    """The id this computer reports with, worked out the same way as the reporter's machine_identity."""
    try:
        machine = (Path(root) / "etc/machine-id").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        machine = ""
    return hashlib.sha256(f"{machine}|{socket.gethostname()}".encode()).hexdigest()[:16]


class UpdateAll:
    def __init__(self, path=None, version="0", hub_id=None, request_file=None, clock=time.time):
        self._path = Path(path) if path else None
        self._version, self._hub_id, self._clock = version, hub_id, clock
        self._request_file = Path(request_file) if request_file else None
        self._lock = threading.RLock()
        self._run = self._load()
        with self._lock:
            self._move_on()

    def _load(self):
        try:
            run = json.loads(self._path.read_text(encoding="utf-8")) if self._path else None
            ok = isinstance(run, dict) and parts(run["target"]) and isinstance(run["pis"], dict) and run["phase"] in (
                "first", "rest", "hub", "done", "stopped") and all(isinstance(p["state"], str) for p in run["pis"].values())
            return run if ok else None
        except (OSError, ValueError, KeyError, TypeError):
            return None  # Nothing is under way. Unlike remote.json, there's no trust to protect here.

    def _save(self):
        if self._path:
            with tempfile.NamedTemporaryFile("w", dir=self._path.parent, delete=False) as f:
                json.dump(self._run, f)
            os.replace(f.name, self._path)

    def active(self):
        return bool(self._run) and self._run["phase"] in ("first", "rest", "hub")

    def start(self, target, pis):
        """pis: [{"id", "name", "version", "last_seen"}]. Returns None, or plain words for why it can't start."""
        with self._lock:
            if self.active():
                return "An update is already under way."
            if not parts(target):
                return "The hub doesn't know the newest version yet. Check it's online, then try again in a few minutes."
            now, waiting = self._clock(), {}
            for pi in pis:
                if below(pi["version"], target):
                    online = now - pi["last_seen"] <= ONLINE_SECONDS
                    waiting[pi["id"]] = {"name": pi["name"], "state": "waiting" if online else "offline"}
            ready = [i for i, p in waiting.items() if p["state"] == "waiting" and i != self._hub_id]
            hub_old = below(self._version, target)
            if not ready and not hub_old:
                return "Everything that's online is already up to date."
            self._run = {"target": target, "started": now, "since": now, "phase": "first" if ready else "hub", "pis": waiting,
                         "first": ready[0] if ready else None, "first_back": None, "hub_old": hub_old, "text": ""}
            if ready:
                waiting[ready[0]]["state"] = "asked"
            self._save()
            self._move_on()
            return None

    def heard(self, device, version):
        """Called for each report. Returns the version this Pi should update to now, or None."""
        with self._lock:
            if not self.active():
                return None
            run, now = self._run, self._clock()
            pi = run["pis"].get(device)
            if pi and pi["state"] in ("asked", "late") and not below(version, run["target"]) and parts(version):
                pi["state"] = "done"
                if device == run["first"]:
                    run["first_back"] = now
                self._save()
            self._move_on()
            return run["target"] if self.active() and pi and pi["state"] == "asked" else None

    def _move_on(self):
        """Steps from the first Pi to the rest to the hub, as each part finishes or runs out of time."""
        run, now = self._run, self._clock()
        if not run or not self.active():
            return
        before = json.dumps(run)
        if run["phase"] == "first":
            first = run["pis"][run["first"]]
            if run["first_back"] is not None:
                if now - run["first_back"] >= SETTLE_SECONDS:
                    run.update(phase="rest", since=now)
                    for device, pi in run["pis"].items():
                        if pi["state"] == "waiting" and device != self._hub_id:
                            pi["state"] = "asked"
            elif now - run["since"] > FIRST_SECONDS:
                first["state"] = "late"
                run.update(phase="stopped", text=f"{first['name']} went first and didn't come back on {run['target']} within "
                           f"{FIRST_SECONDS // 60} minutes, so nothing else was updated. Look at {first['name']}, or see whether its "
                           "updates are on hold.")
        if run["phase"] == "rest":
            if now - run["since"] > REST_SECONDS:
                for pi in run["pis"].values():
                    if pi["state"] == "asked":
                        pi["state"] = "late"
            if not any(pi["state"] == "asked" for pi in run["pis"].values()):
                run.update(phase="hub", since=now)
        if run["phase"] == "hub":
            if not below(self._version, run["target"]):
                own = run["pis"].get(self._hub_id)
                if own and own["state"] in ("waiting", "asked"):
                    own["state"] = "done"
                late = [p["name"] for p in run["pis"].values() if p["state"] in ("late", "offline")]
                run.update(phase="done", text=f"Updated to {run['target']}." + (
                    f" Not updated: {', '.join(late)}. They update when they're back online, or look at them if they are." if late else ""))
            elif now - run["since"] > REST_SECONDS:
                run.update(phase="stopped", text="The Pis are updated, but the hub's own update didn't finish. On the hub, run the "
                           "update command to see why.")
            else:
                self._ask_own_updater()
        if json.dumps(run) != before:
            self._save()

    def _ask_own_updater(self):
        if self._request_file and not self._run.get("hub_asked"):
            try:
                self._request_file.write_text(self._run["target"] + "\n", encoding="ascii")
                self._run["hub_asked"] = True
            except OSError:
                self._run.update(phase="stopped", text="The Pis are updated. The hub couldn't start its own update; run the update "
                                 "command on it.")

    def status(self):
        """For the dashboard: None when nothing has run lately."""
        with self._lock:
            self._move_on()
            run = self._run
            if not run or (not self.active() and self._clock() - run["started"] > 86400):
                return None
            return {"target": run["target"], "phase": run["phase"], "text": run["text"],
                    "first": run["pis"][run["first"]]["name"] if run["first"] else None,
                    "pis": [{"name": p["name"], "state": p["state"]} for p in run["pis"].values()]}
