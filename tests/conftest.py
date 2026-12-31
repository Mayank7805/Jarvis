import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")

from core.config import JarvisConfig, set_config  # noqa: E402


@pytest.fixture(autouse=True)
def default_config():
    """Every test starts from validated defaults (no dependency on the user's yaml)."""
    set_config(JarvisConfig())
    from core.services import services
    from core.turn import turns
    turns.reset()
    from core.state import state_machine
    state_machine.reset()
    services.state.clear()
    services.state.update({"coding_mode": False, "ui_mode": "normal"})
    yield


class FakeBus:
    def __init__(self):
        self.events = []

    def broadcast(self, event, data=None):
        self.events.append((event, data or {}))

    def names(self):
        return [e for e, _ in self.events]


@pytest.fixture
def bus():
    return FakeBus()
