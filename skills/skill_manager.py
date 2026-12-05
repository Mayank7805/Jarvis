"""
skills/skill_manager.py — Discovers BaseSkill subclasses in skills/ and routes
to the first one whose can_handle() matches.
"""

from __future__ import annotations

import importlib
import inspect
import logging
import pkgutil
from pathlib import Path

from skills.base_skill import BaseSkill

log = logging.getLogger(__name__)


class SkillManager:
    def __init__(self) -> None:
        self._skills: list[BaseSkill] = []
        for info in pkgutil.iter_modules([str(Path(__file__).parent)]):
            if info.name in ("base_skill", "skill_manager"):
                continue
            try:
                module = importlib.import_module(f"skills.{info.name}")
            except Exception as e:
                log.warning("Skipping skills.%s: %s", info.name, e)
                continue
            for _, cls in inspect.getmembers(module, inspect.isclass):
                if issubclass(cls, BaseSkill) and cls is not BaseSkill and cls.__module__ == module.__name__:
                    try:
                        self._skills.append(cls())
                    except Exception as e:
                        log.warning("Could not load skill %s: %s", cls.__name__, e)
        log.info("Skills loaded: %s", ", ".join(s.name for s in self._skills) or "none")

    @property
    def loaded_skills(self) -> list[str]:
        return [s.name for s in self._skills]

    def route_to_skill(self, query: str, min_confidence: float = 0.0) -> tuple[str, str] | None:
        """Returns (skill_name, reply) from the most confident skill at or above min_confidence, or None
        (the caller then hands the request to the agent)."""
        scored = []
        for skill in self._skills:
            try:
                conf = float(skill.confidence(query))
            except Exception as e:
                log.warning("Skill %s failed to score: %s", skill.name, e)
                continue
            if conf > 0:
                scored.append((conf, skill))
        for conf, skill in sorted(scored, key=lambda x: -x[0]):
            if conf < min_confidence:
                log.info("Skill %s only %.2f confident (< %.2f): leaving it to the agent", skill.name, conf,
                         min_confidence)
                break
            try:
                reply = skill.execute(query)
                if reply:
                    return skill.name, reply
            except Exception as e:
                log.warning("Skill %s failed: %s", skill.name, e)
        return None
