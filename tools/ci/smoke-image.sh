#!/usr/bin/env bash
# Check what `bazel test` can't: that the image runs on its own base. Needs docker
# or podman, and the internet (HTTPS). Never logs in to Discord.
#
#   tools/ci/smoke-image.sh           # build and load //:image, and check that
#   tools/ci/smoke-image.sh <image>   # check an image that is already loaded
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
docker=$(command -v docker || command -v podman)
image=${1:-frizzle-phone:dev}
name=frizzle-phone-smoke-$$
trap '"$docker" rm -f "$name" >/dev/null 2>&1 || true' EXIT

[[ $# -gt 0 ]] || bazel run //:image.load

echo "--- the pieces the bot needs work, on a read-only root"
"$docker" run --rm -i --read-only -e TZ=America/Chicago "$image" python - < tools/ci/image_probe.py

echo "--- it can write to its working directory, and the shell has its locale"
out=$("$docker" run --rm "$image" bash -c 'touch /app/x.pid /app/data/x.db && ls -ld /app /app/data' 2>&1)
echo "$out"
[[ $out != *"cannot change locale"* ]]

echo "--- the server runs: web page, SIP"
# Without a token it does everything but log in to Discord.
if [[ $(uname) == Linux ]]; then
    # On the host's network, as in production.
    network=(--network host -e SIP_PORT=15060 -e WEB_PORT=18080)
else
    network=(-p 127.0.0.1:18080:8080 -p 127.0.0.1:15060:5060/udp)
fi
"$docker" run -d --name "$name" "${network[@]}" "$image" >/dev/null
SIP_PORT=15060 WEB_PORT=18080 scripts/smoke-test.sh || { "$docker" logs "$name"; exit 1; }

echo "--- Python is process 1 and stops cleanly on SIGTERM"
"$docker" exec "$name" sh -c 'tr "\0" " " < /proc/1/cmdline; echo'
[[ $("$docker" exec "$name" readlink /proc/1/exe) == */python3* ]]
"$docker" stop -t 10 "$name" >/dev/null
logs=$("$docker" logs "$name" 2>&1)
[[ $logs == *"Shutting down..."* ]]
[[ $("$docker" inspect -f '{{.State.ExitCode}}' "$name") == 0 ]]
echo "smoke test passed"
