"""
skills/base_skill.py — Base class for simple keyword skills.

Most actions are now tools in core/agent/tools.py (they can be chained and
need confirmation where appropriate). A BaseSkill is still the quickest way to
add a self-contained question->answer skill: drop a module in skills/ and the
SkillManager discovers it.

Matching is whole-word by default ("note" no longer matches "notepad").
"""

from __future__ import annotations

from core.text import has_word


class BaseSkill:
    name: str = "Skill"
    keywords: list[str] = []

    def can_handle(self, query: str) -> bool:
        return has_word(query, *self.keywords)

    def confidence(self, query: str) -> float:
        """How sure this skill is that it should answer (0-1). Below agent.confidence_threshold the
        request goes to the agent instead. Default: 1.0 when can_handle() matches, else 0."""
        return 1.0 if self.can_handle(query) else 0.0

    def execute(self, query: str) -> str | None:
        raise NotImplementedError

    def __repr__(self) -> str:
        return f"<Skill: {self.name}>"
