"""The voice gateway's part of DAVE, Discord's end-to-end voice encryption.

DAVE is MLS (RFC 9420) with the voice server as "external sender": it signs the
proposals that add members, and the clients do everything else. ``davey`` plays
the clients. It has no call for the server's part, so this writes those two
messages by hand. Byte layouts: RFC 9420 sections 6 and 12.1.8.1, and
https://daveprotocol.com/ (opcodes 25 and 27).
"""

import struct

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

_MLS10 = b"\x00\x01"
_PUBLIC_MESSAGE = b"\x00\x01"
_EXTERNAL_SENDER = b"\x02" + bytes(4)  # sender type, index 0
_PROPOSAL, _ADD = b"\x02", b"\x00\x01"


def _vector(data: bytes) -> bytes:
    """A variable-length MLS vector: its size, then the bytes."""
    size = len(data)
    if size < 1 << 6:
        return bytes([size]) + data
    if size < 1 << 14:
        return struct.pack(">H", 0x4000 | size) + data
    return struct.pack(">I", 0x8000_0000 | size) + data


class ExternalSender:
    """Signs "add this member" proposals, as Discord's voice server does."""

    def __init__(self) -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        public = self._key.public_key().public_bytes(
            Encoding.X962, PublicFormat.UncompressedPoint
        )
        #: Payload of opcode 25: the public key and a basic credential.
        self.package = _vector(public) + b"\x00\x01" + _vector(b"\x00")

    def propose_add(self, channel_id: int, epoch: int, key_package: bytes) -> bytes:
        """Payload of opcode 27 that adds the owner of ``key_package``."""
        content = _vector(struct.pack(">Q", channel_id)) + struct.pack(">Q", epoch)
        content += _EXTERNAL_SENDER + _vector(b"") + _PROPOSAL + _ADD + key_package
        message = _MLS10 + _PUBLIC_MESSAGE + content
        signed = _vector(b"MLS 1.0 FramedContentTBS") + _vector(message)
        signature = self._key.sign(signed, ec.ECDSA(SHA256()))
        return b"\x00" + _vector(message + _vector(signature))
