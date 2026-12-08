"""Shared by every test.

No test may reach the network. Everything that would talk to Humble is
faked (see FakeHumble and FakeSite), and a test that slips past the
fakes should fail loudly rather than quietly depend on Humble being up,
or on whatever account the machine running it is signed in to.
Connections to this machine itself are fine: asyncio and Textual use
them internally.
"""
import logging
import socket

import pytest

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost", ""}


class NetworkUsed(RuntimeError):
    pass


def _local(address):
    if not isinstance(address, tuple):
        return True                   # a unix socket path
    return str(address[0]) in LOCAL_HOSTS


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    getaddrinfo = socket.getaddrinfo

    def guarded_connect(self, address):
        if self.family == getattr(socket, "AF_UNIX", None) or _local(address):
            return connect(self, address)
        raise NetworkUsed(f"a test tried to connect to {address}")

    def guarded_connect_ex(self, address):
        if self.family == getattr(socket, "AF_UNIX", None) or _local(address):
            return connect_ex(self, address)
        raise NetworkUsed(f"a test tried to connect to {address}")

    def guarded_getaddrinfo(host, *args, **kwargs):
        if host is None or str(host) in LOCAL_HOSTS:
            return getaddrinfo(host, *args, **kwargs)
        raise NetworkUsed(f"a test tried to look up {host}")

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


@pytest.fixture(autouse=True)
def no_settings_file(monkeypatch):
    """Tests never read the settings of whoever runs them"""
    monkeypatch.setenv("HBD_CONFIG", "")


@pytest.fixture(autouse=True)
def log_lines_at_info(caplog):
    """Every test sees what a run logs: hbd has no levels below INFO"""
    caplog.set_level(logging.INFO)
