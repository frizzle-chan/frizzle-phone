#!/usr/bin/env python3
"""Check that frizzle-phone works when it is installed from its wheel.

Builds the wheel, installs it in a new virtual environment and tries it there,
without the source tree. The environment gets the packages that the wheel says
it needs and no others, copied from this Python's (uv.lock's versions), so a
dependency missing from pyproject.toml fails here. Run by `bazel test`, or:

    uv run scripts/packaging_test.py
"""

import shutil
import subprocess
import sys
import tempfile
import venv
from importlib.metadata import Distribution, distribution
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

ROOT = Path(__file__).parent.parent

CHECKS = {
    "imports": """
import sys
import frizzle_phone
from frizzle_phone.bot import create_bot
from frizzle_phone.sip.server import get_server_ip
from frizzle_phone.rtp.pcmu import pcm_to_ulaw
from frizzle_phone.web import create_app
from frizzle_phone.database import run_migrations
from frizzle_phone.synth import generate_beeps_pcm
import davey
import nacl.secret
assert frizzle_phone.__file__.startswith(sys.prefix), frizzle_phone.__file__
""",
    "migrations are packaged": """
from frizzle_phone.database import _MIGRATIONS_DIR
assert list(_MIGRATIONS_DIR.glob("*.sql")), f"none in {_MIGRATIONS_DIR}"
""",
    "templates are packaged": """
from importlib.resources import files
template = files("frizzle_phone") / "templates" / "extensions.html"
assert template.is_file(), template
""",
}


def run(*command: str | Path, **kwargs) -> None:
    subprocess.run(command, check=True, **kwargs)


def needed_by(dist: Distribution) -> dict[str, Distribution]:
    """The packages that `dist` needs, directly or not, by name."""
    found: dict[str, Distribution] = {}
    visited = set()
    queue = [(dist, "")]
    while queue:
        dist, extra = queue.pop()
        for requirement in map(Requirement, dist.requires or []):
            marker = requirement.marker
            if marker and not marker.evaluate({"extra": extra}):
                continue
            name = canonicalize_name(requirement.name)
            found[name] = distribution(name)
            version = found[name].version
            assert version in requirement.specifier, f"{requirement}: have {version}"
            for wanted in ("", *requirement.extras):
                if (name, wanted) not in visited:
                    visited.add((name, wanted))
                    queue.append((found[name], wanted))
    return found


def copy(dist: Distribution, site_packages: Path) -> None:
    for file in dist.files or []:
        if ".." not in file.parts:  # not scripts, which are in ../../../bin
            target = site_packages / file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(dist.locate_file(file)), target)


def main() -> None:
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory).resolve()

        # Real files: hatchling leaves out links that lead out of the project.
        project = work / "project"
        shutil.copytree(ROOT / "src", project / "src")
        for name in ("pyproject.toml", "README.md", "LICENSE"):
            shutil.copyfile(ROOT / name, project / name)
        build = ["build", "--target", "wheel", "--directory", work]
        run(sys.executable, "-m", "hatchling", *build, cwd=project)
        [wheel] = work.glob("*.whl")
        shutil.rmtree(project)

        environment = work / "venv"
        venv.create(environment, symlinks=True)
        python = environment / "bin" / "python"
        pip = [sys.executable, "-m", "pip", "--python", python]
        run(*pip, "install", "--quiet", "--no-index", "--no-deps", wheel)
        [site_packages] = environment.glob("lib/python*/site-packages")
        [info] = site_packages.glob("frizzle_phone-*.dist-info")
        packages = needed_by(Distribution.at(info))
        for dist in packages.values():
            copy(dist, site_packages)
        print("with", *sorted(packages))
        run(*pip, "check")

        for name, code in CHECKS.items():
            run(python, "-I", "-c", code, cwd=work)
            print("ok:", name)
        script = environment / "bin" / "frizzle-phone"
        run(script, "--help", cwd=work, stdout=subprocess.DEVNULL)
        print("ok: frizzle-phone --help")


if __name__ == "__main__":
    main()
