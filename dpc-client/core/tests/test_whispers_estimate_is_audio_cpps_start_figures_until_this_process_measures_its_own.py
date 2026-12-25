"""ADR-052 L10 and L4 for Whisper on audio.cpp (ADR-058, the retirement amendment): how long a transcription is expected to
take, and what a door asks of the card with it.

`_START_FIGURES` are audio.cpp's own: cuda and the CPU measured on 2026-12-24, metal and vulkan unknown. A call this
process has run replaces them, per backend and apart for a voice recording and a song. Unknown is None, never 0.
"""

import asyncio
import math
import wave

import pytest

from dpc_client_core.managers.card_lease import seconds_from_ratio
from dpc_client_core.providers import whisper_provider as wp
from dpc_client_core.providers.whisper_provider import _START_FIGURES, LocalWhisperProvider, card_ask

from tests._whisper_lease_helpers import audiocpp_stand_in, gpu_whisper, warm

GPU, CPU = _START_FIGURES["cuda"], _START_FIGURES["cpu"]


def close(a, b):
    return a is not None and math.isclose(a, b, rel_tol=1e-9)


def work(figures, kind, audio_s):
    fixed, ratio = figures[kind]
    return fixed + audio_s / ratio


# -- the estimate ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("device,figures", [("cuda", GPU), ("cpu", CPU)])
@pytest.mark.parametrize("song,kind", [(False, "voice"), (True, "song")])
def test_a_cold_call_counts_the_servers_start_and_a_warm_one_does_not(monkeypatch, device, figures, song, kind):
    p = gpu_whisper(monkeypatch, device=device)
    assert close(p.expected_seconds(200, song=song), figures["start_s"] + work(figures, kind, 200))
    warm(p)
    assert close(p.expected_seconds(200, song=song), work(figures, kind, 200))


def test_the_start_figures_hold_the_calls_they_were_taken_from():
    """What was measured on the card on 2026-12-24 (`_START_FIGURES`): not under by more than a second for the usual ones."""
    for audio_s, took in ((30, 0.3), (206, 1.3), (317, 2.7)):
        assert work(GPU, "voice", audio_s) >= took - 0.1
    for audio_s, took in ((100, 2.2), (206, 6.9), (317, 7.0), (384, 8.8)):
        assert work(GPU, "song", audio_s) >= took - 1.0
    assert work(GPU, "voice", 30) + GPU["start_s"] >= 3.4                 # the first call of a 30 s clip
    for kind, audio_s, took in (("voice", 30, 4.7), ("voice", 56, 18.3), ("song", 56, 35.3)):
        assert work(CPU, kind, audio_s) >= took - 0.1
    assert work(CPU, "voice", 30) + CPU["start_s"] >= 6.9


@pytest.mark.parametrize("backend", ["metal", "vulkan"])
def test_a_backend_never_measured_is_unknown_until_a_call_has_run(monkeypatch, backend):
    p = gpu_whisper(monkeypatch)
    monkeypatch.setattr(p, "_audiocpp_target", lambda: (False, backend))
    assert p.expected_seconds(30) is None
    p._note_run(60, False, False, 3.0)
    assert p.expected_seconds(30) is None, "the speed is known, the start is not"
    p._note_run(60, False, True, 5.0)
    assert close(p.expected_seconds(30), 2.0 + 1.5)
    assert p.expected_seconds(30, song=True) is None, "a voice speed says nothing of a song"


@pytest.mark.parametrize("audio_s", [None, 0, -5, float("nan"), "long", True])
def test_an_unknown_length_is_unknown_never_zero(monkeypatch, audio_s):
    assert gpu_whisper(monkeypatch).expected_seconds(audio_s) is None


# -- what a call teaches ------------------------------------------------------------------------------------------------------


def test_a_warm_run_replaces_the_speed_of_its_kind_and_its_backend_only(monkeypatch):
    p = gpu_whisper(monkeypatch)
    warm(p)
    song, twin = p.expected_seconds(200, song=True), p._the_cpu_twin().expected_seconds(200)
    p._note_run(100, False, False, 10.3)                                  # 100 s of audio in 10 s after the fixed 0.3
    assert close(p.expected_seconds(200), 20.3)
    assert close(p.expected_seconds(200, song=True), song) and close(p._the_cpu_twin().expected_seconds(200), twin)
    # another object of any alias on the same backend reads it: the model is the same one
    other = gpu_whisper(monkeypatch, alias="other")
    warm(other)
    assert close(other.expected_seconds(200), 20.3)


def test_a_cold_run_gives_the_start_and_never_a_negative_one(monkeypatch):
    p = gpu_whisper(monkeypatch)
    p._note_run(75, False, True, work(GPU, "voice", 75) + 9.0)
    assert close(p.expected_seconds(75), work(GPU, "voice", 75) + 9.0)
    p._note_run(75, False, True, 0.1)
    assert close(p.expected_seconds(75), work(GPU, "voice", 75))


@pytest.mark.parametrize("audio_s,seconds", [(9.9, 0.2), (None, 1.0), (30, 0), (30, -1.0), (0, 1.0)])
def test_a_run_too_short_or_without_a_figure_teaches_nothing(monkeypatch, audio_s, seconds):
    p = gpu_whisper(monkeypatch)
    p._note_run(audio_s, False, False, seconds)
    assert wp._MEASURED == {}


@pytest.mark.asyncio
async def test_a_real_call_is_recorded_cold_first_and_warm_after(monkeypatch):
    p = gpu_whisper(monkeypatch)
    seen = []
    monkeypatch.setattr(p, "_note_run", lambda audio_s, song, cold, seconds: seen.append((audio_s, song, cold)))
    for _ in range(2):
        await asyncio.wait_for(p.transcribe("a", audio_s=30.0), 5)
    await asyncio.wait_for(p.transcribe("a", audio_s=200.0, with_detail=True), 5)
    assert seen == [(30.0, False, True), (30.0, False, False), (200.0, True, False)]
    await p.shutdown_unload(timeout=2)


# -- the door's ask ---------------------------------------------------------------------------------------------------------------


def provider(monkeypatch, device="cuda"):
    p = gpu_whisper(monkeypatch, device=device)
    warm(p)
    return p


def test_a_persons_door_waits_its_bound_and_a_song_is_estimated_as_one(monkeypatch):
    p = provider(monkeypatch)
    ask = card_ask(p, "dictation", "x.webm", bound_s=600, audio_s=30)
    assert ask == {"purpose": "dictation", "wait_s": 600, "expected_s": p.expected_seconds(30), "audio_s": 30.0}
    assert card_ask(p, "music Align", "x.flac", audio_s=200, song=True)["expected_s"] == p.expected_seconds(200, song=True)


def test_the_queues_deadline_is_never_longer_than_the_callers(monkeypatch):
    # L4: wait_s = min(caller's remaining - margin, bound); margin = max(10 s, estimate).
    p = provider(monkeypatch, "cpu")
    ask = card_ask(p, "agent tool", "x.wav", caller_left_s=1800, audio_s=120)
    assert ask["expected_s"] > 10 and close(ask["wait_s"], 1800 - ask["expected_s"])
    assert card_ask(p, "agent tool", "x.wav", caller_left_s=1800, bound_s=200, audio_s=120)["wait_s"] == 200
    ask = card_ask(provider(monkeypatch), "agent tool", "x.wav", caller_left_s=100, audio_s=10)
    assert ask["expected_s"] < 10 and close(ask["wait_s"], 90.0)          # a short estimate keeps the 10 s margin


def test_an_unknown_estimate_keeps_the_ten_second_margin(monkeypatch):
    p = provider(monkeypatch)
    monkeypatch.setattr(p, "_audiocpp_target", lambda: (False, "metal"))
    ask = card_ask(p, "agent tool", "x.wav", caller_left_s=100, audio_s=10)
    assert ask["expected_s"] is None and close(ask["wait_s"], 90.0)


def test_no_bound_and_no_deadline_is_until_cancelled(monkeypatch):
    ask = card_ask(provider(monkeypatch), "music Transcribe", "x.flac", audio_s=200)
    assert ask["wait_s"] is None and ask["expected_s"] is not None


@pytest.mark.parametrize("song", [False, True])
def test_a_provider_without_figures_gives_an_unknown_estimate(song):
    assert card_ask(object(), "peer node-1", "x.wav", audio_s=30, song=song) == {
        "purpose": "peer node-1", "wait_s": None, "expected_s": None, "audio_s": 30.0}


def test_the_length_is_read_from_the_file_and_an_unreadable_one_is_unknown(monkeypatch, tmp_path):
    broken = tmp_path / "not-audio.webm"
    broken.write_bytes(b"not audio at all")
    assert wp.audio_seconds(str(broken)) is None
    assert card_ask(provider(monkeypatch), "dictation", str(broken), bound_s=600)["expected_s"] is None
    path = tmp_path / "two.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 32000)
    assert math.isclose(wp.audio_seconds(str(path)), 2.0, rel_tol=0.01)


def test_seconds_come_from_a_division_by_the_ratio(monkeypatch):
    audiocpp_stand_in(monkeypatch)
    assert close(wp._work_seconds("cuda", 150, False), GPU["voice"][0] + seconds_from_ratio(150, GPU["voice"][1]))
    assert LocalWhisperProvider("w", {"type": "local_whisper", "device": "cuda"}).expected_seconds(150) > 0
