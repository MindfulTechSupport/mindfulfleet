"""Email and phone-push alerts (#48, #58; Plus): when a message goes, when it doesn't, and setting it up at the hub."""
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "hub")]
import alerts  # noqa: E402


def card(name, *issues, online=True):
    return {"id": f"id-{name}", "hostname": name,
            "health": {"online": online, "issues": [{"level": level, "text": text} for level, text in issues]}}


class Catcher:
    def __init__(self, fails=False):
        self.got, self.fails = [], fails

    def send(self, title, text, urgent):
        if self.fails:
            raise OSError("no network")
        self.got.append((title, text, urgent))


class WhenTests(unittest.TestCase):
    def setUp(self):
        self.now, self.said, self.phone = [1000.0], [], Catcher()
        self.plus = [True]
        self.alerts = alerts.Alerts([self.phone], plus=lambda: self.plus[0], clock=lambda: self.now[0],
                                    say=lambda *a, **k: self.said.append(a[0]))

    def look(self, *cards, wait=30):
        self.now[0] += wait
        return self.alerts.check({"pis": list(cards)})

    def test_a_problem_has_to_last_two_minutes_then_goes_once(self):
        hot = card("pi-5", ("bad", "It's overheating at 81°C."))
        self.assertEqual(self.look(hot, wait=0), [])
        self.assertEqual(self.look(hot, wait=alerts.HOLD_SECONDS - 1), [])
        self.assertEqual(self.look(hot, wait=1), [("pi-5 needs help now", "It's overheating at 81°C.")])
        self.assertEqual(self.look(card("pi-5", ("bad", "It's overheating at 83°C."))), [])  # The same problem.
        self.assertEqual(self.look(hot, wait=alerts.REPEAT_SECONDS), [("pi-5 needs help now", "It's overheating at 81°C.")])
        self.assertEqual(self.look(card("pi-5")), [("pi-5 is back to normal", "The problem it had has cleared.")])
        self.assertEqual(self.phone.got[-1][2], False)

    def test_a_blip_sends_nothing(self):
        self.look(card("pi-5", ("bad", "It's overheating at 81°C.")), wait=0)
        self.assertEqual(self.look(card("pi-5"), wait=60), [])
        self.assertEqual(self.phone.got, [])

    def test_offline_stays_one_problem_and_never_fakes_back_to_normal(self):
        self.look(card("pi-5", ("bad", "Its UPS battery is low.")), wait=0)
        self.look(card("pi-5", ("bad", "Its UPS battery is low.")), wait=alerts.HOLD_SECONDS)
        sent = self.look(card("pi-5", ("offline", "Hasn't checked in for 60 seconds."), online=False))
        self.assertEqual(sent, [])  # Not "back to normal": its battery problem just can't be seen.
        self.look(card("pi-5", ("offline", "Hasn't checked in for 3 minutes."), online=False), wait=alerts.HOLD_SECONDS)
        self.assertEqual([g[0] for g in self.phone.got], ["pi-5 needs help now", "pi-5 is offline"])
        self.assertEqual(self.look(card("pi-5", ("offline", "Hasn't checked in for 2 hours."), online=False)), [])

    def test_only_needs_help_now_and_offline_unless_asked_for_more(self):
        warm = card("pi-5", ("warn", "It's running warm at 72°C."))
        self.look(warm, wait=0)
        self.assertEqual(self.look(warm, wait=alerts.HOLD_SECONDS), [])
        everything = alerts.Alerts([self.phone], level="warn", clock=lambda: self.now[0])
        everything.check({"pis": [warm]})
        self.now[0] += alerts.HOLD_SECONDS
        self.assertEqual(everything.check({"pis": [warm]}), [("pi-5 needs a look", "It's running warm at 72°C.")])

    def test_never_more_than_twenty_an_hour(self):
        fleet = [card(f"pi-{n}", ("bad", "Its power supply isn't keeping up right now.")) for n in range(30)]
        self.look(*fleet, wait=0)
        self.assertEqual(len(self.look(*fleet, wait=alerts.HOLD_SECONDS)), alerts.MAX_PER_HOUR)
        self.assertEqual(len(self.look(*fleet, wait=3600)), 10)

    def test_nothing_on_the_free_plan_and_it_says_so_once(self):
        self.plus[0] = False
        hot = card("pi-5", ("bad", "It's overheating at 81°C."))
        self.look(hot, wait=0)
        self.look(hot, wait=alerts.HOLD_SECONDS)
        self.look(hot)
        self.assertEqual(self.phone.got, [])
        self.assertEqual(len(self.said), 1)
        self.assertIn("MindfulFleet Plus", self.said[0])

    def test_a_failed_send_is_tried_again(self):
        self.phone.fails = True
        hot = card("pi-5", ("bad", "It's overheating at 81°C."))
        self.look(hot, wait=0)
        self.assertEqual(self.look(hot, wait=alerts.HOLD_SECONDS), [])
        self.assertIn("no network", self.said[-1])
        self.phone.fails = False
        self.assertEqual(len(self.look(hot)), 1)


class ChannelTests(unittest.TestCase):
    def test_push_goes_to_the_topic_with_a_title_and_priority(self):
        with mock.patch.object(alerts._web, "open") as opened:
            alerts.Push("https://ntfy.example.com/a-hard-to-guess-topic").send("pi-5 needs help now", "Too hot.", True)
        request = opened.call_args.args[0]
        self.assertEqual((request.full_url, request.data, request.get_header("Title"), request.get_header("Priority")),
                         ("https://ntfy.example.com/a-hard-to-guess-topic", b"Too hot.", "pi-5 needs help now", "high"))

    def test_push_addresses_that_cant_work_or_leak_are_refused(self):
        for bad in ("ntfy.sh/topic", "https://ntfy.sh/", "http://ntfy.sh/topic", "https://user:pw@ntfy.sh/topic",
                    "https://ntfy.sh/topic?x=1", "file:///etc/passwd", None):
            with self.subTest(bad=bad), self.assertRaises(alerts.SetupError):
                alerts.check_push_url(bad)
        self.assertTrue(alerts.check_push_url("http://192.168.1.20/fleet"))  # Your own server at home.

    def test_email_is_always_encrypted_before_the_password_goes(self):
        steps = []
        fake = mock.MagicMock()
        fake.return_value.__enter__.return_value = fake.return_value
        fake.return_value.starttls.side_effect = lambda **k: steps.append("starttls")
        fake.return_value.login.side_effect = lambda *a: steps.append(("login", a))
        with mock.patch.object(alerts.smtplib, "SMTP", fake):
            alerts.Email("smtp://me%40example.com:p%40ss@smtp.example.com:587", "me@example.com").send("t", "x", True)
        self.assertEqual(steps, ["starttls", ("login", ("me@example.com", "p@ss"))])
        with mock.patch.object(alerts.smtplib, "SMTP_SSL") as ssl_mail:
            alerts.Email("smtps://me%40example.com:pw@smtp.example.com", "me@example.com").send("t", "x", False)
        self.assertEqual(ssl_mail.call_args.args[:2], ("smtp.example.com", 465))
        for server, to in (("smtp://smtp.example.com", "me@example.com"), ("smtps://a:b@smtp.example.com", "not an address"),
                           ("http://a:b@example.com", "me@example.com")):
            with self.subTest(server=server), self.assertRaises(alerts.SetupError):
                alerts.Email(server, to)

    def test_settings_make_the_channels(self):
        found, problems = alerts.senders_from({"MINDFUL_FLEET_ALERT_PUSH": "https://ntfy.sh/long-topic-name"})
        self.assertEqual(([type(s).__name__ for s in found], problems), (["Push"], []))
        found, problems = alerts.senders_from({"MINDFUL_FLEET_ALERT_EMAIL": "me@example.com"})
        self.assertEqual(found, [])
        self.assertIn("sudo mindful-fleet alerts", problems[0])


class SetupTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.env = Path(folder.name) / "hub.env"
        self.env.write_text("MINDFUL_FLEET_TOKEN=example-token\nMINDFUL_FLEET_ALLOWED_HOSTS=fleet.example.com\n")
        self.env.chmod(0o640)

    def run_it(self, *argv, answers=(), password="app password"):
        given = iter(answers)
        with mock.patch("builtins.print"):
            return alerts.main(list(argv), self.env, ask=lambda _: next(given), secret=lambda _: password)

    def test_phone_email_level_and_off_keep_every_other_setting(self):
        self.assertEqual(self.run_it("phone", "https://ntfy.sh/long-topic-name"), 0)
        self.assertEqual(self.run_it("email", "me@example.com", answers=("smtp.example.com", "", "me@example.com")), 0)
        self.assertEqual(self.run_it("level", "warn"), 0)
        settings = alerts.read_settings(self.env)
        self.assertEqual(settings["MINDFUL_FLEET_TOKEN"], "example-token")
        self.assertEqual(settings["MINDFUL_FLEET_ALERT_SMTP"], "smtps://me%40example.com:app%20password@smtp.example.com:465")
        self.assertEqual((settings["MINDFUL_FLEET_ALERT_EMAIL"], settings["MINDFUL_FLEET_ALERT_LEVEL"]), ("me@example.com", "warn"))
        self.assertEqual(stat.S_IMODE(self.env.stat().st_mode), 0o640)
        self.assertEqual(self.run_it("off"), 0)
        self.assertEqual(sorted(alerts.read_settings(self.env)), ["MINDFUL_FLEET_ALLOWED_HOSTS", "MINDFUL_FLEET_TOKEN"])

    def test_mistakes_change_nothing(self):
        before = self.env.read_text()
        for argv, answers in ((("phone", "http://ntfy.sh/x"), ()), (("email", "nobody"), ()),
                              (("email", "me@example.com"), ("smtp.example.com; rm", "465", "me")),
                              (("email", "me@example.com"), ("smtp.example.com", "25", "me")), (("level", "all"), ()), (("x",), ())):
            with self.subTest(argv=argv):
                self.assertNotEqual(self.run_it(*argv, answers=answers), 0)
        self.assertEqual(self.env.read_text(), before)
        self.assertEqual(self.run_it("phone", "https://ntfy.sh/line\nMINDFUL_FLEET_TOKEN=x"), 1)
        for spill in ("https://ntfy.sh/topic\\", 'https://ntfy.sh/to"pic', "https://ntfy.sh/to pic"):
            with self.subTest(spill=spill):  # A trailing backslash would swallow the next setting, such as the mail password.
                self.assertEqual(self.run_it("phone", spill), 1)
        self.assertEqual(self.env.read_text(), before)

    def test_test_needs_something_set_up(self):
        self.assertEqual(self.run_it("test"), 1)
        self.run_it("phone", "https://ntfy.sh/long-topic-name")
        with mock.patch.object(alerts.Push, "send") as sent:
            self.assertEqual(self.run_it("test"), 0)
        self.assertEqual(sent.call_args.args[0], "MindfulFleet test")

    def test_the_command_runs_the_installed_copy_and_restarts_the_hub_only_on_a_change(self):
        command = (ROOT / "install" / "mindful-fleet").read_text()
        block = command[command.index("  alerts)"):command.index("  remote)")]
        self.assertIn("/opt/mindful-fleet/hub/alerts.py", block)
        self.assertIn("case \"${2:-}\" in phone|email|level|off) systemctl try-restart mindful-fleet-hub.service", block)
        done = subprocess.run([sys.executable, "-I", str(ROOT / "hub" / "alerts.py"), "nonsense"], cwd="/", capture_output=True,
                              text=True, timeout=30)
        self.assertEqual(done.returncode, 2)
        self.assertIn("Usage: sudo mindful-fleet alerts", done.stderr)


if __name__ == "__main__":
    unittest.main()
