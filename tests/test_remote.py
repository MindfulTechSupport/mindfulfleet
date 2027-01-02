"""Remote actions, the safety layer (doc 16 step 3): signatures, the timed unlock, allowing a Pi, and every way in that must fail."""
import http.client
import json
import re
import stat
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "hub"), str(ROOT / "reporter"), str(ROOT / "tools")]
import auth  # noqa: E402
import mindful_fleet_hub as hub  # noqa: E402
import mindful_fleet_remote as helper  # noqa: E402
import remote  # noqa: E402

from engine.remote import actions, signing  # noqa: E402

PI, OTHER = "abcdef0123456789", "0123456789abcdef"
PASSWORD = "a long example password"
TOKEN = "example-token"


class SigningTests(unittest.TestCase):
    def setUp(self):
        self.secret, self.nonce = signing.new_secret(), signing.new_nonce()
        self.body, self.signature = signing.pack(self.secret, signing.ANSWER, PI, self.nonce, {"actions": []})

    def open(self, **change):
        given = {"secret": self.secret, "direction": signing.ANSWER, "device": PI, "nonce": self.nonce, "body": self.body,
                 "signature": self.signature, **change}
        return signing.unpack(**given)

    def test_a_genuine_message_opens(self):
        self.assertEqual(self.open(), {"actions": []})

    def test_anything_changed_is_refused(self):
        for change in ({"secret": signing.new_secret()}, {"direction": signing.QUESTION}, {"device": OTHER}, {"nonce": signing.new_nonce()},
                       {"body": self.body + b" "}, {"signature": "0" * 64}, {"signature": ""}, {"signature": None}, {"signature": "é"},
                       {"nonce": "x"}, {"device": None}, {"nonce": None}, {"body": b"x" * (signing.MAX_MESSAGE_BYTES + 1)}):
            with self.subTest(change=str(change)[:60]), self.assertRaises(signing.Refused):
                self.open(**change)

    def test_contents_are_never_read_before_the_signature_is_checked(self):
        with mock.patch.object(signing.json, "loads") as loads, self.assertRaises(signing.Refused):
            self.open(signature="0" * 64)
        loads.assert_not_called()

    def test_pairing_code_is_steady_and_six_digits(self):
        self.assertRegex(signing.pairing_code(self.secret), r"^\d{3} \d{3}$")
        first = signing.pairing_code(self.secret)
        self.assertEqual(signing.pairing_code(self.secret), first)

    def test_only_named_actions(self):
        self.assertEqual(actions.checked("find-me")[1], {})
        for name, args in (("rm -rf /", {}), ("find-me", {"extra": "x"}), ("find-me", []), (None, {}), (["find-me"], {})):
            with self.subTest(name=name), self.assertRaises(ValueError):
                actions.checked(name, args)
        self.assertEqual(set(helper.DOES), set(actions.ACTIONS))
        self.assertTrue(actions.ONE_AT_A_TIME <= set(actions.ACTIONS))


class UnlockTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.now = [1000.0]
        self.auth = auth.Auth(Path(folder.name) / "password.json", clock=lambda: self.now[0], iterations=1000)
        self.auth.set_password(PASSWORD)
        self.session = self.auth.sign_in(PASSWORD, "192.0.2.1")[0]

    def test_unlocks_for_15_minutes_in_one_browser(self):
        self.assertEqual(self.auth.unlocked_seconds(self.session), 0)
        self.assertEqual(self.auth.unlock(self.session, PASSWORD, "192.0.2.1"), 0)
        self.assertEqual(self.auth.unlocked_seconds(self.session), 900)
        self.assertEqual(self.auth.unlocked_seconds(self.auth.sign_in(PASSWORD, "192.0.2.1")[0]), 0)
        self.now[0] += 901
        self.assertEqual(self.auth.unlocked_seconds(self.session), 0)

    def test_a_wrong_password_or_no_session_never_unlocks(self):
        self.assertIsNone(self.auth.unlock(self.session, "wrong password", "192.0.2.1"))
        self.assertIsNone(self.auth.unlock("made-up", PASSWORD, "192.0.2.1"))
        self.assertIsNone(self.auth.unlock(None, PASSWORD, "192.0.2.1"))
        self.assertEqual(self.auth.unlocked_seconds(self.session), 0)

    def test_guessing_is_slowed_down(self):
        for _ in range(auth.FREE_TRIES):
            self.auth.unlock(self.session, "wrong password", "192.0.2.1")
        self.assertGreater(self.auth.unlock(self.session, PASSWORD, "192.0.2.1"), 0)

    def test_sign_out_lock_and_a_new_password_all_lock_it(self):
        for lock in (lambda: self.auth.lock(self.session), lambda: self.auth.sign_out(self.session),
                     lambda: self.auth.change(PASSWORD, "another long password", "192.0.2.1")):
            self.auth.unlock(self.session, PASSWORD, "192.0.2.1")
            self.assertGreater(self.auth.unlocked_seconds(self.session), 0)
            lock()
            self.assertEqual(self.auth.unlocked_seconds(self.session), 0)
            self.session = self.auth.sign_in(PASSWORD, "192.0.2.1")[0]

    def test_no_password_never_unlocks(self):
        open_hub = auth.Auth(None)
        self.assertIsNone(open_hub.unlock("x", "", "192.0.2.1"))
        self.assertEqual(open_hub.unlocked_seconds("x"), 0)


class HubCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.now = [1_000_000.0]
        self.fleet = hub.Fleet()
        for device, name in ((PI, "test-pi"), (OTHER, "other-pi")):
            self.fleet.record(hub.clean_report({**hub.demo_report(name, 50), "id": device, "hostname": name}))
        self.auth = auth.Auth(self.folder / "password.json", iterations=1000)
        self.auth.set_password(PASSWORD)
        self.start()

    def start(self):
        self.remote = remote.Remote(self.folder, clock=lambda: self.now[0])
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(self.fleet, TOKEN, passwords=self.auth, remote=self.remote))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port, self.hub_url, self.cookie = server.server_port, f"http://127.0.0.1:{server.server_port}", None

    def call(self, path, body=None, headers=None, method=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(connection.close)
        given = {"Content-Type": "application/json", **({"Cookie": self.cookie} if self.cookie else {}), **(headers or {})}
        data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
        connection.request(method or ("GET" if data is None else "POST"), path, data, given)
        answer = connection.getresponse()
        text = answer.read()
        if answer.getheader("Set-Cookie"):
            self.cookie = answer.getheader("Set-Cookie").split(";")[0]
        return answer.status, json.loads(text)

    def sign_in(self, unlock=True):
        self.assertEqual(self.call("/api/sign-in", {"password": PASSWORD})[0], 200)
        if unlock:
            self.assertEqual(self.call("/api/remote/unlock", {"password": PASSWORD}), (200, {"unlocked": mock.ANY}))

    def pair(self, device=PI):
        secret = signing.new_secret()
        self.assertEqual(self.remote.ask_to_join(device, "test-pi", secret), "waiting")
        self.remote.allow(device, signing.pairing_code(secret))
        return secret

    def states(self):
        return [entry["state"] for entry in self.remote.status()["log"]]


class WholeRouteTests(HubCase):
    def test_from_remote_on_to_done(self):
        """The real helper, over real HTTP: join, allow on the dashboard, press Find me, see the result."""
        with mock.patch.object(helper, "SECRET_FILE", self.folder / "remote.key"), mock.patch("builtins.print") as said:
            self.assertEqual(helper.join(self.hub_url, TOKEN, PI, "test-pi"), 0)
        secret = helper.load_secret(self.folder / "remote.key")
        self.assertEqual(stat.S_IMODE((self.folder / "remote.key").stat().st_mode), 0o600)
        self.sign_in()
        waiting = self.call("/api/remote")[1]["waiting"]
        self.assertEqual(waiting, [{"id": PI, "name": "test-pi", "code": signing.pairing_code(secret)}])
        self.assertIn(waiting[0]["code"], said.call_args_list[0].args[0])  # The same code on the Pi's own screen.
        with self.assertRaises(OSError):
            helper.ask(self.hub_url, PI, secret, [])  # Not allowed yet.
        self.assertEqual(self.call("/api/remote/allow", {"id": PI, "code": waiting[0]["code"]})[0], 200)
        self.assertEqual(self.call("/api/remote/do", {"ids": [PI], "action": "find-me"})[0], 200)
        with mock.patch.dict(helper.DOES, {"find-me": lambda args: (True, "Blinked.")}):
            helper.run(self.hub_url, PI, secret, sleep=lambda s: None, rounds=2)
        entry = self.call("/api/remote")[1]["log"][0]
        self.assertEqual((entry["name"], entry["action"], entry["state"], entry["text"]), ("test-pi", "find-me", "done", "Blinked."))
        self.assertEqual(helper.ask(self.hub_url, PI, secret, []), [])  # Done once, never handed out again.

    def test_secrets_never_reach_the_dashboard_and_stay_private_on_disk(self):
        secret = self.pair()
        waiting = signing.new_secret()
        self.remote.ask_to_join(OTHER, "other-pi", waiting)
        self.sign_in()
        shown = json.dumps(self.call("/api/remote")[1])
        self.assertNotIn(secret, shown)
        self.assertNotIn(waiting, shown)
        self.assertEqual(stat.S_IMODE((self.folder / "remote.json").stat().st_mode), 0o600)


class WaysInThatMustFailTests(HubCase):
    def test_dashboard_calls_need_sign_in_and_then_the_unlock(self):
        self.pair()
        calls = (("/api/remote/do", {"ids": [PI], "action": "find-me"}), ("/api/remote/allow", {"id": OTHER, "code": "123 456"}),
                 ("/api/remote/forget", {"id": PI}))
        for path, body in calls:
            self.assertEqual(self.call(path, body)[0], 401, path)
        self.assertEqual(self.call("/api/remote")[0], 401)
        self.sign_in(unlock=False)
        for path, body in calls:
            status, answer = self.call(path, body)
            self.assertEqual((status, answer.get("locked")), (403, True), path)
        self.assertEqual(self.call("/api/remote/unlock", {"password": "wrong password"})[0], 403)
        self.assertEqual(self.states(), [])
        self.assertEqual(self.remote.status()["on"], [PI])

    def test_another_website_cant_press_buttons(self):
        self.pair()
        self.sign_in()
        self.assertEqual(self.call("/api/remote/do", {"ids": [PI], "action": "find-me"}, {"Origin": "http://evil.example"})[0], 404)
        self.assertEqual(self.states(), [])

    def test_no_dashboard_password_means_no_remote(self):
        secret = self.pair()
        (self.folder / "password.json").unlink()
        self.assertEqual(self.call("/api/remote")[0], 409)
        self.assertEqual(self.call("/api/remote/do", {"ids": [PI], "action": "find-me"})[0], 409)
        with self.assertRaises(OSError):
            helper.ask(self.hub_url, PI, secret, [])

    def ask(self, secret, device=PI, nonce=None, signed_as=None):
        nonce = nonce or signing.new_nonce()
        body, signature = signing.pack(secret, signing.QUESTION, signed_as or device, nonce, {"results": []})
        return self.call("/api/remote/ask", body, {"X-Fleet-Device": device, "X-Fleet-Nonce": nonce, "X-Fleet-Signature": signature})

    def test_made_up_borrowed_and_copied_questions_get_nothing(self):
        secret, other = self.pair(), self.pair(OTHER)
        self.sign_in()
        self.call("/api/remote/do", {"ids": [PI], "action": "find-me"})
        refused = (403, {"error": "refused"})
        self.assertEqual(self.ask(signing.new_secret()), refused)
        self.assertEqual(self.ask(other), refused)  # One Pi can't collect another's work.
        self.assertEqual(self.ask(other, signed_as=OTHER), refused)
        self.assertEqual(self.ask(secret, device="f" * 16), refused)
        self.assertEqual(self.call("/api/remote/ask", b"{}"), refused)
        self.assertEqual(self.states(), ["waiting"])  # Still there for the real Pi.
        nonce = signing.new_nonce()
        self.assertEqual(len(self.ask(secret, nonce=nonce)[1]["actions"]), 1)
        self.assertEqual(self.ask(secret, nonce=nonce), refused)

    def test_the_pi_ignores_a_forged_or_older_answer(self):
        secret = signing.new_secret()
        order = {"actions": [{"id": "1", "action": "find-me", "args": {}}]}
        old = signing.pack(secret, signing.ANSWER, PI, signing.new_nonce(), order)  # Genuine once, for another question.
        forged = signing.pack(signing.new_secret(), signing.ANSWER, PI, signing.new_nonce(), order)
        for body, signature in (old, forged, (old[0], None)):
            work = mock.Mock(return_value=(True, ""))
            with mock.patch.object(helper, "post", return_value=(body, {"X-Fleet-Signature": signature})), \
                    mock.patch.dict(helper.DOES, {"find-me": work}), mock.patch("builtins.print"):
                helper.run("http://192.0.2.1:8742", PI, secret, sleep=lambda s: None, rounds=1)
            work.assert_not_called()

    def test_one_pi_cant_report_anothers_result(self):
        self.pair()
        other = self.pair(OTHER)
        entry = self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")[0]
        helper.ask(self.hub_url, OTHER, other, [{"id": entry["id"], "ok": True, "text": "fake"}])
        self.assertEqual(self.states(), ["waiting"])

    def test_joining_needs_the_token_a_known_pi_and_the_owners_ok(self):
        body = json.dumps({"id": PI, "secret": signing.new_secret()}).encode()
        good = {"Authorization": f"Bearer {TOKEN}"}
        self.assertEqual(self.call("/api/remote/join", body)[0], 401)
        self.assertEqual(self.call("/api/remote/join", body, {**good, "Origin": "http://evil.example"})[0], 400)
        self.assertEqual(self.call("/api/remote/join", body.replace(PI.encode(), b"f" * 16), good)[0], 409)
        for bad in (b"[]", b"{}", b"nope", b'{"id": [], "secret": 1}', body.replace(b'"secret": "', b'"secret": "zz')):
            self.assertEqual(self.call("/api/remote/join", bad, good)[0], 400, bad[:30])
        self.assertEqual(self.call("/api/remote/join", body, good), (200, {"state": "waiting"}))
        self.assertEqual(self.remote.status()["on"], [])

    def test_a_request_swapped_in_after_the_owner_looked_is_refused(self):
        real, fake = signing.new_secret(), signing.new_secret()
        self.remote.ask_to_join(PI, "test-pi", real)
        self.remote.ask_to_join(PI, "test-pi", fake)  # Arrives while the owner reads the first code.
        with self.assertRaises(remote.RemoteError):
            self.remote.allow(PI, signing.pairing_code(real))
        self.assertEqual(self.remote.status()["on"], [])

    def test_a_new_request_doesnt_cut_off_a_pi_thats_on(self):
        secret = self.pair()
        self.remote.ask_to_join(PI, "test-pi", signing.new_secret())
        self.assertEqual(helper.ask(self.hub_url, PI, secret, []), [])

    def test_requests_run_out_and_forgetting_a_pi_drops_its_work(self):
        late = signing.new_secret()
        self.remote.ask_to_join(OTHER, "other-pi", late)
        self.now[0] += remote.PENDING_SECONDS + 1
        self.assertEqual(self.remote.status()["waiting"], [])
        with self.assertRaises(remote.RemoteError):
            self.remote.allow(OTHER, signing.pairing_code(late))
        secret = self.pair()
        self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")
        self.remote.forget(PI)
        self.assertEqual(self.states(), ["dropped"])
        with self.assertRaises(OSError):
            helper.ask(self.hub_url, PI, secret, [])

    def test_odd_requests_are_refused_plainly(self):
        self.pair()
        self.sign_in()
        for body in ({"ids": [PI], "action": "reboot; rm -rf /"}, {"ids": [], "action": "find-me"}, {"ids": PI, "action": "find-me"},
                     {"ids": [[]], "action": "find-me"}, {"ids": [PI, PI], "action": "find-me"},
                     {"ids": [PI], "action": "find-me", "args": {"x": "y"}}):
            with self.subTest(body=body):
                self.assertEqual(self.call("/api/remote/do", body)[0], 400)
        for path in ("/api/remote/allow", "/api/remote/forget"):
            self.assertIn(self.call(path, {"id": [], "code": {}})[0], (400, 409), path)
        self.assertEqual(self.call("/api/remote/do", {"ids": [OTHER], "action": "find-me"})[0], 409)
        self.assertEqual(self.states(), [])


class LateAndBrokenTests(HubCase):
    def test_a_pi_that_was_away_never_does_old_work(self):
        secret = self.pair()
        self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")
        self.now[0] += remote.PICKUP_SECONDS + 1
        self.assertEqual(helper.ask(self.hub_url, PI, secret, []), [])
        self.assertEqual(self.states(), ["missed"])

    def test_a_restarted_hub_forgets_the_queue_but_not_the_pis(self):
        secret = self.pair()
        self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")
        self.start()
        self.assertEqual(self.states(), ["lost"])
        self.assertEqual(helper.ask(self.hub_url, PI, secret, []), [])

    def test_a_damaged_file_locks_remote_and_says_so(self):
        for text in ("{oops", "[]", '{"devices": {"abcdef0123456789": "short"}}'):
            (self.folder / "remote.json").write_text(text)
            self.start()
            self.sign_in()
            self.assertIn("remote.json", self.call("/api/remote")[1]["problem"])
            self.assertEqual(self.call("/api/remote/do", {"ids": [PI], "action": "find-me"})[0], 503)
            self.assertEqual((self.folder / "remote.json").read_text(), text)  # Left for the owner, never overwritten.

    def test_a_failed_save_changes_nothing(self):
        secret = signing.new_secret()
        self.remote.ask_to_join(PI, "test-pi", secret)
        with mock.patch.object(remote, "_write", side_effect=OSError), self.assertRaises(OSError):
            self.remote.allow(PI, signing.pairing_code(secret))
        self.assertEqual(self.remote.status()["on"], [])

    def test_the_log_is_kept_90_days(self):
        self.pair()
        self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")
        self.now[0] += remote.LOG_SECONDS + 1
        self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")
        self.assertEqual(len(json.loads((self.folder / "remote-log.json").read_text())), 1)


class OnePiFirstTests(HubCase):
    """An action for every Pi that changes something goes to one Pi first; the rest follow only once it has worked."""

    def setUp(self):
        super().setUp()
        self.secrets = {PI: self.pair(PI), OTHER: self.pair(OTHER)}

    def result(self, device, entry, ok):
        self.remote.answer(device, *self.question(device, [{"id": entry["id"], "ok": ok, "text": "x"}]))

    def question(self, device, results):
        nonce = signing.new_nonce()
        body, signature = signing.pack(self.secrets[device], signing.QUESTION, device, nonce, {"results": results})
        return nonce, body, signature

    def handed(self, device):
        nonce, body, signature = self.question(device, [])
        answer, _ = self.remote.answer(device, nonce, body, signature)
        return [item["action"] for item in json.loads(answer)["actions"]]

    def test_the_rest_wait_for_the_first_then_follow(self):
        first, rest = self.remote.request([PI, OTHER], "restart-miner", {}, {}, "192.0.2.1")
        self.assertEqual((first["state"], rest["state"]), ("waiting", "held"))
        self.assertEqual(self.handed(OTHER), [])
        self.assertEqual(self.handed(PI), ["restart-miner"])
        self.assertEqual(self.handed(OTHER), [])  # Still waiting: the first hasn't said how it went.
        self.result(PI, first, True)
        self.assertEqual(self.handed(OTHER), ["restart-miner"])

    def test_if_the_first_doesnt_manage_it_the_rest_are_left_alone(self):
        for ending in ("failed", "missed", "unknown", "forgotten"):
            with self.subTest(ending=ending):
                if ending == "forgotten":
                    self.secrets[PI] = self.pair(PI)
                first, rest = self.remote.request([PI, OTHER], "cpu-speed", {"to": "2.0 GHz"}, {}, "192.0.2.1")
                if ending == "failed":
                    self.handed(PI)
                    self.result(PI, first, False)
                elif ending == "missed":
                    self.now[0] += remote.PICKUP_SECONDS + 1
                elif ending == "unknown":
                    self.handed(PI)
                    self.now[0] += remote.RESULT_SECONDS + 1
                else:
                    self.remote.forget(PI)
                entry = next(e for e in self.remote.status()["log"] if e["id"] == rest["id"])
                self.assertEqual((entry["state"], entry["text"]), ("dropped", remote.FIRST_FAILED))
                self.assertEqual(self.handed(OTHER), [])
                if ending == "unknown":
                    self.result(PI, first, True)  # A late "it worked" doesn't start the others after all.
                    self.assertEqual(self.handed(OTHER), [])

    def test_a_look_only_action_goes_to_every_pi_at_once(self):
        self.remote.request([PI, OTHER], "find-me", {}, {}, "192.0.2.1")
        self.assertEqual((self.handed(PI), self.handed(OTHER)), (["find-me"], ["find-me"]))

    def test_anything_that_acts_after_answering_goes_to_one_pi_at_a_time(self):
        """Its "done" only means "about to", so it can never be what lets the next Pi go (the review's first finding)."""
        self.sign_in()
        for name in ("reboot", "shut-down", "restart-wifi", "update-now"):
            with self.subTest(name=name):
                self.assertEqual(self.call("/api/remote/do", {"ids": [PI, OTHER], "action": name})[0], 400)
        self.assertEqual(self.states(), [])
        self.assertEqual({a["name"] for a in self.call("/api/remote")[1]["actions"] if not a["all"]},
                         {"reboot", "shut-down", "restart-wifi", "update-now"})

    def test_a_late_wasnt_done_corrects_the_log(self):
        entry = self.remote.request([PI], "reboot", {}, {}, "192.0.2.1")[0]
        self.handed(PI)
        self.result(PI, entry, True)
        self.result(PI, entry, False)  # The Pi couldn't reach the hub in time, so it didn't restart after all.
        self.assertEqual(self.states(), ["failed"])
        other = self.remote.request([PI], "find-me", {}, {}, "192.0.2.1")[0]
        self.handed(PI)
        self.result(PI, other, True)
        self.result(PI, other, False)  # Anything else stays as first reported.
        self.assertEqual(self.states()[0], "done")

    def test_a_restarted_hub_never_sends_held_work(self):
        self.remote.request([PI, OTHER], "restart-miner", {}, {}, "192.0.2.1")
        self.start()
        self.assertEqual(self.states(), ["lost", "lost"])
        self.assertEqual(self.handed(OTHER), [])


class LogResultTests(unittest.TestCase):
    def test_only_a_log_keeps_its_line_breaks_and_length(self):
        self.assertEqual(remote.clean_text("show-log", "line one\nline two\x1b[31m\n"), "line one\nline two[31m\n")
        kept = remote.clean_text("show-log", "old\n" + "x" * 5000)
        self.assertEqual(kept, "x" * actions.RESULT_LIMITS["show-log"])  # The newest part of the log.
        self.assertEqual(remote.clean_text("find-me", "one\ntwo" + "y" * 900), ("onetwo" + "y" * 900)[:actions.RESULT_LIMIT - 1])
        self.assertEqual(remote.clean_text("show-log", None), "")

    def test_show_log_takes_only_its_own_choices(self):
        self.assertEqual(actions.checked("show-log", {"of": "miner"})[1], {"of": "miner"})
        for args in ({}, {"of": "ssh"}, {"of": "miner", "lines": "9"}, {"of": ["miner"]}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                actions.checked("show-log", args)


class HelperTests(unittest.TestCase):
    def light(self, name, trigger):
        folder = Path(tempfile.mkdtemp())
        (folder / name).mkdir()
        (folder / name / "trigger").write_text(trigger)
        return folder

    def test_find_me_blinks_then_puts_the_light_back(self):
        for name in ("ACT", "led0"):
            leds = self.light(name, "none timer [mmc0] heartbeat\n")
            during, trigger = [], leds / name / "trigger"
            with mock.patch.object(helper, "LEDS", leds):
                ok, _ = helper.find_me({}, sleep=lambda s, seen=during, t=trigger: seen.append(t.read_text()))
            self.assertEqual((ok, during, (leds / name / "trigger").read_text()), (True, ["timer"], "mmc0"))

    def test_a_failing_or_unknown_action_is_reported_not_fatal(self):
        def breaks(_args):
            raise ValueError("inside the action")
        with mock.patch.dict(helper.DOES, {"find-me": breaks}):
            self.assertEqual(helper.do({"id": "1", "action": "find-me", "args": {}})[0]["text"], "It didn't work (ValueError).")
        for item in ({"id": "1", "action": "format-disk", "args": {}}, {}, None, "x"):
            self.assertFalse(helper.do(item)[0]["ok"])

    def going(self, name, minutes_late=0):
        """Runs the helper's loop with a pretend hub. Returns (systemctl calls, results the hub got)."""
        secret, now, heard, calls = signing.new_secret(), [0.0], [], []
        orders = [[{"id": "1", "action": name, "args": {}}], []]

        def pretend_hub(_hub, _device, _secret, results):
            if results and minutes_late and now[0] < minutes_late * 60:
                now[0] += 30
                raise OSError("away")
            heard.extend(dict(r) for r in results)
            calls.append(("told", len(results)))
            return orders.pop(0) if orders else []
        with mock.patch.object(helper, "ask", pretend_hub), mock.patch("builtins.print"), \
                mock.patch.object(helper, "systemctl", lambda *a: calls.append(a) or (True, "")):
            helper.run("http://192.0.2.1", PI, secret, sleep=lambda s: None, rounds=8, clock=lambda: now[0])
        return calls, heard

    def test_reboot_and_shut_down_tell_the_hub_first_and_happen_once(self):
        for name, verb in (("reboot", "reboot"), ("shut-down", "poweroff")):
            calls, heard = self.going(name)
            self.assertEqual(calls[:3], [("told", 0), ("told", 1), (verb,)])
            self.assertEqual(calls.count((verb,)), 1)
            self.assertTrue(heard[0]["ok"])

    def test_update_now_answers_first_then_starts_the_official_updater_once(self):
        calls, heard = self.going("update-now")
        self.assertEqual(calls[:3], [("told", 0), ("told", 1), ("start", "--no-block", "mindful-fleet-update-now.service")])
        self.assertTrue(heard[0]["ok"])
        updater = (ROOT / "install" / "install-updater.sh").read_text()
        self.assertIn("ExecStart=/usr/local/bin/mindful-fleet update --asked", updater)  # Official release only; hold is kept.

    def test_a_late_reboot_never_happens_and_says_so(self):
        calls, heard = self.going("reboot", minutes_late=3)
        self.assertNotIn(("reboot",), calls)
        self.assertEqual((heard[0]["ok"], heard[0]["text"]), (False, "The hub couldn't be reached in time, so this wasn't done."))

    def test_restart_wifi_always_turns_it_back_on(self):
        net = Path(tempfile.mkdtemp())
        (net / "eth0").mkdir()
        with mock.patch.object(helper, "NET", net):
            self.assertEqual(helper.restart_wifi({}), (False, "This computer has no Wi-Fi.", None))
        (net / "wlan0" / "wireless").mkdir(parents=True)
        calls = []
        with mock.patch.object(helper, "NET", net), mock.patch.object(helper, "nmcli", lambda *a: calls.append(a) or (True, "")), \
                mock.patch.object(helper.shutil, "which", lambda name: None):
            self.assertFalse(helper.restart_wifi({})[0])
        with mock.patch.object(helper, "NET", net), mock.patch.object(helper, "nmcli", lambda *a: calls.append(a) or (True, "")), \
                mock.patch.object(helper.shutil, "which", lambda name: "/usr/bin/nmcli"):
            ok, _, later = helper.restart_wifi({}, sleep=mock.Mock(side_effect=KeyboardInterrupt))
            self.assertTrue(ok)
            self.assertEqual(calls, [])  # Nothing happens until the hub has the answer.
            with self.assertRaises(KeyboardInterrupt):
                later()
        self.assertEqual(calls, [("radio", "wifi", "off"), ("radio", "wifi", "on")])

    def test_show_log_hides_keys_and_wallets(self):
        wallet, token = "4" + "A" * 94, "k" * 43
        printed = f"Jan 01 10:00:00 pi python3[1]: pool login {wallet}\nJan 01 10:00:01 pi python3[1]: token {token}\n" \
                  "Jan 01 10:00:02 pi python3[1]: /opt/mindful-fleet/reporter/mindful_fleet_reporter.py started\n"
        done = mock.Mock(returncode=0, stdout=printed)
        with mock.patch.object(helper.subprocess, "run", return_value=done) as run:
            ok, text = helper.show_log({"of": "reporter"})
        self.assertTrue(ok)
        self.assertEqual(run.call_args.args[0][-1], "mindful-fleet-reporter.service")
        self.assertNotIn(wallet, text)
        self.assertNotIn(token, text)
        self.assertIn("(wallet hidden)", text)
        self.assertIn("token (hidden)", text)
        self.assertIn("/opt/mindful-fleet/reporter/mindful_fleet_reporter.py started", text)
        with mock.patch.object(helper, "running_miner", lambda: None), mock.patch.object(helper, "noted_miner", lambda: None):
            self.assertEqual(helper.show_log({"of": "miner"}), (False, helper.NO_MINER))

    def test_long_results_go_in_as_many_questions_as_they_need(self):
        secret, told = signing.new_secret(), []
        orders = [[{"id": str(n), "action": "show-log", "args": {"of": "reporter"}} for n in range(6)]]

        def pretend_hub(_hub, _device, _secret, results):
            told.append(results)
            return orders.pop(0) if orders else []
        with mock.patch.object(helper, "ask", pretend_hub), \
                mock.patch.dict(helper.DOES, {"show-log": lambda args: (True, "line\n" * 1000)}):
            helper.run("http://192.0.2.1", PI, secret, sleep=lambda s: None, rounds=6)
        sizes = [len(json.dumps(batch).encode()) for batch in told if batch]
        self.assertGreater(len(sizes), 1)
        self.assertTrue(all(size <= helper.RESULTS_BYTES for size in sizes), sizes)
        self.assertEqual(sorted(r["id"] for batch in told for r in batch), [str(n) for n in range(6)])

    def test_a_reboot_waits_for_its_own_result_and_nothing_new_starts_first(self):
        secret, events, find_me = signing.new_secret(), [], mock.Mock()
        orders = [[{"id": str(n), "action": "show-log", "args": {"of": "reporter"}} for n in range(4)]
                  + [{"id": "r", "action": "reboot", "args": {}}], [{"id": "f", "action": "find-me", "args": {}}]]

        def pretend_hub(_hub, _device, _secret, results):
            events.extend(("told", r["id"], r["ok"]) for r in results)
            return orders.pop(0) if orders else []
        systemctl = lambda *a: events.append(a) or (True, "")  # noqa: E731
        with mock.patch.object(helper, "ask", pretend_hub), mock.patch.object(helper, "systemctl", systemctl), \
                mock.patch.dict(helper.DOES, {"show-log": lambda args: (True, "line\n" * 1000), "find-me": find_me}):
            helper.run("http://192.0.2.1", PI, secret, sleep=lambda s: None, rounds=6)
        find_me.assert_not_called()
        self.assertEqual(events.count(("reboot",)), 1)
        self.assertLess(events.index(("told", "r", True)), events.index(("reboot",)))
        self.assertIn(("told", "f", False), events)  # Said it wasn't done, rather than leaving the hub waiting.

    def test_a_result_always_fits_in_one_message_whatever_the_characters(self):
        for text in ("é" * 3000, "⛏" * 3000, "\U0001F525" * 3000):
            with mock.patch.dict(helper.DOES, {"show-log": lambda args, t=text: (True, t)}):
                result = helper.do({"id": "1", "action": "show-log", "args": {"of": "miner"}})[0]
            self.assertLessEqual(len(json.dumps(result, separators=(",", ":")).encode()), helper.RESULTS_BYTES)
            self.assertTrue(result["text"])

    def test_a_garbled_answer_never_stops_the_helper(self):
        import http.client
        tries = []

        def garbled(*_):
            tries.append(1)
            raise http.client.BadStatusLine("x")
        with mock.patch.object(helper, "ask", garbled), mock.patch("builtins.print"):
            helper.run("http://192.0.2.1", PI, signing.new_secret(), sleep=lambda s: None, rounds=3)
        self.assertEqual(len(tries), 3)

    def test_remote_off_puts_full_speed_back_and_forgets_the_guard(self):
        command = (ROOT / "install" / "mindful-fleet").read_text()
        off = command[command.index("      off)\n        need_root\n        systemctl disable --now \"$UNIT\""):]
        off = off[:off.index(";;")]
        self.assertIn('cat "$POLICY/cpuinfo_max_freq" > "$POLICY/scaling_max_freq"', off)
        self.assertIn("rm -f /var/lib/mindful-fleet-remote/thermal-guard /var/lib/mindful-fleet-remote/cpu-speed", off)

    def test_redirects_are_not_followed(self):
        self.assertIsNone(helper.NoRedirects().redirect_request(None, None, 302, "", {}, "http://192.0.2.9/"))

    def test_remote_is_off_until_someone_turns_it_on_at_the_pi(self):
        command = (ROOT / "install" / "mindful-fleet").read_text()
        installer = (ROOT / "install" / "install-reporter.sh").read_text()
        self.assertIn("mindful_fleet_remote.py", installer)
        self.assertIsNone(re.search(r"systemctl (enable|start|restart) .*mindful-fleet-remote", installer))
        start = command.index("Description=MindfulFleet remote helper")
        unit = command[start:command.index("WantedBy=multi-user.target", start)]
        for line in ("NoNewPrivileges=yes", "ProtectSystem=strict", "CapabilityBoundingSet=CAP_SYS_ADMIN CAP_SYS_BOOT\n"):
            self.assertIn(line, unit)


class SpeedTests(unittest.TestCase):
    """CPU speed and the thermal guard, on a made-up board that runs from 1.5 to 2.4 GHz with four cores."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        here = Path(folder.name)
        self.cpufreq, self.heat, self.said, self.now = here / "cpufreq", here / "temp", [], [0.0]
        for policy in ("policy0", "policy4"):
            for name, value in (("cpuinfo_min_freq", 1500000), ("cpuinfo_max_freq", 2400000), ("scaling_max_freq", 2400000)):
                (self.cpufreq / policy).mkdir(parents=True, exist_ok=True)
                (self.cpufreq / policy / name).write_text(f"{value}\n")
        (here / "boot_id").write_text("first-start\n")
        self.boot = here / "boot_id"
        for name, value in (("CPUFREQ", self.cpufreq), ("THERMAL", self.heat), ("CHOSEN_SPEED", here / "cpu-speed"),
                            ("GUARD_FILE", here / "thermal-guard"), ("BOOT_ID", self.boot)):
            patch = mock.patch.object(helper, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.guard = helper.ThermalGuard(clock=lambda: self.now[0], say=lambda words, **_: self.said.append(words))

    def tops(self):
        return {(self.cpufreq / p / "scaling_max_freq").read_text().strip() for p in ("policy0", "policy4")}

    def hot(self, celsius, seconds=helper.GUARD_SECONDS):
        self.heat.write_text(f"{int(celsius * 1000)}\n")
        self.now[0] += seconds
        self.guard.tick()

    def test_cpu_speed_is_live_on_every_core_and_stays_in_range(self):
        self.assertEqual(helper.cpu_speed({"to": "2.0 GHz"}),
                         (True, "Top speed is now 2.0 GHz (it was 2.4 GHz). It goes back to full speed after a restart."))
        self.assertEqual(self.tops(), {"2000000"})
        self.assertEqual(helper.chosen_top(), 2000000)
        self.boot.write_text("after-a-restart\n")
        self.assertEqual(helper.chosen_top(), 2400000)  # A choice made before a restart no longer counts.
        for core in ("policy0", "policy4"):
            (self.cpufreq / core / "cpuinfo_max_freq").write_text("1800000\n")
        self.assertFalse(helper.cpu_speed({"to": "2.2 GHz"})[0])
        self.assertTrue(helper.cpu_speed({"to": "full speed"})[0])
        self.assertEqual(self.tops(), {"1800000"})
        with mock.patch.object(helper, "CPUFREQ", self.cpufreq / "none"):
            self.assertFalse(helper.cpu_speed({"to": "2.0 GHz"})[0])

    def test_the_guard_slows_a_step_at_a_time_and_speeds_back_up_once_cool(self):
        self.hot(90)
        self.assertEqual(self.tops(), {"2400000"})  # Off until it's turned on.
        self.assertTrue(helper.thermal_guard({"at": "78 °C (172 °F)"})[0])
        self.hot(79)
        self.assertEqual(self.tops(), {"2200000"})
        self.hot(79, seconds=5)
        self.assertEqual(self.tops(), {"2200000"})  # It looks every 30 seconds, not every round.
        for _ in range(6):
            self.hot(85)
        self.assertEqual(self.tops(), {"1500000"})  # Never below the board's lowest speed.
        self.hot(72)
        self.assertEqual(self.tops(), {"1500000"})  # Not cool enough yet: it waits for 8 degrees under.
        self.hot(69, seconds=helper.GUARD_COOL_SECONDS)
        self.assertEqual(self.tops(), {"1700000"})
        self.hot(69)
        self.assertEqual(self.tops(), {"1700000"})  # Then one step each 5 minutes.
        self.assertIn("Thermal guard: 79 °C is at or over 78 °C, so top speed 2.4 GHz -> 2.2 GHz.", self.said)

    def test_the_guard_never_goes_past_the_owners_speed_and_off_puts_it_back(self):
        helper.cpu_speed({"to": "2.0 GHz"})
        helper.thermal_guard({"at": "75 °C (167 °F)"})
        self.hot(80)
        self.assertEqual(self.tops(), {"1800000"})
        for _ in range(3):
            self.hot(50, seconds=helper.GUARD_COOL_SECONDS)
        self.assertEqual(self.tops(), {"2000000"})
        self.hot(80)
        self.assertEqual(helper.thermal_guard({"at": "off"}), (True, "Thermal guard is off. Top speed is back to 2.0 GHz."))
        self.assertEqual(self.tops(), {"2000000"})
        self.hot(95)
        self.assertEqual(self.tops(), {"2000000"})

    def test_a_tampered_guard_file_is_ignored(self):
        for text in ("20", "200", "hot", ""):
            helper.GUARD_FILE.write_text(text)
            self.hot(99)
            self.assertEqual(self.tops(), {"2400000"}, text)


class PlusOnlyTests(HubCase):
    def test_thermal_guard_needs_plus(self):
        self.pair()
        self.sign_in()
        body = {"ids": [PI], "action": "thermal-guard", "args": {"at": "78 °C (172 °F)"}}
        status, answer = self.call("/api/remote/do", body)
        self.assertEqual(status, 403)
        self.assertIn("MindfulFleet Plus", answer["error"])
        self.assertEqual(self.call("/api/remote/do", {"ids": [PI], "action": "cpu-speed", "args": {"to": "2.0 GHz"}})[0], 200)
        off = {"ids": [PI], "action": "thermal-guard", "args": {"at": "off"}}
        self.assertEqual(self.call("/api/remote/do", off)[0], 200)  # Turning it off always works, Plus or not.


class MinerTests(unittest.TestCase):
    """Pausing finds the miner's own service and can never stop anything else."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.proc, self.note, self.calls = Path(folder.name) / "proc", Path(folder.name) / "note", []
        self.proc.mkdir()
        self.main_pid = "0"
        for name, value in (("PROC", self.proc), ("MINER_NOTE", self.note), ("systemctl", self.systemctl)):
            patch = mock.patch.object(helper, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def systemctl(self, *args):
        if args[0] == "show":
            return True, self.main_pid
        self.calls.append(args)
        return True, ""

    def process(self, pid, program, cgroup):
        (self.proc / pid).mkdir()
        (self.proc / pid / "cmdline").write_bytes(program + b"\0--config=x\0")
        (self.proc / pid / "cgroup").write_text(f"0::{cgroup}\n")

    def test_pause_restart_and_resume(self):
        self.process("41", b"/usr/bin/python3", "/system.slice/other.service")
        self.process("42", b"/home/pi/xmrig/xmrig", "/system.slice/monero.service")
        self.main_pid = "42"
        self.assertEqual(helper.restart_miner({}), (True, "Restarted monero.service."))
        self.assertEqual(helper.pause_mining({}), (True, "Paused monero.service."))
        (self.proc / "42" / "cmdline").write_bytes(b"")  # It stopped.
        self.assertFalse(helper.pause_mining({})[0])
        self.assertFalse(helper.restart_miner({})[0])
        self.assertEqual(helper.resume_mining({}), (True, "Started monero.service."))
        self.assertEqual(self.calls, [(verb, "--", "monero.service") for verb in ("restart", "stop", "start")])
        self.assertFalse(helper.resume_mining({})[0])  # The note is gone once it's running again.

    def test_nothing_else_is_ever_stopped(self):
        own = "/user.slice/user-1000.slice/"
        for number, cgroup in enumerate((own + "user@1000.service/app.slice/xmrig.service", own + "session-3.scope", "/",
                                         "/system.slice/web.service", "/system.slice/mindful-fleet-hub.service",
                                         "/system.slice/bad;name.service")):
            self.process(str(50 + number), b"xmrig", cgroup)
        self.assertEqual(helper.pause_mining({}), (False, helper.NO_MINER))
        self.assertEqual(self.calls, [])

    def test_a_tampered_note_is_ignored(self):
        for text in ("mindful-fleet-hub.service", "--now", "a b.service", "../x.service", ""):
            self.note.write_text(text)
            self.assertFalse(helper.resume_mining({})[0], text)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
