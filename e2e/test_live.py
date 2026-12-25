"""``verify-live`` against a made-up cluster, web page and SIP server.

A whole successful check, with a real call, is a scenario (``test_verify_live``):
here nothing can play the recordings.
"""

import http.server
import os
import re
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import live
from stub_cluster import StubCluster, stamp

SHA = "9da32ddd0577c23c2ef9a04aa53f47bc0512ead1"
OTHER_SHA = "deadbeef" * 5
TAG = "20261126023203-9da32dd"

PAGE = (
    '<tr><td>Guild</td><td>Lobby</td><td><input name="discord_1_2" value="777"></td>'
    '</tr><tr><td>techno</td><td><input name="audio_techno" value="9001"></td></tr>'
    '<tr><td>beeps</td><td><input name="audio_beeps" value="9000"></td></tr>'
)


class FakeApp:
    """A web page and a SIP port that note every contact. SIP answers OPTIONS only."""

    def __init__(self) -> None:
        self.page, self.calls = PAGE, 0
        self.requests: list[str] = []
        self.sip_methods: list[str] = []
        app = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                app.requests.append(f"GET {self.path}")
                metrics = f"frizzle_active_calls {app.calls}\n"
                body = metrics if self.path == "/metrics" else app.page
                self.send_response(200)
                self.end_headers()
                self.wfile.write(body.encode())

            def do_POST(self) -> None:
                app.requests.append(f"POST {self.path}")
                self.send_error(500)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        self._web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._sip = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sip.bind(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._web.server_port}"
        self.sip_port = self._sip.getsockname()[1]
        threading.Thread(target=self._web.serve_forever, daemon=True).start()
        threading.Thread(target=self._serve_sip, daemon=True).start()

    def _serve_sip(self) -> None:
        while True:
            try:
                data, sender = self._sip.recvfrom(65535)
            except OSError:
                return
            first, *headers = data.decode().split("\r\n")
            self.sip_methods.append(first.split()[0])
            if first.startswith("OPTIONS"):
                kept = re.compile("(via|from|to|call-id|cseq):", re.I)
                reply = ["SIP/2.0 200 OK", *filter(kept.match, headers), "", ""]
                self._sip.sendto("\r\n".join(reply).encode(), sender)

    @property
    def untouched(self) -> bool:
        return not self.requests and not self.sip_methods

    def close(self) -> None:
        self._web.shutdown()
        self._web.server_close()
        self._sip.close()


@pytest.fixture
def app() -> Iterator[FakeApp]:
    app = FakeApp()
    yield app
    app.close()


@pytest.fixture
def cluster(tmp_path: Path) -> StubCluster:
    return StubCluster(tmp_path, TAG)


def verify_live(app: FakeApp, cluster: StubCluster, *args: str) -> tuple[int, str]:
    """Run it as the command does; returns its exit status and output."""
    cluster.save()
    where = ["--url", app.url, "--sip-host=127.0.0.1", f"--sip-port={app.sip_port}"]
    done = subprocess.run(
        [sys.executable, "-B", Path(live.__file__), *where, *args],
        env={**os.environ, "KUBECTL": str(cluster.kubectl)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
    )
    # Whatever happens, it only looks.
    assert {command.split()[0] for command in cluster.asked()} <= {"get", "logs"}
    assert not [request for request in app.requests if request.startswith("POST")]
    assert "Traceback" not in done.stdout, done.stdout
    return done.returncode, done.stdout


# ------------------------------------- a wrong rollout stops it before it calls


def test_wrong_sha_is_noticed_before_anything_is_contacted(
    app: FakeApp, cluster: StubCluster
) -> None:
    status, output = verify_live(app, cluster, "--expect-sha", OTHER_SHA)
    assert status == 1
    assert f"Flux has not seen an image of {OTHER_SHA[:7]}" in output
    assert app.untouched


@pytest.mark.parametrize("sha", ["", "HEAD", "9da32d", SHA + "0", SHA.upper()])
def test_malformed_sha_is_refused(app: FakeApp, cluster: StubCluster, sha: str) -> None:
    status, output = verify_live(app, cluster, "--expect-sha", sha)
    assert status == 2
    assert "--expect-sha takes a commit id" in output
    assert app.untouched and not cluster.asked()


def _not_deployed(cluster: StubCluster) -> None:
    cluster.objects["imagepolicy"]["status"]["latestRef"]["tag"] = "1-" + OTHER_SHA[:7]


def _not_acted_on(cluster: StubCluster) -> None:
    cluster.objects["statefulset"]["metadata"]["generation"] = 4


def _shutting_down(cluster: StubCluster) -> None:
    cluster.objects["pod"]["metadata"]["deletionTimestamp"] = stamp(1)


def _old_pod(cluster: StubCluster) -> None:
    cluster.objects["pod"]["spec"]["containers"][0]["image"] = "older"


def _pending(cluster: StubCluster) -> None:
    cluster.objects["pod"]["status"] = {"phase": "Pending"}


def _crash_loop(cluster: StubCluster) -> None:
    state = {"waiting": {"reason": "CrashLoopBackOff"}}
    cluster.container |= {"ready": False, "restartCount": 7, "state": state}


def _no_such_image(cluster: StubCluster) -> None:
    state = {"waiting": {"reason": "ImagePullBackOff"}}
    cluster.container |= {"ready": False, "state": state}


def _other_digest(cluster: StubCluster) -> None:
    cluster.container["imageID"] = "registry.example/app@sha256:" + "0" * 64


@pytest.mark.parametrize(
    ("break_it", "complaint"),
    [
        (_not_deployed, f"the StatefulSet says {TAG}, but Flux knows 1-deadbee"),
        (_not_acted_on, "Kubernetes has not acted on the new StatefulSet yet"),
        (_shutting_down, "the old pod is still shutting down"),
        (_old_pod, "the pod still runs the previous image"),
        (_pending, "the pod is Pending"),
        (_crash_loop, "the pod is not ready: CrashLoopBackOff, 7 restart(s)"),
        (_no_such_image, "the pod is not ready: ImagePullBackOff"),
        (_other_digest, "not the pinned"),
        (lambda cluster: cluster.crash(30), "exit code 3 (Error) and was restarted"),
    ],
)
def test_bad_rollout(
    app: FakeApp, cluster: StubCluster, break_it: Any, complaint: str
) -> None:
    break_it(cluster)
    status, output = verify_live(app, cluster)
    assert status == 1
    assert complaint in output
    assert app.untouched


def test_new_image_that_flux_has_not_rolled_out(
    app: FakeApp, cluster: StubCluster
) -> None:
    _not_deployed(cluster)
    status, output = verify_live(app, cluster, "--expect-sha", OTHER_SHA)
    assert status == 1
    assert f"Flux knows 1-deadbee, but the StatefulSet still says {TAG}" in output
    assert app.untouched


def test_unreachable_cluster(app: FakeApp, cluster: StubCluster) -> None:
    cluster.down = True
    status, output = verify_live(app, cluster, "--expect-sha", SHA)
    assert status == 2
    assert "Unable to connect to the server" in output
    assert app.untouched


def test_missing_pod(app: FakeApp, cluster: StubCluster) -> None:
    cluster.objects["pod"] = None
    status, output = verify_live(app, cluster)
    assert status == 2
    assert "NotFound" in output
    assert app.untouched


def test_unknown_address(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    monkeypatch.delenv("VERIFY_LIVE_HOST", raising=False)
    monkeypatch.setattr(sys, "argv", ["verify-live"])
    with pytest.raises(SystemExit) as ended:
        live.main()
    assert ended.value.code == 2
    assert "VERIFY_LIVE_HOST" in capsys.readouterr().err


def test_waits_for_the_rollout(
    cluster: StubCluster, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """The commit appears bit by bit while it waits; --wait bounds the waiting."""
    monkeypatch.setenv("KUBECTL", str(cluster.kubectl))
    latest = cluster.objects["imagepolicy"]["status"]["latestRef"]
    latest["tag"], pod = "1-0000000", cluster.objects["pod"]
    images = [
        cluster.objects["statefulset"]["spec"]["template"]["spec"]["containers"][0]
    ]
    new, images[0]["image"] = images[0]["image"], "old:1-0000000"
    steps: list[Any] = [
        lambda: latest.update(tag=TAG),
        lambda: (images[0].update(image=new), cluster.objects.update(pod=None)),
        lambda: cluster.objects.update(pod=pod),
    ]
    cluster.save()

    def sleep(_seconds: float) -> None:
        steps.pop(0)()
        cluster.save()

    monkeypatch.setattr(live.time, "sleep", sleep)
    args = live.parse_args(
        ["--expect-sha", SHA, "--wait", "1", "--url=x", "--sip-host=x"]
    )
    live.check_rollout(live.Cluster(), args)
    output = capsys.readouterr().out
    assert not steps
    assert output.count("wait  ") == 3
    assert f"ok    pod runs {TAG}, 0 restart(s)" in output


# --------------------------------------------------------- the app does not work


def test_bot_is_not_on_discord(app: FakeApp, cluster: StubCluster) -> None:
    app.page = PAGE.replace("discord_", "audio_")
    status, output = verify_live(app, cluster, "--expect-sha", SHA)
    assert status == 1
    assert "the bot is not on Discord" in output
    assert not app.sip_methods


def test_extensions_are_gone(app: FakeApp, cluster: StubCluster) -> None:
    app.page = PAGE.replace('value="777"', 'value=""')
    status, output = verify_live(app, cluster)
    assert status == 1
    assert "did the database survive" in output
    assert not app.sip_methods


@pytest.mark.parametrize(
    ("log", "expected"),
    [("DEBUG aiohttp", 1), ("INFO aiohttp", 2)],
    ids=["none", "not logged"],
)
def test_no_heartbeats(
    app: FakeApp, cluster: StubCluster, log: str, expected: int
) -> None:
    secret = "a private message"
    cluster.log = f"2026-01-01 12:00:00,000 {log}: {secret}"
    status, output = verify_live(app, cluster)
    assert status == expected
    assert "no Discord heartbeat" in output
    assert secret not in output
    assert not app.sip_methods


def test_somebody_is_on_the_phone(app: FakeApp, cluster: StubCluster) -> None:
    app.calls = 1
    status, output = verify_live(app, cluster, "--expect-sha", SHA)
    assert status == 3
    assert "BUSY  1 call(s) in progress" in output
    assert app.sip_methods == ["OPTIONS"]


@pytest.mark.parametrize("crashes", [False, True])
def test_crash_soon_after_the_call(
    cluster: StubCluster, monkeypatch: pytest.MonkeyPatch, crashes: bool
) -> None:
    monkeypatch.setenv("KUBECTL", str(cluster.kubectl))
    cluster.container["state"]["running"]["startedAt"] = stamp(20)
    cluster.save()
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if crashes:
            cluster.crash(1)
            cluster.save()

    monkeypatch.setattr(live.time, "sleep", sleep)
    args = live.parse_args(["--url=x", "--sip-host=x"])
    if crashes:
        with pytest.raises(live.Problem, match="after the call: the app stopped"):
            live.check_settled(live.Cluster(), args)
    else:
        live.check_settled(live.Cluster(), args)
    assert slept == [pytest.approx(live.SETTLED_SECONDS - 20, abs=3)]
