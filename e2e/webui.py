"""Reads the app's web page and metrics. GET only, so it is safe in production.

Saving extensions is deliberately not here: POST /extensions first deletes every
mapping. Only ``Lab.save_extensions`` does it, and that can only reach the
throwaway container that it started itself.
"""

from __future__ import annotations

import html
import re
import urllib.request
from dataclasses import dataclass, field

_ROW = re.compile(
    r"<tr><td>([^<]*)</td>(?:<td>([^<]*)</td>)?"
    r'<td><input name="([^"]*)" value="([^"]*)"'
)


@dataclass
class Page:
    """The extension table. ``discord`` is keyed by form field name."""

    channels: dict[str, list[str]] = field(default_factory=dict)  # by guild
    discord: dict[str, str] = field(default_factory=dict)
    audio: dict[str, str] = field(default_factory=dict)


def parse_page(body: bytes) -> Page:
    page = Page()
    for row in _ROW.findall(body.decode()):
        first, channel, name, extension = map(html.unescape, row)
        if name.startswith("audio_"):
            page.audio[first] = extension
        else:
            page.channels.setdefault(first, []).append(channel)
            page.discord[name] = extension
    return page


def parse_metrics(body: bytes) -> dict[str, float]:
    lines = [line for line in body.decode().splitlines() if line and line[0] != "#"]
    return {name: float(value) for name, value in (line.split() for line in lines)}


def get(url: str, timeout: float = 5) -> bytes:
    with urllib.request.urlopen(url, timeout=timeout) as reply:
        return reply.read()
