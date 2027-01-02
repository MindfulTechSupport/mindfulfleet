#!/usr/bin/env python3
"""Email and phone-push alerts (#48, #58; MindfulFleet Plus): the hub tells you when a computer needs help.

It watches the same plain-English problems the cards show (too hot, fan stopped, offline, low voltage, UPS on battery,
a drive gone read-only, and the rest) and sends one message when a problem has lasted 2 minutes, then "back to normal"
when it clears. The same problem on the same computer is sent again no sooner than 6 hours later, and never more than
20 messages an hour in all, so a bad night can't flood a phone.

Phone push goes through ntfy (the free ntfy app, or your own ntfy server); email through your own mail account's SMTP
server, always encrypted. Both are set at the hub, never on the dashboard, and kept in its settings file that only
root and the hub can read:
    sudo mindful-fleet alerts phone https://ntfy.sh/your-own-hard-to-guess-topic
    sudo mindful-fleet alerts email you@example.com      (asks for the mail server and password)
    sudo mindful-fleet alerts level warn | bad            (bad is the default: only "Needs help now" and offline)
    sudo mindful-fleet alerts test | status | off
Standard library only.
"""
import getpass
import os
import re
import smtplib
import ssl
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path

HOLD_SECONDS = 120
REPEAT_SECONDS = 6 * 3600
MAX_PER_HOUR = 20
TIMEOUT = 20
ENV_FILE = Path("/etc/mindful-fleet/hub.env")
PREFIX = "MINDFUL_FLEET_"
KEYS = ("ALERT_PUSH", "ALERT_SMTP", "ALERT_EMAIL", "ALERT_LEVEL")
_EMAIL = re.compile(r"[^@\s,;<>]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")
TITLES = {"warn": "needs a look", "bad": "needs help now", "offline": "is offline"}


class SetupError(ValueError):
    """Something the owner typed that can't work. The text says what to do."""


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_web = urllib.request.build_opener(NoRedirects)


def check_push_url(url):
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in ("https", "http") or not parsed.hostname or len(parsed.path.strip("/")) < 1 or parsed.query \
            or parsed.username or len(url) > 300:
        raise SetupError("Give the full address of your ntfy topic, such as https://ntfy.sh/a-long-hard-to-guess-name")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1") and not parsed.hostname.endswith(".local") \
            and not re.fullmatch(r"(10|127|192\.168|172\.(1[6-9]|2\d|3[01]))\.[\d.]+", parsed.hostname):
        raise SetupError("Only your own ntfy server at home may use http://. Anything on the internet needs https://.")
    return url


def check_smtp_url(url):
    """smtps://user:password@host:465 (encrypted from the start) or smtp://user:password@host:587 (STARTTLS, required)."""
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in ("smtps", "smtp") or not parsed.hostname or not parsed.username or parsed.password is None:
        raise SetupError("The mail server needs its address, your sign-in name and your password.")
    return url


class Push:
    def __init__(self, url):
        self.url = check_push_url(url)

    def send(self, title, text, urgent):
        request = urllib.request.Request(self.url, data=text.encode(), method="POST", headers={  # noqa: S310 - checked above
            "Title": title.encode("ascii", "replace").decode(), "Priority": "high" if urgent else "default",
            "Tags": "warning" if urgent else "white_check_mark"})
        with _web.open(request, timeout=TIMEOUT) as answer:
            answer.read(1024)


class Email:
    def __init__(self, server, to):
        self.server = urllib.parse.urlparse(check_smtp_url(server))
        if not isinstance(to, str) or not _EMAIL.fullmatch(to):
            raise SetupError("That email address doesn't look right.")
        self.to = to

    def send(self, title, text, urgent):
        message = EmailMessage()
        sender = urllib.parse.unquote(self.server.username)
        message["From"], message["To"], message["Subject"] = sender if "@" in sender else self.to, self.to, title
        if urgent:
            message["X-Priority"] = "1"
        message.set_content(text + "\n\nSent by your MindfulFleet hub. To stop these: sudo mindful-fleet alerts off\n")
        context = ssl.create_default_context()
        host, password = self.server.hostname, urllib.parse.unquote(self.server.password)
        if self.server.scheme == "smtps":
            mail = smtplib.SMTP_SSL(host, self.server.port or 465, timeout=TIMEOUT, context=context)
        else:
            mail = smtplib.SMTP(host, self.server.port or 587, timeout=TIMEOUT)
            mail.starttls(context=context)  # Never sends the password unencrypted: this fails instead.
        with mail:
            mail.login(sender, password)
            mail.send_message(message)


def senders_from(settings):
    """The channels that are set up, from the hub's settings. Returns (senders, problems)."""
    found, problems = [], []
    try:
        if settings.get(PREFIX + "ALERT_PUSH"):
            found.append(Push(settings[PREFIX + "ALERT_PUSH"]))
        if settings.get(PREFIX + "ALERT_SMTP") or settings.get(PREFIX + "ALERT_EMAIL"):
            found.append(Email(settings.get(PREFIX + "ALERT_SMTP"), settings.get(PREFIX + "ALERT_EMAIL")))
    except SetupError as error:
        problems.append(f"Alerts: {error} Fix it with: sudo mindful-fleet alerts")
    return found, problems


def _kind(text):
    """The same problem with different numbers in it ("at 81°C", "at 83°C") counts as one problem."""
    return re.sub(r"\d[\d.,]*", "#", text)


class Alerts:
    def __init__(self, senders, plus=lambda: True, level="bad", clock=time.time, say=print):
        self._senders, self._plus, self._clock, self._say = senders, plus, clock, say
        self._levels = {"warn", "bad", "offline"} if level == "warn" else {"bad", "offline"}
        self._first, self._sent, self._history = {}, {}, []
        self._lock = threading.Lock()
        self._said_free = False

    def check(self, snapshot):
        """Look at every card once. Returns the messages sent, as (title, text)."""
        with self._lock:
            now, sent = self._clock(), []
            showing, away = {}, set()
            for card in snapshot.get("pis", []):
                if not card.get("health", {}).get("online", True):
                    away.add(card["id"])
                for issue in card.get("health", {}).get("issues", []):
                    if issue.get("level") in self._levels:
                        kind = "offline" if issue["level"] == "offline" else _kind(issue["text"])  # "for 5 minutes", then "2 hours"
                        showing[(card["id"], kind)] = (card["hostname"], issue["level"], issue["text"])
            cleared = {}
            for key in [k for k in self._first if k not in showing]:
                if key[0] in away and key[1] != "offline":
                    continue  # Its other problems can't be seen while it's offline, so they haven't cleared.
                del self._first[key]
                if key in self._sent:
                    cleared[key[0]] = self._sent.pop(key)[1]
            for name in cleared.values():  # One message per computer, however many problems cleared.
                sent += self._send(f"{name} is back to normal", "The problem it had has cleared.", False, now)
            for key, (name, level, text) in showing.items():
                self._first.setdefault(key, now)
                last = self._sent.get(key, (None,))[0]
                if now - self._first[key] >= HOLD_SECONDS and (last is None or now - last >= REPEAT_SECONDS):
                    result = self._send(f"{name} {TITLES[level]}", text, True, now)
                    if result:
                        self._sent[key] = (now, name)
                        sent += result
            return sent

    def _send(self, title, text, urgent, now):
        if not self._plus():
            if not self._said_free:
                self._say("Alerts are part of MindfulFleet Plus, so none are sent on the free plan.", flush=True)
                self._said_free = True
            return []
        self._history = [t for t in self._history if now - t < 3600]
        if len(self._history) >= MAX_PER_HOUR:
            return []
        self._history.append(now)
        worked = False
        for sender in self._senders:
            try:
                sender.send(title, text, urgent)
                worked = True
            except (OSError, smtplib.SMTPException, ValueError) as error:
                self._say(f"Couldn't send an alert by {type(sender).__name__.lower()}: {error}", file=sys.stderr, flush=True)
        return [(title, text)] if worked else []


# ---------- setting it up, from `mindful-fleet alerts` ----------

def read_settings(path=ENV_FILE):
    settings = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.partition("=")
            if sep and key.startswith(PREFIX):
                settings[key] = value
    except OSError:
        pass
    return settings


def write_settings(changes, path=ENV_FILE):
    """Change some settings and keep every other line as it was. Readable only by root and the hub, like before."""
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    kept = [line for line in lines if line.partition("=")[0] not in changes]
    kept += [f"{key}={value}" for key, value in changes.items() if value]
    for value in changes.values():
        # systemd reads a trailing backslash as "carry on with the next line", and quotes and spaces change a value too.
        if value and (any(ch in value for ch in "\\\"' ") or not value.isprintable()):
            raise SetupError("That has a character a setting can't hold (a space, a quote or a backslash).")
    info = path.stat() if path.exists() else None
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False, encoding="utf-8") as f:
        f.write("\n".join(kept) + "\n")
    os.chmod(f.name, 0o640)
    if info:
        os.chown(f.name, info.st_uid, info.st_gid)
    os.replace(f.name, path)


def main(argv=None, path=ENV_FILE, ask=input, secret=getpass.getpass):
    argv = sys.argv[1:] if argv is None else argv
    words = "Usage: sudo mindful-fleet alerts phone NTFY-ADDRESS | email YOU@EXAMPLE.COM | level warn|bad | test | status | off"
    try:
        if argv[:1] == ["phone"] and len(argv) == 2:
            write_settings({PREFIX + "ALERT_PUSH": check_push_url(argv[1])}, path)
            print("Phone alerts are set. Subscribe to that same address in the ntfy app, then run: sudo mindful-fleet alerts test")
        elif argv[:1] == ["email"] and len(argv) == 2:
            Email("smtps://x:y@example.com", argv[1])  # Checks the address.
            host = ask("Your mail server (such as smtp.example.com): ").strip()
            port = ask("Its port (465 for SSL/TLS, 587 for STARTTLS) [465]: ").strip() or "465"
            user = ask("Your sign-in name for it (usually your email address): ").strip()
            password = secret("Its password (an app password if your mail has one; it won't show as you type): ")
            if port not in ("465", "587") or not re.fullmatch(r"[A-Za-z0-9.-]{1,190}", host) or not user:
                raise SetupError("That mail server, port or sign-in name doesn't look right. Nothing was changed.")
            scheme = "smtps" if port == "465" else "smtp"
            server = f"{scheme}://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}@{host}:{port}"
            Email(server, argv[1])
            write_settings({PREFIX + "ALERT_SMTP": server, PREFIX + "ALERT_EMAIL": argv[1]}, path)
            print("Email alerts are set. Send one to check: sudo mindful-fleet alerts test")
        elif argv[:1] == ["level"] and len(argv) == 2 and argv[1] in ("warn", "bad"):
            write_settings({PREFIX + "ALERT_LEVEL": argv[1]}, path)
            which = "anything that needs a look." if argv[1] == "warn" else "anything that needs help now, and offline."
            print(f"Alerts now come for {which}")
        elif argv == ["off"]:
            write_settings(dict.fromkeys(PREFIX + k for k in KEYS), path)
            print("Alerts are off, and the phone and email settings are deleted.")
        elif argv == ["status"]:
            settings = read_settings(path)
            push, mail = settings.get(PREFIX + "ALERT_PUSH"), settings.get(PREFIX + "ALERT_EMAIL")
            print(f"Phone: {'on' if push else 'off'}. Email: {mail or 'off'}. Level: {settings.get(PREFIX + 'ALERT_LEVEL') or 'bad'}.")
        elif argv == ["test"]:
            senders, problems = senders_from(read_settings(path))
            for problem in problems:
                print(problem, file=sys.stderr)
            if not senders:
                print("No alerts are set up yet. " + words, file=sys.stderr)
                return 1
            failed = 0
            for sender in senders:
                try:
                    sender.send("MindfulFleet test", "This is a test alert from your hub. If you can read it, alerts work.", False)
                    print(f"Sent a test by {type(sender).__name__.lower()}.")
                except (OSError, smtplib.SMTPException, ValueError) as error:
                    failed = 1
                    print(f"The {type(sender).__name__.lower()} test didn't go through: {error}", file=sys.stderr)
            return failed
        else:
            print(words, file=sys.stderr)
            return 2
    except SetupError as error:
        print(f"{error} Nothing was changed.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
