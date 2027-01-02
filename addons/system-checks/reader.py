# SPDX-License-Identifier: MIT
"""System checks add-on: what a Linux server, a laptop or a small board needs watching beyond its core readings.

Read-only, standard library only, and it needs no extra programs or special rights. Anything it can't see is left out
rather than guessed:
  disks    each drive: kind, model, size, read-only, error count, and for USB drives the bridge chip and its driver
  raid     software RAID from /proc/mdstat: ok, degraded, rebuilding or inactive
  failed   services systemd lists as failed
  updates  packages waiting to be installed, and how many are security fixes (Debian and Ubuntu, checked every 6 hours
           in the background so a report is never held up)
  reboot   whether the system says it needs a restart to finish an update
  iowait   percent of time the processor sat waiting on disks since the last report
  battery  a laptop's charge, whether it's charging, and its wear
  temps    up to 8 more temperatures (drives, chipset, NVMe)
"""

import os
import re
import shutil
import subprocess  # noqa: S404 - fixed argument lists only, never a shell
import threading
import time
from pathlib import Path

MAX_DISKS, MAX_RAID, MAX_FAILED, MAX_TEMPS = 8, 4, 10, 8
UPDATES_EVERY = 6 * 3600
NOT_DISKS = re.compile(r"(loop|ram|zram|dm-|md|sr|fd|nbd|mtdblock|zd)")
READ_ONLY_KINDS = {"squashfs", "iso9660", "udf", "erofs", "cramfs"}
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:-]{0,120}\.(service|mount|socket|timer|path|swap|target|device|scope)")


def _read(root, path):
    try:
        return (Path(root) / path.lstrip("/")).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def _whole(text, base=10):
    try:
        return int(text, base)
    except (TypeError, ValueError):
        return None


# ---------- drives ----------

def _usb(device):
    """(bridge, driver) for a drive on USB, or (None, None). The interface folder names the driver (uas or
    usb-storage); the folder above it is the USB device, which names the bridge chip."""
    driver = None
    for folder in (device, *device.parents):
        if driver is None and (folder / "bInterfaceNumber").exists():
            driver = os.path.basename(os.path.realpath(folder / "driver")) if (folder / "driver").exists() else "none"
        elif (folder / "idVendor").exists():
            words = " ".join(w for w in (_read(folder, "manufacturer"), _read(folder, "product")) if w)
            ids = f"{_read(folder, 'idVendor') or '?'}:{_read(folder, 'idProduct') or '?'}"
            return f"{words} ({ids})".strip()[:60], driver
    return None, None


def _mounted_read_only(root):
    """Device names with a filesystem mounted read-only that is normally writable."""
    found = set()
    for line in (_read(root, "/proc/mounts") or "").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].startswith("/dev/") and parts[2] not in READ_ONLY_KINDS \
                and "ro" in parts[3].split(","):
            found.add(parts[0][5:])
    return found


def read_disks(root="/"):
    block, gone_read_only, found = Path(root) / "sys/block", _mounted_read_only(root), []
    try:
        names = sorted(p.name for p in block.iterdir())
    except OSError:
        return []
    for name in names:
        if NOT_DISKS.match(name) or len(found) >= MAX_DISKS:
            continue
        here = block / name
        sectors = _whole(_read(here, "size"))
        if not sectors:
            continue  # An empty card reader or a drive that's gone.
        bridge, driver = _usb((here / "device").resolve()) if (here / "device").exists() else (None, None)
        errors = _read(here, "device/ioerr_cnt")
        kind = "usb" if bridge else "nvme" if name.startswith("nvme") else "sd card" if name.startswith("mmcblk") else "disk"
        found.append({
            "name": name[:20], "kind": kind,
            "model": (_read(here, "device/model") or _read(here, "device/name") or "")[:40] or None,
            "size": sectors * 512,
            "read_only": _read(here, "ro") == "1" or any(part.startswith(name) for part in gone_read_only),
            "errors": _whole(errors, 16) if errors and errors.startswith("0x") else _whole(errors),
            "bridge": bridge, "driver": driver,
        })
    return found


def read_raid(root="/"):
    found, current = [], None
    for line in (_read(root, "/proc/mdstat") or "").splitlines():
        head = re.match(r"(md\d+)\s*:\s*(\w+)", line)
        if head:
            if len(found) >= MAX_RAID:
                break
            current = {"name": head.group(1), "state": "inactive" if head.group(2) == "inactive" else "ok", "members": None}
            found.append(current)
        elif current:
            members = re.search(r"\[(\d+)/(\d+)\]\s*\[([U_]+)\]", line)
            if members:
                current["members"] = f"{members.group(2)}/{members.group(1)}"
                if "_" in members.group(3) and current["state"] == "ok":
                    current["state"] = "degraded"
            if re.search(r"\b(recovery|resync|reshape)\b", line):
                current["state"] = "rebuilding"
    return found


# ---------- the system ----------

def read_failed(run=subprocess.run):
    if not shutil.which("systemctl"):
        return None
    try:
        done = run(["systemctl", "--failed", "--no-legend", "--plain", "--no-pager"], capture_output=True, text=True,
                   timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    names = [line.split()[0] for line in done.stdout.splitlines() if line.split()]
    return [name for name in names if UNIT.fullmatch(name)][:MAX_FAILED]


def check_updates(run=subprocess.run):
    """{"pending", "security"} from a simulated upgrade (changes nothing, needs no rights), or None off Debian/Ubuntu."""
    if not shutil.which("apt-get"):
        return None
    try:
        done = run(["apt-get", "-s", "-q", "-o", "Debug::NoLocking=1", "upgrade"], capture_output=True, text=True,
                   timeout=120, check=False, env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    installs = [line for line in done.stdout.splitlines() if line.startswith("Inst ")]
    return {"pending": len(installs), "security": sum(1 for line in installs if "security" in line.lower())}


class Updates:
    """Checks in the background at most every 6 hours, so a report is never held up by the package lists."""

    def __init__(self, check=check_updates, clock=time.monotonic):
        self._check, self._clock, self._lock = check, clock, threading.Lock()
        self.found, self._at, self._running = None, None, False

    def _work(self, run):
        found = self._check(run)
        with self._lock:
            self.found, self._at, self._running = found, self._clock(), False

    def get(self, run=subprocess.run, background=True):
        with self._lock:
            due = not self._running and (self._at is None or self._clock() - self._at >= UPDATES_EVERY)
            if due:
                self._running = True
        if due and background:
            threading.Thread(target=self._work, args=(run,), daemon=True).start()
        elif due:
            self._work(run)
        return self.found


_updates = Updates()


def read_reboot_needed(root="/"):
    return any((Path(root) / path).exists() for path in ("run/reboot-required", "var/run/reboot-required"))


class IoWait:
    """Percent of processor time spent waiting on disks between two reports."""

    def __init__(self):
        self._before = None

    def read(self, root="/"):
        fields = (_read(root, "/proc/stat") or "").split("\n", 1)[0].split()
        if len(fields) < 6 or fields[0] != "cpu":
            return None
        try:
            numbers = [int(n) for n in fields[1:9]]
        except ValueError:
            return None
        before, self._before = self._before, (sum(numbers), numbers[4])
        if before is None or sum(numbers) <= before[0]:
            return None
        return round(100 * (numbers[4] - before[1]) / (sum(numbers) - before[0]), 1)


_iowait = IoWait()


def read_battery(root="/"):
    supplies = Path(root) / "sys/class/power_supply"
    try:
        names = sorted(p.name for p in supplies.iterdir())
    except OSError:
        return None
    for name in names:
        here = supplies / name
        if _read(here, "type") != "Battery" or _read(here, "scope") == "Device":  # Not a mouse's or a keyboard's.
            continue
        full = _whole(_read(here, "energy_full")) or _whole(_read(here, "charge_full"))
        design = _whole(_read(here, "energy_full_design")) or _whole(_read(here, "charge_full_design"))
        status = (_read(here, "status") or "unknown").lower()
        return {"percent": _whole(_read(here, "capacity")), "status": status[:20],
                "health": round(100 * full / design) if full and design else None}
    return None


def read_temps(root="/"):
    found = []
    for folder in sorted((Path(root) / "sys/class/hwmon").glob("hwmon*")):
        name = _read(folder, "name") or folder.name
        if name == "cpu_thermal":
            continue  # Already the card's main temperature.
        for reading in sorted(folder.glob("temp*_input")):
            value = _whole(_read(reading, ""))
            if value is None or not -40000 <= value <= 150000 or len(found) >= MAX_TEMPS:
                continue
            label = _read(folder, reading.name.replace("_input", "_label"))
            found.append({"label": f"{name} {label}" if label else name, "c": round(value / 1000, 1)})
    return found


def read_checks(root="/", run=subprocess.run, updates=None, iowait=None, background=True):
    return {
        "disks": read_disks(root),
        "raid": read_raid(root),
        "failed": read_failed(run),
        "updates": (updates or _updates).get(run, background),
        "reboot": read_reboot_needed(root),
        "iowait": (iowait or _iowait).read(root),
        "battery": read_battery(root),
        "temps": read_temps(root),
    }


def read(settings):
    return {"checks": read_checks(settings.get("root", "/"), settings.get("run", subprocess.run))}
