"""Linux servers, laptops and drive health (D-102, D-106 and Mining Help's spark): the system-checks add-on, what the hub
keeps of it, and the warnings on the card. Every reading comes from a made-up system folder, so nothing here needs a
real disk, battery or RAID."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "hub"), str(ROOT / "reporter")]
import health  # noqa: E402
import mindful_fleet_hub as hub  # noqa: E402
import mindful_fleet_reporter as reporter  # noqa: E402

checks = reporter._ADDONS["system-checks"]


def put(root, path, text):
    target = Path(root) / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)


class FakeSystem(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def usb_drive(self, name="sda", driver="uas", errors="0x3"):
        """A drive behind a USB bridge, laid out the way sysfs lays it out."""
        device = self.root / "sys/devices/platform/usb/1-1"
        put(device, "idVendor", "174c\n")
        put(device, "idProduct", "55aa\n")
        put(device, "manufacturer", "ASMedia\n")
        put(device, "product", "ASM1153E\n")
        interface = device / "1-1:1.0"
        put(interface, "bInterfaceNumber", "00\n")
        drivers = self.root / "sys/bus/usb/drivers" / driver
        drivers.mkdir(parents=True)
        os.symlink(drivers, interface / "driver")
        disk = interface / "host0/target0:0:0/0:0:0:0"
        put(disk, "model", "Portable SSD    \n")
        put(disk, "ioerr_cnt", errors + "\n")
        block = self.root / "sys/block" / name
        block.mkdir(parents=True)
        os.symlink(disk, block / "device")
        put(block, "size", "1953525168\n")
        put(block, "ro", "0\n")


class DriveTests(FakeSystem):
    def test_a_usb_drive_names_its_bridge_chip_driver_and_errors(self):
        self.usb_drive()
        put(self.root, "sys/block/mmcblk0/size", "62333952\n")
        put(self.root, "sys/block/mmcblk0/ro", "0\n")
        for skipped in ("loop0", "zram0", "ram0", "md0", "dm-0"):
            put(self.root, f"sys/block/{skipped}/size", "100\n")
        put(self.root, "sys/block/sdb/size", "0\n")  # An empty card reader.
        found = checks.read_disks(self.root)
        self.assertEqual([d["name"] for d in found], ["mmcblk0", "sda"])
        usb = found[1]
        self.assertEqual((usb["kind"], usb["model"], usb["size"], usb["errors"]), ("usb", "Portable SSD", 1953525168 * 512, 3))
        self.assertEqual((usb["bridge"], usb["driver"], usb["read_only"]), ("ASMedia ASM1153E (174c:55aa)", "uas", False))
        self.assertEqual((found[0]["kind"], found[0]["bridge"], found[0]["errors"]), ("sd card", None, None))

    def test_a_drive_that_went_read_only_is_caught_either_way(self):
        self.usb_drive()
        put(self.root, "proc/mounts", "/dev/sda2 / ext4 ro,relatime 0 0\n/dev/loop1 /snap squashfs ro 0 0\n")
        self.assertTrue(checks.read_disks(self.root)[0]["read_only"])
        put(self.root, "proc/mounts", "/dev/sda2 / ext4 rw,relatime 0 0\n")
        put(self.root, "sys/block/sda/ro", "1\n")
        self.assertTrue(checks.read_disks(self.root)[0]["read_only"])

    def test_raid_states(self):
        put(self.root, "proc/mdstat", "Personalities : [raid1]\n"
            "md0 : active raid1 sdb1[1] sda1[0]\n      976630464 blocks super 1.2 [2/2] [UU]\n\n"
            "md1 : active raid1 sdc1[0]\n      976630464 blocks super 1.2 [2/1] [U_]\n\n"
            "md2 : active raid5 sdd1[0] sde1[1] sdf1[2]\n      blocks [3/3] [UUU]\n"
            "      [==>..........]  recovery = 12.6% (123/456) finish=80.1min\n\n"
            "md3 : inactive sdg1[0](S)\n      976630464 blocks super 1.2\n\nunused devices: <none>\n")
        found = checks.read_raid(self.root)
        self.assertEqual([(r["name"], r["state"], r["members"]) for r in found],
                         [("md0", "ok", "2/2"), ("md1", "degraded", "1/2"), ("md2", "rebuilding", "3/3"), ("md3", "inactive", None)])


class SystemTests(FakeSystem):
    def test_failed_services_take_only_unit_names(self):
        printed = "nginx.service loaded failed failed A web server\nbad;name.service x\nbackup.timer loaded failed failed Backup\n"
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=printed))
        with mock.patch.object(checks.shutil, "which", return_value="/usr/bin/systemctl"):
            self.assertEqual(checks.read_failed(run), ["nginx.service", "backup.timer"])
        self.assertEqual(run.call_args.args[0][:2], ["systemctl", "--failed"])
        with mock.patch.object(checks.shutil, "which", return_value=None):
            self.assertIsNone(checks.read_failed(run))

    def test_updates_are_counted_from_a_simulation_and_checked_rarely(self):
        printed = ("NOTE: This is only a simulation!\nInst libc6 [2.36-9] (2.36-9+deb12u4 Debian-Security:12/stable-security [arm64])\n"
                   "Inst curl [7.88] (7.88.1-10+deb12u5 Debian:12.5/stable [arm64])\nConf curl (7.88.1)\n")
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout=printed))
        with mock.patch.object(checks.shutil, "which", return_value="/usr/bin/apt-get"):
            self.assertEqual(checks.check_updates(run), {"pending": 2, "security": 1})
        self.assertIn("-s", run.call_args.args[0])  # A simulation: it never installs anything.
        now, calls = [0.0], []
        updates = checks.Updates(check=lambda run: calls.append(1) or {"pending": 0, "security": 0}, clock=lambda: now[0])
        self.assertEqual(updates.get(background=False), {"pending": 0, "security": 0})
        now[0] += checks.UPDATES_EVERY - 1
        updates.get(background=False)
        now[0] += 2
        updates.get(background=False)
        self.assertEqual(len(calls), 2)

    def test_updates_never_hold_up_a_report(self):
        started = []
        with mock.patch.object(checks.threading, "Thread") as thread:
            thread.return_value.start = lambda: started.append(1)
            self.assertIsNone(checks.Updates(check=lambda run: {"pending": 1, "security": 0}).get())
        self.assertEqual(started, [1])

    def test_reboot_needed_iowait_battery_and_temperatures(self):
        self.assertFalse(checks.read_reboot_needed(self.root))
        put(self.root, "run/reboot-required", "*** System restart required ***\n")
        self.assertTrue(checks.read_reboot_needed(self.root))
        wait = checks.IoWait()
        put(self.root, "proc/stat", "cpu  100 0 100 700 100 0 0 0 0 0\n")
        self.assertIsNone(wait.read(self.root))
        put(self.root, "proc/stat", "cpu  110 0 110 720 160 0 0 0 0 0\n")
        self.assertEqual(wait.read(self.root), 60.0)
        for name, text in (("type", "Battery"), ("capacity", "18"), ("status", "Discharging"), ("energy_full", "40000000"),
                           ("energy_full_design", "50000000")):
            put(self.root, f"sys/class/power_supply/BAT0/{name}", text + "\n")
        put(self.root, "sys/class/power_supply/hidpp_battery_0/type", "Battery\n")
        put(self.root, "sys/class/power_supply/hidpp_battery_0/scope", "Device\n")  # A wireless mouse's.
        self.assertEqual(checks.read_battery(self.root), {"percent": 18, "status": "discharging", "health": 80})
        put(self.root, "sys/class/hwmon/hwmon0/name", "cpu_thermal\n")
        put(self.root, "sys/class/hwmon/hwmon0/temp1_input", "51000\n")
        put(self.root, "sys/class/hwmon/hwmon1/name", "nvme\n")
        put(self.root, "sys/class/hwmon/hwmon1/temp1_input", "38850\n")
        put(self.root, "sys/class/hwmon/hwmon1/temp1_label", "Composite\n")
        put(self.root, "sys/class/hwmon/hwmon2/name", "drivetemp\n")
        put(self.root, "sys/class/hwmon/hwmon2/temp1_input", "999999\n")  # Nonsense is left out.
        self.assertEqual(checks.read_temps(self.root), [{"label": "nvme Composite", "c": 38.9}])

    def test_the_addon_reads_a_whole_system_and_the_hub_keeps_it(self):
        self.usb_drive()
        found = checks.read_checks(self.root, run=mock.Mock(side_effect=OSError), updates=checks.Updates(check=lambda run: None),
                                   background=False)
        kept = hub.clean_report({**hub.demo_report("server-1", 40), "checks": found})["checks"]
        self.assertEqual(kept["disks"][0]["bridge"], "ASMedia ASM1153E (174c:55aa)")
        self.assertEqual((kept["raid"], kept["reboot"], kept["battery"], kept["temps"]), ([], False, None, []))

    def test_dmi_names_a_pc_or_server_and_a_board_keeps_its_own_name(self):
        put(self.root, "sys/class/dmi/id/sys_vendor", "Dell Inc.\n")
        put(self.root, "sys/class/dmi/id/product_name", "OptiPlex 7050\n")
        self.assertEqual(reporter.read_model(self.root), "Dell Inc. OptiPlex 7050")
        put(self.root, "sys/class/dmi/id/product_name", "To Be Filled By O.E.M.\n")
        self.assertEqual(reporter.read_model(self.root), "Dell Inc.")
        put(self.root, "proc/device-tree/model", "Raspberry Pi 5 Model B Rev 1.0\x00")
        self.assertEqual(reporter.read_model(self.root), "Raspberry Pi 5 Model B Rev 1.0")


class HubKeepsTests(unittest.TestCase):
    def kept(self, value):
        return hub.clean_report({**hub.demo_report("server-1", 40), "checks": value})["checks"]

    def test_odd_parts_are_dropped_not_the_report(self):
        kept = self.kept({
            "disks": [{"name": "sda", "kind": "usb", "size": 10, "errors": 2, "read_only": "yes", "bridge": "x" * 90},
                      {"name": "../etc", "kind": "usb"}, {"name": 5}, "sdb"] + [{"name": f"sd{c}"} for c in "cdefghijk"],
            "raid": [{"name": "md0", "state": "ok"}, {"name": "md0; x", "state": "ok"}, {"name": "md1", "state": "exploded"}],
            "failed": ["a.service", "rm -rf", 7], "updates": {"pending": -1, "security": 2}, "reboot": "true",
            "iowait": 250, "battery": {"percent": 50, "status": "on fire", "health": 80},
            "temps": [{"label": "nvme", "c": 40}, {"label": "x", "c": 900}, {"c": 30}],
            "wallet": "never kept",
        })
        self.assertEqual([d["name"] for d in kept["disks"]], ["sda", "sdc", "sdd", "sde", "sdf"])  # Only the first 8 are looked at.
        self.assertEqual(kept["disks"][0], {"name": "sda", "kind": "usb", "model": None, "size": 10, "read_only": False, "errors": 2,
                                            "bridge": "x" * 60, "driver": None})
        self.assertEqual(kept["raid"], [{"name": "md0", "state": "ok", "members": None}])
        self.assertEqual((kept["failed"], kept["updates"], kept["reboot"], kept["iowait"]),
                         (["a.service"], {"pending": None, "security": 2}, False, None))
        self.assertEqual(kept["battery"], {"percent": 50, "status": "unknown", "health": 80})
        self.assertEqual(kept["temps"], [{"label": "nvme", "c": 40}, {"label": "sensor", "c": 30}])
        self.assertNotIn("wallet", kept)
        self.assertIsNone(self.kept("everything is fine"))
        self.assertIsNone(self.kept(None))


class CardTests(unittest.TestCase):
    def issues(self, **checks_part):
        summary = health.assess({**hub.demo_report("server-1", 40), "checks": {"disks": [], "raid": [], **checks_part}}, 1)
        return summary["checks"]["level"], [(i["level"], i["text"]) for i in summary["issues"]]

    def test_warnings_in_plain_words(self):
        level, said = self.issues(disks=[{"name": "sda", "read_only": True, "errors": 9}])
        self.assertEqual(level, "bad")
        self.assertIn("Its drive sda has gone read-only.", said[0][1])
        self.assertEqual(self.issues(disks=[{"name": "sda", "read_only": False, "errors": 3}])[0], "warn")
        self.assertEqual(self.issues(raid=[{"name": "md1", "state": "degraded"}])[0], "bad")
        self.assertEqual(self.issues(raid=[{"name": "md1", "state": "rebuilding"}])[0], "warn")
        self.assertIn((health.WARN, "2 services have failed: a.service, b.service."),
                      self.issues(failed=["a.service", "b.service"])[1])
        self.assertIn((health.WARN, "1 security update is waiting to be installed."),
                      self.issues(updates={"pending": 4, "security": 1})[1])
        self.assertEqual(self.issues(updates={"pending": 4, "security": 0}), ("ok", []))
        self.assertEqual(self.issues(reboot=True)[0], "warn")
        self.assertEqual(self.issues(iowait=45.0)[0], "warn")
        self.assertEqual(self.issues(battery={"percent": 9, "status": "discharging"})[0], "bad")
        self.assertEqual(self.issues(battery={"percent": 9, "status": "charging"})[0], "ok")

    def test_a_card_without_checks_is_unchanged(self):
        summary = health.assess(hub.demo_report("pi-1", 40), 1)
        self.assertEqual(summary["checks"], {"level": "ok"})


class InstalledCopyTests(unittest.TestCase):
    def test_the_addon_runs_on_this_computer_from_an_installed_copy(self):
        """A real read of this machine, started like the service starts the reporter (-I, from /)."""
        code = ("import importlib.util, json, sys; s = importlib.util.spec_from_file_location('r', sys.argv[1]); "
                "m = importlib.util.module_from_spec(s); s.loader.exec_module(m); c = m.read_checks(); "
                "print(sorted(c) if c else c)")
        done = subprocess.run([sys.executable, "-I", "-c", code, str(ROOT / "reporter" / "mindful_fleet_reporter.py")], cwd="/",
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), "['battery', 'disks', 'failed', 'iowait', 'raid', 'reboot', 'temps', 'updates']",
                         done.stderr)


if __name__ == "__main__":
    unittest.main()
