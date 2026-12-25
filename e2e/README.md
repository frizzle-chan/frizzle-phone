# End-to-end tests

They treat the image as a black box, so it does not matter how it was built.
Both commands need [uv](https://docs.astral.sh/uv/) and exit non-zero with a
reason if something is wrong.

## Before a deploy: `e2e/run <image>`

    just image                    # builds frizzle-phone:dev
    e2e/run frizzle-phone:dev
    e2e/run <image> -k beeps      # further arguments go to pytest

Needs docker (or podman, on a Mac), no secrets, and about 4 minutes. It runs the app without
internet access, next to a software phone, a fake Discord and a fake Discord voice
server. The phone dials the recordings and a voice channel, and what each end hears is
checked: headers, pace, pitch, and that no sound is missing. Voice is encrypted as on
Discord (transport encryption and DAVE). It also restarts the app, kills it during a
call, and upgrades a database that an older image wrote. An app that logs an error
fails, too. That the image has the CA certificates for the real Discord is checked
with a copy of Discord's public certificates.

- `--expect-sha SHA`: the commit that the image must be built from. Only builds with
  Bazel's `--config=release` name one; others say "unknown".
- `--baseline IMAGE`: also run this older image, such as
  `ghcr.io/frizzle-chan/frizzle-phone:main`, kill it during a call, and start the
  tested image on the files that it left. Without it, that scenario is skipped, and
  only `database-9da32dd.sql` is upgraded. If a change to the web page keeps the old
  image from doing its part, that one pull request has to do without the baseline.
- A tag that is already on this machine is tested as it is there, however old. The
  first lines of the output show its build date and commit; pull it first if you want
  the newest.
- `E2E_ARTIFACTS=DIR` saves the containers' logs and all recordings (WAV, and JSON with
  the arrival times). `E2E_CONTAINER_RUNTIME` picks docker or podman.
- `XFAIL` is a known bug in the app: after one Discord voice connection that times out,
  voice calls fail until the app restarts.

CI (`smoke-test` in `ci.yaml`) does this on arm64 and amd64 with the very images that
`publish` then pushes. If it fails, the logs and recordings are attached to the run.

The app has no jitter buffer, so a Discord packet that comes a moment late costs a
short pause. That happens on an idle machine too, in 1 of about 30 tones, with every
image so far. So one pause of up to 70 ms per tone passes (30 ms towards Discord); two
fail. On a machine whose processors stop for a moment there are more and longer ones.
The harness watches for such moments (5 ms or more): a scenario that fails for its
sound during one is repeated, up to twice, and pytest prints a warning, even though
the run may then pass. Any other failure counts at once.

**Not covered:** the real Discord and the real network (`verify-live` is for that), the
Cisco phone except for its use of ports, and an app that only breaks after a minute or
two. Two known bugs are not reported: a stray 503 after a CANCEL while Discord does not
answer, and an app whose start fails but that keeps running (here it fails the run, but
Kubernetes shows it as ready).

## After a deploy: `e2e/verify-live`

    e2e/verify-live --expect-sha "$(git rev-parse origin/main)" --wait 30

Run it on the phones' network with `kubectl` access. It waits until Flux has rolled out
the commit, then checks the pod, the web page, the Discord connection, and makes one
real 1-second call to the "beeps" extension. It changes nothing: it only sends GET
requests, and skips the call if somebody is on the phone. If the commit is not
deployed, it stops before it contacts the app. One of the call's 54 audio packets may
get lost on the way; that is printed as a note. After a rollout it waits until the app
has been up for 90 seconds, in case it crashes soon after its start.

| Exit status | Meaning |
| --- | --- |
| 0 | the deployed app works |
| 1 | something is wrong |
| 2 | cannot check: usage, no answer from `kubectl`, or no heartbeats in the log |
| 3 | not verified: a call was in progress |

`--voice EXT` also joins the real voice channel of that extension for 4 seconds.
Without it, a real Discord voice connection is **not** checked.

Say where the deployment is in `e2e/verify-live.local.env`, which git ignores:

    VERIFY_LIVE_HOST=192.0.2.1      # serves the web page on 8080 and SIP on 5060
    KUBECONFIG=/path/to/kubeconfig
    KUBECTL=/path/to/kubectl        # if it is not in PATH

## Files

`e2e/check` lints and type-checks this directory and runs its unit tests (`test_*.py`);
Bazel and the repo's own pytest, ty and vulture skip it. Its dependencies are its own
(`pyproject.toml`, `uv.lock`), and its container image is pinned in `run`.

`container.py`, `gate.py` and `fake_discord.py` are copies shared with our other
bots; change them in all. `phone.py` is the SIP phone, `voice_server.py` and
`dave.py` are Discord's voice side, `trust_store.py` has the real one's certificates,
`audio.py` judges sound, `lab.py` connects it all. `live.py` is `verify-live`, and
`stub_cluster.py` stands in for its cluster in tests.
