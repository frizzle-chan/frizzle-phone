"""Would the image trust the real Discord?

No scenario with the fake Discord can tell: an image gets our throwaway CA
*instead of* its own certificates there. So this server presents the real chain of
discord.com (discord-chain.pem; it is public). It has no key for it and cannot go
on, but by then OpenSSL has judged the chain, and the app dies with what it thought.
OpenSSL looks for the root before it looks at dates, so it does not matter that the
chain expires.

To refresh it: openssl s_client -connect discord.com:443 -showcerts
"""

from __future__ import annotations

import contextlib
import re
import socket
import ssl
import struct
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Self

from container import Runtime, Sandbox, ThrowawayCA, _mountable, bind_host

CHAIN = Path(__file__).with_name("discord-chain.pem")


def _sized(data: bytes, size: int = 3) -> bytes:
    return len(data).to_bytes(size, "big") + data


def _hello() -> bytes:
    """ServerHello, Certificate, ServerHelloDone, in TLS 1.2, where all is readable."""
    pem = re.findall("-----BEGIN.+?-----END CERTIFICATE-----", CHAIN.read_text(), re.S)
    chain = b"".join(_sized(ssl.PEM_cert_to_DER_cert(cert)) for cert in pem)
    # version, random, no session, ECDHE-ECDSA-AES128-GCM-SHA256, no compression,
    # extension "secure renegotiation"
    server = b"\x03\x03" + 32 * b"e" + b"\0" + b"\xc0\x2b" + b"\0"
    server += _sized(b"\xff\x01\0\x01\0", 2)
    messages = (2, server), (11, _sized(chain)), (14, b"")
    records = [bytes([kind]) + _sized(body) for kind, body in messages]
    return b"".join(struct.pack(">BHH", 22, 0x0303, len(r)) + r for r in records)


class _ChainServer:
    def __init__(self) -> None:
        self._socket = socket.create_server((bind_host(), 0))
        self.port: int = self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._socket.close()

    def _serve(self) -> None:
        while True:
            try:
                client, _ = self._socket.accept()
            except OSError:
                return  # closed
            # What counts is what the client logs, however the connection ends.
            with client, contextlib.suppress(OSError):
                client.settimeout(10)
                client.recv(65536)  # ClientHello
                client.sendall(_hello())
                while client.recv(65536):
                    pass


class _OwnTrust(Runtime):
    """Takes back the variables with which ``Sandbox.run`` replaces the trust store."""

    def __call__(self, *args: str, **options: Any) -> str:
        ours = re.compile("(SSL_CERT_FILE|SSL_CERT_DIR|(REQUESTS|CURL)_CA_BUNDLE)=")
        kept: list[str] = []
        for arg in args:
            if ours.match(arg) and kept[-1] == "-e":
                kept.pop()
            else:
                kept.append(arg)
        return super().__call__(*kept, **options)


def verdict(output: str) -> bool | None:
    """What OpenSSL's error message says about the root; None if there is none."""
    if re.search(
        "unable to get (local )?issuer certificate|self.signed certificate", output
    ):
        return False
    # Got past the root, and then missed our key exchange or saw the date.
    if re.search("unexpected.message|certificate has expired", output, re.I):
        return True
    return None


def trusts_discord(image: str, *, timeout: float = 60) -> bool:
    """Start ``image`` with its own trust store, and show it Discord's chain."""
    found = Runtime.detect()
    runtime = _OwnTrust(found.binary, found.is_podman)
    with (
        tempfile.TemporaryDirectory(prefix="e2e-", dir=_mountable()) as directory,
        _ChainServer() as server,
        Sandbox(
            discord_port=server.port, ca=ThrowawayCA(Path(directory)), runtime=runtime
        ) as sandbox,
    ):
        token = {"DISCORD_TOKEN": "e2e-dummy-token"}
        app = sandbox.run(image, env=token, dead_end_route=True)
        deadline = time.monotonic() + timeout
        while (judged := verdict(app.logs())) is None:
            app.assert_running()
            if time.monotonic() > deadline:
                raise AssertionError(
                    f"no word about Discord's certificate within {timeout:g} s"
                )
            time.sleep(0.2)
        return judged
