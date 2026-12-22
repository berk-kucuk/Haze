"""Loopback ports for the host's two servers.

The onion service is published before the servers behind it start, so its port
numbers have to be decided first. They used to be random numbers nobody had
checked: when one was already taken, the server failed silently and the session
stayed up with nothing behind its address. Binding the socket here and handing
that same socket to the server leaves no moment for anyone else to take it.
"""
from __future__ import annotations

import socket


def reserve() -> socket.socket:
    """A socket bound to a free loopback port, not listening yet."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setblocking(False)
    s.bind(("127.0.0.1", 0))
    return s


def free_port() -> int:
    """A port that is free right now, for a program that binds it itself (tor)."""
    with reserve() as s:
        return s.getsockname()[1]
