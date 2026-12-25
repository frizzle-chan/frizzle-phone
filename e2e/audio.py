"""Judges what a phone heard: RTP packet flow, and the sound inside.

As strict as a machine that keeps time allows. What to do on one that does not is up
to the caller; see ``lab.steady``.
"""

from __future__ import annotations

import json
import os
import struct
import wave
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from typing import Any

import numpy as np

RATE, FRAME = 8000, 160
BEEP_HZ = 880
BEEPS_PACKETS = 54  # 80 ms of silence, then 1 s of beeps
# One bar of the techno loop: 8 eighth notes at 130 BPM, cut to whole samples.
BAR = int(RATE * 60 / 130 / 2) * 8

type Samples = np.ndarray[Any, np.dtype[np.float64]]


class AudioError(AssertionError):
    pass


def expect(condition: object, problem: str) -> None:
    if not condition:
        raise AudioError(problem)


_numbers = count(1)


def keep(samples: Samples, rate: int, times: list[float] | None = None) -> None:
    """If E2E_ARTIFACTS names a directory, save there what was heard, and when."""
    if not (artifacts := os.environ.get("E2E_ARTIFACTS")):
        return
    scenario = os.environ.get("PYTEST_CURRENT_TEST", "").partition("::")[2]
    name = f"{next(_numbers):02}-{scenario.partition(' ')[0] or 'sound'}-{rate}"
    Path(artifacts).mkdir(parents=True, exist_ok=True)
    with wave.open(str(Path(artifacts, f"{name}.wav")), "wb") as file:
        file.setparams((1, 2, rate, 0, "NONE", ""))
        file.writeframes((samples * 32767).astype("<i2").tobytes())
    if times:
        seconds = [round(at - times[0], 4) for at in times]
        Path(artifacts, f"{name}.json").write_text(json.dumps(seconds))


def _ulaw_table() -> Samples:
    code = ~np.arange(256) & 0xFF
    magnitude = (((code & 15) << 3) + 132 << (code >> 4 & 7)) - 132
    return np.where(code & 0x80, -magnitude, magnitude) / 32768


_ULAW = _ulaw_table()


@dataclass
class Recording:
    """An RTP stream of G.711 mu-law whose packet headers are known to be sound."""

    times: list[float]
    samples: Samples
    sources: set[str]
    lost: int
    longest_gap: float

    @property
    def packets(self) -> int:
        return len(self.times)

    @classmethod
    def of(cls, heard: list[list[Any]], *, max_loss: float = 0) -> Recording:
        """Check headers, order and pace of the packets from ``Phone.heard``."""
        expect(heard, "no audio arrived at all (SIP worked, RTP did not)")
        packets = [(at, source, bytes.fromhex(raw)) for at, source, raw in heard]
        times = [at for at, _, _ in packets]
        rows = []
        for _, _, data in packets:
            expect(len(data) == 12 + FRAME, f"RTP packet of {len(data)} bytes")
            rows.append((*struct.unpack("!BBHII", data[:12]), data[12:]))
        expect({row[0] for row in rows} == {0x80}, "not plain RTP version 2")
        kinds = {row[1] & 0x7F for row in rows}
        expect(kinds == {0}, f"payload types {kinds}, not only 0 (PCMU)")
        marked = rows[0][1] & 0x80 or max_loss  # the marked packet may be lost
        expect(marked, "the first packet lacks the marker bit")
        expect(not any(row[1] & 0x80 for row in rows[1:]), "marker bit mid-stream")
        expect(len({row[4] for row in rows}) == 1, "the SSRC changed mid-stream")

        first_seq, first_stamp = rows[0][2], rows[0][3]
        index = [(row[2] - first_seq) & 0xFFFF for row in rows]
        expect(
            index == sorted(set(index)), "packets repeated, reordered or jumping back"
        )
        for position, row in zip(index, rows, strict=True):
            stamp = (first_stamp + position * FRAME) & 0xFFFFFFFF
            expect(row[3] == stamp, "the timestamp does not advance by 160 a packet")
        samples = np.zeros((index[-1] + 1) * FRAME)
        for position, row in zip(index, rows, strict=True):
            payload = np.frombuffer(row[5], np.uint8)
            samples[position * FRAME : (position + 1) * FRAME] = _ULAW[payload]
        keep(samples, RATE, times)
        lost = index[-1] + 1 - len(index)
        expect(
            lost <= max_loss * (index[-1] + 1),
            f"{lost} of {index[-1] + 1} packets lost",
        )

        gaps = np.diff(times)
        span, expected = times[-1] - times[0], index[-1] * FRAME / RATE
        slack = max(0.1, 0.03 * expected)
        expect(
            abs(span - expected) <= slack,
            f"{index[-1] + 1} packets took {span:.2f} s instead of {expected:.2f} s",
        )
        longest = float(gaps.max(initial=0))
        expect(longest < 0.25, f"the audio paused for {longest * 1000:.0f} ms")
        sources = {source for _, source, _ in packets}
        return cls(times, samples, sources, lost, longest)


def rms(samples: Samples) -> float:
    return float(np.sqrt(np.mean(samples**2))) if len(samples) else 0.0


def pitch(samples: Samples, rate: int = RATE) -> float:
    """The strongest frequency, in Hz."""
    spectrum = np.abs(np.fft.rfft(samples * np.hanning(len(samples)), 1 << 17))
    return float(spectrum.argmax()) * rate / (1 << 17)


def purity(samples: Samples, frequency: float, rate: int = RATE) -> float:
    """The share of the energy within 30 Hz of ``frequency`` (0 to 1)."""
    power = np.abs(np.fft.rfft(samples * np.hanning(len(samples)))) ** 2
    bins = np.fft.rfftfreq(len(samples), 1 / rate)
    return float(power[np.abs(bins - frequency) <= 30].sum() / max(power.sum(), 1e-12))


def loud_parts(
    samples: Samples, rate: int = RATE, *, level: float = 0.02, join: float = 0.05
) -> list[tuple[float, float]]:
    """Start and end, in seconds, of each stretch of sound.

    Pauses shorter than ``join`` seconds do not split a stretch.
    """
    step = rate // 200  # 5 ms
    blocks = samples[: len(samples) // step * step].reshape(-1, step)
    parts: list[list[float]] = []
    for number in np.flatnonzero(np.sqrt((blocks**2).mean(axis=1)) > level):
        start, end = number / 200, (number + 1) / 200
        if parts and start - parts[-1][1] < join:
            parts[-1][1] = end
        else:
            parts.append([start, end])
    return [(round(float(start), 3), round(float(end), 3)) for start, end in parts]


def check_tone(
    samples: Samples,
    frequency: float,
    seconds: float,
    *,
    rate: int = RATE,
    pause: float = 0.07,
) -> float:
    """Expect one clean tone of ``seconds`` in ``samples``, and nothing else; returns
    its purity.

    One pause shorter than ``pause`` may be in it. The app has no jitter buffer: if
    speech arrives a moment after it was due, it sends silence and restarts its
    resampler, which takes 20 or 60 ms; from then on it has a packet in reserve. On an
    idle machine this hit 3 of 80 tones with the image of November 2026 (9da32dd), and
    2 of 80 with the first one that Bazel built; none was hit twice. Towards Discord
    it takes 15 ms.
    """
    parts = loud_parts(samples, rate, join=0.01)
    expect(parts, f"silence instead of a {frequency:g} Hz tone")
    length = parts[-1][1] - parts[0][0]
    pauses = length - sum(end - start for start, end in parts)
    expect(
        abs(length - seconds) < 0.05,
        f"{length:.2f} s of the {frequency:g} Hz tone, not {seconds:g} s: {parts}",
    )
    expect(
        len(parts) <= 2 and pauses < pause,
        f"the {frequency:g} Hz tone is in pieces: {parts}",
    )
    start, end = max(parts, key=lambda part: part[1] - part[0])
    margin = 0.1  # encoder and gain control settle here
    tone = samples[int((start + margin) * rate) : int((end - margin) * rate)]
    found, share = pitch(tone, rate), purity(tone, frequency, rate)
    expect(abs(found - frequency) < 3, f"heard {found:.0f} Hz, not {frequency:g} Hz")
    expect(share > 0.95, f"only {share:.0%} of the sound is the {frequency:g} Hz tone")
    return share


def check_beeps(recording: Recording, *, may_miss: int = 0) -> str:
    """Expect the "beeps" recording: three 880 Hz beeps of 0.2 s, 0.2 s apart.

    ``may_miss`` packets may be missing, counting the end, which has no later
    packet to show the gap.
    """
    samples = recording.samples
    count = len(samples) // FRAME
    expect(
        BEEPS_PACKETS - may_miss <= recording.packets <= count <= BEEPS_PACKETS,
        f"{recording.packets} packets arrived, the last as number {count}; the "
        f"recording has {BEEPS_PACKETS}",
    )
    length = len(samples) / RATE
    parts = loud_parts(samples)
    expect(len(parts) == 3, f"heard {len(parts)} sounds, not 3 beeps: {parts}")
    expect(rms(samples[: 4 * FRAME]) < 0.001, "no silence before the first beep")
    pitches = []
    for number, (start, end) in enumerate(parts):
        due = 0.08 + 0.4 * number
        expect(
            abs(start - due) < 0.015 and abs(end - min(due + 0.2, length)) < 0.015,
            f"beep {number + 1} is at {start:.3f}-{end:.3f} s, not at {due:.2f} s",
        )
        beep = samples[int((start + 0.01) * RATE) : int((end - 0.01) * RATE)]
        pitches.append(pitch(beep))
        share, level = purity(beep, BEEP_HZ), rms(beep)
        expect(abs(pitches[-1] - BEEP_HZ) < 3, f"beep of {pitches[-1]:.0f} Hz")
        clean = 0.9 if recording.lost else 0.95  # a hole in a beep adds a click
        expect(share > clean, f"beep {number + 1} is only {share:.0%} 880 Hz")
        expect(0.5 < level < 0.75, f"beep {number + 1} has a level of {level:.2f}")
    return "3 beeps of " + ", ".join(f"{hz:.0f}" for hz in pitches) + " Hz"


def check_techno(recording: Recording) -> str:
    """Expect the 130 BPM loop. Bass and noise are random, but every bar repeats
    the same drums, so above the bass there is a hit on every eighth note, and the
    sound matches itself one bar later, and only then."""
    samples = recording.samples[4 * FRAME :]
    expect(len(samples) > 2 * BAR, "too short: record at least two bars (3.8 s)")
    spectrum = np.fft.rfft(samples)
    spectrum[np.fft.rfftfreq(len(samples), 1 / RATE) < 2000] = 0
    drums = np.fft.irfft(spectrum, len(samples))

    eighths = [rms(drums[n : n + BAR // 8]) for n in range(0, 2 * BAR, BAR // 8)]
    expect(min(eighths) > 0.003, "an eighth note without a drum hit")

    def likeness(lag: int) -> float:
        return float(np.corrcoef(drums[:-lag], drums[lag:])[0, 1])

    same, off_beat = likeness(BAR), likeness(BAR + 137)
    expect(same > 0.8, f"bars match only {same:.0%}: not a 130 BPM loop")
    expect(abs(off_beat) < 0.3, "repeats at any distance: not a drum loop")
    return f"130 BPM drum loop (bars match {same:.0%})"
