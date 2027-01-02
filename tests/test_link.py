"""The Link's engine: the pinned programs, the fleet's authority, who may talk to whom, and one-time codes.

These use a stand-in for the certificate program, so they run anywhere. tests/test_link_tunnel.py uses the real one.
"""

import base64
import hashlib
import io
import json
import os
import re
import secrets
import stat
import sys
import tarfile
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT)]

from engine.link import authority, joining, network, program  # noqa: E402
from engine.remote import signing  # noqa: E402

RELAY = ["relay.example.com:4242"]


def public_key():
    return authority._PEM.format(base64.b64encode(secrets.token_bytes(32)).decode())


def fake_tool(args):
    """Does what nebula-cert does with files, without the cryptography."""
    args = [str(a) for a in args]
    given = dict(zip(args[2::2], args[3::2], strict=False))
    if args[1] == "ca":
        Path(given["-out-key"]).write_text("the ca's private key")
        Path(given["-out-crt"]).write_text("-----BEGIN NEBULA CERTIFICATE V2-----\nca\n")
    elif args[1] == "keygen":
        Path(given["-out-key"]).write_text("a private key")
        Path(given["-out-pub"]).write_text(public_key())
    elif args[1] == "sign":
        Path(given["-out-crt"]).write_text("-----BEGIN NEBULA CERTIFICATE V2-----\n" + json.dumps(
            {"groups": given["-groups"].split(","), "networks": [given["-networks"]], "isCa": False, "n": secrets.token_hex(4)}))
    elif args[1] == "print":
        text = Path(args[args.index("-path") + 1]).read_text()
        return json.dumps([{"details": json.loads(text.split("\n", 1)[1]), "fingerprint": hashlib.sha256(text.encode()).hexdigest()}])
    return ""


class LinkCase(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name) / "link"
        self.now = 1_800_000_000
        self.ca = self.open()

    def open(self, run=fake_tool):
        return authority.Authority(self.folder, "nebula-cert", clock=lambda: self.now, run=run)

    def set_up(self):
        self.ca.create("fleet")
        self.hub, _ = self.ca.add("hub", network.HUB, public_key())
        self.relay, _ = self.ca.add("relay", network.RELAY, public_key(), RELAY)


class AuthorityTests(LinkCase):
    def test_setting_up_keeps_the_signing_key_private_and_never_hands_it_out(self):
        self.set_up()
        self.assertEqual(stat.S_IMODE((self.folder / "ca.key").stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.folder.stat().st_mode), 0o700)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["ca.crt", "ca.key", "link.json"])  # No leftovers.
        seen = json.dumps([self.ca.members(), self.ca.certificate(), self.ca.relays(), self.ca.blocked()])
        self.assertNotIn("private", seen)
        self.assertNotIn("PUBLIC KEY", seen)

    def test_the_authority_can_only_vouch_for_its_own_range_and_roles(self):
        calls = []
        self.ca = self.open(lambda args: calls.append([str(a) for a in args]) or fake_tool(args))
        self.ca.create("fleet")
        self.assertEqual(calls[0][calls[0].index("-networks") + 1], self.ca.network())
        self.assertEqual(calls[0][calls[0].index("-groups") + 1], "hub,device,joining,relay")

    def test_it_survives_a_restart_and_refuses_to_be_made_twice(self):
        self.set_up()
        again = self.open()
        self.assertEqual(again.members(), self.ca.members())
        with self.assertRaisesRegex(authority.LinkError, "already set up"):
            again.create("fleet")

    def test_damaged_or_missing_files_lock_it_and_nothing_is_made_afresh(self):
        self.set_up()
        good = (self.folder / "link.json").read_text()
        book = json.loads(good)
        member = next(iter(book["members"].values()))
        damage = {
            "not json": "{", "a list": "[]", "no network": json.dumps({"members": {}, "blocked": {}}),
            "public range": json.dumps({**book, "network": "8.8.0.0/22"}),
            "bad role": json.dumps({**book, "members": {"a" * 16: {**member, "role": "admin"}}}),
            "two at one address": json.dumps({**book, "members": {"a" * 16: member, "b" * 16: member}}),
            "outside": json.dumps({**book, "members": {"a" * 16: {**member, "address": "192.0.2.1"}}}),
            "bad block": json.dumps({**book, "blocked": {"zz": 1}}),
        }
        for what, text in damage.items():
            with self.subTest(what=what):
                (self.folder / "link.json").write_text(text)
                locked = self.open()
                self.assertFalse(locked.ready)
                for tried in (lambda c=locked: c.create("fleet"), lambda c=locked: c.add("pi", network.DEVICE, public_key()),
                              lambda c=locked: c.joining_pass(0), lambda c=locked: c.remove(self.relay)):
                    with self.assertRaisesRegex(authority.LinkError, "The Link is locked"):
                        tried()
        (self.folder / "link.json").write_text(good)
        self.assertTrue(self.open().ready)
        (self.folder / "ca.key").chmod(0o640)
        self.assertIn("locked", self.open().broken)
        (self.folder / "ca.key").unlink()
        self.assertIn("locked", self.open().broken)

    def test_addresses_never_repeat_while_in_use(self):
        self.set_up()
        for n in range(5):
            self.ca.add(f"pi-{n}", network.DEVICE, public_key())
        found = [m["address"] for m in self.ca.members()]
        self.assertEqual(len(found), len(set(found)))
        self.assertIn(network.hub_address(self.ca.network()), found)
        self.assertFalse(set(found) & set(network.joining_addresses(self.ca.network())))

    def test_bad_requests_are_refused(self):
        self.set_up()
        key = public_key()
        self.ca.add("pi", network.DEVICE, key)
        for name, role, public, places in (
                ("pi", network.DEVICE, key, ()),  # Already in
                ("pi", network.DEVICE, key.replace("PUBLIC", "PRIVATE"), ()), ("pi", network.DEVICE, "nope", ()),
                ("pi", network.DEVICE, None, ()), ("-pi", network.DEVICE, public_key(), ()), ("pi\n", network.DEVICE, public_key(), ()),
                ("pi", "admin", public_key(), ()), ("pi", network.JOINING, public_key(), ()),
                ("hub2", network.HUB, public_key(), ()), ("relay", network.RELAY, public_key(), ()),
                ("relay", network.RELAY, public_key(), ["relay.example.com"]), ("pi", network.DEVICE, public_key(), RELAY)):
            with self.subTest(name=name, role=role), self.assertRaises(authority.LinkError):
                self.ca.add(name, role, public, places)
        self.assertEqual(len(self.ca.members()), 3)

    def test_removing_blocks_every_certificate_it_had_until_they_run_out(self):
        self.set_up()
        pi, _ = self.ca.add("pi", network.DEVICE, public_key())
        self.now += 300 * 86400
        self.ca.renew(pi)
        self.ca.remove(pi)
        self.assertEqual(len(self.ca.blocked()), 2)
        self.assertEqual(self.open().blocked(), self.ca.blocked())
        self.assertNotIn(pi, [m["id"] for m in self.ca.members()])
        self.now += 66 * 86400  # The first one has now run out by itself.
        self.assertEqual(len(self.ca.blocked()), 1)
        with self.assertRaisesRegex(authority.LinkError, "hub can't be removed"):
            self.ca.remove(self.hub)

    def test_a_certificate_that_isnt_what_was_asked_for_is_not_used(self):
        self.set_up()

        def wrong(args):
            shown = fake_tool(args)
            return shown.replace('"device"', '"hub"') if args[1] == "print" else shown
        with self.assertRaisesRegex(authority.LinkError, "wasn't used"):
            self.open(wrong).add("pi", network.DEVICE, public_key())
        self.assertEqual(len(self.open().members()), 2)

    def test_a_failed_save_changes_nothing(self):
        self.set_up()
        with unittest.mock.patch.object(authority, "_write", side_effect=OSError), self.assertRaises(OSError):
            self.ca.add("pi", network.DEVICE, public_key())
        self.assertEqual(len(self.ca.members()), 2)


class SettingsTests(unittest.TestCase):
    PLACES = {"10.64.0.2": RELAY}

    def made(self, role, **more):
        return network.settings(role, "/etc/example/link", self.PLACES, 8742, listen="::", **more)

    def test_each_role_can_do_exactly_its_own_job(self):
        def rules(role):
            wall = self.made(role)["firewall"]
            self.assertEqual((wall["inbound_action"], wall["outbound_action"]), ("drop", "drop"))
            self.assertTrue(all(r["proto"] == "tcp" for r in wall["inbound"] + wall["outbound"]))
            return [[(r["port"], r["group"]) for r in wall[way]] for way in ("outbound", "inbound")]
        self.assertEqual(rules("hub"), [[(22, "device")], [(8742, "device"), (8742, "joining")]])
        self.assertEqual(rules("device"), [[(8742, "hub")], [(22, "hub")]])
        self.assertEqual(rules("joining"), [[(8742, "hub")], []])
        self.assertEqual(rules("relay"), [[], []])

    def test_only_a_relay_helps_others_connect_and_it_has_no_door_into_its_computer(self):
        relay, device = self.made("relay"), self.made("device", blocked=["b" * 64, "a" * 64])
        self.assertEqual(relay["tun"], {"disabled": True})
        self.assertTrue(relay["lighthouse"]["am_lighthouse"] and relay["relay"]["am_relay"])
        self.assertFalse(device["lighthouse"]["am_lighthouse"] or device["relay"]["am_relay"])
        self.assertEqual(device["lighthouse"]["hosts"], ["10.64.0.2"])
        self.assertEqual(device["pki"]["blocklist"], ["a" * 64, "b" * 64])
        self.assertEqual(json.loads(network.as_text(device)), device)

    def test_bad_places_and_missing_relays_are_refused(self):
        for place in ("relay.example.com", "relay.example.com:0", "relay.example.com:70000", "a b:1", ":4242", "x:1\n", "[nope]:1", None,
                      "relay.example.com:٤"):
            with self.subTest(place=place), self.assertRaises(ValueError):
                network.checked_place(place)
        self.assertEqual(network.checked_place("[2001:db8::1]:4242"), "[2001:db8::1]:4242")
        for relays in ({}, {"10.64.0.2": []}, {"nope": RELAY}):
            with self.subTest(relays=relays), self.assertRaises(ValueError):
                network.settings("device", "/x", relays, 8742, listen="::")

    def test_the_fleets_range_stays_clear_of_networks_already_in_use(self):
        import ipaddress
        for _ in range(50):
            net = ipaddress.ip_network(network.choose_network(["10.64.0.0/10", "10.128.5.7/10", "192.168.1.9/24"]))
            self.assertTrue(net.subnet_of(ipaddress.ip_network("10.192.0.0/10")))
        with self.assertRaises(ValueError):
            network.choose_network(["10.0.0.0/8"])


class JoiningTests(LinkCase):
    def setUp(self):
        super().setUp()
        self.set_up()
        self.codes = joining.Joining(self.ca, 8742, clock=lambda: self.now)

    def ask(self, inside, name="new-pi", key=None):
        nonce, body, signature = joining.question(inside, name, key or public_key())
        return nonce, self.codes.answer(inside["id"], nonce, body, signature)

    def test_a_device_joins_once_with_its_own_key(self):
        code_id, code, until = self.codes.new_code()
        self.assertEqual(until, self.now + 15 * 60)
        self.assertRegex(code, r"\ALINK1-[A-Za-z0-9_-]+\Z")  # Safe to paste into a terminal as it is.
        inside = joining.read_code(f"  {code[:80]}\n{code[80:]} ")
        self.assertEqual((inside["id"], inside["port"], inside["relays"]), (code_id, 8742, self.ca.relays()))
        nonce, (body, signature) = self.ask(inside)
        self.assertIn("CERTIFICATE", joining.certificate_from(inside, nonce, body, signature))
        new = [m for m in self.ca.members() if m["name"] == "new-pi"]
        self.assertEqual([m["role"] for m in new], ["device"])
        with self.assertRaises(signing.Refused):  # Someone else with the same code is too late.
            self.ask(inside, "other-pi")
        self.assertEqual(len(self.ca.members()), 3)

    def test_a_lost_answer_can_be_asked_for_again_by_the_same_device_only(self):
        inside, key = joining.read_code(self.codes.new_code()[1]), public_key()
        asked = [self.ask(inside, key=key) for _ in range(2)]
        certs = [joining.certificate_from(inside, nonce, *answer) for nonce, answer in asked]
        self.assertEqual(certs[0], certs[1])
        self.assertEqual(len(self.ca.members()), 3)

    def test_codes_run_out_and_can_be_cancelled(self):
        first, second = (joining.read_code(self.codes.new_code()[1]) for _ in range(2))
        self.codes.cancel(first["id"])
        with self.assertRaises(signing.Refused):
            self.ask(first)
        self.now += 15 * 60
        with self.assertRaises(signing.Refused):
            self.ask(second)
        self.assertEqual(len(self.ca.members()), 2)

    def test_forged_changed_or_turned_round_messages_are_refused(self):
        inside = joining.read_code(self.codes.new_code()[1])
        nonce, body, signature = joining.question(inside, "new-pi", public_key())
        other = joining.question({**inside, "secret": signing.new_secret()}, "new-pi", public_key())
        for tried in ((inside["id"], nonce, body.replace(b"new-pi", b"old-pi"), signature), (inside["id"], *other),
                      (inside["id"], signing.new_nonce(), body, signature), ("f" * 16, nonce, body, signature),
                      (None, nonce, body, signature), (inside["id"], None, body, signature), (inside["id"], nonce, body, None)):
            with self.subTest(tried=tried), self.assertRaises(signing.Refused):
                self.codes.answer(*tried)
        with self.assertRaises(signing.Refused):  # A question played back as if it were the hub's answer
            joining.certificate_from(inside, nonce, body, signature)
        self.assertEqual(len(self.ca.members()), 2)

    def test_a_bad_name_doesnt_use_up_the_code(self):
        inside = joining.read_code(self.codes.new_code()[1])
        nonce = signing.new_nonce()
        body, signature = signing.pack(inside["secret"], signing.QUESTION, inside["id"], nonce, {"name": "a b", "public_key": public_key()})
        with self.assertRaises(authority.LinkError):
            self.codes.answer(inside["id"], nonce, body, signature)
        self.ask(inside)
        self.assertEqual(len(self.ca.members()), 3)

    def test_waiting_codes_each_have_their_own_address_and_are_limited(self):
        for _ in range(network.JOINING_SLOTS):
            self.codes.new_code()
        with self.assertRaisesRegex(authority.LinkError, "already waiting"):
            self.codes.new_code()
        self.assertEqual(len({c["slot"] for c in self.codes._codes.values()}), network.JOINING_SLOTS)

    def test_no_code_without_a_relay(self):
        self.ca.remove(self.relay)
        with self.assertRaisesRegex(authority.LinkError, "needs a relay"):
            self.codes.new_code()

    def test_damaged_codes_get_a_plain_message(self):
        import zlib
        code = self.codes.new_code()[1]
        inside = joining.read_code(code)

        def packed(data):
            return joining.CODE_START + base64.urlsafe_b64encode(zlib.compress(json.dumps(data).encode())).decode().rstrip("=")
        bad = [None, "", "hello", code[:-20], code[6:], code.replace("LINK1", "LINK2"), joining.CODE_START + "A" * 9000,
               packed("x" * 100_000), packed([]), packed({**inside, "port": "8742"}), packed({**inside, "port": True}),
               packed({**inside, "hub": "example.com"}), packed({**inside, "relays": {}}), packed({**inside, "relays": []}),
               packed({**inside, "relays": {"10.64.0.2": ["x y:1"]}}), packed({**inside, "secret": "short"}),
               packed({k: v for k, v in inside.items() if k != "ca"})]
        for text in bad:
            with self.subTest(text=str(text)[:30]), self.assertRaisesRegex(authority.LinkError, "isn't a whole code"):
                joining.read_code(text)


class ProgramTests(unittest.TestCase):
    """Nothing runs or is installed from a download that isn't exactly the pinned one."""

    def release(self, folder, programs=(("nebula", b"one"), ("nebula-cert", b"two")), kind=tarfile.REGTYPE):
        path = Path(folder) / "release.tar.gz"
        with tarfile.open(path, "w:gz") as tar:
            for name, data in programs:
                member = tarfile.TarInfo(name)
                member.size, member.type, member.linkname = (len(data), kind, "/etc/passwd")
                tar.addfile(member, io.BytesIO(data))
        return path, program.Build("x", program.fingerprint(path), hashlib.sha256(b"one").hexdigest(), hashlib.sha256(b"two").hexdigest())

    def install(self, folder, path, build):
        with unittest.mock.patch.dict(program.BUILDS, {"testbox": build}):
            return program.install(Path(folder) / "app", "testbox", fetch=lambda _b, target: target.write_bytes(path.read_bytes()))

    def test_every_processor_has_a_full_set_of_fingerprints(self):
        self.assertEqual(set(program.BUILDS), {"aarch64", "arm64", "armv7l", "x86_64", "amd64"})
        for build in program.BUILDS.values():
            self.assertTrue(all(re.fullmatch(r"[0-9a-f]{64}", f) for f in build[1:]))
        with self.assertRaisesRegex(program.LinkProgramError, "armv6l"):
            program.build_for("armv6l")

    def test_a_good_download_is_installed_once(self):
        with tempfile.TemporaryDirectory() as folder:
            made = self.release(folder)
            self.assertTrue(self.install(folder, *made))
            app = Path(folder) / "app"
            self.assertEqual(sorted(p.name for p in app.iterdir()), ["nebula", "nebula-cert"])
            self.assertTrue(os.access(app / "nebula", os.X_OK))
            self.assertFalse(self.install(folder, *made))
            (app / "nebula").write_bytes(b"changed by someone")
            self.assertTrue(self.install(folder, *made))  # A changed program is put right.
            self.assertEqual((app / "nebula").read_bytes(), b"one")

    def test_a_wrong_download_installs_nothing_and_leaves_the_old_one(self):
        with tempfile.TemporaryDirectory() as folder:
            path, build = self.release(folder)
            self.install(folder, path, build)
            zero = "0" * 64
            links = self.release(folder, kind=tarfile.SYMTYPE)
            missing = self.release(folder, (("../nebula", b"one"), ("nebula-cert", b"two")))
            path, build = self.release(folder)
            newer = build._replace(nebula="1" * 64)  # So it counts as not installed yet.
            for what, made in {"archive": (path, build._replace(archive=zero, nebula=zero)), "program": (path, newer), "links": links,
                               "paths": missing}.items():
                with self.subTest(what=what), self.assertRaises(program.LinkProgramError) as caught, \
                        unittest.mock.patch.object(program, "installed", return_value=False):
                    self.install(folder, *made)
                self.assertIn("Nothing was installed", str(caught.exception))
                self.assertEqual(sorted(p.name for p in (Path(folder) / "app").iterdir()), ["nebula", "nebula-cert"])
                self.assertEqual((Path(folder) / "app" / "nebula").read_bytes(), b"one")

    def test_the_download_stays_encrypted_and_has_a_size_limit(self):
        handler = program._HttpsOnly()
        with self.assertRaises(program.LinkProgramError):
            handler.redirect_request(None, None, 302, "", {}, "http://example.com/x")

        class Endless(io.RawIOBase):
            def read(self, size=-1):
                return b"x" * size
        opener = unittest.mock.Mock()
        opener.open.return_value = Endless()
        with tempfile.TemporaryDirectory() as folder, self.assertRaisesRegex(program.LinkProgramError, "bigger"):
            program.download(program.BUILDS["arm64"], Path(folder) / "x", opener)
        self.assertTrue(program.SOURCE.startswith("https://"))


if __name__ == "__main__":
    unittest.main()
