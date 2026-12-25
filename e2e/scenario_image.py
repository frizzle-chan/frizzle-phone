"""What the image shows without a call: its commit, and whom it trusts."""

import os
import tempfile
from pathlib import Path

from container import Runtime
from trust_store import trusts_discord

EXPECT_SHA = os.environ.get("E2E_EXPECT_SHA", "")


def test_image_names_its_commit(image: str) -> None:
    """In its label and in /app/.commit_sha. Which one is only checked with
    --expect-sha: a local build without --config=release says "unknown"."""
    runtime = Runtime.detect()
    template = '{{index .Config.Labels "org.opencontainers.image.revision"}}'
    label = runtime("image", "inspect", "-f", template, image)
    container = runtime("create", "--label", "e2e-harness=1", image)
    try:
        with tempfile.TemporaryDirectory() as directory:
            copy = Path(directory, "commit_sha")
            runtime("cp", f"{container}:/app/.commit_sha", str(copy))
            built_from = copy.read_text().strip()
    finally:
        runtime("rm", "--force", container)
    assert built_from == label
    assert built_from.startswith(EXPECT_SHA)


def test_image_trusts_the_real_discord(image: str) -> None:
    """The one thing that the fake Discord hides."""
    assert trusts_discord(image), (
        "the image has no root certificate for the real discord.com: is "
        "ca-certificates missing, or does SSL_CERT_FILE name a wrong file?"
    )
