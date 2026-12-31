"""Learning from rewards (core/learning.py): feedback, value updates, and the policy changes they cause."""

import pytest

from core import learning
from core.learning import Learner, MemoryStore, feedback_kind, strategy_of
from core.session import Session
from llm.router import collect
from tests.test_router import FakeGemini, make_router


@pytest.mark.parametrize("said, kind", [
    ("good job", "praise"), ("Perfect, Jarvis!", "praise"), ("shabash", "praise"), ("bahut badhiya", "praise"),
    ("that's right", "praise"), ("thanks", "thanks"), ("thank you sir", "thanks"),
    ("wrong", "criticism"), ("that's not what I asked", "criticism"), ("galat hai", "criticism"),
    ("you messed up", "criticism"),
    ("good, now open notepad and write a long poem", None),   # praise with a request: handled as a request
    ("good but too slow", None), ("thanks but open it in chrome", None),
    ("what's a good restaurant nearby", None), ("set volume to 30", None),
])
def test_feedback_is_recognised(said, kind):
    assert feedback_kind(said) == kind


def test_rewards_update_the_value():
    L = Learner(MemoryStore())
    L.record("open the world monitor", "local_plan", ["open_app"], "failed")
    assert L.last.meta["q"] == pytest.approx(-0.3)
    L.feedback("criticism", "wrong")
    assert L.last.meta["q"] == pytest.approx(-0.3 + 0.6 * (-1 + 0.3))          # Q <- Q + a(r - Q)
    L.record("what's the bitcoin price", "agent_task", ["live_price"], "done")
    L.feedback("praise", "perfect")
    assert L.last.meta["q"] == pytest.approx(0.1 + 0.6 * 0.9)


def test_asking_again_right_away_is_a_bad_sign():
    L = Learner(MemoryStore())
    L.record("show cafes near IPU Dwarka", "agent_task", ["web_lookup"], "done")
    first = L.last
    L.record("show cafes near IPU Dwarka", "agent_task", ["nearby_places"], "done")
    assert first.meta["q"] < 0 and "ask again" in first.meta["note"]


def test_the_policy_avoids_what_was_punished_and_repeats_what_was_praised():
    L = Learner(MemoryStore())
    for _ in range(2):
        L.record("open the world monitor", "local_plan", ["open_app"], "failed")
        L.feedback("criticism", "wrong")
        L.record("it's a panel on your screen, not an app", "chat")             # the user says what they wanted
    L.record("show bitcoin price in the world monitor", "agent_task", ["live_price", "show_in_monitor"], "done",
             reply="Bitcoin is 46,500 on Binance.")
    L.feedback("praise", "perfect")
    L.last = None
    assert L.avoid("open the world monitor", strategy_of("local_plan", ["open_app"]))
    g = L.guidance("open the world monitor")
    assert "disliked the instant shortcut with open_app" in g and "panel on your screen" in g
    g = L.guidance("show bitcoin price in the world monitor")
    assert "approved working it out with live_price, show_in_monitor" in g and "46,500" in g
    assert L.guidance("play some music") == ""                                  # nothing learned about this


def test_old_lessons_fade(monkeypatch):
    L = Learner(MemoryStore())
    L.record("open the world monitor", "local_plan", ["open_app"], "failed")
    L.feedback("criticism", "wrong")
    L.last = None
    assert L.avoid("open the world monitor", "local:open_app")
    for _i, (_d, m) in L.store.rows.items():
        m["ts"] -= 200 * 86400                         # 200 days later: weight drops below the threshold
    assert not L.avoid("open the world monitor", "local:open_app")


def test_router_takes_feedback_and_learns_from_it():
    r = make_router(FakeGemini())
    s = Session()
    collect(r.handle("set volume to 30", s))
    assert r.learner.last.strategy == "local:set_volume" and r.learner.last.meta["q"] == pytest.approx(0.1)
    out = collect(r.handle("wrong", s))
    assert "What should I have done instead" in out and r.last_route == "feedback"
    assert r.learner.last.meta["q"] < 0
    collect(r.handle("I wanted 20 percent", s))                                 # the next words are the note
    first = next(m for _i, (d, m) in r.learner.store.rows.items() if d == "set volume to 30")
    assert "20 percent" in first["note"]
    assert "learned from 1 rated" in collect(r.handle("what have you learned", s))


def test_praise_is_thanked_and_never_needs_the_cloud():
    r = make_router(FakeGemini())
    s = Session()
    collect(r.handle("set volume to 30", s))
    assert "do it that way again" in collect(r.handle("good job", s))
    assert r.learner.last.meta["q"] > 0.5


def test_learning_never_breaks_a_turn():
    class Broken(MemoryStore):
        def add(self, doc, meta):
            raise RuntimeError("disk full")
    L = Learner(Broken())
    assert L.record("hello", "chat") is None and not L.feedback("praise", "good")
