# SPDX-License-Identifier: MIT
"""Who may talk to whom inside the Link, and the settings file each computer gets.

Four roles, written into each certificate by the fleet's own authority:
  hub      takes reports and dashboard visits on its one port; may open SSH to a device
  device   reaches the hub's port and nothing else; takes SSH from the hub and nothing else
  joining  a device with a one-time code: reaches the hub's port for 15 minutes, takes nothing
  relay    helps the others find each other and passes on what it can't read; takes nothing and opens nothing

Everything not listed is dropped. Settings are written as JSON, which is also valid YAML, so no value can break out of its place.
"""

import ipaddress
import json
import re
import secrets
import socket

HUB, DEVICE, JOINING, RELAY = ROLES = ("hub", "device", "joining", "relay")
PREFIX = 22  # About 1,000 addresses for each fleet.
RELAY_PORT = 4242
SSH_PORT = 22
JOINING_SLOTS = 16  # The top addresses, kept for devices that are joining.
_HOST = re.compile(r"(?=.{1,253}\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,62})(?:\.[A-Za-z0-9][A-Za-z0-9-]{0,62})*")


def choose_network(avoid=()):
    """A random private range for this fleet, clear of the ranges in avoid (the networks this computer is already on)."""
    taken = [ipaddress.ip_network(a, strict=False) for a in avoid]
    for _ in range(1000):
        net = ipaddress.ip_network((int(ipaddress.ip_address("10.64.0.0")) + (secrets.randbelow(3 * 2**12) << (32 - PREFIX)), PREFIX))
        if not any(t.version == 4 and net.overlaps(t) for t in taken):
            return str(net)
    raise ValueError("no free private range was found")


def hub_address(network):
    return str(ipaddress.ip_network(network)[1])


def joining_addresses(network):
    net = ipaddress.ip_network(network)
    return [str(net[-2 - n]) for n in range(JOINING_SLOTS)]


def member_addresses(network):
    """Every address a device or relay may get, in order."""
    net = ipaddress.ip_network(network)
    return (str(net[n]) for n in range(2, net.num_addresses - 1 - JOINING_SLOTS))


def checked_place(text):
    """A relay's place on the internet as name:port or address:port; ValueError otherwise."""
    host, colon, port = text.rpartition(":") if isinstance(text, str) else ("", "", "")
    if not colon or not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("a relay's address needs a name and a port, such as relay.example.com:4242")
    if host.startswith("[") and host.endswith("]"):
        ipaddress.IPv6Address(host[1:-1])
    elif not _HOST.fullmatch(host):
        raise ValueError("a relay's address needs a name and a port, such as relay.example.com:4242")
    return f"{host}:{int(port)}"


def any_address():
    """Listen on IPv6 and IPv4 where the computer has both (many homes can only connect directly over IPv6)."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as probe:
            probe.bind(("::", 0))
        return "::"
    except OSError:
        return "0.0.0.0"  # noqa: S104 - outgoing tunnels only; everything unasked for is dropped


def _rules(role, hub_port):
    def rule(port, *groups):
        return [{"port": port, "proto": "tcp", "group": group} for group in groups]
    return {  # (out, in)
        HUB: (rule(SSH_PORT, DEVICE), rule(hub_port, DEVICE, JOINING)),
        DEVICE: (rule(hub_port, HUB), rule(SSH_PORT, HUB)),
        JOINING: (rule(hub_port, HUB), []),
        RELAY: ([], []),
    }[role]


def settings(role, folder, relays, hub_port, blocked=(), interface="link0", listen=None, relay_port=RELAY_PORT):
    """One computer's Nebula settings. relays: {address in the Link: [places on the internet]}."""
    if role not in ROLES:
        raise ValueError("no such role")
    if role != RELAY and not relays:
        raise ValueError("the Link needs at least one relay")
    places = {str(ipaddress.IPv4Address(a)): [checked_place(p) for p in found] for a, found in relays.items()}
    if not all(places.values()):
        raise ValueError("every relay needs an address on the internet")
    is_relay = role == RELAY
    out, into = _rules(role, hub_port)
    return {
        "pki": {"ca": f"{folder}/ca.crt", "cert": f"{folder}/host.crt", "key": f"{folder}/host.key",
                "blocklist": sorted(blocked), "disconnect_invalid": True},
        "static_host_map": {} if is_relay else places,
        "lighthouse": {"am_lighthouse": is_relay, "interval": 10, "hosts": [] if is_relay else list(places)},
        "listen": {"host": listen or any_address(), "port": relay_port if is_relay else 0},
        "punchy": {"punch": True, "respond": True},
        "relay": {"am_relay": is_relay, "use_relays": not is_relay, "relays": [] if is_relay else list(places)},
        # A relay has no door into its own computer at all, so it needs no special rights to run.
        "tun": {"disabled": True} if is_relay else {"disabled": False, "dev": interface, "mtu": 1300},
        "local_api": {"control": {"enabled": False}},
        "logging": {"level": "info", "format": "text"},
        "firewall": {"outbound_action": "drop", "inbound_action": "drop", "outbound": out, "inbound": into},
    }


def as_text(data):
    return json.dumps(data, indent=2) + "\n"
