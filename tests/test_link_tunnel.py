"""The Link with the real Nebula: a hub and two devices that can't reach each other, only a relay, like homes behind Starlink.

It needs Linux, root, the ip command and the pinned programs, so it's skipped unless FLEET_LINK_PROGRAMS names their folder:
    sudo python3 -B -m engine.link.program /tmp/link && sudo FLEET_LINK_PROGRAMS=/tmp/link python3 -B -m unittest tests.test_link_tunnel
Everything runs in throwaway network spaces; this computer's own network isn't touched.
"""

import json
import os
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from engine.link import authority, joining, network, program  # noqa: E402

PROGRAMS = os.environ.get("FLEET_LINK_PROGRAMS")
PORT = 8742
SPACES = {"hub": "198.51.100", "pi": "203.0.113", "pi2": "192.0.2"}  # Each on its own network, joined only to the relay.

# A stand-in for the hub: answers on a port with its name, and swaps lines of JSON through files for the join question.
SERVE = """
import http.server, pathlib, sys, time
box = pathlib.Path(sys.argv[2])
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self): self.reply(b"hello")
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        (box / "q.new").write_bytes(body); (box / "q.new").rename(box / "question")
        while not (box / "answer").exists(): time.sleep(0.05)
        data = (box / "answer").read_bytes(); (box / "answer").unlink(); self.reply(data)
    def reply(self, data):
        self.send_response(200); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
http.server.ThreadingHTTPServer(("0.0.0.0", int(sys.argv[1])), H).serve_forever()
"""
ASK = """
import sys, urllib.request
data = sys.stdin.buffer.read() or None
print(urllib.request.urlopen(urllib.request.Request(sys.argv[1], data=data), timeout=float(sys.argv[2])).read().decode())
"""
LISTEN = """
import socket, sys, time
s = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.ntohs(3)); s.settimeout(0.2)
end, seen, count = time.time() + float(sys.argv[2]), False, 0
print("ready", flush=True)
while time.time() < end:
    try: data = s.recv(65535)
    except TimeoutError: continue
    count += 1; seen = seen or sys.argv[1].encode() in data
print(count, seen)
"""


@unittest.skipUnless(PROGRAMS and os.geteuid() == 0 and shutil.which("ip"), "needs root, ip and FLEET_LINK_PROGRAMS")
class TunnelTests(unittest.TestCase):
    def setUp(self):
        self.assertTrue(program.installed(PROGRAMS), "FLEET_LINK_PROGRAMS doesn't hold the pinned programs")
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.top, self.mark = Path(folder.name), secrets.token_hex(3)
        self.running = {}
        self.addCleanup(self.stop_all)
        for name in ("relay", *SPACES):
            self.ip("netns", "add", self.space(name))
            self.addCleanup(subprocess.run, ["ip", "netns", "del", self.space(name)], check=False)
            self.ip("-n", self.space(name), "link", "set", "lo", "up")
            (self.top / name).mkdir()
        for name, net in SPACES.items():
            inside, outside = f"a{self.mark}{name}"[:15], f"b{self.mark}{name}"[:15]
            self.ip("link", "add", inside, "netns", self.space(name), "type", "veth", "peer", "name", outside, "netns", self.space("relay"))
            self.ip("-n", self.space(name), "addr", "add", f"{net}.2/24", "dev", inside)
            self.ip("-n", self.space("relay"), "addr", "add", f"{net}.1/24", "dev", outside)
            self.ip("-n", self.space(name), "link", "set", inside, "up")
            self.ip("-n", self.space("relay"), "link", "set", outside, "up")
        self.tool = Path(PROGRAMS) / "nebula-cert"
        self.ca = authority.Authority(self.top / "authority", self.tool)
        self.ca.create("fleet")
        self.hub_at = network.hub_address(self.ca.network())
        _, cert = self.ca.add("relay", network.RELAY, authority.make_key(self.tool, self.top / "relay"),
                              [f"{net}.1:{network.RELAY_PORT}" for net in SPACES.values()])
        self.start("relay", network.RELAY, cert)
        _, cert = self.ca.add("hub", network.HUB, authority.make_key(self.tool, self.top / "hub"))
        self.start("hub", network.HUB, cert)
        for port in (PORT, 22, 9999):
            for name in ("hub", "pi", "pi2"):
                self.spawn(f"serve-{name}-{port}", name, [sys.executable, "-c", SERVE, str(port), str(self.top / name)])
        self.codes = joining.Joining(self.ca, PORT)

    def space(self, name):
        return f"link-{self.mark}-{name}"

    def ip(self, *args):
        subprocess.run(["ip", *args], check=True, capture_output=True, timeout=20)

    def spawn(self, key, name, command, **more):
        log = open(self.top / f"{key}.log", "ab")  # noqa: SIM115 - closed with the process
        self.addCleanup(log.close)
        self.running[key] = subprocess.Popen(["ip", "netns", "exec", self.space(name), *command], stderr=log,
                                             stdout=more.pop("stdout", log), **more)
        return self.running[key]

    def stop(self, key):
        process = self.running.pop(key)
        process.terminate()
        process.wait(10)
        if process.stdout:
            process.stdout.close()

    def stop_all(self):
        for key in list(self.running):
            self.stop(key)

    def start(self, name, role, cert, ca=None, relays=None):
        here = self.top / name
        (here / "ca.crt").write_text(ca or self.ca.certificate())
        (here / "host.crt").write_text(cert)
        self.settle(name, role, relays)
        self.spawn(f"link-{name}", name, [str(Path(PROGRAMS) / "nebula"), "-config", str(here / "link.yml")])

    def settle(self, name, role, relays=None):
        data = network.settings(role, str(self.top / name), relays or self.ca.relays(), PORT, self.ca.blocked())
        (self.top / name / "link.yml").write_text(network.as_text(data))

    def ask(self, name, address, port=PORT, data=b"", wait=3.0):
        """What the address answers, or None."""
        done = subprocess.run(["ip", "netns", "exec", self.space(name), sys.executable, "-c", ASK, f"http://{address}:{port}/", str(wait)],
                              input=data, capture_output=True, timeout=wait + 20, check=False)
        return done.stdout.decode().strip() if done.returncode == 0 else None

    def until_answers(self, name, address, port=PORT):
        for _ in range(15):
            if self.ask(name, address, port) == "hello":
                return
            time.sleep(0.5)
        self.fail(f"{name} never reached {address}:{port}\n" + "\n".join(p.read_text()[-1500:] for p in self.top.glob("link-*.log")))

    def join(self, name):
        """All of it, the way a new device does: read the code, use the pass, ask over the Link, come back with its own key."""
        inside = joining.read_code(self.codes.new_code()[1])
        here = self.top / name
        (here / "host.key").write_text(inside["key"])
        self.start(name, network.JOINING, inside["cert"], inside["ca"], inside["relays"])
        self.until_answers(name, inside["hub"])
        self.assertIsNone(self.ask(name, inside["hub"], 22))  # A pass opens the hub's one port, nothing else,
        self.assertIsNone(self.ask(name, inside["hub"], 9999))
        pass_at = json.loads(subprocess.run([self.tool, "print", "-json", "-path", here / "host.crt"], capture_output=True,
                                            check=True).stdout)[0]["details"]["networks"][0].split("/")[0]
        self.assertIsNone(self.ask("hub", pass_at, 22))  # and nothing reaches in.
        nonce, body, signature = joining.question(inside, name, authority.make_key(self.tool, here))
        asking = self.spawn(f"ask-{name}", name, [sys.executable, "-c", ASK, f"http://{inside['hub']}:{PORT}/", "20"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        asking.stdin.write(body)
        asking.stdin.close()
        box = self.top / "hub"
        for _ in range(200):
            if (box / "question").exists():
                break
            time.sleep(0.1)
        answer, signed = self.codes.answer(inside["id"], nonce, (box / "question").read_bytes(), signature)
        (box / "question").unlink()
        (box / "a.new").write_bytes(answer)
        (box / "a.new").rename(box / "answer")
        got = asking.stdout.read().strip()
        self.stop(f"ask-{name}")
        cert = joining.certificate_from(inside, nonce, got, signed)
        self.stop(f"link-{name}")
        self.start(name, network.DEVICE, cert, inside["ca"], inside["relays"])
        self.until_answers(name, inside["hub"])
        return next(m for m in self.ca.members() if m["name"] == name)

    def test_join_through_the_relay_reach_only_what_is_allowed_then_be_removed(self):
        self.assertIsNone(self.ask("pi", "198.51.100.2", wait=1))  # No way between them except the Link.
        pi, pi2 = self.join("pi"), self.join("pi2")
        for port in (22, 9999):
            self.assertIsNone(self.ask("pi", self.hub_at, port), port)
        self.until_answers("hub", pi["address"], 22)  # Connect: the hub opens a terminal on a device,
        for port in (PORT, 9999):
            self.assertIsNone(self.ask("hub", pi["address"], port), port)  # and nothing more.
        for port in (22, PORT, 9999):
            self.assertIsNone(self.ask("pi", pi2["address"], port), port)  # Devices never reach each other.

        secret = f"SECRET-{secrets.token_hex(12)}"
        ear = self.spawn("ear", "relay", [sys.executable, "-c", LISTEN, secret, "6"], stdout=subprocess.PIPE)
        self.assertEqual(ear.stdout.readline().strip(), b"ready")
        for _ in range(3):
            done = subprocess.run(["ip", "netns", "exec", self.space("pi"), sys.executable, "-c", ASK,
                                   f"http://{self.hub_at}:{PORT}/{secret}", "3"], input=b"", capture_output=True, timeout=20, check=True)
            self.assertEqual(done.stdout.strip(), b"hello")
        count, seen = ear.stdout.read().split()
        self.assertGreater(int(count), 10)  # The relay passed it on,
        self.assertEqual(seen, b"False")  # and couldn't read it.

        self.ca.remove(pi["id"])
        self.settle("hub", network.HUB)
        os.kill(self.nebula_of("hub"), signal.SIGHUP)
        for _ in range(20):
            if self.ask("pi", self.hub_at, wait=1) is None:
                break
            time.sleep(0.5)
        self.assertIsNone(self.ask("pi", self.hub_at))  # Out at once, without a restart,
        self.until_answers("pi2", self.hub_at)  # and the others stay in.

    def nebula_of(self, name):
        return self.running[f"link-{name}"].pid  # ip netns exec becomes the program it starts.

    def test_another_fleets_certificate_gets_nowhere(self):
        other = authority.Authority(self.top / "other", self.tool)
        with unittest.mock.patch.object(network, "choose_network", return_value=self.ca.network()):
            other.create("other")
        _, cert = other.add("pi", network.DEVICE, authority.make_key(self.tool, self.top / "pi"))
        self.start("pi", network.DEVICE, cert)  # It trusts our fleet, but our fleet doesn't know it.
        time.sleep(3)
        self.assertIsNone(self.ask("pi", self.hub_at))


if __name__ == "__main__":
    unittest.main()
