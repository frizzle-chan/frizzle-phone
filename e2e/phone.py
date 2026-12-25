"""A SIP desk phone for tests: REGISTER, OPTIONS, calls, and G.711 audio over RTP.

Standard library only, and one file, because it runs in two places:

* in this process, on the LAN, for the check of the live deployment;
* in a container beside the image under test (``phone.py serve PORT``), where the
  test process drives it through ``RemotePhone``. There it reaches the app
  directly, as a phone does, so the addresses in SDP work and the timing of the
  audio is not blurred by port forwarding.

Methods only take and return JSON types. Behaviour follows a Cisco 7970G: it
sends RTP for as long as it is off hook, and with ``cisco=True`` it sends from a
random port but expects answers on the port in its Via header, without rport.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import random
import socket
import socketserver
import struct
import sys
import threading
import time
import traceback
from collections import deque
from typing import Any

RATE, FRAME = 8000, 160  # G.711: 8 kHz, 20 ms per packet
SILENCE = b"\xff" * FRAME
USER_AGENT = "frizzle-phone-e2e (automated test)"
T1 = 0.5  # RFC 3261 retransmission timer


class PhoneError(AssertionError):
    pass


#: Seconds. This already costs the app a packet: it has no jitter buffer.
STALL = 0.005


class StallWatch:
    """Notices when the machine gives its programs no time, by waking up on each of
    its processors every 10 ms. Sound that is late then says nothing about the app."""

    def __init__(self) -> None:
        self.lost = 0.0  # seconds, of all stalls longer than STALL
        for cpu in os.sched_getaffinity(0):  # Linux only, as is the container
            threading.Thread(target=self._watch, args=(cpu,), daemon=True).start()

    def _watch(self, cpu: int) -> None:
        os.sched_setaffinity(0, {cpu})  # of this thread
        due = time.monotonic()
        while True:
            due += 0.01
            time.sleep(max(0.0, due - time.monotonic()))
            late = time.monotonic() - due
            if late > STALL:
                self.lost += late
                due += late


def encode_ulaw(sample: int) -> int:
    """G.711 mu-law, written from the spec rather than taken from the app."""
    sign, magnitude = (0x80, -sample) if sample < 0 else (0, sample)
    magnitude = min(magnitude, 32635) + 132
    exponent = magnitude.bit_length() - 8
    return ~(sign | exponent << 4 | (magnitude >> (exponent + 3)) & 0x0F) & 0xFF


def _token(prefix: str = "") -> str:
    return prefix + f"{random.getrandbits(64):016x}"


class _Message:
    def __init__(self, data: bytes) -> None:
        self.time = time.monotonic()
        head, _, self.body = data.decode("utf-8", "replace").partition("\r\n\r\n")
        self.start, *lines = head.split("\r\n")
        pairs = [line.partition(":")[::2] for line in lines]
        self.headers = [(name.strip().lower(), value.strip()) for name, value in pairs]
        first = self.start.split(" ")
        self.is_response = first[0] == "SIP/2.0"
        self.status = int(first[1]) if self.is_response else 0
        number, _, self.method = self["cseq"].partition(" ")
        self.cseq = int(number or 0)

    def __getitem__(self, name: str) -> str:
        return next((v for n, v in self.headers if n == name), "")

    def as_dict(self) -> dict[str, Any]:
        """A header that appears twice keeps its first value."""
        return {
            "status": self.status,
            "headers": dict(reversed(self.headers)),
            "body": self.body,
        }


class _Call:
    def __init__(self, extension: str, uri: str, tag: str, media: socket.socket):
        self.extension, self.uri, self.tag, self.media = extension, uri, tag, media
        self.id = _token("e2e-")
        self.branch = _token("z9hG4bK")
        self.to = f"<{uri}>"
        self.cseq = 1
        self.ringing = True  # no final answer yet
        self.up = False  # answered, and not hung up
        self.far_end: tuple[str, int] | None = None
        self.heard: list[tuple[float, str, bytes]] = []
        self.to_say: deque[bytes] = deque()


class Phone:
    def __init__(
        self,
        server: str,
        port: int = 5060,
        *,
        name: str = "e2e test phone",
        user: str = "e2e",
        cisco: bool = False,
    ) -> None:
        self._server = (socket.gethostbyname(server), port)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(self._server)
            self.ip: str = probe.getsockname()[0]
        self._sip = self._socket(5060 if cisco else 0)
        # The Cisco sends from another port than the one it listens on.
        self._out = self._socket() if cisco else self._sip
        self.port: int = self._sip.getsockname()[1]
        self._via = "" if cisco else ";rport"
        self._identity = f'"{name}" <sip:{user}@{self.ip}>'
        self._contact = f"<sip:{user}@{self.ip}:{self.port};transport=udp>"
        self._calls: dict[str, _Call] = {}
        self._messages: list[_Message] = []
        self._changed = threading.Condition()
        self._closed = False
        self._sip.settimeout(0.2)  # so that the receiver notices close()
        self._receiver = threading.Thread(target=self._receive, daemon=True)
        self._receiver.start()

    def _socket(self, port: int = 0) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.bind((self.ip, port))
        return sock

    # ----------------------------------------------------------- signalling

    def _receive(self) -> None:
        while not self._closed:
            try:
                data = self._sip.recv(65535)
            except TimeoutError:
                continue
            except OSError:
                return
            if not data.strip():
                with self._changed:
                    self._keepalives += 1
                    self._changed.notify_all()
                continue
            message = _Message(data)
            call = self._calls.get(message["call-id"])
            if not message.is_response:
                self._answer_request(message, call)
            elif message.method == "INVITE" and message.status >= 200 and call:
                self._final_answer(message, call)
            with self._changed:
                self._messages.append(message)
                self._changed.notify_all()

    _keepalives = 0

    def _answer_request(self, message: _Message, call: _Call | None) -> None:
        """The app only ever sends BYE."""
        known = message.method == "BYE" and call is not None
        lines = ["SIP/2.0 200 OK" if known else "SIP/2.0 481 Unknown Call"]
        for name, value in message.headers:
            if name in ("via", "from", "to", "call-id", "cseq"):
                lines.append(f"{name.title()}: {value}")
        lines += ["Content-Length: 0", "", ""]
        self._out.sendto("\r\n".join(lines).encode(), self._server)
        if call is not None:
            call.up = False

    def _final_answer(self, message: _Message, call: _Call) -> None:
        if not call.ringing and call.up:  # our ACK got lost
            self._send_ack(call)
        call.ringing = False
        call.to = message["to"]
        if message.status >= 300:  # ACK belongs to the INVITE's transaction
            self._send("ACK", call.uri, call, branch=call.branch, cseq=1)
            return
        host = port = None
        for line in message.body.splitlines():
            if line.startswith("c=IN IP4 "):
                host = line[9:].strip()
            elif line.startswith("m=audio "):
                port = int(line.split()[1])
        if host and port:
            call.far_end = (host, port)

    def _send(
        self,
        method: str,
        uri: str,
        call: _Call | None = None,
        *,
        branch: str = "",
        cseq: int = 1,
        extra: tuple[str, ...] = (),
        body: str = "",
    ) -> tuple[str, int, bytes]:
        call_id = call.id if call else _token("e2e-")
        tag = call.tag if call else _token()
        to = call.to if call else f"<{uri}>"
        branch = branch or _token("z9hG4bK")
        lines = [
            f"{method} {uri} SIP/2.0",
            f"Via: SIP/2.0/UDP {self.ip}:{self.port};branch={branch}{self._via}",
            f"From: {self._identity};tag={tag}",
            f"To: {to}",
            f"Call-ID: {call_id}",
            f"CSeq: {cseq} {method}",
            "Max-Forwards: 70",
            f"User-Agent: {USER_AGENT}",
            f"Contact: {self._contact}",
            *extra,
            f"Content-Length: {len(body.encode())}",
            "",
            body,
        ]
        data = "\r\n".join(lines).encode()
        self._out.sendto(data, self._server)
        return call_id, cseq, data

    def _responses(self, call_id: str, method: str, cseq: int = 0) -> list[_Message]:
        return [
            m
            for m in self._messages
            if m.is_response
            and m["call-id"] == call_id
            and m.method == method
            and (not cseq or m.cseq == cseq)
        ]

    def _wait(self, condition: Any, timeout: float, what: str) -> Any:
        with self._changed:
            result = self._changed.wait_for(condition, timeout)
        if not result:
            raise PhoneError(f"no {what} within {timeout:g} s")
        return result

    def _transact(
        self, sent: tuple[str, int, bytes], method: str, timeout: float, *, first: int
    ) -> _Message:
        """Wait for a response with at least status ``first``, retransmitting."""
        call_id, cseq, data = sent
        deadline = time.monotonic() + timeout
        pause = T1

        def answered(least: int) -> list[_Message]:
            found = self._responses(call_id, method, cseq)
            return [m for m in found if m.status >= least]

        while time.monotonic() < deadline:
            with self._changed:
                left = deadline - time.monotonic()
                self._changed.wait_for(lambda: answered(first), min(pause, left))
                if found := answered(first):
                    return found[0]
                quiet = not answered(100)
            if quiet:
                self._out.sendto(data, self._server)
                pause *= 2
        raise PhoneError(f"no answer to {method} within {timeout:g} s")

    def info(self) -> dict[str, Any]:
        return {"ip": self.ip, "port": self.port, "server": self._server[0]}

    def keepalive(self, timeout: float = 5) -> bool:
        """An empty packet; RFC 5626 says that the server returns it."""
        before = self._keepalives
        self._sip.sendto(b"\r\n\r\n", self._server)
        self._wait(lambda: self._keepalives > before, timeout, "keep-alive echo")
        return True

    def request(
        self, method: str, uri: str = "", headers: list[str] | None = None
    ) -> dict[str, Any]:
        """Send a request outside any call and return the final response."""
        uri = uri or f"sip:{self._server[0]}:{self._server[1]}"
        sent = self._send(method, uri, extra=tuple(headers or ()))
        return self._transact(sent, method, 5, first=200).as_dict()

    # ---------------------------------------------------------------- calls

    def invite(self, extension: str) -> str:
        """Dial; returns the call's id as soon as the app reacted at all."""
        host, port = self._server
        media = self._socket()
        call = _Call(extension, f"sip:{extension}@{host}:{port}", _token(), media)
        self._calls[call.id] = call
        threading.Thread(target=self._listen, args=(call,), daemon=True).start()
        offer = [
            "v=0",
            f"o=e2e 1 1 IN IP4 {self.ip}",
            "s=SIP Call",
            f"c=IN IP4 {self.ip}",
            "t=0 0",
            f"m=audio {media.getsockname()[1]} RTP/AVP 0 101",
            "a=rtpmap:0 PCMU/8000",
            "a=rtpmap:101 telephone-event/8000",
            "a=fmtp:101 0-15",
            "a=sendrecv",
            "",
        ]
        sent = self._send(
            "INVITE",
            call.uri,
            call,
            branch=call.branch,
            extra=("Allow: ACK,BYE,CANCEL,INVITE", "Content-Type: application/sdp"),
            body="\r\n".join(offer),
        )
        self._transact(sent, "INVITE", 15, first=100)
        return call.id

    def answer(self, call_id: str, timeout: float = 15) -> dict[str, Any]:
        """Wait for the final response to the INVITE."""

        def final() -> list[_Message]:
            found = self._responses(call_id, "INVITE")
            return [m for m in found if m.status >= 200]

        what = "final answer to INVITE"
        return self._wait(final, timeout, what)[0].as_dict()

    def statuses(self, call_id: str) -> list[int]:
        """Every response to the INVITE so far, in order."""
        with self._changed:
            return [m.status for m in self._responses(call_id, "INVITE")]

    def pick_up(self, call_id: str) -> None:
        """ACK the 200, which starts the audio in both directions."""
        call = self._calls[call_id]
        if call.far_end is None:
            raise PhoneError("the answer has no usable audio address in its SDP")
        call.up = True
        self._send_ack(call)
        threading.Thread(target=self._talk, args=(call,), daemon=True).start()

    def _send_ack(self, call: _Call) -> None:
        self._send("ACK", call.uri, call, cseq=1)

    def cancel(self, call_id: str) -> dict[str, Any]:
        """Give up before the call is answered; returns the CANCEL's response."""
        call = self._calls[call_id]
        sent = self._send("CANCEL", call.uri, call, branch=call.branch, cseq=1)
        return self._transact(sent, "CANCEL", 5, first=200).as_dict()

    def hang_up(self, call_id: str) -> dict[str, Any]:
        """Send BYE; returns its response."""
        call = self._calls[call_id]
        call.up = False
        call.cseq += 1
        sent = self._send("BYE", call.uri, call, cseq=call.cseq)
        return self._transact(sent, "BYE", 5, first=200).as_dict()

    def wait_hung_up(self, call_id: str, timeout: float = 10) -> bool:
        """Wait for the app to end the call with BYE."""

        def bye() -> bool:
            return any(
                not m.is_response and m.method == "BYE" and m["call-id"] == call_id
                for m in self._messages
            )

        return self._wait(bye, timeout, "BYE from the app")

    def abandon(self) -> None:
        """Whatever went wrong, do not leave a call up or ringing."""
        for call in self._calls.values():
            with contextlib.suppress(PhoneError):
                if call.ringing:
                    self.cancel(call.id)
                    self.answer(call.id, 2)  # may still be a 200 that was on its way
                if call.far_end and not self._ended(call):
                    self.hang_up(call.id)

    def _ended(self, call: _Call) -> bool:
        return any(
            m.method == "BYE" and m["call-id"] == call.id for m in self._messages
        )

    def close(self) -> None:
        self.abandon()
        self._closed = True
        # A socket that a thread still waits on would keep its port.
        self._receiver.join()
        for call in self._calls.values():
            call.media.close()
        self._out.close()
        self._sip.close()

    # ---------------------------------------------------------------- audio

    def _listen(self, call: _Call) -> None:
        while True:
            try:
                data, source = call.media.recvfrom(2048)
            except OSError:
                return
            call.heard.append((time.monotonic(), f"{source[0]}:{source[1]}", data))

    def _talk(self, call: _Call) -> None:
        """Send a packet every 20 ms: queued speech, otherwise silence."""
        ssrc, seq = random.getrandbits(32), random.getrandbits(16)
        stamp = random.getrandbits(32)
        due = time.monotonic()
        first = True
        while call.up:
            payload = call.to_say.popleft() if call.to_say else SILENCE
            header = struct.pack("!BBHII", 0x80, 0x80 * first, seq, stamp, ssrc)
            try:
                call.media.sendto(header + payload, call.far_end or self._server)
            except OSError:
                return
            first = False
            seq, stamp = (seq + 1) & 0xFFFF, (stamp + FRAME) & 0xFFFFFFFF
            due += FRAME / RATE
            time.sleep(max(0.0, due - time.monotonic()))

    def say(self, call_id: str, frequency: float, seconds: float) -> None:
        """Queue a sine tone; it is sent in real time in the background."""
        count = int(seconds * RATE) // FRAME * FRAME
        wave = bytes(
            encode_ulaw(round(12000 * math.sin(math.tau * frequency * n / RATE)))
            for n in range(count)
        )
        packets = [wave[n : n + FRAME] for n in range(0, count, FRAME)]
        self._calls[call_id].to_say.extend(packets)

    def heard(self, call_id: str) -> list[list[Any]]:
        """Every packet received: [monotonic time, source, hex of the packet]."""
        call = self._calls[call_id]
        return [[at, source, data.hex()] for at, source, data in list(call.heard)]

    def clock(self) -> float:
        """This phone's idea of "now", for comparing with ``heard`` times."""
        return time.monotonic()


# ------------------------------------------------------------ remote control


class RemotePhone:
    """The same methods as ``Phone``, executed by ``phone.py serve``.

    One more, ``stalled()``, returns the time that the phone's ``StallWatch`` lost.
    """

    def __init__(self, address: tuple[str, int], key: str, **options: Any) -> None:
        self._address, self._key, self._options = address, key, options

    def __getattr__(self, method: str) -> Any:
        if method.startswith("_"):
            raise AttributeError(method)

        def call(*args: Any, **kwargs: Any) -> Any:
            request = [self._key, self._options, method, args, kwargs]
            with socket.create_connection(self._address, 10) as sock:
                sock.settimeout(60)
                sock.sendall(json.dumps(request).encode() + b"\n")
                reply = sock.makefile("rb").readline()
            if not reply:
                raise PhoneError("the phone container closed the connection")
            result, error = json.loads(reply)
            if error:
                raise PhoneError(error)
            return result

        return call


def serve(port: int) -> None:
    phones: dict[str, Phone] = {}
    lock = threading.Lock()
    watch = StallWatch()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            if not (line := self.rfile.readline()):
                return
            key, options, method, args, kwargs = json.loads(line)
            result, error = None, ""
            try:
                if method == "stalled":
                    result = watch.lost
                else:
                    with lock:
                        if key not in phones:
                            phones[key] = Phone(**options)
                    result = getattr(phones[key], method)(*args, **kwargs)
            except PhoneError as problem:
                error = str(problem)
            except Exception:
                error = traceback.format_exc()
            self.wfile.write(json.dumps([result, error]).encode() + b"\n")

    class Server(socketserver.ThreadingTCPServer):
        allow_reuse_address = True
        daemon_threads = True

    with Server(("", port), Handler) as server:
        print("phone ready", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    serve(int(sys.argv[2]))
