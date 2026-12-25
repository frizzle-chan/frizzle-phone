"""The SQLite database outlives the app: restarts, and upgrades of the image."""

import os
import re
import time
from pathlib import Path

import pytest

from audio import Recording, check_beeps
from lab import BEEPS, LOBBY_EXTENSION, TECHNO, DataVolume, Lab, dial, steady
from live import IN_FLIGHT_SECONDS

# Written by the image that ran in production when this harness was made.
OLD_DATABASE = Path(__file__).with_name("database-9da32dd.sql")
OLD_GUILD = 1234567890
BASELINE = os.environ.get("E2E_BASELINE", "")


@steady
def hear_beeps(lab: Lab) -> None:
    phone = lab.phone()
    call = dial(phone, BEEPS)
    assert phone.wait_hung_up(call)
    time.sleep(IN_FLIGHT_SECONDS)
    check_beeps(Recording.of(phone.heard(call)))
    phone.close()


def test_restart_during_a_call(image: str, volume: DataVolume) -> None:
    with Lab(image, volume) as lab:
        assert set(lab.page().audio.values()) == {""}, "a new app has no extensions"
        fields = lab.save_usual_extensions()
        phone = lab.phone()
        call = dial(phone, TECHNO)

        assert lab.app.stop() == 0, "SIGTERM did not end the app cleanly"
        assert phone.wait_hung_up(call), "the caller was not told"
        lab.start_again()

        page = lab.page()
        assert page.discord == {lab.lobby_field(): fields[lab.lobby_field()]}
        assert page.audio == {"techno": TECHNO, "beeps": BEEPS}
        hear_beeps(lab)
        lab.wait_idle()
        lab.assert_clean()
        log = "SELECT extension, status FROM calls ORDER BY rowid"
        assert volume.query(log)[-1] == [BEEPS, "completed"]


def test_crash_during_a_voice_call(image: str, volume: DataVolume) -> None:
    """The database still says that the phone is in a call; it must not stay busy."""
    with Lab(image, volume) as lab:
        lab.save_usual_extensions()
        lab.meet_in_lobby(lab.alice)
        phone = lab.phone()
        lab.dial_lobby(phone)
        lab.harness.sandbox.runtime("kill", lab.app.name)
        lab.app.wait(10)
        lab.start_again()

        lab.meet_in_lobby(lab.alice)
        assert phone.hang_up(lab.dial_lobby(phone))["status"] == 200
        lab.wait_idle()
        lab.assert_clean()
        open_calls = "SELECT count(*) FROM calls WHERE status IN ('ringing', 'active')"
        assert volume.query(open_calls) == [[0]]


@pytest.mark.skipif(not BASELINE, reason="no --baseline to upgrade from")
def test_upgrade_from_the_baseline_image(image: str, new_volume: DataVolume) -> None:
    """The image opens the very files that the baseline wrote, which it left as a
    crash does: with a call open and everything still in SQLite's write-ahead log."""
    old_calls = "SELECT * FROM calls WHERE status != 'active' ORDER BY rowid LIMIT 2"
    with Lab(BASELINE, new_volume) as lab:
        lab.save_usual_extensions()
        page = lab.page()
        hear_beeps(lab)
        phone = lab.phone()
        assert phone.answer(phone.invite("404404"))["status"] == 404
        lab.meet_in_lobby(lab.alice)
        lab.dial_lobby(phone)
        before = new_volume.query(old_calls)
        assert [row[2] for row in before] == [BEEPS, "404404"]

        lab.replace_app(image)
        assert lab.page() == page
        assert new_volume.query(old_calls) == before
        hear_beeps(lab)
        phone = lab.phone()
        lab.meet_in_lobby(lab.alice)
        assert phone.hang_up(lab.dial_lobby(phone))["status"] == 200
        lab.wait_idle()
        lab.assert_clean()
        open_calls = "SELECT count(*) FROM calls WHERE status IN ('ringing', 'active')"
        assert new_volume.query(open_calls) == [[0]]


def test_upgrade_from_the_recorded_database(image: str, new_volume: DataVolume) -> None:
    new_volume.load(OLD_DATABASE)
    calls = new_volume.query("SELECT count(*) FROM calls")[0][0]
    assert calls >= 3
    with Lab(image, new_volume, guild_id=OLD_GUILD) as lab:
        page = lab.page()
        assert page.audio == {"techno": TECHNO, "beeps": BEEPS}
        hear_beeps(lab)  # which also writes to the call log
        assert new_volume.query("SELECT count(*) FROM calls")[0][0] == calls + 1

        # The old database knows a voice channel that is gone; map the new one.
        assert re.search(LOBBY_EXTENSION, OLD_DATABASE.read_text())
        assert page.discord == {lab.lobby_field(): ""}
        lab.save_usual_extensions()
        lab.meet_in_lobby(lab.alice)
        phone = lab.phone()
        call = lab.dial_lobby(phone)
        assert phone.hang_up(call)["status"] == 200
        phone.close()
        lab.assert_clean()
