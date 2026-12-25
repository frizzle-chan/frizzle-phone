"""Discord's voice servers do not answer. In a file of its own, for a fresh app:
the known bug below breaks voice calls until the app is restarted."""

from typing import Any

import pytest

from lab import LOBBY_EXTENSION, Lab

KNOWN_BUG = (
    "known bug: a voice connection that times out leaves (1) the call 'ringing' in "
    "the database, so this phone gets 486, and (2) the voice client registered in "
    "discord.py, so every phone gets 503; both last until the app restarts"
)


def try_lobby(phone: Any) -> int:
    call = phone.invite(LOBBY_EXTENSION)
    status = phone.answer(call)["status"]
    if status == 200:
        phone.pick_up(call)
        phone.hang_up(call)
    return status


def test_calls_after_discord_voice_was_down(lab: Lab, phone: Any) -> None:
    lab.meet_in_lobby(lab.alice)
    lab.expected_errors = "Failed to connect to voice channel"
    lab.voice.hold()
    assert try_lobby(phone) == 503  # after 10 s
    lab.wait_idle()
    lab.voice.release()
    lab.voice.wait_left()

    other = lab.phone()
    statuses = [try_lobby(phone), try_lobby(other)]
    if statuses == [486, 503]:
        pytest.xfail(KNOWN_BUG)
    assert statuses == [200, 200]
