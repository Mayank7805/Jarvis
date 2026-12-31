"""Only a short, clear yes confirms. No model, mic or network is used here."""

import pytest

from core.agent.registry import ToolResult
from core.answers import read_answer
from core.session import Session
from llm.router import collect
from tests.test_agent_loop import make
from tests.test_honest_sending import ASK, SENT, pc, real_registry  # noqa: F401
from tests.test_sync import _assistant

NOT_A_YES = ["ha ha ha", "Haha!", "Ha.", "hmm", "okay so what happened next", "yes I know what you mean", "yes but wait", "Okay.",
             "ok", "sure", "Yes?", "wait", "haan main kal aaunga", "sure thing I'll be there", "yes it is on the same wifi",
             "Okay, wait I will see what I can do.", "yes the weather is nice today and I like it", "haan na", "ji", "yes okay whatever"]


@pytest.mark.parametrize("text", ["yes", "Yes!", "haan", "Haan ji.", "ji haan", "haan bhej do", "Haan, bhej do.", "yes send it", "ok send",
                                  "Send it. Yes. Send it.", "Yes. Send the message.", "yes, send it to Amit", "send it to him now",
                                  "haan Amit ko bhej do", "yes please", "do it", "हाँ भेज दो", "okay go ahead"])
def test_clear_yes_to_a_message(text):
    assert read_answer(text, "whatsapp_send", send=True, who="Amit Mehra") == "yes"


@pytest.mark.parametrize("text", NOT_A_YES)
@pytest.mark.parametrize("tool,send", [("whatsapp_send", True), ("delete_file", False), ("", False)])
def test_not_a_clear_yes(text, tool, send):
    assert read_answer(text, tool, send, "Amit Mehra") == "unclear"


def test_the_action_said_must_be_the_action_asked():
    assert read_answer("yes delete it", "delete_file") == "yes" and read_answer("ok run it", "run_skill") == "yes"
    assert read_answer("yes send it", "delete_file") == "unclear"
    assert read_answer("yes send it to Rahul", "whatsapp_send", True, "Amit Mehra") == "correction"


@pytest.mark.parametrize("text", ["no", "No!", "stop", "ruko", "Ruko ruko", "haan ruko", "nahi", "mat bhejo", "usko mat bhejo", "cancel",
                                  "don't send it", "no, don't send it", "yes no wait", "No, currently no. I was just asking you.",
                                  "okay leave it", "yes stop", "नहीं", "रुको", "na", "yes... cancel", "Yes. No. Haan. Nahi. Send it."])
@pytest.mark.parametrize("tool,send", [("whatsapp_send", True), ("delete_file", False)])
def test_no_always_cancels(text, tool, send):
    assert read_answer(text, tool, send, "Amit Mehra") == "no"


@pytest.mark.parametrize("text", ["yes, but say 3 pm", "yes, three", "no, to Rahul", "nahi Rahul ko bhejo", "yes but change it to tomorrow",
                                  "haan lekin 3 baje likho", "to Rahul", "make it 3 pm", "change the message to hello"])
def test_corrections_of_a_message(text):
    assert read_answer(text, "whatsapp_send", True, "Amit Mehra") == "correction"


@pytest.mark.parametrize("text", ["what's the weather", "play some music", "open Chrome and search for flights", ""])
def test_new_requests_are_not_answers(text):
    assert read_answer(text, "whatsapp_send", True, "Amit Mehra") == "" and read_answer(text, "delete_file") == ""


# ── asked once more, then cancelled ──

DELETE = [("call", "delete_file", {"path": "a.txt"})]


def _asked(more=3):
    r, g, calls = make([DELETE, *[[("text", "Deleted it.")]] * more])
    a = _assistant(r)
    r.bus = a.bus
    assert a.process_text("delete a.txt", channel="voice") == "Delete a.txt?"
    return a, calls


@pytest.mark.parametrize("text", ["ha ha ha", "okay so what happened next", "yes I know what you mean", "yes but wait"])
def test_unclear_twice_cancels(text):
    a, calls = _asked()
    again = a.process_text(text, channel="voice")
    assert again == "I need a clear yes or no. Delete a.txt?" and a.session.pending is not None and calls == []
    assert "confirm_closed" not in a.bus.names()
    assert "cancelled" in a.process_text(text, channel="voice") and a.session.pending is None
    assert "confirm_closed" in a.bus.names()
    assert "haven't done anything" in a.process_text("yes", channel="voice") and calls == []


def test_a_clear_yes_after_being_asked_again_runs_it_once():
    a, calls = _asked()
    a.process_text("ha ha ha", channel="voice")
    a.process_text("yes", channel="hud", confirm=a.session.pending.turn_id)       # also the HUD's button
    assert calls == [("delete_file", "a.txt")]


def test_a_badly_heard_yes_never_counts():
    a, calls = _asked()
    assert "clear yes" in a.process_text("yes", channel="voice", certainty="low")
    assert "cancelled" in a.process_text("yes", channel="voice", certainty="low") and calls == []


def test_an_engine_that_cannot_say_how_sure_it_is_needs_two():
    a, calls = _asked()
    assert "clear yes" in a.process_text("yes", channel="voice", certainty="unknown") and calls == []
    a.process_text("yes", channel="voice", certainty="unknown")
    assert calls == [("delete_file", "a.txt")]


@pytest.mark.parametrize("text", ["no", "ruko", "haan ruko"])
def test_a_badly_heard_no_still_cancels(text):
    a, calls = _asked()
    a.process_text(text, channel="voice", certainty="low")
    assert a.session.pending is None and calls == []


def test_the_question_still_closes_in_time_after_being_asked_again():
    import time
    a, calls = _asked()
    a.session.pending.ttl = 0.2
    a.process_text("ha ha ha", channel="voice")
    time.sleep(1.1)
    assert a.session.pending is None and calls == []


@pytest.mark.parametrize("text", ["ha ha ha", "yes I know what you mean", "yes but wait"])
def test_a_message_is_not_sent_by_an_unclear_reply(pc, text):  # noqa: F811
    router, calls, results = pc
    results["whatsapp_send"] = SENT
    r, s = router([[ASK], [("text", "Sent.")]]), Session()
    collect(r.handle("text Amit about 2", s))
    assert collect(r.handle(text, s)).endswith("To Amit Mehra: see you at 2 pm. Send it?") and calls == []
    collect(r.handle("haan bhej do", s))
    assert len(calls) == 1


# ── the microphone ──

class _STT:
    """Replays (text, confidence, last_unclear)."""
    redact = expect_answer = last_unclear = False
    last_confidence = None

    def __init__(self, *heard):
        self.heard = list(heard)

    def transcribe(self, audio):
        text, self.last_confidence, self.last_unclear = self.heard.pop(0)
        return text


@pytest.mark.parametrize("heard,ran,spoken", [
    ([("Yes.", -0.3, False)], True, None),
    ([("Yes.", -0.9, False), ("Yes.", -0.7, False)], False, "cancelled it"),
    ([("Yes.", -0.9, False), ("Yes.", -0.2, False)], True, "clear yes or no"),
    ([(None, -1.2, True), (None, -1.2, True)], False, "cancelled it"),
    ([("Yes.", None, False)], False, "clear yes or no"),
    ([("Ruko.", -2.5, False)], False, None),
])
def test_by_voice(monkeypatch, heard, ran, spoken):
    from core import audio_capture
    a, calls = _asked()
    said = []

    class Voice:
        def speak(self, text, **k):
            said.append(text)

        def stop(self):
            pass

        def speak_stream(self, sentences, on_first_audio=None, turn=None, **k):
            said.extend(sentences)
            return " ".join(said)
    a.tts, a.stt, a.beep = Voice(), _STT(*heard), lambda freq=None: None
    a.cfg.conversation.barge_in = False
    a.cfg.conversation.end_after_silence_s = a.cfg.conversation.end_after_question_s = 1
    mic = iter([b"x"] * len(heard))
    monkeypatch.setattr(audio_capture, "record_speech", lambda **k: next(mic, None))
    a._conversation()
    assert calls == ([("delete_file", "a.txt")] if ran else [])
    assert spoken is None or any(spoken in s for s in said)


def test_a_phone_voice_note_carries_how_well_it_was_heard(monkeypatch):
    import main
    from types import SimpleNamespace as NS
    from core.answers import heard
    from core.config import JarvisConfig
    from core.services import services
    conf = [-0.9]
    groq = NS(transcribe=lambda audio, **k: {"text": " Yes.", "segments": [{"text": "Yes.", "avg_logprob": conf[0]}]})
    monkeypatch.setattr(services, "get_groq", lambda: groq)
    bot = NS()
    main._wire_phone(JarvisConfig(), NS(tts=None, router=None, session=Session()), bot)
    token = heard.set("sure")
    try:
        assert bot.transcribe(b"ogg") == "Yes." and heard.get() == "low"
        conf[0] = -0.2
        assert bot.transcribe(b"ogg") == "Yes." and heard.get() == "sure"
    finally:
        heard.reset(token)
