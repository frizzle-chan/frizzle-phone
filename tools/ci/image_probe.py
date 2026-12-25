"""Runs inside the image: check what only the image can show.

That is its user, its system libraries, and that the native code in the packages
works with them. tools/ci/smoke-image.sh pipes this to the image's `python`.
"""

import contextlib
import ctypes
import hashlib
import locale
import math
import os
import secrets
import struct
import sys
import time
import urllib.error
import urllib.request
from array import array
from importlib.resources import files
from pathlib import Path

import davey
import nacl.secret
import numpy as np
import soxr
from discord import opus

import frizzle_phone
from frizzle_phone.database import _MIGRATIONS_DIR


def check_environment() -> None:
    assert sys.version_info[:2] == (3, 15), sys.version
    assert (os.getuid(), os.getgid(), os.getcwd()) == (1000, 1000, "/app")
    assert Path("/app/.commit_sha").read_text().strip()
    assert locale.setlocale(locale.LC_ALL, "") == "en_US.UTF-8"
    assert time.tzname == ("CST", "CDT"), time.tzname  # with TZ=America/Chicago
    assert list(_MIGRATIONS_DIR.glob("*.sql"))
    assert (files(frizzle_phone) / "templates" / "extensions.html").is_file()
    # Any answer shows that the certificates work, a refusal too.
    with contextlib.suppress(urllib.error.HTTPError):
        urllib.request.urlopen("https://discord.com/api/v10/gateway", timeout=20)


def check_native_libraries() -> int:
    libraries = [
        path
        for path in Path("/app/frizzle-phone.runfiles").rglob("*.so*")
        if path.is_file()
    ]
    for library in libraries:
        ctypes.CDLL(str(library))
    return len(libraries)


def check_opus() -> bytes:
    """Encode a tone and decode it again; return one packet."""
    frames = opus.Encoder.SAMPLES_PER_FRAME
    encoder, decoder = opus.Encoder(), opus.Decoder()
    encoded, sent, received = [], array("h"), array("h")
    for start in range(0, frames * 50, frames):
        pcm = array("h")
        for i in range(start, start + frames):
            sample = int(12000 * math.sin(2 * math.pi * 440 * i / 48000))
            pcm.extend((sample, sample))
        encoded.append(encoder.encode(pcm.tobytes(), frames))
        sent.extend(pcm)
        received.frombytes(decoder.decode(encoded[-1], fec=False))
    # Compare the spectra: the codec delays the signal.
    peaks = [
        int(np.abs(np.fft.rfft(np.array(x[0::2], float)[-48000 // 2 :])).argmax()) * 2
        for x in (sent, received)
    ]
    loudness = [float(np.std(np.array(x, float)[-48000:])) for x in (sent, received)]
    assert peaks == [440, 440], peaks
    assert 0.9 < loudness[1] / loudness[0] < 1.1, loudness
    return encoded[-1]


# --- DAVE, Discord's end-to-end encryption: a call between two members ---

# P-256, for the voice server's signature; the image has no library that signs.
P = 2**256 - 2**224 + 2**192 + 2**96 - 1
N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
G = (
    0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296,
    0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5,
)
type Point = tuple[int, int] | None


def _add(a: Point, b: Point) -> Point:
    if a is None or b is None:
        return a or b
    if a[0] == b[0] and (a[1] + b[1]) % P == 0:
        return None
    if a == b:
        slope = (3 * a[0] * a[0] - 3) * pow(2 * a[1], -1, P)
    else:
        slope = (b[1] - a[1]) * pow(b[0] - a[0], -1, P)
    x = (slope * slope - a[0] - b[0]) % P
    return x, (slope * (a[0] - x) - a[1]) % P


def _times_g(factor: int) -> tuple[int, int]:
    result: Point = None
    addend: Point = G
    while factor:
        if factor & 1:
            result = _add(result, addend)
        addend = _add(addend, addend)
        factor >>= 1
    assert result
    return result


def _der_integer(value: int) -> bytes:
    data = value.to_bytes(value.bit_length() // 8 + 1, "big")
    return bytes([2, len(data)]) + data


def _sign(key: int, message: bytes) -> bytes:
    digest = int.from_bytes(hashlib.sha256(message).digest(), "big")
    nonce = secrets.randbelow(N - 1) + 1
    r = _times_g(nonce)[0] % N
    s = pow(nonce, -1, N) * (digest + r * key) % N
    body = _der_integer(r) + _der_integer(s)
    return bytes([0x30, len(body)]) + body


def _vector(data: bytes) -> bytes:
    """A variable-length vector (RFC 9420 section 2.1.2)."""
    if len(data) < 1 << 6:
        return bytes([len(data)]) + data
    return struct.pack(">H", 0x4000 | len(data)) + data


def check_dave(packet: bytes) -> None:
    channel, alice_id, bob_id = 1001, 2001, 2002
    key = secrets.randbelow(N - 1) + 1
    x, y = _times_g(key)
    public = b"\x04" + x.to_bytes(32, "big") + y.to_bytes(32, "big")
    external_sender = _vector(public) + b"\x00\x01" + _vector(b"\x00")

    alice = davey.DaveSession(1, alice_id, channel)
    bob = davey.DaveSession(1, bob_id, channel)
    alice.set_external_sender(external_sender)
    bob.set_external_sender(external_sender)
    alice.get_serialized_key_package()

    # The server proposes to add Bob (RFC 9420 sections 6 and 12.1.8.1).
    message = (
        b"\x00\x01\x00\x01"  # MLS 1.0, public message
        + _vector(struct.pack(">Q", channel))
        + bytes(8)  # epoch
        + b"\x02\x00\x00\x00\x00"  # external sender 0
        + _vector(b"")
        + b"\x02\x00\x01"  # proposal, add
        + bob.get_serialized_key_package()
    )
    signature = _sign(key, _vector(b"MLS 1.0 FramedContentTBS") + _vector(message))
    commit = alice.process_proposals(
        davey.ProposalsOperationType.append, _vector(message + _vector(signature))
    )
    assert commit and commit.welcome
    alice.process_commit(commit.commit)
    bob.process_welcome(commit.welcome)
    assert alice.ready and bob.ready
    assert alice.voice_privacy_code == bob.voice_privacy_code

    for sender, sender_id, receiver in (
        (alice, alice_id, bob),
        (bob, bob_id, alice),
    ):
        encrypted = sender.encrypt_opus(packet)
        assert packet not in encrypted
        assert receiver.decrypt(sender_id, davey.MediaType.audio, encrypted) == packet
        damaged = bytes([encrypted[0] ^ 1]) + encrypted[1:]
        try:
            receiver.decrypt(sender_id, davey.MediaType.audio, damaged)
        except ValueError, RuntimeError:
            pass
        else:
            raise AssertionError("davey accepted a damaged packet")


def main() -> None:
    check_environment()
    print("user, locale, time zone, package data and HTTPS work")
    print(check_native_libraries(), "native libraries load")
    packet = check_opus()
    print("discord.py found opus, which encodes and decodes")
    box = nacl.secret.Aead(bytes(32))
    assert box.decrypt(box.encrypt(packet, b"header"), b"header") == packet
    assert len(soxr.resample(np.zeros(48000, np.int16), 48000, 8000)) == 8000
    print("PyNaCl and soxr work")
    check_dave(packet)
    print(f"davey {davey.__version__}: two members hear each other, encrypted")


main()
