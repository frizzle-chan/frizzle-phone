"""Calls to a running app: signalling, and what both ends actually hear."""

import time
from pathlib import Path
from typing import Any

import pytest

import live
from audio import (
    FRAME,
    RATE,
    Recording,
    check_beeps,
    check_techno,
    check_tone,
    expect,
)
from lab import BEEPS, HTTP, LOBBY_EXTENSION, TECHNO, Lab, dial, steady
from stub_cluster import StubCluster

# ------------------------------------------------------------------- web page


def test_web_page_lists_guild_and_extensions(lab: Lab) -> None:
    page = lab.page()
    assert page.channels == {"Phone <Guild>": ["Lobby"]}
    assert page.discord == {lab.lobby_field(): LOBBY_EXTENSION}
    assert page.audio == {"techno": TECHNO, "beeps": BEEPS}


def test_duplicate_extension_is_refused_and_changes_nothing(lab: Lab) -> None:
    before = lab.page()
    assert lab.save_extensions({"audio_techno": "1", "audio_beeps": "1"}) == 400
    assert lab.page() == before


# ----------------------------------------------------------------- signalling


@pytest.mark.parametrize("cisco", [False, True], ids=["rport", "cisco"])
def test_registration_and_keepalives(lab: Lab, cisco: bool) -> None:
    """What the desk phone does when nobody is calling."""
    phone = lab.phone(cisco=cisco, user="100")
    me = phone.info()
    contact = f"<sip:100@{me['ip']}:{me['port']};transport=udp>"
    registrar = f"sip:{me['server']}"
    reply = phone.request("REGISTER", registrar, ["Expires: 3600"])
    assert reply["status"] == 200
    assert contact in reply["headers"]["contact"]
    assert reply["headers"]["expires"] == "3600"
    assert f"received={me['ip']}" in reply["headers"]["via"]
    reply = phone.request("OPTIONS")
    assert reply["status"] == 200
    assert "INVITE" in reply["headers"]["allow"]
    assert phone.keepalive()


def test_unknown_extension(phone: Any) -> None:
    call = phone.invite("404404")
    assert phone.answer(call)["status"] == 404


@steady
def test_beeps_play_to_the_end_and_the_app_hangs_up(lab: Lab, phone: Any) -> None:
    call = dial(phone, BEEPS)
    assert phone.wait_hung_up(call)
    time.sleep(live.IN_FLIGHT_SECONDS)
    recording = Recording.of(phone.heard(call))
    check_beeps(recording)
    # The app hung up, so there is no call left to end.
    assert phone.hang_up(call)["status"] == 481


@steady
def test_techno_until_the_caller_hangs_up(lab: Lab) -> None:
    """From a phone with the Cisco's ports: answers must go to its Via address."""
    phone = lab.phone(cisco=True)
    call = dial(phone, TECHNO)
    assert lab.metrics()["frizzle_active_calls"] == 1
    time.sleep(4.5)
    assert phone.hang_up(call)["status"] == 200
    hung_up = phone.clock()
    time.sleep(0.5)
    heard = phone.heard(call)
    expect(heard[-1][0] < hung_up + 0.1, "the audio went on after BYE")
    recording = Recording.of(heard)
    expect(recording.packets > 4.3 * RATE / FRAME, "the audio stopped early")
    check_techno(recording)
    # It comes from the address that the SDP answer promised.
    answer = phone.answer(call)["body"]
    port = answer.split("m=audio ")[1].split()[0]
    assert recording.sources == {f"{phone.info()['server']}:{port}"}


# -------------------------------------------------------------------- Discord


@steady
def test_two_way_audio_with_discord(lab: Lab, phone: Any) -> None:
    """Both directions at once, so that neither may leak into the other."""
    lab.meet_in_lobby(lab.alice)
    call = lab.dial_lobby(phone)
    assert lab.bot_in_voice()
    phone.say(call, 1000, 2)
    lab.voice.say(lab.alice, 440, 2).result(10)
    time.sleep(0.7)
    assert phone.hang_up(call)["status"] == 200

    check_tone(Recording.of(phone.heard(call)).samples, 440, 2)
    check_tone(lab.voice.heard(), 1000, 2, rate=48000, pause=0.03)
    lab.voice.wait_left()
    assert not lab.bot_in_voice()


@steady
def test_second_call_from_a_busy_phone(lab: Lab, phone: Any) -> None:
    lab.meet_in_lobby(lab.alice)
    call = lab.dial_lobby(phone)
    second = phone.invite(LOBBY_EXTENSION)
    assert phone.answer(second)["status"] == 486
    # The first call is unharmed.
    lab.voice.say(lab.alice, 440, 1).result(10)
    time.sleep(0.5)
    check_tone(Recording.of(phone.heard(call)).samples, 440, 1)
    assert phone.hang_up(call)["status"] == 200


@steady
def test_somebody_joins_the_channel_during_the_call(lab: Lab, phone: Any) -> None:
    """Everybody gets new encryption keys; the call must go on with them."""
    lab.meet_in_lobby(lab.alice)
    call = lab.dial_lobby(phone)
    lab.discord.set_voice_channel(lab.guild, lab.bob, lab.lobby)
    lab.voice.join(lab.bob)
    lab.voice.say(lab.bob, 600, 1).result(10)
    phone.say(call, 1000, 1)
    time.sleep(1.7)
    assert phone.hang_up(call)["status"] == 200
    check_tone(Recording.of(phone.heard(call)).samples, 600, 1)
    check_tone(lab.voice.heard(), 1000, 1, rate=48000, pause=0.03)


def test_caller_gives_up_while_it_rings(lab: Lab, phone: Any) -> None:
    lab.meet_in_lobby(lab.alice)
    lab.voice.hold()
    call = phone.invite(LOBBY_EXTENSION)
    assert phone.statuses(call) == [100]
    # The app says 100 a moment before a CANCEL would find the call.
    ringing = "the app to register the call"
    lab.discord.wait_until(
        lambda: lab.metrics()["frizzle_active_calls"] == 1, what=ringing
    )
    assert phone.cancel(call)["status"] == 200
    assert phone.answer(call)["status"] == 487
    lab.voice.release()  # the bot gets in after all, and has to leave again
    lab.discord.wait_until(lambda: not lab.bot_in_voice(), what="bot to leave voice")
    lab.voice.wait_left()
    assert phone.statuses(call) == [100, 487]


def test_bot_is_disconnected_from_voice(lab: Lab, phone: Any) -> None:
    lab.meet_in_lobby(lab.alice)
    call = lab.dial_lobby(phone)
    lab.discord.set_voice_channel(lab.guild, lab.discord.bot, None)
    assert phone.wait_hung_up(call)
    lab.voice.wait_left()


def test_discord_gateway_drops(lab: Lab, phone: Any) -> None:
    before = lab.discord.resumes
    lab.discord.drop_connection()
    lab.discord.wait_until(lambda: lab.discord.resumes > before, what="bot to resume")
    lab.meet_in_lobby(lab.alice)
    call = lab.dial_lobby(phone)
    assert phone.hang_up(call)["status"] == 200


@steady
def test_long_voice_call(lab: Lab, phone: Any) -> None:
    """Outlasts what short calls never meet: the app checks the call every 5 and
    every 30 s, Discord wants heartbeats every 14 s (voice) and 41 s (gateway), and
    an app may crash only some time after it started."""
    lab.meet_in_lobby(lab.alice)
    call = lab.dial_lobby(phone)
    dialled = time.monotonic()
    time.sleep(max(32, lab.started + 60 - dialled))
    lab.app.assert_running()
    assert lab.metrics()["frizzle_active_calls"] == 1, "the app ended the call early"
    phone.say(call, 1000, 1)
    lab.voice.say(lab.alice, 440, 1).result(10)
    time.sleep(0.7)
    seconds = time.monotonic() - dialled
    assert phone.hang_up(call)["status"] == 200
    recording = Recording.of(phone.heard(call))
    expect(recording.packets > (seconds - 1) * RATE / FRAME, "the audio stopped early")
    check_tone(recording.samples, 440, 1)
    check_tone(lab.voice.heard(), 1000, 1, rate=48000, pause=0.03)


@steady
def test_verify_live(
    lab: Lab, phone: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All that verify-live does, on this app and a made-up cluster, and with the
    call that joins a voice channel, which in production is only made on request."""
    cluster = StubCluster(tmp_path, "20260101000000-abcdef0")
    # Discord wants the first heartbeat after 41 s. This is what the app logs then.
    lab.app.wait_log("websocket alive with sequence", timeout=60)
    cluster.log = lab.app.logs()
    cluster.save()
    monkeypatch.setenv("KUBECTL", str(cluster.kubectl))
    lab.meet_in_lobby(lab.alice)
    where = ["--url", lab.app.url(HTTP, ""), "--sip-host", "app"]
    asked = ["--expect-sha", "abcdef0" + "1" * 33, "--voice", LOBBY_EXTENSION]
    live.verify(live.parse_args([*where, *asked]), phone)
    lab.voice.wait_left()
