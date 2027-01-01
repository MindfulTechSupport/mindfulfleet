# SPDX-License-Identifier: MIT
"""The actions a hub may ask for. Named actions only: there is no way to send a command line.

Both ends check against this list: the hub before it queues an action, and the device again before it acts.
"""

from collections import namedtuple

# args: {name: (allowed values)}. changes: whether it changes anything on the device.
# confirm: what to ask before doing it, or "" when there is nothing to confirm.
Action = namedtuple("Action", "name label args changes meaning confirm")

ACTIONS = {action.name: action for action in (
    Action("find-me", "Find me", {}, False, "Blinks the device's green light for 30 seconds", ""),
    Action("pause-mining", "Pause mining", {}, True, "Stops the miner's service until it's resumed or the device restarts",
           "Mining stops until you press Resume mining or it restarts."),
    Action("resume-mining", "Resume mining", {}, True, "Starts the miner's service again", ""),
    Action("restart-miner", "Restart miner", {}, True, "Restarts the miner's service",
           "Mining stops for a moment, then starts again."),
    Action("restart-reporter", "Restart reporter", {}, True, "Restarts the service that sends readings to the hub", ""),
    Action("reboot", "Reboot", {}, True, "Restarts the whole device cleanly", "Everything on it stops for a minute or two."),
    Action("shut-down", "Shut down", {}, True, "Shuts the device down cleanly",
           "It can't be turned back on from here: someone has to unplug it and plug it back in."),
    Action("restart-wifi", "Restart Wi-Fi", {}, True, "Turns Wi-Fi off and straight back on, so it connects afresh",
           "Its card goes quiet for up to a minute while Wi-Fi connects again."),
    Action("show-log", "Show log", {"of": ("reporter", "miner", "remote")}, False,
           "Shows the newest lines of a service's log, with anything that looks like a key or wallet hidden", ""),
    Action("update-now", "Update now", {}, True,
           "Installs the newest official release on it now, the same as Update all does; a device on hold is left alone",
           "Its own services restart for a moment while it updates."),
    Action("cpu-speed", "CPU speed", {"to": ("full speed", "2.2 GHz", "2.0 GHz", "1.8 GHz", "1.6 GHz", "1.5 GHz")}, True,
           "Sets the processor's top speed, live: nothing is saved, and it's back to full speed after a restart",
           "It runs at that top speed until you set it back or it restarts."),
    Action("thermal-guard", "Thermal guard", {"at": ("75 °C (167 °F)", "78 °C (172 °F)", "80 °C (176 °F)", "off")}, True,
           "Plus: slows the processor a step at a time when it gets this hot, and speeds it back up once it has cooled",
           "While it's on, the processor runs slower whenever it's this hot."),
)}

# Paid parts (the flavor's plus plan): the hub refuses them on the free plan.
PLUS_ONLY = frozenset({"thermal-guard"})

# These go to one device at a time, never to every device at once. They all answer first and act afterwards, so
# their "done" means "about to happen": it can't be what lets the next device go. (Update all does the fleet-wide update,
# one device first, waiting until it's back on the new version.)
ONE_AT_A_TIME = frozenset({"reboot", "shut-down", "restart-wifi", "update-now"})
# How much of a result the hub keeps, and which results keep their line breaks.
RESULT_LIMITS = {"show-log": 3000}
RESULT_LIMIT = 500
MULTILINE = frozenset({"show-log"})


def checked(name, args=None):
    """(action, args) when the name and every argument are on the list; ValueError otherwise."""
    action = ACTIONS.get(name) if isinstance(name, str) else None
    args = {} if args is None else args
    if action is None or not isinstance(args, dict) or set(args) != set(action.args):
        raise ValueError("that action isn't on the list")
    for key, allowed in action.args.items():
        if not isinstance(args[key], str) or args[key] not in allowed:
            raise ValueError("that action isn't on the list")
    return action, dict(args)
