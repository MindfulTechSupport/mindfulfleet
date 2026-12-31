"""Windows and Mac cards: the hub's saved list and the dashboard's RustDesk links."""
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hub"))
import auth  # noqa: E402
import mindful_fleet_hub as hub  # noqa: E402

OFFICE = {"name": "Office laptop", "kind": "windows", "rustdesk": "123456789"}


class ComputersTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.fleet = hub.Fleet(self.folder / "fleet.json")

    def serve(self, **options):
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(self.fleet, "secret", **options))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}/api/computers"

    def call(self, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url, data=data, method="GET" if data is None else "PUT",
                                         headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    def test_saved_and_kept_after_a_restart(self):
        self.serve()
        self.assertEqual(self.call(), (200, {"computers": []}))
        mac = {"name": "MacBook", "kind": "mac", "rustdesk": ""}
        self.assertEqual(self.call({"computers": [OFFICE, mac]})[0], 200)
        self.assertEqual(hub.Fleet(self.folder / "fleet.json").load_computers(), [OFFICE, mac])

    def test_passwords_and_other_extras_are_never_kept(self):
        self.serve()
        self.assertEqual(self.call({"computers": [{**OFFICE, "password": "not-kept"}]}), (200, {"computers": [OFFICE]}))
        self.assertNotIn("not-kept", (self.folder / "computers.json").read_text())

    def test_bad_lists_refused_and_the_saved_one_kept(self):
        self.serve()
        self.call({"computers": [OFFICE]})
        for bad in ([OFFICE], {"computers": "x"}, {"computers": [OFFICE] * (hub.MAX_COMPUTERS + 1)}, {"computers": [1]},
                    {"computers": [{**OFFICE, "kind": "toaster"}]}, {"computers": [{**OFFICE, "kind": []}]},
                    {"computers": [{**OFFICE, "name": "  "}]}, {"computers": [{**OFFICE, "rustdesk": 123456789}]},
                    {"computers": [{**OFFICE, "rustdesk": "123456789?password=x"}]},
                    {"computers": [{**OFFICE, "rustdesk": "123456789\n"}]}):
            with self.subTest(bad=str(bad)[:80]):
                self.assertEqual(self.call(bad)[0], 400)
        self.assertEqual(self.call(), (200, {"computers": [OFFICE]}))

    def test_a_damaged_file_says_so(self):
        (self.folder / "computers.json").write_text("{oops")
        self.serve()
        status, body = self.call()
        self.assertEqual(status, 500)
        self.assertIn("computers.json", body["error"])

    def test_needs_sign_in_and_the_same_site(self):
        passwords = auth.Auth(self.folder / "password.json", iterations=1000)
        passwords.set_password("a long test password")
        self.serve(passwords=passwords)
        self.assertEqual(self.call()[0], 401)
        self.assertEqual(self.call({"computers": []})[0], 401)

    def test_other_sites_cant_change_it(self):
        self.serve()
        self.assertEqual(self.call({"computers": []}, {"Origin": "http://evil.example"})[0], 404)

    @unittest.skipUnless(shutil.which("node"), "Node isn't installed")
    def test_rustdesk_links(self):
        script = ("const c = require(process.argv[1]);"
                  "console.log(JSON.stringify([c.tidyId(' 123 456 789 '), c.tidyId(''), c.tidyId('12'), c.tidyId('1234567?password=x'),"
                  "c.spacedId('1234567890'), c.rustdeskLink('connect', 'Office_PC')]))")
        result = subprocess.run(["node", "-e", script, str(ROOT / "hub" / "dashboard" / "computers.js")],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout),
                         ["123456789", "", None, None, "1 234 567 890", "rustdesk://connect/Office_PC"])


if __name__ == "__main__":
    unittest.main()
