"""Checks the deployed app; run it as ``verify-live``. Changes nothing there.

1. Kubernetes: the pod runs the expected image, is ready, and does not crash.
2. Web page: it lists a guild, so the bot has logged in to the real Discord, and
   the app's log shows recent gateway heartbeats, so it still is.
3. SIP: OPTIONS is answered, then a real call to the "beeps" extension, whose
   sound is checked; the number of active calls must return to what it was.

It only sends GET requests, and calls no Discord voice channel unless told to.
Exit status: 0 verified, 1 something is wrong, 2 cannot check (usage, kubectl),
3 not verified because somebody was on the phone.
"""

from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import time
from typing import Any, NoReturn

from audio import BEEPS_PACKETS, Recording, check_beeps
from phone import Phone
from webui import Page, get, parse_metrics, parse_page

FAILED, CANNOT_CHECK, BUSY = 1, 2, 3
RECENT_CRASH_SECONDS = 600
IN_FLIGHT_SECONDS = 0.3  # audio and BYE use different ports and can overtake
STARTUP_SECONDS = 120  # the app renders its recordings before it opens its ports
HEARTBEAT_SECONDS = 180  # Discord wants one every 41 s
SETTLED_SECONDS = 90  # without probes, a pod is "ready" even if it soon crashes
CALLER = "e2e verify-live check"


class Problem(Exception):
    def __init__(self, reason: str, status: int = FAILED) -> None:
        super().__init__(reason)
        self.status = status


def ok(what: str) -> None:
    print(f"ok    {what}", flush=True)


# ---------------------------------------------------------------- Kubernetes


class Cluster:
    """Read-only kubectl."""

    def __init__(self) -> None:
        self._binary = shutil.which(os.environ.get("KUBECTL") or "kubectl") or ""
        if not self._binary:
            raise Problem("kubectl not found; set KUBECTL", CANNOT_CHECK)

    def _kubectl(self, namespace: str, *args: str) -> str:
        done = subprocess.run(
            [self._binary, "-n", namespace, "--request-timeout=15s", *args],
            capture_output=True,
            text=True,
            errors="replace",
        )
        if done.returncode != 0:
            why = done.stderr.strip().splitlines()[-1:] or ["no output"]
            raise Problem(f"kubectl {' '.join(args[:3])}: {why[0]}", CANNOT_CHECK)
        return done.stdout

    def get(self, namespace: str, kind: str, name: str) -> dict[str, Any]:
        return json.loads(self._kubectl(namespace, "get", kind, name, "-o", "json"))

    def recent_log(self, namespace: str, pod: str) -> str:
        """For searching only. It can hold private data: never print any of it."""
        return self._kubectl(namespace, "logs", pod, f"--since={HEARTBEAT_SECONDS}s")


def _seconds_since(timestamp: str) -> float:
    moment = time.strptime(timestamp, "%Y-%m-%dT%H:%M:%SZ")
    return time.time() - calendar.timegm(moment)


def _tag(image: str) -> str:
    """ghcr.io/a/b:20261126023203-9da32dd@sha256:... -> 20261126023203-9da32dd"""
    return image.partition("@")[0].rpartition(":")[2]


def _runs(tag: str, sha: str) -> bool:
    """Release tags end in the first 7 characters of the commit."""
    built_from = tag.rpartition("-")[2]
    return len(built_from) >= 7 and sha.startswith(built_from)


def rollout_problem(cluster: Cluster, args: argparse.Namespace) -> str | None:
    """Why the wanted version is not (yet) up; None once it is."""
    policy = cluster.get("flux-system", "imagepolicy", args.name)
    newest = policy.get("status", {}).get("latestRef", {}).get("tag", "none")
    app = cluster.get(args.namespace, "statefulset", args.name)
    wanted = app["spec"]["template"]["spec"]["containers"][0]["image"]
    if args.expect_sha and not _runs(_tag(wanted), args.expect_sha):
        if not _runs(newest, args.expect_sha):
            return (
                f"Flux has not seen an image of {args.expect_sha[:7]}; the newest is "
                f"{newest}. Did CI publish it? (Flux looks every 10 minutes)"
            )
        return f"Flux knows {newest}, but the StatefulSet still says {_tag(wanted)}"
    if not args.expect_sha and _tag(wanted) != newest:
        return f"the StatefulSet says {_tag(wanted)}, but Flux knows {newest}"

    status = app["status"]
    if status.get("observedGeneration") != app["metadata"]["generation"]:
        return "Kubernetes has not acted on the new StatefulSet yet"
    pod = cluster.get(args.namespace, "pod", f"{args.name}-0")
    if pod["metadata"].get("deletionTimestamp"):
        return "the old pod is still shutting down"
    if pod["spec"]["containers"][0]["image"] != wanted:
        return "the pod still runs the previous image"
    states = pod["status"].get("containerStatuses")
    if not states:
        return f"the pod is {pod['status'].get('phase')}"
    [state] = states
    if not state["ready"]:
        waiting = state["state"].get("waiting") or state["state"].get("terminated")
        reason = (waiting or {}).get("reason", "starting")
        return f"the pod is not ready: {reason}, {state['restartCount']} restart(s)"
    if (
        "@" in wanted
        and state["imageID"].rpartition("@")[2] != wanted.partition("@")[2]
    ):
        return f"the node runs {state['imageID']}, not the pinned {wanted}"
    ended = state.get("lastState", {}).get("terminated")
    if ended:
        ago = _seconds_since(ended["finishedAt"])
        if ago < RECENT_CRASH_SECONDS:
            return (
                f"the app stopped {ago:.0f} s ago with exit code {ended['exitCode']} "
                f"({ended.get('reason')}) and was restarted; see kubectl logs -p"
            )
    return None


def check_rollout(cluster: Cluster, args: argparse.Namespace) -> None:
    deadline = time.monotonic() + args.wait * 60
    shown = ""
    while True:
        left = deadline - time.monotonic()
        try:
            problem = rollout_problem(cluster, args)
        except Problem as error:  # the pod is gone for a moment, or the API server
            if left <= 0:
                raise
            problem = str(error)
        if problem is None:
            break
        if left <= 0:
            waited = f" (waited {args.wait:g} min)" if args.wait else ""
            raise Problem(problem + waited)
        if problem != shown:
            print(f"wait  {problem}", flush=True)
            shown = problem
        time.sleep(min(10, max(left, 0)))
    pod = cluster.get(args.namespace, "pod", f"{args.name}-0")
    [state] = pod["status"]["containerStatuses"]
    ok(f"pod runs {_tag(state['image'])}, {state['restartCount']} restart(s)")


def check_gateway(cluster: Cluster, args: argparse.Namespace) -> None:
    """The page lists guilds from memory; this shows that the connection is alive."""
    pod = f"{args.name}-0"
    [state] = cluster.get(args.namespace, "pod", pod)["status"]["containerStatuses"]
    age = _seconds_since(state["state"]["running"]["startedAt"])
    if age < HEARTBEAT_SECONDS:
        ok(f"the app logged in to Discord after it started {age:.0f} s ago")
        return
    log = cluster.recent_log(args.namespace, pod)
    if beats := log.count("websocket alive with sequence"):
        ok(f"{beats} Discord heartbeats in the last {HEARTBEAT_SECONDS} s")
        return
    problem = f"no Discord heartbeat in the app's log in the last {HEARTBEAT_SECONDS} s"
    if " DEBUG " in log:
        raise Problem(problem)
    problem += "; it has no DEBUG lines at all, so maybe they are just not logged"
    raise Problem(problem, CANNOT_CHECK)


def check_settled(cluster: Cluster, args: argparse.Namespace) -> None:
    """The app may crash only some time after its start, or because of our call."""
    pod = cluster.get(args.namespace, "pod", f"{args.name}-0")
    [state] = pod["status"]["containerStatuses"]
    if running := state["state"].get("running"):
        left = SETTLED_SECONDS - _seconds_since(running["startedAt"])
        if left > 0:
            print(
                f"wait  {left:.0f} s, to see whether the new app stays up", flush=True
            )
            time.sleep(left)
    if problem := rollout_problem(cluster, args):
        raise Problem(f"after the call: {problem}")
    ok("the app is still up")


# ------------------------------------------------------------------ web page


def active_calls(url: str) -> float:
    metrics = parse_metrics(get(f"{url}/metrics"))
    if "frizzle_active_calls" not in metrics:
        raise Problem("/metrics has no frizzle_active_calls")
    return metrics["frizzle_active_calls"]


def check_web(url: str) -> Page:
    deadline = time.monotonic() + STARTUP_SECONDS
    while True:
        try:
            page = parse_page(get(f"{url}/"))
            break
        except OSError as error:
            if time.monotonic() > deadline:
                raise Problem(f"{url} does not answer: {error}") from None
            time.sleep(2)
    active_calls(url)
    if not page.channels:
        raise Problem("the web page lists no guild: the bot is not on Discord")
    count = sum(map(len, page.channels.values()))
    ok(f"web page lists {len(page.channels)} guild(s) with {count} voice channels")
    if sorted(page.audio) != ["beeps", "techno"]:
        raise Problem(f"the web page offers the recordings {sorted(page.audio)}")
    mapped = [name for name, extension in page.discord.items() if extension]
    if not mapped or not page.audio["beeps"]:
        raise Problem("extensions are missing: did the database survive the update?")
    ok(f"extensions: {len(mapped)} voice channel(s), beeps on {page.audio['beeps']}")
    return page


# --------------------------------------------------------------------- calls


def _wait_for_calls(url: str, wanted: float, timeout: float = 5) -> None:
    deadline = time.monotonic() + timeout
    while (now := active_calls(url)) != wanted:
        if time.monotonic() > deadline:
            raise Problem(f"{now:g} active calls after hanging up, {wanted:g} before")
        time.sleep(0.2)


def _dial(phone: Any, url: str, extension: str) -> tuple[str, float]:
    before = active_calls(url)
    if before:
        raise Problem(f"{before:g} call(s) in progress, so no test call", BUSY)
    call = phone.invite(extension)
    reply = phone.answer(call)
    if reply["status"] != 200:
        raise Problem(f"calling {extension} got SIP status {reply['status']}")
    if active_calls(url) != before + 1:
        raise Problem("frizzle_active_calls did not count the test call")
    phone.pick_up(call)
    return call, before


def check_beeps_call(phone: Any, url: str, extension: str) -> None:
    """The recording lasts 1.1 s; then the app, not the caller, sends BYE."""
    call, before = _dial(phone, url, extension)
    phone.wait_hung_up(call)
    heard_by_then = len(phone.heard(call))
    time.sleep(IN_FLIGHT_SECONDS)
    heard = phone.heard(call)
    if late := len(heard) - heard_by_then:
        print(f"note  {late} audio packet(s) arrived after the BYE")
    recording = Recording.of(heard, max_loss=0.02)
    beeps = check_beeps(recording, may_miss=1)
    if missing := BEEPS_PACKETS - recording.packets:
        print(f"note  {missing} audio packet did not arrive (20 ms of sound)")
    ok(
        f"call to {extension}: {beeps}; {recording.packets} of {BEEPS_PACKETS} "
        f"packets, longest gap {recording.longest_gap * 1000:.0f} ms"
    )
    _wait_for_calls(url, before)
    ok("the app ended the call with BYE; no call is left over")


def check_voice_call(phone: Any, url: str, extension: str, seconds: float = 4) -> None:
    """Joins a real voice channel, silently, and hangs up."""
    call, before = _dial(phone, url, extension)
    time.sleep(seconds)
    reply = phone.hang_up(call)
    if reply["status"] != 200:
        raise Problem(f"BYE got SIP status {reply['status']}")
    recording = Recording.of(phone.heard(call), max_loss=0.02)
    if recording.packets < 0.9 * seconds * 50:
        raise Problem(f"only {recording.packets} packets in {seconds:g} s")
    ok(f"voice call to {extension}: {recording.packets} packets in {seconds:g} s")
    _wait_for_calls(url, before)
    ok("the caller ended the call with BYE; no call is left over")


def check_sip(phone: Any) -> None:
    me = phone.info()
    via = phone.request("OPTIONS")["headers"]["via"]
    seen = re.search(r"received=([\d.]+)", via)
    if seen and seen[1] != me["ip"]:
        print(f"note  the app sees {seen[1]}, not {me['ip']}: NAT may stop the audio")
    ok(f"SIP answers OPTIONS from {me['ip']}")


def verify(args: argparse.Namespace, phone: Any = None) -> None:
    """``phone`` is for the tests, whose phone is beside the app."""
    cluster = None if args.no_cluster else Cluster()
    if cluster:
        check_rollout(cluster, args)
    page = check_web(args.url)
    if cluster:
        check_gateway(cluster, args)
    if args.voice and args.voice not in page.discord.values():
        raise Problem(f"{args.voice} is not a voice channel's extension", CANNOT_CHECK)
    phone = phone or Phone(
        args.sip_host, args.sip_port, name=CALLER, user="e2e-verify-live"
    )
    try:
        check_sip(phone)
        check_beeps_call(phone, args.url, page.audio["beeps"])
        if args.voice:
            check_voice_call(phone, args.url, args.voice)
    finally:
        phone.close()  # hangs up whatever is still up
    if cluster:
        check_settled(cluster, args)
    else:
        print("note  without the cluster, neither version nor Discord login is checked")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="verify-live", description="Check the deployed frizzle-phone."
    )
    add = parser.add_argument
    add("--expect-sha", help="commit that must be running")
    add(
        "--wait", type=float, default=0, metavar="MIN", help="wait for Flux to roll out"
    )
    add("--voice", metavar="EXT", help="also JOIN THE REAL VOICE CHANNEL of EXT")
    add("--no-cluster", action="store_true", help="skip the Kubernetes checks")
    host = os.environ.get("VERIFY_LIVE_HOST")
    add("--url", default=host and f"http://{host}:8080", help="the web page")
    add("--sip-host", default=host, help="default for both: $VERIFY_LIVE_HOST")
    add("--sip-port", type=int, default=5060)
    add("--namespace", default="frizzle-phone")
    add("--name", default="frizzle-phone", help="StatefulSet and ImagePolicy")
    args = parser.parse_args(argv)
    if not (args.url and args.sip_host):
        parser.error(
            "where is the app? Set VERIFY_LIVE_HOST in e2e/verify-live.local.env, or "
            "give --url and --sip-host"
        )
    # Also refuses "", which "$(git rev-parse HEAD)" is outside a checkout.
    if args.expect_sha is not None and not re.fullmatch(
        r"[0-9a-f]{7,40}", args.expect_sha
    ):
        parser.error("--expect-sha takes a commit id of at least 7 hex digits")
    if args.no_cluster and (args.expect_sha or args.wait):
        parser.error("--no-cluster cannot check --expect-sha or --wait")
    return args


def main() -> NoReturn:
    args = parse_args()
    try:
        verify(args)
    except Problem as problem:
        label = "BUSY" if problem.status == BUSY else "FAIL"
        print(f"{label}  {problem}", flush=True)
        sys.exit(problem.status)
    except (AssertionError, OSError) as error:  # PhoneError, AudioError
        print(f"FAIL  {error}", flush=True)
        sys.exit(FAILED)
    print("frizzle-phone is up and working")
    sys.exit(0)


if __name__ == "__main__":
    main()
