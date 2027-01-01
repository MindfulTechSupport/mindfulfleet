#!/usr/bin/env python3
"""MindfulFleet remote helper: runs on a Pi whose owner typed `sudo mindful-fleet remote on` there.

It asks this Pi's own hub "anything for me?" every few seconds, checks the hub's signature, and does only the
named actions in engine/remote/actions.py. Nothing listens on the Pi, and no command lines are ever accepted.
Standard library only.
    mindful_fleet_remote.py join     make this Pi's secret and ask the hub to let it take part
    mindful_fleet_remote.py run      the service
"""
import http.client
import json
import os
import re
import shutil
import socket
import subprocess  # nosec B404 - fixed commands only, never a shell
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(APP), str(APP / "reporter")]
import mindful_fleet_reporter as reporter  # noqa: E402

from engine.remote import actions, signing  # noqa: E402

SECRET_FILE = Path("/etc/mindful-fleet/remote.key")
POLL_SECONDS = 5
MAX_POLL_GAP = 60  # When the hub can't be reached, ask less and less often, up to this.
BLINK_SECONDS = 30
LEDS = Path("/sys/class/leds")
PROC = Path("/proc")
MINER_NOTE = Path("/var/lib/mindful-fleet-remote/miner-service")  # Which service to start again after a pause.
UNIT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9@_.:-]{0,120}\.service")
AFTER_SECONDS = 60  # A reboot or shutdown happens only this soon after it was asked for, never later by surprise.
NET = Path("/sys/class/net")
WIFI_OFF_SECONDS = 3
LOG_LINES = 40
LOG_UNITS = {"reporter": "mindful-fleet-reporter.service", "remote": "mindful-fleet-remote.service"}
# A Monero wallet address (standard, sub-address or integrated), and any long run of key-like characters.
WALLET = re.compile(r"(?<![0-9A-Za-z])[48][1-9A-HJ-NP-Za-km-z]{93,105}(?![0-9A-Za-z])")
KEYLIKE = re.compile(r"[A-Za-z0-9_-]{32,}")  # The fleet token and remote secrets look like this; paths don't.
RESULTS_BYTES = 12 * 1024  # What one question may carry, leaving room inside a message.
CPUFREQ = Path("/sys/devices/system/cpu/cpufreq")
THERMAL = Path("/sys/class/thermal/thermal_zone0/temp")
STATE = Path("/var/lib/mindful-fleet-remote")  # The helper's own folder (systemd StateDirectory).
CHOSEN_SPEED = STATE / "cpu-speed"  # The top speed the owner picked, in kHz, and the start it's for; missing is full speed.
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
GUARD_FILE = STATE / "thermal-guard"  # The thermal guard's temperature, in °C; missing means it's off.
GUARD_SECONDS = 30  # How often the guard looks.
GUARD_STEP_KHZ = 200_000
GUARD_COOL_BY = 8  # It speeds up again only once this many degrees under its temperature,
GUARD_COOL_SECONDS = 300  # and no sooner than this after its last step.


class NoRedirects(urllib.request.HTTPRedirectHandler):
    """The hub never sends a Pi elsewhere, so a redirect is refused instead of followed."""

    def redirect_request(self, *args, **kwargs):
        return None


_web = urllib.request.build_opener(NoRedirects)


def post(url, body, headers):
    """Returns (body, headers) of the answer, reading no more than a message may hold."""
    request = urllib.request.Request(  # noqa: S310 - callers check the hub address is http(s)
        url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    with _web.open(request, timeout=15) as response:
        return response.read(signing.MAX_MESSAGE_BYTES + 1), response.headers


def save_secret(secret, path=None):
    path = path or SECRET_FILE
    temporary = path.with_name(f".{path.name}.new")
    temporary.unlink(missing_ok=True)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # Root's eyes only, from the first moment.
    with os.fdopen(fd, "w") as f:
        f.write(secret + "\n")
    os.replace(temporary, path)


def load_secret(path=None):
    try:
        secret = (path or SECRET_FILE).read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    return secret if signing.valid_secret(secret) else None


# ---------- the actions ----------

def green_light():
    for name in ("ACT", "led0"):  # Its name on newer and older Raspberry Pi OS.
        if (LEDS / name / "trigger").exists():
            return LEDS / name
    return None


def find_me(_args, sleep=time.sleep):
    light = green_light()
    if light is None:
        return False, "This computer has no light MindfulFleet can blink."
    choices = (light / "trigger").read_text()
    before = choices[choices.index("[") + 1:choices.index("]")] if "[" in choices and "]" in choices else "none"
    try:
        (light / "trigger").write_text("timer")
        sleep(BLINK_SECONDS)
    finally:
        (light / "trigger").write_text(before)
    return True, f"Blinked the green light for {BLINK_SECONDS} seconds."


def systemctl(*args):
    """Run systemctl with fixed arguments. Returns (worked, output)."""
    try:
        done = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=60, check=False)  # noqa: S603, S607 - fixed command
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, type(error).__name__
    return done.returncode == 0, (done.stdout or done.stderr).strip()[:200]


def running_miner():
    """The systemd service XMRig runs in, or None. A service is only trusted to be the miner's own when XMRig is its main
    program or its name says so, so pausing can never stop something else, such as a login session."""
    for folder in PROC.glob("[0-9]*"):
        try:
            args = (folder / "cmdline").read_bytes().split(b"\0")
            if b"xmrig" not in os.path.basename(args[0]).lower():
                continue
            path = (folder / "cgroup").read_text().strip().splitlines()[-1].split(":", 2)[2]
        except (OSError, IndexError):
            continue
        unit = path.rsplit("/", 1)[-1]
        if not path.startswith("/system.slice/") or not UNIT_NAME.fullmatch(unit) or unit.startswith("mindful-fleet"):
            continue
        main = systemctl("show", "--property=MainPID", "--value", "--", unit)[1]
        if main == folder.name or "xmrig" in unit.lower() or "miner" in unit.lower():
            return unit
    return None


def noted_miner():
    try:
        unit = MINER_NOTE.read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        return None
    return unit if UNIT_NAME.fullmatch(unit) and not unit.startswith("mindful-fleet") else None


NO_MINER = "XMRig isn't running as a service here, so MindfulFleet can't control it."


def pause_mining(_args):
    unit = running_miner()
    if not unit:
        return False, "The miner is already paused." if noted_miner() else NO_MINER
    MINER_NOTE.write_text(unit + "\n", encoding="ascii")  # First, so Resume always knows what to start.
    ok, words = systemctl("stop", "--", unit)
    return ok, f"Paused {unit}." if ok else f"Couldn't stop {unit}: {words}"


def resume_mining(_args):
    unit = running_miner()
    if unit:
        return True, f"{unit} is already running."
    unit = noted_miner()
    if not unit:
        return False, "Nothing to resume: mining wasn't paused from here."
    ok, words = systemctl("start", "--", unit)
    if ok:
        MINER_NOTE.unlink(missing_ok=True)
    return ok, f"Started {unit}." if ok else f"Couldn't start {unit}: {words}"


def restart_miner(_args):
    unit = running_miner()
    if not unit:
        return False, "The miner is paused. Press Resume mining instead." if noted_miner() else NO_MINER
    ok, words = systemctl("restart", "--", unit)
    return ok, f"Restarted {unit}." if ok else f"Couldn't restart {unit}: {words}"


def restart_reporter(_args):
    ok, words = systemctl("restart", "mindful-fleet-reporter.service")
    return ok, "Restarted the reporter." if ok else f"Couldn't restart the reporter: {words}"


def wifi_device():
    """This computer's Wi-Fi adapter's name, or None."""
    found = sorted(folder.name for folder in NET.glob("*") if (folder / "wireless").is_dir() or (folder / "phy80211").exists())
    return found[0] if found else None


def nmcli(*args):
    try:
        done = subprocess.run(["nmcli", *args], capture_output=True, text=True, timeout=30, check=False)  # noqa: S603, S607 - fixed command
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, type(error).__name__
    return done.returncode == 0, (done.stdout or done.stderr).strip()[:200]


def restart_wifi(_args, sleep=time.sleep):
    if wifi_device() is None:
        return False, "This computer has no Wi-Fi.", None
    if shutil.which("nmcli") is None:
        return False, "This computer doesn't use NetworkManager, so MindfulFleet can't restart its Wi-Fi.", None

    def off_and_on():
        try:
            nmcli("radio", "wifi", "off")
            sleep(WIFI_OFF_SECONDS)
        finally:
            for _ in range(3):  # Always back on, whatever happened above; tried again if it didn't take.
                if nmcli("radio", "wifi", "on")[0]:
                    break
                time.sleep(2)
    return True, "Restarting Wi-Fi now. Its card should come back within a minute.", off_and_on


def hide_secrets(text):
    return KEYLIKE.sub("(hidden)", WALLET.sub("(wallet hidden)", text))


def show_log(args):
    unit = (running_miner() or noted_miner()) if args["of"] == "miner" else LOG_UNITS[args["of"]]
    if not unit:
        return False, NO_MINER
    try:
        done = subprocess.run(["journalctl", "--no-pager", "--output=short", "-n", str(LOG_LINES), "-u", unit],  # noqa: S603, S607
                              capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, f"Couldn't read the log ({type(error).__name__})."
    lines = [hide_secrets(line) for line in done.stdout.splitlines() if line.strip()]
    if done.returncode != 0 or not lines:
        return False, f"Nothing in the log for {unit} yet." if done.returncode == 0 else "Couldn't read the log."
    text = "\n".join(lines)
    return True, text[-actions.RESULT_LIMITS["show-log"]:]


# ---------- CPU speed and the thermal guard ----------

def _khz(path):
    try:
        return int(path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None


def speed_range():
    """(lowest, highest) top speed in kHz that every core allows, or None where speed can't be set."""
    policies = sorted(CPUFREQ.glob("policy*"))
    lows, highs = [_khz(p / "cpuinfo_min_freq") for p in policies], [_khz(p / "cpuinfo_max_freq") for p in policies]
    if not policies or None in lows or None in highs:
        return None
    return max(lows), min(highs)


def current_top():
    tops = [_khz(p / "scaling_max_freq") for p in sorted(CPUFREQ.glob("policy*"))]
    return min(tops) if tops and None not in tops else None


def set_top(khz):
    for policy in sorted(CPUFREQ.glob("policy*")):
        (policy / "scaling_max_freq").write_text(str(khz), encoding="ascii")


def boot_id():
    try:
        return BOOT_ID.read_text(encoding="ascii").strip()
    except OSError:
        return ""


def chosen_top():
    """The owner's chosen top speed (or the full speed), kept inside what the board allows. A speed chosen before the
    last restart no longer counts, because a restart always brings back full speed."""
    allowed = speed_range()
    if allowed is None:
        return None
    try:
        khz, since = CHOSEN_SPEED.read_text(encoding="ascii").split()
        chosen = int(khz) if since == boot_id() else None
    except (OSError, ValueError):
        chosen = None
    return allowed[1] if chosen is None else max(allowed[0], min(allowed[1], chosen))


def ghz(khz):
    return f"{khz / 1_000_000:.1f} GHz"


def cpu_speed(args):
    allowed, before = speed_range(), current_top()
    if allowed is None or before is None:
        return False, "This computer doesn't let MindfulFleet set its speed."
    low, high = allowed
    want = high if args["to"] == "full speed" else int(float(args["to"].split()[0]) * 1_000_000)
    if not low <= want <= high:
        return False, f"This computer runs between {ghz(low)} and {ghz(high)}, so {args['to']} isn't possible here."
    if want == high:
        CHOSEN_SPEED.unlink(missing_ok=True)
    else:
        CHOSEN_SPEED.write_text(f"{want} {boot_id()}\n", encoding="ascii")
    set_top(want)
    return True, f"Top speed is now {ghz(want)} (it was {ghz(before)}). It goes back to full speed after a restart."


def guard_limit():
    try:
        limit = int(GUARD_FILE.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return None
    return limit if 50 <= limit <= 95 else None


def thermal_guard(args):
    if speed_range() is None:
        return False, "This computer doesn't let MindfulFleet set its speed, so the thermal guard can't work here."
    if args["at"] == "off":
        GUARD_FILE.unlink(missing_ok=True)
        top = chosen_top()
        set_top(top)
        return True, f"Thermal guard is off. Top speed is back to {ghz(top)}."
    limit = int(args["at"].split()[0])
    GUARD_FILE.write_text(str(limit), encoding="ascii")
    return True, f"Thermal guard is on: at {args['at']} or hotter it slows down a step at a time, and speeds back up once cool."


class ThermalGuard:
    """Runs inside the helper, so it keeps working with the hub or the internet down. Every step goes in the log."""

    def __init__(self, clock=time.monotonic, say=print):
        self._clock, self._say = clock, say
        self._looked, self._stepped = None, None

    def tick(self):
        now = self._clock()
        if self._looked is not None and now - self._looked < GUARD_SECONDS:
            return
        self._looked = now
        limit, top, chosen = guard_limit(), current_top(), chosen_top()
        heat = _khz(THERMAL)
        if limit is None or top is None or chosen is None or heat is None:
            return
        celsius, low = heat / 1000, speed_range()[0]
        if celsius >= limit and top > low:
            lower = max(low, top - GUARD_STEP_KHZ)
            set_top(lower)
            self._stepped = now
            self._say(f"Thermal guard: {celsius:.0f} °C is at or over {limit} °C, so top speed {ghz(top)} -> {ghz(lower)}.", flush=True)
        elif celsius <= limit - GUARD_COOL_BY and top < chosen and \
                (self._stepped is None or now - self._stepped >= GUARD_COOL_SECONDS):
            higher = min(chosen, top + GUARD_STEP_KHZ)
            set_top(higher)
            self._stepped = now
            self._say(f"Thermal guard: cooled to {celsius:.0f} °C, so top speed {ghz(top)} -> {ghz(higher)}.", flush=True)


# These answer first and act once the hub has the answer, or the dashboard would never hear about it.

def reboot(_args):
    return True, "Restarting now. Its card comes back in a minute or two.", lambda: systemctl("reboot")


def shut_down(_args):
    return True, "Shutting down now. Wait 30 seconds before you unplug it.", lambda: systemctl("poweroff")


def update_now(_args):
    # The same unit Update all starts: it installs only the official release and leaves a computer on hold alone. The
    # update restarts this helper, so it answers first.
    return True, "Updating now. Its card shows the new version within a few minutes, unless its updates are on hold.", \
        lambda: systemctl("start", "--no-block", "mindful-fleet-update-now.service")


DOES = {"find-me": find_me, "pause-mining": pause_mining, "resume-mining": resume_mining, "restart-miner": restart_miner,
        "restart-reporter": restart_reporter, "reboot": reboot, "shut-down": shut_down, "restart-wifi": restart_wifi,
        "show-log": show_log, "cpu-speed": cpu_speed, "thermal-guard": thermal_guard, "update-now": update_now}


def do(item):
    """Do one action from a signed answer. Returns (its result, what to do once the hub has that result); never raises."""
    ident = item.get("id") if isinstance(item, dict) else None
    try:
        action, args = actions.checked(item.get("action"), item.get("args"))
        work = DOES[action.name]
    except (AttributeError, KeyError, ValueError):
        return {"id": ident, "ok": False,
                "text": "This Pi doesn't know that action. Update MindfulFleet on it, then try again."}, None
    try:
        ok, text, *after = work(args)
    except Exception as error:  # noqa: BLE001 - one failed action never stops the helper
        ok, text, after = False, f"It didn't work ({type(error).__name__}).", []
    limit = actions.RESULT_LIMITS.get(action.name, actions.RESULT_LIMIT)
    result = {"id": ident, "ok": ok, "text": text[-limit:] if action.name in actions.MULTILINE else text[:limit]}
    while len(json.dumps(result, separators=(",", ":")).encode()) > RESULTS_BYTES:
        # Characters aren't bytes: accented text and emoji grow in a message. Keep trimming until it fits.
        cut = max(1, len(result["text"]) // 4)
        result["text"] = result["text"][cut:] if action.name in actions.MULTILINE else result["text"][:-cut]
    return result, after[0] if ok and after else None


def fitting(results):
    """As many results, from the oldest, as one question can carry (always at least one)."""
    size = 0
    for count, result in enumerate(results):
        size += len(json.dumps(result, separators=(",", ":")).encode())
        if size > RESULTS_BYTES and count:
            return results[:count]
    return results


def ask(hub, device, secret, results):
    """One question to the hub. Returns the actions in its answer, or raises."""
    nonce = signing.new_nonce()
    body, signature = signing.pack(secret, signing.QUESTION, device, nonce, {"results": results})
    answer, headers = post(hub.rstrip("/") + "/api/remote/ask", body,
                           {"X-Fleet-Device": device, "X-Fleet-Nonce": nonce, "X-Fleet-Signature": signature})
    found = signing.unpack(secret, signing.ANSWER, device, nonce, answer, headers.get("X-Fleet-Signature"))
    wanted = found.get("actions")
    return wanted if isinstance(wanted, list) else []


BUSY = "Not done: this Pi was about to restart something. Try again in a minute."


def run(hub, device, secret, sleep=time.sleep, rounds=None, clock=time.monotonic, guard=None):
    results, gap, said = [], POLL_SECONDS, None
    after, after_result, asked_at = None, None, 0

    def told():  # Whether the result of what's about to happen has reached the hub.
        return not any(result is after_result for result in results)

    while rounds is None or rounds > 0:
        rounds = None if rounds is None else rounds - 1
        if after and not told() and clock() - asked_at > AFTER_SECONDS:
            after = None  # Too late: doing it now would be a surprise. Say so instead.
            after_result.update(ok=False, text="The hub couldn't be reached in time, so this wasn't done.")
        try:
            sending = fitting(results)
            wanted = ask(hub, device, secret, sending)
            results, gap = results[len(sending):], POLL_SECONDS  # The signed answer means the hub has them.
            if said:
                print("Back in touch with the hub.", flush=True)
            said = None
            if after and told():
                doing, after = after, None
                doing()
            if after:  # Its result is still on the way; nothing new starts before it happens.
                results += [{"id": item.get("id") if isinstance(item, dict) else None, "ok": False, "text": BUSY} for item in wanted]
                continue
            for item in wanted:
                result, then = do(item)
                results.append(result)
                if then:
                    after, after_result, asked_at = then, result, clock()
                    break  # Nothing else starts once it's going down.
            if results:
                continue  # Say how it went straight away; anything that didn't fit goes next.
        except (OSError, ValueError, http.client.HTTPException) as error:  # A garbled answer never stops the helper.
            waiting = isinstance(error, urllib.error.HTTPError) and error.code == 403
            words = ("Waiting to be allowed: open the dashboard, unlock Remote and allow this Pi." if waiting
                     else f"Ignored the hub's answer: {error}." if isinstance(error, signing.Refused)
                     else f"Can't reach the hub: {error}.")
            if words != said:
                print(words, file=sys.stderr, flush=True)
            said, gap = words, POLL_SECONDS if waiting else min(MAX_POLL_GAP, gap * 2)
        if guard:
            try:
                guard.tick()
            except OSError as error:
                print(f"Thermal guard couldn't change the speed: {error}.", file=sys.stderr, flush=True)
        sleep(gap)


def join(hub, token, device, name):
    secret = signing.new_secret()
    body = json.dumps({"id": device, "hostname": name, "secret": secret}).encode()
    try:
        post(hub.rstrip("/") + "/api/remote/join", body, {"Authorization": f"Bearer {token}"})
    except urllib.error.HTTPError as error:
        try:
            words = json.loads(error.read(4096)).get("error")
        except (ValueError, AttributeError, OSError):
            words = None
        if error.code == 404:
            words = "The hub doesn't have remote actions yet. Update the hub first: sudo mindful-fleet update"
        print(words or f"The hub said no (HTTP {error.code}).", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Can't reach the hub: {error}. Nothing was changed.", file=sys.stderr)
        return 1
    save_secret(secret)
    print(f"This Pi's code is  {signing.pairing_code(secret)}")
    print("Within 15 minutes: open the dashboard, go to Settings > Remote, unlock it, check that it shows the same code")
    print("for this Pi, then press Allow. If the code is different, don't allow it.")
    return 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    hub, token = os.environ.get("MINDFUL_FLEET_HUB"), os.environ.get("MINDFUL_FLEET_TOKEN")
    if argv not in (["join"], ["run"]):
        print("Usage: sudo mindful-fleet remote on | off | status", file=sys.stderr)
        return 2
    if not reporter.is_web_address(hub) or not token:
        print("This computer doesn't report to a hub yet. Add it to the dashboard first.", file=sys.stderr)
        return 1
    name = socket.gethostname()
    device = reporter.machine_identity(name)
    if argv == ["join"]:
        return join(hub, token, device, name)
    secret = load_secret()
    if secret is None:
        print("This Pi's remote secret is missing or damaged, so remote stays off. Run: sudo mindful-fleet remote on", file=sys.stderr)
        return 1
    run(hub, device, secret, guard=ThermalGuard())
    return 0


if __name__ == "__main__":
    sys.exit(main())
