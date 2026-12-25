"""The phone, in this process and without an app."""

import socket

from phone import Phone


def test_closed_phone_frees_its_port_at_once() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as server:
        server.bind(("127.0.0.1", 0))
        phone = Phone("127.0.0.1", server.getsockname()[1])
        assert phone.port
        phone.close()
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as next_one:
            next_one.bind(("127.0.0.1", phone.port))
