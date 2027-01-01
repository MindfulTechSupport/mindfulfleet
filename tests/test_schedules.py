"""Scheduled actions (#52, Plus): what can be scheduled, pressing at the right minute in the right time zone, and never
late, never twice, never without Plus."""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "hub"), str(ROOT / "tools"), str(ROOT / "tests")]
import remote  # noqa: E402
import schedules  # noqa: E402
from test_remote import OTHER, PI, HubCase  # noqa: E402

# Monday 4 January 2027, 03:30 in Denver (UTC-7 in winter).
MONDAY_0330_DENVER = datetime(2027, 1, 4, 10, 30, tzinfo=timezone.utc).timestamp()


def weekly_reboot(**change):
    return {"action": "reboot", "args": {}, "devices": [PI], "days": [0], "time": "03:30", "zone": "America/Denver", **change}


class ScheduleTests(HubCase):
    def setUp(self):
        super().setUp()
        self.pair(PI)
        self.pair(OTHER)
        self.plus = [True]
        self.make()

    def make(self):
        self.synced = [True]
        self.schedules = schedules.Schedules(self.folder / "schedules.json", self.remote, self.fleet.names,
                                             plus=lambda: self.plus[0], clock=lambda: self.now[0], clock_set=lambda: self.synced[0])

    def test_only_safe_buttons_and_sensible_times(self):
        for bad, words in ((weekly_reboot(action="shut-down"), "can't be scheduled"),
                           (weekly_reboot(action="show-log", args={"of": "miner"}), "can't be scheduled"),
                           (weekly_reboot(devices=[PI, OTHER]), "one Pi at a time"),
                           (weekly_reboot(devices=["fedcba9876543210"]), "Remote isn't on"),
                           (weekly_reboot(devices=[]), "Pick at least one Pi"),
                           (weekly_reboot(days=[]), "Pick at least one day"), (weekly_reboot(days=[7]), "Pick at least one day"),
                           (weekly_reboot(days=[True]), "Pick at least one day"),
                           (weekly_reboot(time="3:30"), "Pick a time"), (weekly_reboot(time="24:00"), "Pick a time"),
                           (weekly_reboot(zone="Mars/Olympus"), "time zone"), (weekly_reboot(zone="../../etc/passwd"), "time zone"),
                           (weekly_reboot(action="cpu-speed", args={"to": "9 GHz"}), "can't be scheduled"), ("x", "bad request")):
            with self.subTest(bad=str(bad)[:60]), self.assertRaisesRegex(schedules.ScheduleError, words):
                self.schedules.add(bad, "192.0.2.1")
        self.assertEqual(self.schedules.status()["schedules"], [])

    def test_presses_once_at_its_minute_in_its_own_time_zone(self):
        made = self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.now[0] = MONDAY_0330_DENVER - 60
        self.assertEqual(self.schedules.tick(), [])
        self.now[0] = MONDAY_0330_DENVER + 5
        self.assertEqual(self.schedules.tick(), [made["id"]])
        self.now[0] += 20
        self.assertEqual(self.schedules.tick(), [])  # Once a minute, not every tick.
        entry = self.remote.status()["log"][0]
        self.assertEqual((entry["action"], entry["device"], entry["who"]), ("reboot", PI, f"schedule {made['id']}"))
        self.now[0] = MONDAY_0330_DENVER + 86400  # Tuesday: not one of its days.
        self.assertEqual(self.schedules.tick(), [])
        self.now[0] = MONDAY_0330_DENVER + 7 * 86400
        self.assertEqual(self.schedules.tick(), [made["id"]])

    def test_a_missed_minute_is_never_made_up(self):
        self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.now[0] = MONDAY_0330_DENVER + 120  # The hub was off at 03:30.
        self.assertEqual(self.schedules.tick(), [])
        self.assertEqual(self.remote.status()["log"], [])

    def test_a_change_on_several_pis_goes_to_one_first(self):
        self.schedules.add(weekly_reboot(action="pause-mining", devices=[PI, OTHER]), "192.0.2.1")
        self.now[0] = MONDAY_0330_DENVER
        self.schedules.tick()
        self.assertEqual(sorted(e["state"] for e in self.remote.status()["log"]), ["held", "waiting"])

    def test_nothing_runs_without_plus_and_it_says_so(self):
        self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.plus[0] = False
        self.now[0] = MONDAY_0330_DENVER
        self.assertEqual(self.schedules.tick(), [])
        self.assertEqual(self.remote.status()["log"], [])
        self.assertIn("MindfulFleet Plus", self.schedules.status()["schedules"][0]["note"])

    def test_a_pi_that_left_remote_says_why_and_forgetting_it_removes_it(self):
        self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.schedules.add(weekly_reboot(action="restart-miner", devices=[PI, OTHER]), "192.0.2.1")
        self.remote.forget(PI)
        self.now[0] = MONDAY_0330_DENVER
        self.schedules.tick()
        self.assertTrue(all("Couldn't run" in s["note"] for s in self.schedules.status()["schedules"]))
        self.schedules.forget_device(PI)
        self.assertEqual([s["devices"] for s in self.schedules.status()["schedules"]], [[OTHER]])

    def test_kept_across_a_restart_and_a_damaged_file_stops_everything(self):
        self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.make()
        self.assertEqual(len(self.schedules.status()["schedules"]), 1)
        saved = json.loads((self.folder / "schedules.json").read_text())
        saved.append({"action": "shut-down", "devices": [PI], "days": [0], "time": "03:30", "zone": "UTC"})
        (self.folder / "schedules.json").write_text(json.dumps(saved))
        self.make()
        self.assertEqual([s["action"] for s in self.schedules.status()["schedules"]], ["reboot"])  # The bad one never runs.
        (self.folder / "schedules.json").write_text("{oops")
        self.make()
        self.assertIn("schedules.json", self.schedules.status()["problem"])
        self.now[0] = MONDAY_0330_DENVER
        self.assertEqual(self.schedules.tick(), [])
        with self.assertRaises(schedules.ScheduleError):
            self.schedules.add(weekly_reboot(), "192.0.2.1")

    def test_two_restarts_never_land_together_and_the_browser_cant_set_the_history(self):
        self.schedules.add(weekly_reboot(), "192.0.2.1")
        with self.assertRaisesRegex(schedules.ScheduleError, "15 minutes apart"):
            self.schedules.add(weekly_reboot(devices=[OTHER], time="03:40"), "192.0.2.1")
        self.schedules.add(weekly_reboot(devices=[OTHER], time="03:45"), "192.0.2.1")
        self.schedules.add(weekly_reboot(devices=[OTHER], days=[1]), "192.0.2.1")  # Another day is fine.
        made = self.schedules.add(weekly_reboot(action="restart-miner", last="2027-01-04 03:30", note="x" * 9000), "192.0.2.1")
        self.assertEqual((made["last"], made["note"]), ("", ""))
        self.now[0] = MONDAY_0330_DENVER
        self.assertIn(made["id"], self.schedules.tick())

    def test_nothing_runs_until_the_clock_is_set(self):
        self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.synced[0] = False
        self.now[0] = MONDAY_0330_DENVER
        self.assertEqual(self.schedules.tick(), [])
        with tempfile.TemporaryDirectory() as folder:
            flag = Path(folder) / "timesync" / "synchronized"
            self.assertTrue(schedules.clock_is_set(flag))  # No timesyncd: nothing to wait for.
            flag.parent.mkdir()
            self.assertFalse(schedules.clock_is_set(flag))
            flag.write_text("")
            self.assertTrue(schedules.clock_is_set(flag))

    def test_removing(self):
        made = self.schedules.add(weekly_reboot(), "192.0.2.1")
        self.schedules.remove(made["id"])
        with self.assertRaisesRegex(schedules.ScheduleError, "already gone"):
            self.schedules.remove(made["id"])


class ScheduleRouteTests(HubCase):
    def start(self):
        self.remote = remote.Remote(self.folder, clock=lambda: self.now[0])
        self.schedules = schedules.Schedules(self.folder / "schedules.json", self.remote, self.fleet.names)
        import threading
        from http.server import ThreadingHTTPServer

        import mindful_fleet_hub as hub
        import plan as plans
        self.plan_file = self.folder / "plan"
        server = ThreadingHTTPServer(("127.0.0.1", 0), hub.make_handler(self.fleet, "example-token", passwords=self.auth,
                                                                         remote=self.remote, schedules=self.schedules,
                                                                         plan=plans.Plan(self.plan_file)))
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.port, self.hub_url, self.cookie = server.server_port, f"http://127.0.0.1:{server.server_port}", None

    def test_adding_needs_the_unlock_and_plus(self):
        self.pair()
        self.sign_in(unlock=False)
        self.assertEqual(self.call("/api/remote/schedule", weekly_reboot())[0], 403)  # Locked.
        self.assertEqual(self.call("/api/remote/unlock", {"password": "a long example password"})[0], 200)
        status, answer = self.call("/api/remote/schedule", weekly_reboot())
        self.assertEqual(status, 403)
        self.assertIn("MindfulFleet Plus", answer["error"])
        self.plan_file.write_text("owner\n")
        status, answer = self.call("/api/remote/schedule", weekly_reboot())
        self.assertEqual(status, 200)
        self.assertEqual(self.call("/api/remote")[1]["scheduled"]["schedules"][0]["id"], answer["schedule"]["id"])
        self.assertEqual(self.call("/api/remote/schedule", weekly_reboot(action="shut-down"))[0], 400)
        self.assertEqual(self.call("/api/remote/unschedule", {"id": answer["schedule"]["id"]})[0], 200)


if __name__ == "__main__":
    unittest.main()
