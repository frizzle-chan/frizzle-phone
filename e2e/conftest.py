"""Fixtures. ``run`` says what to test: E2E_IMAGE, E2E_BASELINE, E2E_EXPECT_SHA."""

import os
from collections.abc import Iterator
from typing import Any

import pytest

from container import ContainerError, Runtime
from lab import DataVolume, Lab


def describe(runtime: Runtime, image: str) -> str:
    """Which build a tag means here: a local copy of it is used, however old."""
    label = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
    shown = f"{{{{.Id}}}} for {{{{.Architecture}}}}, built {{{{.Created}}}}, {label}"
    inspect = ("image", "inspect", "-f", shown, image)
    if not (found := runtime(*inspect, check=False)):
        runtime("pull", image, timeout=900)
        found = runtime(*inspect)
    return f"{image}\n  {found}"


def pytest_report_header() -> list[str]:
    if not (image := os.environ.get("E2E_IMAGE")):
        return []  # the unit tests
    baseline = os.environ.get("E2E_BASELINE")
    try:
        runtime = Runtime.detect()
        header = [f"image: {describe(runtime, image)}"]
        if baseline:
            header.append(f"upgrades from: {describe(runtime, baseline)}")
        else:
            header.append("upgrades from: only the recorded database (no --baseline)")
    except ContainerError as error:
        pytest.exit(str(error), returncode=2)
    return header


@pytest.fixture(scope="session")
def image() -> str:
    if not (image := os.environ.get("E2E_IMAGE", "")):
        pytest.exit("set E2E_IMAGE, or use e2e/run <image>", returncode=2)
    return image


def _volume() -> Iterator[DataVolume]:
    volume = DataVolume()
    yield volume
    volume.remove()


volume = pytest.fixture(_volume, scope="module", name="volume")
new_volume = pytest.fixture(_volume, name="new_volume")


@pytest.fixture(scope="module")
def shared_lab(image: str, volume: DataVolume) -> Iterator[Lab]:
    with Lab(image, volume) as lab:
        lab.save_usual_extensions()
        yield lab


@pytest.fixture
def lab(shared_lab: Lab) -> Iterator[Lab]:
    """The file's app. Every scenario must leave it without calls or problems."""
    yield shared_lab
    shared_lab.close_phones()
    shared_lab.voice.release()
    shared_lab.wait_idle()
    shared_lab.assert_clean()


@pytest.fixture
def phone(lab: Lab) -> Any:
    return lab.phone()
