"""Update all (D-061, SR-012): one Pi first, then the rest, the hub last, and only ever the official release."""
import http.client
import json
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "hub"), str(ROOT / "reporter")]
import auth  # noqa: E402
import mindful_fleet_hub as hub  # noqa: E402
import mindful_fleet_reporter as reporter  # noqa: E402
import updates  # noqa: E402

OLD, NEW = "0.3.0", "0.3.1"
A, B, C, HUB = "a" * 16, "b" * 16, "c" * 16, "d" * 16


class UpdateAllTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.now = Path(folder.name), [10_000.0]
        self.update = self.make()

    def make(self, version=OLD):
        return updates.UpdateAll(self.folder / "update-all.json", version, HUB, self.folder / "request", clock=lambda: self.now[0])

    def begin(self, *devices, away=()):
        pis = [{"id": d, "name": d[0], "version": OLD, "last_seen": self.now[0] - (3600 if d in away else 5)} for d in devices]
        self.assertIsNone(self.update.start(NEW, pis))

    def states(self):
        return {p["name"]: p["state"] for p in self.update.status()["pis"]}

    def test_first_then_the_rest_then_the_hub(self):
        self.begin(HUB, A, B, C, away=(C,))
        self.assertEqual([self.update.heard(d, OLD) for d in (HUB, A, B, C)], [None, NEW, None, None])  # The hub's own Pi never goes first.
        self.assertIsNone(self.update.heard(A, NEW))
        self.now[0] += updates.SETTLE_SECONDS - 1
        self.assertIsNone(self.update.heard(B, OLD))  # Still making sure the first one is well.
        self.now[0] += 1
        self.assertEqual(self.update.heard(B, OLD), NEW)
        self.assertFalse((self.folder / "request").exists())
        self.assertIsNone(self.update.heard(B, NEW))
        self.assertEqual((self.folder / "request").read_text(), NEW + "\n")
        self.assertEqual(self.update.status()["phase"], "hub")
        self.update = self.make(NEW)  # The hub restarts on the new version and picks up where it was.
        self.assertEqual(self.update.status()["phase"], "done")
        self.assertIn("Not updated: c.", self.update.status()["text"])
        self.assertEqual(self.states(), {"d": "done", "a": "done", "b": "done", "c": "offline"})

    def test_a_bad_first_update_stops_everything(self):
        self.begin(A, B, HUB)
        self.now[0] += updates.FIRST_SECONDS + 1
        self.assertEqual([self.update.heard(d, OLD) for d in (A, B, HUB)], [None, None, None])
        self.assertEqual((self.update.status()["phase"], self.states()["b"]), ("stopped", "waiting"))
        self.assertFalse((self.folder / "request").exists())

    def test_a_slow_one_doesnt_hold_up_the_hub_forever(self):
        self.begin(A, B, C)
        self.update.heard(A, NEW)
        self.now[0] += updates.SETTLE_SECONDS
        self.update.heard(B, OLD)
        self.update.heard(B, NEW)
        self.now[0] += updates.REST_SECONDS + 1
        self.assertEqual(self.update.status()["phase"], "hub")
        self.assertEqual(self.states()["c"], "late")

    def test_when_it_cant_start(self):
        old = {"id": A, "name": "a", "version": OLD, "last_seen": self.now[0]}
        self.assertIn("doesn't know the newest version", self.update.start(None, [old]))
        self.assertIn("doesn't know the newest version", self.update.start("latest; rm -rf /", [old]))
        self.update = self.make(NEW)
        self.assertIn("already up to date", self.update.start(NEW, [{**old, "version": NEW}, {**old, "id": B, "version": "0.4.0"}]))
        self.assertIn("already up to date", self.update.start(NEW, [{**old, "version": None}]))
        self.begin(A)
        self.assertIn("already under way", self.update.start(NEW, [old]))

    def test_a_hub_on_its_own(self):
        self.begin()
        self.assertEqual((self.update.status()["phase"], (self.folder / "request").read_text()), ("hub", NEW + "\n"))

    def test_a_damaged_file_means_nothing_is_under_way(self):
        for text in ("{oops", "[]", '{"target": "0.3.1", "pis": {}, "phase": "boom"}', '{"target": 5}'):
            (self.folder / "update-all.json").write_text(text)
            self.assertIsNone(self.make().status())

    def test_the_hub_knows_its_own_computer(self):
        import socket
        self.assertEqual(updates.own_id(), reporter.machine_identity(socket.gethostname()))


class OverTheNetworkTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.fleet = hub.Fleet()
        self.fleet.latest_version = NEW
        self.auth = auth.Auth(self.folder / "password.json", iterations=1000)
        self.auth.set_password("a long example password")
        self.update = updates.UpdateAll(None, OLD, HUB, self.folder / "hub-request")
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(self.fleet, "tok", passwords=self.auth, updating=self.update))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def report(self, device, version):
        return reporter.send(f"http://127.0.0.1:{self.port}", "tok",
                             {**hub.demo_report("pi", 50), "id": device, "reporter_version": version})

    def press(self, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(connection.close)
        connection.request("POST", "/api/update-all", b"{}", {"Content-Type": "application/json", **(headers or {})})
        answer = connection.getresponse()
        answer.read()
        return answer.status

    def test_pressing_it_needs_signing_in_on_this_site(self):
        self.report(A, OLD)
        self.assertEqual(self.press(), 401)
        cookie = {"Cookie": f"{auth.COOKIE}={self.auth.sign_in('a long example password', '192.0.2.1')[0]}"}
        self.assertEqual(self.press({**cookie, "Origin": "http://evil.example"}), 404)
        self.assertEqual(json.loads(self.report(A, OLD)), {"ok": True})
        self.assertEqual(self.press(cookie), 200)
        self.assertEqual(json.loads(self.report(A, OLD)), {"ok": True, "update": NEW})
        self.assertEqual(self.press(cookie), 409)

    def test_the_reporter_only_ever_says_now(self):
        request = self.folder / "update"
        self.assertEqual(reporter.ask_for_update(b'{"ok": true, "update": "0.9.1"}', None, request), "0.9.1")
        self.assertEqual(request.read_text(), "0.9.1\n")
        request.unlink()
        self.assertEqual(reporter.ask_for_update(b'{"update": "0.9.1"}', "0.9.1", request), "0.9.1")  # Asked for once.
        for odd in (b"", b"[]", b'{"update": "0.9.1; reboot"}', b'{"update": 5}', b'{"update": "https://evil.example"}',
                    json.dumps({"update": reporter.VERSION}).encode()):
            self.assertIsNone(reporter.ask_for_update(odd, None, request))
        self.assertFalse(request.exists())

    def test_the_pieces_line_up_in_the_installers(self):
        updater = (ROOT / "install" / "install-updater.sh").read_text()
        self.assertIn(f"PathExists={reporter.UPDATE_REQUEST}\n", updater)
        self.assertIn(f"PathExists=/run/{hub.HUB_SERVICE}/update\n", updater)
        self.assertIn("ExecStart=/usr/local/bin/mindful-fleet update --asked\n", updater)
        self.assertIn("RuntimeDirectory=mindful-fleet-reporter\n", (ROOT / "install" / "install-reporter.sh").read_text())
        self.assertIn("RuntimeDirectory=mindful-fleet-hub\n", (ROOT / "install" / "install-hub.sh").read_text())
        self.assertIn('[ "${2:-}" = "--asked" ]', (ROOT / "install" / "mindful-fleet").read_text())


if __name__ == "__main__":
    unittest.main()
