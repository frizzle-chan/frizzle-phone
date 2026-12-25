"""The image under test, wired up as in production but with a fake world.

    phone container ---+
                       +--- internal network --- gate --- this process
    app container -----+    (no route out)                (fake Discord,
      + data volume                                        fake voice server)

The data volume has the owner and modes that the k3s volume has (root:1000 and
setgid, files 1000:1000), and the app gets group 1000 as ``fsGroup`` gives it.
So an image that runs as another user than the last one fails here if it would
fail there.
"""

from __future__ import annotations

import functools
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable
from pathlib import Path
from typing import Any

from audio import AudioError
from container import GATE_IMAGE, Container, Harness, Publish, Runtime
from fake_discord import VOICE, Obj
from phone import RemotePhone
from voice_server import VoiceError, VoiceServer
from webui import Page, parse_metrics, parse_page

HTTP, PHONE_CONTROL = 8080, 7000
DATA, DB = "/app/data", "frizzle-phone.db"  # as in the deployment
LOBBY_EXTENSION, TECHNO, BEEPS = "777", "9001", "9000"

# Runs in a helper container; argv: the volume's mount point, then its mode.
_VOLUME_TOOL = f"""
import os, shutil, sqlite3, sys, json
root, action, *rest = sys.argv[1:]
path = os.path.join(root, "{DB}")
if action == "create":
    os.chown(root, 0, 1000)
    os.chmod(root, 0o2777)
elif action == "load":
    db = sqlite3.connect(path)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(sys.stdin.read())
    db.close()
    os.chown(path, 1000, 1000)
    os.chmod(path, 0o664)
else:
    for name in os.listdir(root):
        shutil.copy(os.path.join(root, name), "/tmp")
    db = sqlite3.connect("/tmp/{DB}")
    if action == "dump":
        print("\\n".join(db.iterdump()))
    else:
        print(json.dumps(db.execute(rest[0]).fetchall()))
"""


def dial(phone: Any, extension: str) -> str:
    """Call an extension and expect it to be answered."""
    call = phone.invite(extension)
    status = phone.answer(call)["status"]
    assert status == 200, f"dialling {extension} got {status}"
    phone.pick_up(call)
    return call


def steady(scenario: Callable[..., None]) -> Callable[..., None]:
    """Repeat a scenario that failed for its sound while this machine stalled.

    A virtual machine can lose its processors for a moment. Then the app sends late
    or leaves holes, however good it is. So such a failure only counts if the
    machine kept time, or if it happens three times; everything else counts at once.
    """

    @functools.wraps(scenario)
    def repeated(*args: Any, **kwargs: Any) -> None:
        [lab] = [x for x in (*args, *kwargs.values()) if isinstance(x, Lab)]
        for tries_left in (2, 1, 0):
            before = lab.stalled()
            try:
                return scenario(*args, **kwargs)
            except (AudioError, VoiceError) as error:
                stalled = lab.stalled() - before
                if not stalled or not tries_left:
                    error.add_note(f"this machine stalled for {stalled * 1000:.0f} ms")
                    raise
                warnings.warn(
                    f"machine stalled for {stalled * 1000:.0f} ms; repeated: {error}",
                    stacklevel=2,
                )
            lab.close_phones()
            lab.wait_idle()
            if "phone" in kwargs:
                kwargs["phone"] = lab.phone()

    return repeated


class DataVolume:
    """A named volume: bind mounts on macOS would not have real owners."""

    def __init__(self) -> None:
        self.runtime = Runtime.detect()
        self.name = f"e2e-{secrets.token_hex(4)}-data"
        self.runtime("volume", "create", "--label", "e2e-harness=1", self.name)
        self._tool("create")

    def _tool(self, *args: str, stdin: Path | None = None) -> str:
        command = ["run", "--rm", "-i", "--network", "none", "--memory", "64m"]
        command += ["-v", f"{self.name}:{DATA}"]
        script = _VOLUME_TOOL
        if stdin is not None:
            command += ["-v", f"{stdin.resolve()}:/dump.sql:ro"]
            script = script.replace("sys.stdin", 'open("/dump.sql")')
        command += [GATE_IMAGE, "python3", "-I", "-c", script, DATA, *args]
        return self.runtime(*command)

    def load(self, dump: Path) -> None:
        """Fill the volume with a database, owned as the first image left it."""
        self._tool("load", stdin=dump)

    def dump(self) -> str:
        return self._tool("dump")

    def query(self, sql: str) -> list[list[Any]]:
        return json.loads(self._tool("query", sql))

    def remove(self) -> None:
        self.runtime("volume", "rm", "--force", self.name, check=False)


class Lab:
    """One running app with a guild, a voice channel, two people and a phone."""

    def __init__(self, image: str, volume: DataVolume, guild_id: int | None = None):
        self.volume = volume
        #: Matches the errors in the app's log that a scenario provokes.
        self.expected_errors = "(?!)"  # none
        self._log_lines_checked = 0
        self._phones: list[RemotePhone] = []
        self.voice = VoiceServer()
        self.harness = Harness(
            publish=[Publish(HTTP), Publish(PHONE_CONTROL, "phone")],
            host_services=self.voice.services,
        )
        try:
            self._start(image, guild_id)
        except BaseException as error:
            for app in self.harness.sandbox._containers[1:]:  # after the phone
                # It may still be running: a database thread keeps it alive.
                if said := re.findall(
                    r"^[\w.]+(?:Error|Exception): .*", app.logs(), re.M
                ):
                    error.add_note(f"the app's last error: {said[-1]}")
            self.close()
            raise

    def __enter__(self) -> Lab:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _start(self, image: str, guild_id: int | None) -> None:
        self.voice.attach(self.harness)
        self.discord = self.harness.discord
        self.alice, self.bob = map(self.discord.add_user, ("alice", "bob"))
        people = [self.alice, self.bob]
        name = "Phone <Guild>"
        self.guild = self.discord.add_guild(name, members=people, guild_id=guild_id)
        self.lobby = self.discord.add_channel(self.guild, "Lobby", VOICE)
        phone = self.harness.sandbox.run(
            GATE_IMAGE,
            ["python3", "-I", "-u", "/phone.py", "serve", str(PHONE_CONTROL)],
            name="phone",
            mounts={Path(__file__).with_name("phone.py"): "/phone.py"},
            memory="96m",
        )
        phone.wait_log("phone ready")
        address = self.harness.sandbox.address(PHONE_CONTROL, "phone")
        self._watch = RemotePhone(address, "")
        self._run_app(image)

    def _run_app(self, image: str) -> None:
        self.app: Container = self.harness.run_bot(
            image,
            env={"DATABASE_PATH": f"{DATA}/{DB}"},
            dead_end_route=True,
            # nocopy, or an empty volume would take over the image's owner and mode
            extra_args=[
                *("-v", f"{self.volume.name}:{DATA}:nocopy"),
                *("--group-add", "1000"),
            ],
        )
        self.app.wait_http(HTTP)
        self.started = time.monotonic()

    def close(self) -> None:
        self.harness.close()
        self.voice.stop()

    def start_again(self) -> None:
        """Start the ended app, as Kubernetes does after a node restart or a crash."""
        before = self.discord.identifies
        self.harness.sandbox.runtime("start", self.app.name)
        self.discord.wait_until(lambda: self.discord.identifies > before, timeout=60)
        self.app.wait_http(HTTP)

    def replace_app(self, image: str) -> None:
        """Kill the app and run another image on its data, in the same Discord."""
        self.close_phones()  # they know the old address
        sandbox, old = self.harness.sandbox, self.app
        for name in (old.name, f"{old.name}-net"):
            sandbox.runtime("kill", name)
            sandbox.runtime("rm", name)
        sandbox._containers.remove(old)
        self._log_lines_checked = 0
        before = self.discord.identifies
        self._run_app(image)
        assert self.discord.identifies > before

    def phone(self, **options: Any) -> RemotePhone:
        address = self.harness.sandbox.address(PHONE_CONTROL, "phone")
        key = secrets.token_hex(4)
        self._phones.append(RemotePhone(address, key, server="app", **options))
        return self._phones[-1]

    def stalled(self) -> float:
        """Seconds for which this machine kept its programs waiting so far."""
        return self._watch.stalled() + self.voice.stalled

    def close_phones(self) -> None:
        """Hang up everything. A phone that stayed would also keep its ports."""
        while self._phones:
            self._phones.pop().close()

    def page(self) -> Page:
        return parse_page(self.app.wait_http(HTTP))

    def metrics(self) -> dict[str, float]:
        return parse_metrics(self.app.wait_http(HTTP, "/metrics"))

    def wait_idle(self, timeout: float = 5) -> None:
        """Wait until the app has no call left."""
        deadline = time.monotonic() + timeout
        while calls := self.metrics()["frizzle_active_calls"]:
            if time.monotonic() > deadline:
                raise AssertionError(f"{calls:g} call(s) still active, phone is idle")
            time.sleep(0.1)

    def lobby_field(self) -> str:
        return f"discord_{self.guild['id']}_{self.lobby['id']}"

    def save_extensions(self, fields: dict[str, str]) -> int:
        """Submit the web form, which replaces all extensions; returns the status.

        Always aims at this lab's own container, never at a given address.
        """
        request = urllib.request.Request(
            self.app.url(HTTP, "/extensions"),
            urllib.parse.urlencode(fields).encode(),
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                return reply.status  # after the redirect to /
        except urllib.error.HTTPError as error:
            return error.code

    def save_usual_extensions(self) -> dict[str, str]:
        fields = {
            self.lobby_field(): LOBBY_EXTENSION,
            "audio_techno": TECHNO,
            "audio_beeps": BEEPS,
        }
        assert self.save_extensions(fields) == 200
        return fields

    def meet_in_lobby(self, *people: Obj) -> None:
        """Put exactly these people into the voice channel."""
        for person in (self.alice, self.bob):
            channel = self.lobby if person in people else None
            self.discord.set_voice_channel(self.guild, person, channel)
        self.voice.open_channel(self.lobby, *people)

    def dial_lobby(self, phone: Any) -> str:
        """Call the voice channel, and wait until its sound is encrypted."""
        call = dial(phone, LOBBY_EXTENSION)
        self.voice.wait_encrypted()
        return call

    def bot_in_voice(self) -> bool:
        """Whether the bot last asked to be in a voice channel."""
        requests = self.discord.voice_requests
        return bool(requests) and requests[-1]["channel_id"] is not None

    def assert_clean(self) -> None:
        self.discord.assert_clean()
        self.voice.assert_clean()
        # The app survives errors in background tasks, and only logs them.
        log = self.app.logs().splitlines()
        new, self._log_lines_checked = log[self._log_lines_checked :], len(log)
        errors = [
            line
            for line in new
            if re.search(r"\b(ERROR|CRITICAL)\b", line)
            and not re.search(self.expected_errors, line)
        ]
        assert not errors, "the app logged errors:\n" + "\n".join(errors[:10])
