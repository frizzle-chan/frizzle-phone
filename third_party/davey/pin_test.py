"""MODULE.bazel builds the davey that uv.lock names.

Bazel compiles the sdist from MODULE.bazel in place of uv.lock's davey, so
without this an update to uv.lock alone would pass and change nothing.
"""

import sys
import tomllib
from pathlib import Path

lock, module = map(Path, sys.argv[1:])
[davey] = [
    package
    for package in tomllib.loads(lock.read_text())["package"]
    if package["name"] == "davey"
]
sdist = davey["sdist"]
text = module.read_text()
for wanted in (
    f'"{sdist["url"]}"',
    f'"{sdist["hash"].removeprefix("sha256:")}"',
    f'"davey-{davey["version"]}"',
):
    assert wanted in text, f"MODULE.bazel lacks uv.lock's {wanted}: update davey_sdist"
