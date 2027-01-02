# SPDX-License-Identifier: MIT
"""The Link: one private, encrypted network per fleet, so devices can join and be reached from anywhere.

It runs Nebula (MIT licence, github.com/slackhq/nebula). program.py fetches a pinned, checked copy; authority.py is the
fleet's own certificate authority; network.py writes each computer's settings; joining.py adds a device with a one-time code.
"""
