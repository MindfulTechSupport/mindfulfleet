# SPDX-License-Identifier: MIT
"""The actions a hub may ask for. Named actions only: there is no way to send a command line.

Both ends check against this list: the hub before it queues an action, and the device again before it acts.
"""

from collections import namedtuple

# args: {name: (allowed values)}. changes: whether it changes anything on the device.
Action = namedtuple("Action", "name label args changes meaning")

ACTIONS = {action.name: action for action in (
    Action("find-me", "Find me", {}, False, "Blinks the device's green light for 30 seconds"),
)}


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
