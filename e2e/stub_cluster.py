"""A stand-in for kubectl, to try ``verify-live`` without a cluster.

``StubCluster`` writes an executable that answers from a JSON file. It describes a
healthy rollout; tests change ``objects`` and ``log`` and call ``save()``.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

# argv: -n NAMESPACE --request-timeout=15s get KIND NAME -o json | logs POD --since=N
_KUBECTL = """#!{python}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
verb, *rest = sys.argv[4:]
with (here / "asked").open("a") as asked:
    print(verb, *rest, file=asked)
state = json.loads((here / "cluster.json").read_text())
if state["down"]:
    sys.exit("Unable to connect to the server: i/o timeout")
if verb == "logs":
    print(state["log"])
elif verb == "get":
    if state["objects"].get(rest[0]) is None:
        sys.exit(f"Error from server (NotFound): {{rest[0]}} {{rest[1]}} not found")
    print(json.dumps(state["objects"][rest[0]]))
else:
    sys.exit(f"verify-live must not use kubectl {{verb}}")
"""

DIGEST = "sha256:" + "ab" * 32


def stamp(seconds_ago: float) -> str:
    moment = time.gmtime(time.time() - seconds_ago)
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", moment)


class StubCluster:
    def __init__(self, directory: Path, tag: str, *, age: float = 3600) -> None:
        self._directory = directory
        self.kubectl = directory / "kubectl"
        self.kubectl.write_text(_KUBECTL.format(python=sys.executable))
        self.kubectl.chmod(0o755)
        self.down = False
        self.log = (
            "2026-01-01 12:00:00,000 DEBUG discord: websocket alive with sequence 1"
        )
        image = f"registry.example/app:{tag}@{DIGEST}"
        spec = {"containers": [{"image": image}]}
        running = {"running": {"startedAt": stamp(age)}}
        self.container: dict[str, Any] = {
            "ready": True,
            "restartCount": 0,
            "image": image.partition("@")[0],
            "imageID": f"registry.example/app@{DIGEST}",
            "state": running,
            "lastState": {},
        }
        self.objects: dict[str, Any] = {
            "imagepolicy": {"status": {"latestRef": {"tag": tag}}},
            "statefulset": {
                "metadata": {"generation": 3},
                "spec": {"template": {"spec": spec}},
                "status": {"observedGeneration": 3},
            },
            "pod": {
                "metadata": {},
                "spec": json.loads(json.dumps(spec)),
                "status": {
                    "phase": "Running",
                    "containerStatuses": [self.container],
                },
            },
        }
        self.save()

    def crash(self, seconds_ago: float) -> None:
        ended = {"finishedAt": stamp(seconds_ago), "exitCode": 3, "reason": "Error"}
        self.container |= {
            "restartCount": 1,
            "lastState": {"terminated": ended},
            "state": {"running": {"startedAt": stamp(seconds_ago)}},
        }

    def save(self) -> None:
        state = {"down": self.down, "log": self.log, "objects": self.objects}
        (self._directory / "cluster.json").write_text(json.dumps(state))

    def asked(self) -> list[str]:
        """Every command that kubectl got, without its global options."""
        file = self._directory / "asked"
        return file.read_text().splitlines() if file.exists() else []
