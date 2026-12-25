"""A fake Discord voice server: websocket, UDP media, and DAVE encryption.

Goes with ``FakeDiscord``, which only sends the bot here (``voice_endpoint``).
What the bot goes through is what production goes through today: voice gateway
version 8, IP discovery, ``aead_xchacha20_poly1305_rtpsize`` on every packet,
and inside that DAVE protocol version 1, with a real MLS group whose other
members are the test's users. So a call only has sound if the image's Opus,
libsodium and davey all work, in both directions.

    voice = VoiceServer()
    with Harness(host_services=voice.services) as harness:
        voice.attach(harness)
        voice.join(alice)
        ...  # the bot joins the voice channel
        voice.wait_encrypted()
        voice.say(alice, 440, seconds=2)
        voice.heard()  # what the bot played into the channel

Protocol: https://discord.com/developers/docs/topics/voice-connections and
https://daveprotocol.com/. Not simulated: resuming, video, moving between
servers, protocol downgrades, and members leaving the MLS group.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import socket
import struct
import threading
import time
from collections.abc import Coroutine
from concurrent.futures import Future
from typing import Any, cast

import av
import numpy as np
from aiohttp import WSMsgType, web
from davey import DaveSession, MediaType, ProposalsOperationType
from nacl.bindings import (
    crypto_aead_xchacha20poly1305_ietf_decrypt as xchacha_decrypt,
)
from nacl.bindings import (
    crypto_aead_xchacha20poly1305_ietf_encrypt as xchacha_encrypt,
)

from audio import Samples, keep
from container import Harness, HostService, bind_host
from dave import ExternalSender
from fake_discord import Obj, Ref
from phone import STALL

HOST, WS_PORT, UDP_PORT = "voice.e2e.test", 8443, 50000
MODE = "aead_xchacha20_poly1305_rtpsize"
RATE, FRAME = 48000, 960
OPUS_SILENCE = b"\xf8\xff\xfe"
OPUS_PAYLOAD_TYPE = 0x78


class VoiceError(AssertionError):
    pass


def _encode_tone(frequency: float, seconds: float) -> list[bytes]:
    encoder = cast(Any, av.CodecContext.create("libopus", "w"))
    encoder.sample_rate, encoder.layout, encoder.format = RATE, "stereo", "s16"
    encoder.bit_rate = 64000
    count = int(seconds * RATE) // FRAME * FRAME
    wave = 12000 * np.sin(2 * np.pi * frequency * np.arange(count) / RATE)
    packets: list[bytes] = []
    for start in range(0, count, FRAME):
        stereo = np.repeat(wave[start : start + FRAME].astype(np.int16), 2)
        frame = av.AudioFrame.from_ndarray(stereo.reshape(1, -1), "s16", "stereo")
        frame.sample_rate, frame.pts = RATE, start
        packets += [bytes(packet) for packet in encoder.encode(frame)]
    return packets


def _decode(frames: list[bytes | None]) -> Samples:
    """Opus frames to mono samples; a frame that was lost becomes silence."""
    decoder = cast(Any, av.CodecContext.create("libopus", "r"))
    decoder.sample_rate, decoder.layout = RATE, "stereo"
    sound: list[Samples] = []
    for frame in frames:
        if frame is None:
            sound.append(np.zeros(FRAME))
            continue
        for decoded in decoder.decode(av.Packet(frame)):
            stereo = decoded.to_ndarray().reshape(-1, 2)
            sound.append(stereo.mean(axis=1) / 32768)
    return np.concatenate(sound) if sound else np.zeros(0)


class _Member:
    """A person in the voice channel, with their own end of the encryption."""

    def __init__(self, user_id: int, channel_id: int, package: bytes) -> None:
        self.id, self.ssrc = user_id, secrets.randbits(31)
        self.dave = DaveSession(1, user_id, channel_id)
        self.key_package = self.dave.get_serialized_key_package()
        self.dave.set_external_sender(package)
        self.seq, self.stamp, self.nonce = secrets.randbits(16), secrets.randbits(32), 0


class _Session:
    """One voice connection of the bot."""

    def __init__(self, ws: web.WebSocketResponse, identify: Obj) -> None:
        self.ws = ws
        self.identify = identify
        self.bot_id = int(identify["user_id"])
        self.ssrc = secrets.randbits(31)
        self.key = secrets.token_bytes(32)
        self.udp_client: tuple[str, int] | None = None
        self.sent = 0  # sequence number of our websocket messages
        self.sender = ExternalSender()
        self.members: dict[int, _Member] = {}
        self.transition = 0
        self.bot_ready: asyncio.Queue[int] = asyncio.Queue()
        self.bot_commit: asyncio.Queue[bytes] = asyncio.Queue()
        self.encrypted_since: float | None = None
        self.dave_works = False  # the bot has sent sound that the members could play
        self.media: list[tuple[int, int, bytes]] = []  # seq, timestamp, Opus
        self.closed = False


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, server: VoiceServer) -> None:
        self._server = server

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._server._udp = cast(asyncio.DatagramTransport, transport)

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        self._server._datagram(data, addr)


class VoiceServer:
    def __init__(self) -> None:
        #: Anything the bot did that a real voice server would not accept.
        self.problems: list[str] = []
        self.sessions: list[_Session] = []
        self.channel_id = 0
        #: Seconds by which people's speech left late: our fault, not the bot's.
        self.stalled = 0.0
        self._people: list[int] = []
        self._gate_ip = ""
        self._udp: asyncio.DatagramTransport | None = None
        self._tcp_socket = socket.create_server((bind_host(), 0))
        self._udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_socket.bind((bind_host(), 0))
        self.services = [
            HostService(HOST, WS_PORT, self._tcp_socket.getsockname()[1]),
            HostService(HOST, UDP_PORT, self._udp_socket.getsockname()[1], "udp"),
        ]
        self._loop = asyncio.new_event_loop()
        self._open = asyncio.Event()  # cleared while hold() is in force
        self._open.set()
        self._runner: web.AppRunner | None = None
        threading.Thread(target=self._loop.run_forever, daemon=True).start()

    def _run[T](self, coro: Coroutine[Any, Any, T]) -> Future[T]:
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    # -------------------------------------------------------------- for tests

    def attach(self, harness: Harness) -> None:
        """Start serving, and have the fake Discord send the bot here."""
        self._gate_ip = harness.sandbox.gate_ip
        context = harness.ca.server_context([HOST])

        async def start() -> None:
            app = web.Application()
            app.router.add_get("/", self._websocket)
            self._runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
            await self._runner.setup()
            await web.SockSite(
                self._runner, self._tcp_socket, ssl_context=context
            ).start()
            await self._loop.create_datagram_endpoint(
                lambda: _Udp(self), sock=self._udp_socket
            )

        self._run(start()).result(10)
        harness.discord.voice_endpoint = f"{HOST}:{WS_PORT}"

    def stop(self) -> None:
        async def stop() -> None:
            if self._runner is not None:
                await self._runner.cleanup()
            if self._udp is not None:
                self._udp.close()

        self._run(stop()).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)

    def open_channel(self, channel: Obj, *people: Ref) -> None:
        """Choose the channel (it names the MLS group) and who is in it."""
        self.channel_id = int(channel["id"])
        self._people = [_user_id(person) for person in people]

    def hold(self) -> None:
        """Leave the bot's next connections hanging, as an overloaded server does."""
        self._loop.call_soon_threadsafe(self._open.clear)

    def release(self) -> None:
        self._loop.call_soon_threadsafe(self._open.set)

    def _wait(self, condition: Any, timeout: float, what: str) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                raise VoiceError(f"{what} within {timeout:g} s; {self.diagnose()}")
            time.sleep(0.02)

    def diagnose(self) -> str:
        if not self.sessions:
            return "the bot never opened a voice websocket"
        session = self.sessions[-1]
        return (
            f"problems: {self.problems or 'none'}; packets from the bot: "
            f"{len(session.media)}; closed: {session.closed}"
        )

    def wait_encrypted(self, timeout: float = 15) -> None:
        """Wait until the bot has joined the MLS group and confirmed the switch."""

        def encrypted() -> bool:
            return bool(self.sessions) and (
                self.sessions[-1].encrypted_since is not None
            )

        self._wait(encrypted, timeout, "the DAVE handshake did not finish")

    def wait_left(self, timeout: float = 10) -> None:
        self._wait(
            lambda: all(session.closed for session in self.sessions),
            timeout,
            "the bot did not close its voice connection",
        )

    def join(self, person: Ref) -> None:
        """Somebody joins while the bot is there: a new MLS epoch for everyone."""
        session = self.sessions[-1]
        self._run(self._add_person(session, _user_id(person))).result(15)

    def say(self, person: Ref, frequency: float, seconds: float) -> Future[None]:
        """Speak a tone into the channel, in real time, in the background."""
        packets = _encode_tone(frequency, seconds)
        session = self.sessions[-1]
        member = session.members[_user_id(person)]
        return self._run(self._speak(session, member, packets))

    def mark(self) -> int:
        """A position in what the bot plays, for ``heard(since=...)``."""
        return len(self.sessions[-1].media)

    def heard(self, since: int = 0) -> Samples:
        """What people in the channel heard from the bot: mono, 48 kHz."""
        media = self.sessions[-1].media[since:]
        if not media:
            raise VoiceError(f"the bot played nothing; {self.diagnose()}")
        first_seq, first_stamp, _ = media[0]
        frames: dict[int, bytes] = {}
        for seq, stamp, opus in media:
            position = (seq - first_seq) & 0xFFFF
            if (first_stamp + position * FRAME) & 0xFFFFFFFF != stamp:
                raise VoiceError("the bot's RTP timestamps do not match its sequence")
            frames[position] = opus
        total = max(frames) + 1
        if len(frames) < 0.98 * total:
            raise VoiceError(f"{total - len(frames)} of {total} packets were lost")
        samples = _decode([frames.get(position) for position in range(total)])
        keep(samples, RATE)
        return samples

    def assert_clean(self) -> None:
        if self.problems:
            raise VoiceError("\n".join(dict.fromkeys(self.problems)))

    # -------------------------------------------------------------- websocket

    async def _send(self, session: _Session, op: int, data: Obj) -> None:
        session.sent += 1
        await session.ws.send_json({"op": op, "d": data, "seq": session.sent})

    async def _send_binary(self, session: _Session, op: int, data: bytes) -> None:
        session.sent += 1
        await session.ws.send_bytes(struct.pack(">HB", session.sent, op) + data)

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=0)
        await ws.prepare(request)
        if request.query.get("v") != "8":
            self.problems.append(f"voice gateway version {request.query.get('v')}")
        await ws.send_json({"op": 8, "d": {"v": 8, "heartbeat_interval": 13750}})
        session: _Session | None = None
        tasks: set[asyncio.Task[None]] = set()
        try:
            async for frame in ws:
                if frame.type is WSMsgType.BINARY and session is not None:
                    work = self._binary(session, frame.data[0], frame.data[1:])
                elif frame.type is WSMsgType.TEXT:
                    message = json.loads(frame.data)
                    if message["op"] == 0:
                        session = _Session(ws, message["d"])
                        self.sessions.append(session)
                    if session is None:
                        self.problems.append(f"op {message['op']} before IDENTIFY")
                        continue
                    work = self._message(session, message["op"], message.get("d"))
                else:
                    continue
                # Tasks, because adding a member waits for more messages.
                task = asyncio.create_task(self._guard(work))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
                task.add_done_callback(lambda _, work=work: work.close())
        finally:
            if session is not None:
                session.closed = True
            for task in tasks:
                task.cancel()
        return ws

    async def _guard(self, work: Coroutine[Any, Any, None]) -> None:
        try:
            await work
        except ConnectionError:
            pass  # the bot hung up in the meantime
        except Exception as error:
            self.problems.append(f"voice server: {error!r}")

    async def _message(self, session: _Session, op: int, data: Any) -> None:
        if op == 0:  # IDENTIFY
            if data["token"] != "e2e-voice-token":
                self.problems.append("wrong voice token")
            if data.get("max_dave_protocol_version", 0) < 1:
                self.problems.append("the bot does not support DAVE (davey missing?)")
            await self._open.wait()
            ready = {
                "ssrc": session.ssrc,
                "ip": self._gate_ip,
                "port": UDP_PORT,
                "modes": ["aead_aes256_gcm_rtpsize", MODE],
            }
            await self._send(session, 2, ready)
        elif op == 1:  # SELECT PROTOCOL
            await self._select_protocol(session, data["data"])
        elif op == 3:  # HEARTBEAT
            await session.ws.send_json({"op": 6, "d": {"t": data["t"]}})
        elif op == 23:  # DAVE TRANSITION READY
            session.bot_ready.put_nowait(data["transition_id"])
        elif op == 31:  # INVALID COMMIT
            self.problems.append("the bot rejected an MLS commit or welcome")
        elif op not in (5, 12):  # SPEAKING, CLIENT CONNECT
            self.problems.append(f"unexpected voice opcode {op}")

    async def _select_protocol(self, session: _Session, data: Obj) -> None:
        if session.udp_client is None:
            self.problems.append("protocol selected before IP discovery")
        elif data["mode"] != MODE:
            self.problems.append(f"encryption mode {data['mode']} was not offered")
        for user_id in self._people:
            package = session.sender.package
            session.members[user_id] = _Member(user_id, self.channel_id, package)
        description = {
            "mode": MODE,
            "secret_key": list(session.key),
            "audio_codec": "opus",
            "dave_protocol_version": 1,
        }
        await self._send(session, 4, description)
        await self._send_binary(session, 25, session.sender.package)
        await self._send(session, 11, {"user_ids": [str(u) for u in session.members]})
        for member in session.members.values():
            await self._announce(session, member)

    async def _announce(self, session: _Session, member: _Member) -> None:
        """SPEAKING tells the bot whose audio an SSRC carries."""
        event = {"user_id": str(member.id), "ssrc": member.ssrc, "speaking": 1}
        await self._send(session, 5, event)

    async def _binary(self, session: _Session, op: int, data: bytes) -> None:
        if op == 26:  # MLS KEY PACKAGE
            await self._add_bot(session, data)
        elif op == 28:  # MLS COMMIT WELCOME
            session.bot_commit.put_nowait(data)
        else:
            self.problems.append(f"unexpected binary voice opcode {op}")

    # ------------------------------------------------------------------- DAVE

    async def _add_bot(self, session: _Session, key_package: bytes) -> None:
        """The first person in the channel lets the bot into their MLS group."""
        host = next(iter(session.members.values()))
        proposal = session.sender.propose_add(
            self.channel_id, host.dave.epoch or 0, key_package
        )
        welcome = self._commit(host, proposal)[1]
        await self._transition(session, 30, welcome)
        session.encrypted_since = time.monotonic()

    async def _add_person(self, session: _Session, user_id: int) -> None:
        host, *others = session.members.values()
        newcomer = _Member(user_id, self.channel_id, session.sender.package)
        proposal = session.sender.propose_add(
            self.channel_id, host.dave.epoch or 0, newcomer.key_package
        )
        await self._send(session, 11, {"user_ids": [str(user_id)]})
        # Every member answers with a commit; Discord takes the first to arrive.
        await self._send_binary(session, 27, proposal)
        await asyncio.wait_for(session.bot_commit.get(), 5)
        commit, welcome = self._commit(host, proposal)
        for member in others:
            append = ProposalsOperationType.append
            member.dave.process_proposals(append, proposal[1:])
            member.dave.process_commit(commit)
        newcomer.dave.process_welcome(welcome)
        session.members[user_id] = newcomer
        await self._transition(session, 29, commit)
        await self._announce(session, newcomer)

    @staticmethod
    def _commit(member: _Member, proposal: bytes) -> tuple[bytes, bytes]:
        append = ProposalsOperationType.append
        result = member.dave.process_proposals(append, proposal[1:])
        if result is None or result.welcome is None:
            raise VoiceError("davey made no commit")
        member.dave.process_commit(result.commit)
        return result.commit, result.welcome

    async def _transition(self, session: _Session, op: int, data: bytes) -> None:
        """Hand the bot its commit or welcome, then switch everybody's keys."""
        session.transition += 1
        number = session.transition
        for member in session.members.values():
            member.dave.prepare_transition(number, 1)
        await self._send_binary(session, op, struct.pack(">H", number) + data)
        ready = await asyncio.wait_for(session.bot_ready.get(), 5)
        if ready != number:
            raise VoiceError(f"the bot is ready for transition {ready}, not {number}")
        await self._send(session, 22, {"transition_id": number})
        for member in session.members.values():
            member.dave.execute_transition(number)

    # ------------------------------------------------------------------ media

    async def _speak(
        self, session: _Session, member: _Member, packets: list[bytes]
    ) -> None:
        assert self._udp is not None and session.udp_client is not None
        due = self._loop.time()
        # Clients end with five frames of silence, which DAVE leaves in the clear.
        for opus in [*packets, *[OPUS_SILENCE] * 5]:
            frame = member.dave.encrypt_opus(opus)
            # As from Discord: with a header extension (audio level). Its 4-byte
            # head is authenticated only, its body is encrypted with the frame.
            head = struct.pack(
                ">BBHIIHH",
                *(0x90, OPUS_PAYLOAD_TYPE, member.seq, member.stamp, member.ssrc),
                *(0xBEDE, 1),
            )
            body = b"\x10\x30\x00\x00" + frame
            member.nonce += 1
            nonce = struct.pack("<I", member.nonce)
            sealed = xchacha_encrypt(body, head, nonce + bytes(20), session.key)
            late = self._loop.time() - due
            if late > STALL:
                self.stalled += late
            self._udp.sendto(head + sealed + nonce, session.udp_client)
            member.seq = (member.seq + 1) & 0xFFFF
            member.stamp = (member.stamp + FRAME) & 0xFFFFFFFF
            due += FRAME / RATE
            await asyncio.sleep(due - self._loop.time())

    def _datagram(self, data: bytes, addr: tuple[str, int]) -> None:
        if len(data) == 74 and data[:2] == b"\x00\x01":
            self._discover(data, addr)
            return
        if len(data) < 16 or data[:2] != bytes([0x80, OPUS_PAYLOAD_TYPE]):
            self.problems.append(f"unexpected UDP packet {data[:2].hex()}")
            return
        seq, stamp, ssrc = struct.unpack_from(">HII", data, 2)
        session = next((s for s in self.sessions if s.ssrc == ssrc), None)
        if session is None:
            self.problems.append("audio with an SSRC that was never assigned")
            return
        nonce = data[-4:] + bytes(20)
        try:
            frame = xchacha_decrypt(data[12:-4], data[:12], nonce, session.key)
        except Exception as error:
            self.problems.append(f"undecryptable audio packet: {error!r}")
            return
        started = session.encrypted_since
        if started is None:
            return  # sent before the MLS group was set up; nobody can play it
        if frame != OPUS_SILENCE:
            host = next(iter(session.members.values()))
            try:
                frame = host.dave.decrypt(session.bot_id, MediaType.audio, frame)
            except Exception as error:
                # The first may have been on their way before the bot switched.
                if session.dave_works or time.monotonic() - started > 1:
                    self.problems.append(f"audio without valid DAVE: {error}")
                return
            session.dave_works = True
        session.media.append((seq, stamp, frame))

    def _discover(self, data: bytes, addr: tuple[str, int]) -> None:
        [ssrc] = struct.unpack_from(">I", data, 4)
        for session in self.sessions:
            if session.ssrc == ssrc:
                session.udp_client = addr
        assert self._udp is not None
        address = b"203.0.113.7".ljust(64, b"\0")  # what the bot "looks like"
        reply = struct.pack(">HHI", 2, 70, ssrc) + address + struct.pack(">H", 40000)
        self._udp.sendto(reply, addr)


def _user_id(person: Ref) -> int:
    return int(person["id"] if isinstance(person, dict) else person)
