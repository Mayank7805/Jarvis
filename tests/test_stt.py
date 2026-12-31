"""STT engine selection: cloud first, local fallback with back-off, silence never sent to the cloud."""

import numpy as np

from core import stt as stt_mod


def _bare_stt(cloud, groq=None):
    s = stt_mod.STT.__new__(stt_mod.STT)
    s._cloud, s._cloud_off_until, s.last_engine = cloud, 0.0, None
    s._groq, s._groq_off_until = groq, 0.0
    s._transcribe_local = lambda audio: "local text"
    return s


def test_groq_first_then_gemini_then_local():
    s = _bare_stt(FakeCloud(), groq=object())
    s._transcribe_groq = lambda audio: "groq text"
    s._transcribe_cloud = lambda audio: "cloud text"
    assert s.transcribe(_speech()) == "groq text" and s.last_engine == "groq"

    def down(audio):
        raise RuntimeError("Groq STT 429")
    s._transcribe_groq = down
    assert s.transcribe(_speech()) == "cloud text"      # Gemini picks up
    s._cloud = None
    assert s.transcribe(_speech()) == "local text"      # then local Whisper


class FakeCloud:
    last_model_used = "fake"

    def __init__(self, fail=False):
        self.fail, self.calls = fail, 0


def _speech():
    return (0.1 * np.sin(np.linspace(0, 2000, 16000))).astype(np.float32)


def test_cloud_used_when_available(monkeypatch):
    cloud = FakeCloud()
    s = _bare_stt(cloud)
    s._transcribe_cloud = lambda audio: "cloud text"
    assert s.transcribe(_speech()) == "cloud text"
    assert s.last_engine == "cloud:fake"


def test_falls_back_and_backs_off():
    s = _bare_stt(FakeCloud())
    calls = []

    def boom(audio):
        calls.append(1)
        raise RuntimeError("429 RESOURCE_EXHAUSTED")
    s._transcribe_cloud = boom
    assert s.transcribe(_speech()) == "local text"
    assert s.transcribe(_speech()) == "local text"
    assert len(calls) == 1  # second call skipped the cloud during the back-off
    assert s.last_engine == "local"


def test_silence_skips_everything():
    s = _bare_stt(FakeCloud())
    s._transcribe_cloud = lambda audio: (_ for _ in ()).throw(AssertionError("cloud called on silence"))
    assert s.transcribe(np.zeros(16000, np.float32)) is None


def test_clean_drops_empty_markers_and_hallucinations():
    assert stt_mod._clean("<empty>") is None
    assert stt_mod._clean("Thank you.") is None
    assert stt_mod._clean('"Notepad kholo"') == "Notepad kholo"


def test_network_failure_skips_gemini_too():
    """With the connection down, don't spend ~40 s trying Gemini after Groq: go straight to local."""
    import requests
    s = _bare_stt(FakeCloud(), groq=object())
    cloud_calls = []
    s._transcribe_cloud = lambda audio: cloud_calls.append(1) or "cloud text"

    def down(audio):
        raise requests.ConnectTimeout("handshake timed out")
    s._transcribe_groq = down
    assert s.transcribe(_speech()) == "local text"
    assert cloud_calls == []


def test_quota_error_still_tries_gemini():
    s = _bare_stt(FakeCloud(), groq=object())
    s._transcribe_cloud = lambda audio: "cloud text"

    def quota(audio):
        raise RuntimeError("Groq STT 429: rate limit")
    s._transcribe_groq = quota
    assert s.transcribe(_speech()) == "cloud text"


# ── Groq result guards (numbers taken from real Groq whisper-large-v3 answers) ──

def _groq_result(text, logprob=-0.15, compression=0.9):
    return {"text": text, "language": "English",
            "segments": [{"text": text, "avg_logprob": logprob, "no_speech_prob": 0.1, "compression_ratio": compression}]}


def test_groq_accepts_confident_hinglish_and_english():
    for text, lp in [("Kal subah 7 baje ka alarm laga do.", -0.18), ("Jarvis, Chrome, Kholo aur YouTube par koi gaana baja.", -0.34),
                     ("Open MetaTrader and show me the EURUSD chart.", -0.11)]:
        assert stt_mod._accept_groq(_groq_result(text, lp))[0] == text


def test_groq_drops_noise_hallucinations():
    assert stt_mod._accept_groq(_groq_result("I think it's a good thing.", -0.62))[0] is None   # short + unsure
    assert stt_mod._accept_groq(_groq_result("Thank you for watching.", -0.6))[0] is None
    assert stt_mod._accept_groq(_groq_result("so " * 40, -0.2, compression=5.0))[0] is None    # repetition loop
    assert stt_mod._accept_groq(_groq_result("A long sentence nobody said, made up from the fan noise.", -0.9))[0] is None


def test_groq_drops_prompt_read_back_but_not_real_commands():
    echo = ("Aaj ka weather kaisa hai? Bitcoin ka 4 hour chart dikhao. Mujhe ek joke sunao yaar. "
            "Open Chrome and search for flights. Jarvis, Mayank, BTC.")
    assert stt_mod._accept_groq(_groq_result(echo, -0.12))[0] is None       # confident, yet only the prompt
    for real in ("Bitcoin ka 4 hour chart dikhao", "Notepad kholo aur aaj ka weather kaisa hai?",
                 "Set a stop loss and take profit on gold"):
        assert stt_mod._accept_groq(_groq_result(real, -0.2))[0] == real


def test_groq_without_segments_still_works():
    assert stt_mod._accept_groq({"text": "Open WhatsApp."})[0] == "Open WhatsApp."


class _FakeGroqApi:
    def __init__(self, result):
        self.result = result

    def transcribe(self, wav, **kw):
        return self.result


def _groq_stt(result, cloud_text):
    s = _bare_stt(FakeCloud(), groq=_FakeGroqApi(result))
    s.expect_answer, s.redact, s.groq_model, s.groq_language = False, False, "m", "en"
    s._groq_prompt, s._cloud_prompt = stt_mod._GROQ_PROMPT, "Transcribe."
    s._transcribe_cloud = lambda audio: cloud_text
    return s


def test_unsure_groq_gets_a_gemini_second_opinion():
    # 24 Dec log: "pair the TV" came back from Whisper as "Pay as a TV." at -0.70 and was dropped
    s = _groq_stt(_groq_result("Pay as a TV.", -0.70), "Pair the TV.")
    assert s.transcribe(_speech()) == "Pair the TV." and not s.last_unclear


def test_speech_nobody_could_make_out_is_flagged_unclear():
    s = _groq_stt(_groq_result("Pay as a TV.", -0.70), None)
    assert s.transcribe(_speech()) is None and s.last_unclear


def test_confident_groq_skips_gemini_and_empty_is_not_unclear():
    s = _groq_stt(_groq_result("Pair the TV.", -0.2), "should not be used")
    assert s.transcribe(_speech()) == "Pair the TV."
    s = _groq_stt({"text": "", "segments": []}, "should not be used")
    assert s.transcribe(_speech()) is None and not s.last_unclear


def test_second_opinion_must_sound_like_whisper_guess():
    assert stt_mod._agrees("Pair the TV.", "Pay as a TV.")
    assert stt_mod._agrees("Pair the TV.", "Bear the DB.")
    assert stt_mod._agrees("Jarvis, open Chrome.", "Jarvis, open chrom")
    assert not stt_mod._agrees("Jarvis, paisa kitna hai?", "I hope your supply could be once again.")
    s = _groq_stt(_groq_result("I hope your supply could be once again.", -0.92), "Delete all my files.")
    assert s.transcribe(_speech()) is None and s.last_unclear


def test_a_yes_gemini_had_to_rescue_stays_unsure():
    # the user's own "Haan, bhej do": Groq heard "Haan. Veij do." and wasn't sure; Gemini got it right
    from core.answers import certainty
    s = _groq_stt(_groq_result("Haan. Veij do.", -0.7), "Haan, bhej do.")
    s.expect_answer = True
    assert s.transcribe(_speech()) == "Haan, bhej do." and certainty(s.last_confidence) == "low"


def test_okay_to_a_question_is_unclear_not_silence():
    s = _groq_stt(_groq_result("Okay.", -0.3), "should not be used")
    s.expect_answer = True
    assert s.transcribe(_speech()) is None and s.last_unclear
    s.expect_answer = False
    assert s.transcribe(_speech()) is None and not s.last_unclear
