"""Scheduled actions (#52, MindfulFleet Plus): a remote button pressed by the hub on the days and at the time the owner
picked, such as a weekly reboot or pausing mining while electricity costs the most.

A schedule is made on the dashboard while Remote is unlocked, and only for Pis that have remote on. At its time the hub
queues the action exactly as if the owner had pressed it, so every rule in hub/remote.py still holds: signed, one Pi
first for a change on several Pis, nothing old done late. A run the hub missed (it was off at that minute) is skipped,
never made up later. Shut down is never scheduled, because nobody could turn the Pi back on from here.
"""
import copy
import json
import re
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from engine.remote import actions

CAN_SCHEDULE = ("reboot", "restart-miner", "pause-mining", "resume-mining", "restart-reporter", "restart-wifi", "cpu-speed",
                "update-now")
MAX_SCHEDULES = 50
SPACING_MINUTES = 15  # Between two schedules that each take a Pi down (reboot, Wi-Fi, update).
SYNCED = Path("/run/systemd/timesync/synchronized")  # systemd-timesyncd makes this once the clock is right.
DAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_TIME = re.compile(r"([01]\d|2[0-3]):[0-5]\d")
_ZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+\-]*(/[A-Za-z0-9_+\-]+){0,2}")


def _minutes(at):
    hours, minutes = at.split(":")
    return int(hours) * 60 + int(minutes)


def clock_is_set(synced=SYNCED):
    """False only while systemd-timesyncd is in use and hasn't set the clock yet: a board with no clock battery starts with
    an old time, and a schedule must never run at a wrong hour because of it."""
    return synced.exists() or not synced.parent.is_dir()


class ScheduleError(Exception):
    """Something the owner should read."""


def _zone(name):
    if not isinstance(name, str) or len(name) > 40 or not _ZONE.fullmatch(name):
        raise ScheduleError("That time zone isn't known. Pick one under Settings > Region and units.")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ScheduleError("That time zone isn't known. Pick one under Settings > Region and units.") from None


class Schedules:
    def __init__(self, path, remote, names, plus=lambda: True, clock=time.time, clock_set=clock_is_set):
        self._clock_set = clock_set
        self._path = Path(path) if path else None
        self._remote, self._names, self._plus, self._clock = remote, names, plus, clock
        self._lock = threading.RLock()
        self.broken = None
        self._list = self._load()

    def _load(self):
        try:
            saved = json.loads(self._path.read_text(encoding="utf-8")) if self._path else []
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            # Fail closed: nothing runs by itself until the owner sorts it out.
            self.broken = f"Scheduled actions are paused: the hub can't read {self._path.name}. Move it aside and restart the hub."
            return []
        kept = []
        for item in saved if isinstance(saved, list) else ():
            try:
                kept.append(self._checked(item, item.get("id"), item.get("who"), item.get("made"), existing=True))
            except (ScheduleError, AttributeError, TypeError):
                continue  # A damaged entry never runs.
        return kept

    def _save(self):
        if not self._path:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_name(f".{self._path.name}.new")
        temporary.write_text(json.dumps(self._list), encoding="utf-8")
        temporary.replace(self._path)

    def _checked(self, item, ident, who, made, existing=False):
        if not isinstance(item, dict):
            raise ScheduleError("bad request")
        name = item.get("action")
        if name not in CAN_SCHEDULE:
            raise ScheduleError("That button can't be scheduled.")
        try:
            action, args = actions.checked(name, item.get("args") or {})
        except ValueError:
            raise ScheduleError("That button can't be scheduled.") from None
        devices, days, at = item.get("devices"), item.get("days"), item.get("time")
        if not isinstance(devices, list) or not devices or not all(isinstance(d, str) for d in devices) \
                or len(set(devices)) != len(devices):
            raise ScheduleError("Pick at least one Pi.")
        if action.name in actions.ONE_AT_A_TIME and len(devices) > 1:
            raise ScheduleError(f"{action.label} is scheduled one Pi at a time. Make one schedule for each Pi.")
        if not existing and not all(d in self._remote.status()["on"] for d in devices):
            raise ScheduleError("Remote isn't on for one of those Pis.")
        if not isinstance(days, list) or not days or not all(isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6
                                                             for d in days):
            raise ScheduleError("Pick at least one day.")
        if not isinstance(at, str) or not _TIME.fullmatch(at):
            raise ScheduleError("Pick a time, such as 03:30.")
        _zone(item.get("zone"))
        return {"id": ident if isinstance(ident, str) and re.fullmatch(r"[0-9a-f]{16}", ident) else secrets.token_hex(8),
                "action": action.name, "args": args, "devices": devices, "days": sorted(set(days)), "time": at,
                "zone": item["zone"], "who": who if isinstance(who, str) else "", "made": made if isinstance(made, (int, float)) else 0,
                # Only the hub's own saved copy carries these; a browser's values are never kept.
                "last": item.get("last")[:16] if existing and isinstance(item.get("last"), str) else "",
                "note": item.get("note")[:300] if existing and isinstance(item.get("note"), str) else ""}

    def add(self, item, who):
        with self._lock:
            if self.broken:
                raise ScheduleError(self.broken)
            if len(self._list) >= MAX_SCHEDULES:
                raise ScheduleError(f"That's {MAX_SCHEDULES} schedules already. Remove one first.")
            entry = self._checked(item, None, who, self._clock())
            if entry["action"] in actions.ONE_AT_A_TIME:
                for other in self._list:
                    if other["action"] in actions.ONE_AT_A_TIME and set(other["days"]) & set(entry["days"]) \
                            and abs(_minutes(other["time"]) - _minutes(entry["time"])) < SPACING_MINUTES:
                        raise ScheduleError(f"Another schedule already restarts or updates a Pi at {other['time']}. Pick a time at "
                                            f"least {SPACING_MINUTES} minutes apart, so they never all go down at once.")
            self._list.append(entry)
            self._save()
            return copy.deepcopy(entry)

    def remove(self, ident):
        with self._lock:
            kept = [s for s in self._list if s["id"] != ident]
            if len(kept) == len(self._list):
                raise ScheduleError("That schedule is already gone.")
            self._list = kept
            self._save()

    def forget_device(self, device):
        """A Pi that turned remote off leaves every schedule it was in."""
        with self._lock:
            for entry in self._list:
                entry["devices"] = [d for d in entry["devices"] if d != device]
            self._list = [s for s in self._list if s["devices"]]
            self._save()

    def status(self):
        with self._lock:
            return {"problem": self.broken, "plus": bool(self._plus()), "days": DAY_NAMES, "can": list(CAN_SCHEDULE),
                    "schedules": copy.deepcopy(self._list)}

    def tick(self):
        """Press whatever is due this minute. Called about every 20 seconds."""
        with self._lock:
            if self.broken or not self._clock_set():
                return []
            now, pressed, changed = self._clock(), [], False
            for entry in self._list:
                local = datetime.fromtimestamp(now, _zone(entry["zone"]))
                minute = local.strftime("%Y-%m-%d %H:%M")
                if local.weekday() not in entry["days"] or local.strftime("%H:%M") != entry["time"] or entry["last"] == minute:
                    continue
                entry["last"], changed = minute, True
                if not self._plus():
                    entry["note"] = "Skipped: scheduled actions are part of MindfulFleet Plus."
                    continue
                try:
                    self._remote.request(entry["devices"], entry["action"], entry["args"], self._names(), f"schedule {entry['id']}")
                    entry["note"] = f"Last pressed {minute}."
                    pressed.append(entry["id"])
                except Exception as error:  # noqa: BLE001 - one schedule that can't run never stops the others
                    entry["note"] = f"Couldn't run at {minute}: {error}"
            if changed:
                self._save()
            return pressed
