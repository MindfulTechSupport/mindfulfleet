#!/usr/bin/env python3
"""MindfulFleet remote helper: runs on a Pi whose owner typed `sudo mindful-fleet remote on` there.

It asks this Pi's own hub "anything for me?" every few seconds, checks the hub's signature, and does only the
named actions in engine/remote/actions.py. Nothing listens on the Pi, and no command lines are ever accepted.
Standard library only.
    mindful_fleet_remote.py join     make this Pi's secret and ask the hub to let it take part
    mindful_fleet_remote.py run      the service
"""
import json
import os
import socket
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


DOES = {"find-me": find_me}


def do(item):
    """Do one action from a signed answer. Returns its result; never raises."""
    ident = item.get("id") if isinstance(item, dict) else None
    try:
        action, args = actions.checked(item.get("action"), item.get("args"))
        work = DOES[action.name]
    except (AttributeError, KeyError, ValueError):
        return {"id": ident, "ok": False, "text": "This Pi doesn't know that action. Update MindfulFleet on it, then try again."}
    try:
        ok, text = work(args)
    except Exception as error:  # noqa: BLE001 - one failed action never stops the helper
        ok, text = False, f"It didn't work ({type(error).__name__})."
    return {"id": ident, "ok": ok, "text": text}


def ask(hub, device, secret, results):
    """One question to the hub. Returns the actions in its answer, or raises."""
    nonce = signing.new_nonce()
    body, signature = signing.pack(secret, signing.QUESTION, device, nonce, {"results": results})
    answer, headers = post(hub.rstrip("/") + "/api/remote/ask", body,
                           {"X-Fleet-Device": device, "X-Fleet-Nonce": nonce, "X-Fleet-Signature": signature})
    found = signing.unpack(secret, signing.ANSWER, device, nonce, answer, headers.get("X-Fleet-Signature"))
    wanted = found.get("actions")
    return wanted if isinstance(wanted, list) else []


def run(hub, device, secret, sleep=time.sleep, rounds=None):
    results, gap, said = [], POLL_SECONDS, None
    while rounds is None or rounds > 0:
        rounds = None if rounds is None else rounds - 1
        try:
            wanted = ask(hub, device, secret, results)
            results, gap = [], POLL_SECONDS  # The signed answer means the hub has them.
            if said:
                print("Back in touch with the hub.", flush=True)
            said = None
            results = [do(item) for item in wanted]
            if results:
                continue  # Say how it went straight away.
        except (OSError, ValueError) as error:
            waiting = isinstance(error, urllib.error.HTTPError) and error.code == 403
            words = ("Waiting to be allowed: open the dashboard, unlock Remote and allow this Pi." if waiting
                     else f"Ignored the hub's answer: {error}." if isinstance(error, signing.Refused)
                     else f"Can't reach the hub: {error}.")
            if words != said:
                print(words, file=sys.stderr, flush=True)
            said, gap = words, POLL_SECONDS if waiting else min(MAX_POLL_GAP, gap * 2)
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
    run(hub, device, secret)
    return 0


if __name__ == "__main__":
    sys.exit(main())
