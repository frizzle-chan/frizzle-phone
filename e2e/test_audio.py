"""Do the checks in ``audio.py`` accept the right sound, and only that?

Everything here is synthetic, so that each way of being broken is exact.
"""

import struct
from collections.abc import Callable
from typing import Any

import numpy as np
import pytest

from audio import (
    BAR,
    FRAME,
    RATE,
    AudioError,
    Recording,
    Samples,
    check_beeps,
    check_techno,
    check_tone,
)
from phone import encode_ulaw

type Heard = list[list[Any]]


def tone(frequency: float, seconds: float, level: float = 0.8) -> Samples:
    return level * np.sin(2 * np.pi * frequency * np.arange(int(seconds * RATE)) / RATE)


def silence(seconds: float) -> Samples:
    return np.zeros(int(seconds * RATE))


def beeps(frequency: float = 880, level: float = 0.87, pause: float = 0.2) -> Samples:
    beep = tone(frequency, 0.2, level)
    gap = silence(pause)
    return np.concatenate([silence(0.08), beep, gap, beep, gap, beep])


def drums(bar: int = BAR, bars: int = 3) -> Samples:
    """Noise hits on every eighth, the same in every bar, over a changing bass."""
    noise = np.random.default_rng(1)
    eighth = bar // 8
    decay = np.exp(-np.arange(eighth) / 200)
    hits = [0.3 * noise.standard_normal(eighth) * decay for _ in range(8)]
    loop = np.tile(np.concatenate(hits), bars)
    bass = 0.2 * np.sin(2 * np.pi * 55 * np.arange(len(loop)) / RATE)
    return np.concatenate([silence(0.08), np.clip(loop + bass, -1, 1)])


def packets(samples: Samples, *, pace: float = 0.02) -> Heard:
    """What ``Phone.heard`` returns if ``samples`` arrive perfectly."""
    count = len(samples) // FRAME
    heard: Heard = []
    for number in range(count):
        part = samples[number * FRAME : (number + 1) * FRAME]
        payload = bytes(encode_ulaw(round(32767 * float(x))) for x in part)
        header = struct.pack(
            "!BBHII",
            0x80,
            0x80 * (not number),
            65530 + number & 0xFFFF,
            number * 160,
            7,
        )
        heard.append([10 + number * pace, "192.0.2.1:4000", (header + payload).hex()])
    return heard


def patched(heard: Heard, number: int, offset: int, value: int) -> Heard:
    """Change one byte of one packet."""
    data = bytearray.fromhex(heard[number][2])
    data[offset] = value
    heard[number][2] = data.hex()
    return heard


# ------------------------------------------------------------------ the packets


def test_perfect_stream() -> None:
    recording = Recording.of(packets(tone(440, 1)))
    assert (recording.packets, recording.lost) == (50, 0)
    assert np.abs(recording.samples - tone(440, 1)).max() < 0.03


def _delay(heard: Heard, start: int, seconds: float) -> Heard:
    for packet in heard[start:]:
        packet[0] += seconds
    return heard


@pytest.mark.parametrize(
    ("break_it", "complaint"),
    [
        (lambda h: [], "no audio arrived"),
        (lambda h: [[at, src, raw[:-2]] for at, src, raw in h], "171 bytes"),
        (lambda h: patched(h, 5, 0, 0x90), "not plain RTP"),
        (lambda h: patched(h, 5, 1, 8), "payload types"),
        (lambda h: patched(h, 0, 1, 0), "lacks the marker"),
        (lambda h: patched(h, 5, 1, 0x80), "marker bit mid-stream"),
        (lambda h: patched(h, 5, 11, 8), "SSRC changed"),
        (lambda h: patched(h, 5, 7, 1), "timestamp does not advance"),
        (lambda h: h[:20] + h[21:], "1 of 100 packets lost"),
        (lambda h: h[:20] + [h[21], h[20]] + h[22:], "reordered"),
        (lambda h: h[:20] + [h[20]] + h[20:], "repeated"),
        (lambda h: _delay(h, 50, 0.3), "2.28 s instead of 1.98 s"),
    ],
)
def test_broken_stream(break_it: Callable[[Heard], Heard], complaint: str) -> None:
    with pytest.raises(AudioError, match=complaint):
        Recording.of(break_it(packets(tone(440, 2))))


@pytest.mark.parametrize("pace", [0.019, 0.021, 0.04])
def test_wrong_pace(pace: float) -> None:
    with pytest.raises(AudioError, match="instead of"):
        Recording.of(packets(tone(440, 4), pace=pace))


# -------------------------------------------------------------------- the sound


def test_beeps() -> None:
    assert "880, 880, 880" in check_beeps(Recording.of(packets(beeps())))


@pytest.mark.parametrize(
    "samples",
    [
        beeps(870),
        beeps(level=0.3),
        beeps(pause=0.25),
        beeps()[: -2 * FRAME],
        np.concatenate([beeps(), silence(0.1)]),
        beeps()[4 * FRAME :],
        silence(1.08),
        np.clip(beeps(level=5), -1, 1),
        beeps() + 0.3 * tone(500, 1.08),
    ],
    ids=["pitch", "quiet", "slow", "cut", "long", "early", "silent", "clipped", "hum"],
)
def test_wrong_beeps(samples: Samples) -> None:
    with pytest.raises(AudioError):
        check_beeps(Recording.of(packets(samples)))


def test_techno() -> None:
    check_techno(Recording.of(packets(drums())))


@pytest.mark.parametrize(
    "samples",
    [
        drums(BAR * 130 // 126 // 8 * 8),
        drums(bars=1),
        tone(440, 6),
        0.1 * np.random.default_rng(2).standard_normal(6 * RATE),
        silence(6),
    ],
    ids=["tempo", "short", "tone", "noise", "silent"],
)
def test_wrong_techno(samples: Samples) -> None:
    with pytest.raises(AudioError):
        check_techno(Recording.of(packets(samples)))


def test_tone() -> None:
    samples = np.concatenate([silence(0.5), tone(440, 2), silence(0.5)])
    assert check_tone(samples, 440, 2) > 0.99


@pytest.mark.parametrize("pause", [0.02, 0.06])
def test_tone_that_came_a_moment_late_once(pause: float) -> None:
    parts = [tone(440, 0.5), silence(pause), tone(440, 1.52 - pause)]
    heard = np.concatenate([silence(0.3), *parts, silence(0.3)])
    assert check_tone(heard, 440, 2) > 0.99
    if pause > 0.03:
        with pytest.raises(AudioError):
            check_tone(heard, 440, 2, pause=0.03)


@pytest.mark.parametrize(
    "samples",
    [
        tone(450, 2),
        tone(440, 1.5),
        tone(440, 2.5),
        silence(2),
        tone(440, 2) * (np.arange(2 * RATE) // FRAME % 10 != 0),
        np.concatenate([tone(440, 0.4), silence(0.02)] * 5),
        np.concatenate([tone(440, 0.65), silence(0.02)] * 3),
        np.concatenate([tone(440, 1), silence(0.08), tone(440, 0.92)]),
        tone(440, 2) + 0.3 * tone(1000, 2),
    ],
    ids=[
        "pitch",
        "short",
        "long",
        "silent",
        "every tenth packet missing",
        "many pauses",
        "two pauses",
        "one long pause",
        "leak",
    ],
)
def test_wrong_tone(samples: Samples) -> None:
    with pytest.raises(AudioError):
        check_tone(np.concatenate([silence(0.3), samples, silence(0.3)]), 440, 2)
