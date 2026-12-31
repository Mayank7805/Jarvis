"""The own-voice recording script, with a fake microphone and fake engines."""

import numpy as np
import pytest

from core import audio_capture
from scripts import stt_compare as sc
from tests.test_audio_and_server import FakeStream, blocks


def test_twenty_commands_in_three_languages_each_understood_as_written():
    assert len(sc.COMMANDS) == 20 and {c[0] for c in sc.COMMANDS} == {"English", "Hindi", "Hinglish"}
    for _, say, keys in sc.COMMANDS:
        assert sc.understood(say, keys), say
        assert not sc.understood("something else entirely", keys) and not sc.understood("", keys)


@pytest.mark.parametrize("n,heard,ok", [
    (2, "Set the volume to 35%.", True), (2, "Set the volume to 25%.", False),
    (4, "Pay as a TV.", False), (8, "Aj mosam kaisa he?", True),
    (16, "BTC ka 4 hour chart dikhaao", True), (20, "Han, bhej do.", True), (20, "Haan, beta.", False),
    (7, "No, change it to 3pm.", True), (18, "Mera next meeting kitnay bajay hai?", True), (19, "Bedroom key light of karo", False),
    (12, "Rahul ko bolo, main 10 minute mein aaraha huu.", True), (20, "Haan, bhej doo.", True)])
def test_understood_allows_spelling_not_other_words(n, heard, ok):
    assert sc.understood(heard, sc.COMMANDS[n - 1][2]) is ok


def test_word_errors():
    assert sc.word_errors("Notepad kholo", "notepad kolo.") == 0
    assert sc.word_errors("open the door", "open door") == pytest.approx(1 / 3)
    assert sc.word_errors("open", "") == 1


def test_a_pause_in_the_middle_does_not_end_the_recording():
    stream = FakeStream(blocks([("silence", 20), ("speech", 10), ("silence", 20), ("speech", 10), ("silence", 60)]))
    audio = sc.record_one(stream, 0.05)
    n = len(audio) / 1024
    assert 40 + 31 <= n <= 40 + 7 + 33                       # both parts, 0.5 s before, 2 s after
    assert sc.record_one(FakeStream([]), 0.05, wait_s=1) is None


def test_clips_are_trimmed_to_what_jarvis_would_send():
    audio = np.zeros(sc.RATE * 5, np.float32)
    assert len(sc.as_jarvis_sends_it(audio, 0.7)) == pytest.approx(sc.RATE * 3.7, abs=2)


def test_record_keeps_repeats_and_carries_on(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(sc, "FOLDER", tmp_path / "clips")
    monkeypatch.setattr(sc, "jarvis_running", lambda: False)
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    monkeypatch.setattr(audio_capture, "calibrate_silence_threshold", lambda **k: 0.05)
    opened = []
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **k: opened.append(1) or FakeStream(
        blocks([("silence", 8), ("speech", 20), ("silence", 40)])))
    typed = iter(["", "", "r", "", "", "", "q"])             # start; 1: again, keep; 2: stop here
    monkeypatch.setattr("builtins.input", lambda *_: next(typed))
    sc.record()
    assert len(opened) == 3 and sc.clip_path(1).exists() and sc.clip_path(2).exists() and not sc.clip_path(3).exists()
    assert len(sc.load_wav(sc.clip_path(1))) > sc.RATE
    typed = iter(["", "", "q"])
    monkeypatch.setattr("builtins.input", lambda *_: next(typed))
    sc.record()
    assert "[3/20]" in capsys.readouterr().out


def test_it_refuses_while_jarvis_is_listening(monkeypatch):
    monkeypatch.setattr(sc, "jarvis_running", lambda: True)
    with pytest.raises(SystemExit, match="Close it first"):
        sc.record()


def test_report_counts_failed_calls_apart_from_mishearings():
    def broken(audio, answering):
        raise RuntimeError("429 quota")
    engines = {"good": lambda a, q: ("Pair the TV", "", 0.5), "drops": lambda a, q: ("Pair the TV", "low confidence", 0.4), "down": broken}
    out = sc.report(sc.compare(engines, {4: np.zeros(100, np.float32)}))
    assert "| good | 1/1 | 1/1 | 0/0 | 0/0 | 0% | 0.50 s | 0.50 s | 0 |" in out
    assert "| drops | 0/1 |" in out and "| down | 0/0 | 0/0 | 0/0 | 0/0 | - | - | - | 1 |" in out
    assert "dropped (low confidence)" in out and "failed: 429 quota" in out


def test_the_pause_before_a_recording_ends_is_reported(monkeypatch):
    from core.audio_state import audio_state
    audio_state._last_speech_end = 0
    monkeypatch.setattr(audio_capture, "open_input_stream", lambda **kw: FakeStream(
        blocks([("silence", 5), ("speech", 30), ("silence", 30)])))
    audio_capture.record_speech(silence_threshold=0.05, silence_duration=0.7)
    assert audio_capture.last_pause_s == pytest.approx(0.7, abs=0.08)
