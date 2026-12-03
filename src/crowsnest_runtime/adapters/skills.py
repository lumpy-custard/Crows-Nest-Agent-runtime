"""Skill catalogues (ADR-12)."""

from __future__ import annotations

from pathlib import Path

import yaml

from ..core.ports import Skill, SkillSpec


class SkillNotFound(Exception):
    pass


class InMemorySkillCatalogue:
    def __init__(self, skills: list[Skill] | None = None) -> None:
        self._skills: dict[str, Skill] = {}
        for s in skills or []:
            self.add(s)

    def add(self, skill: Skill) -> None:
        if skill.spec.name in self._skills:
            raise ValueError(f"skill '{skill.spec.name}' already registered")
        self._skills[skill.spec.name] = skill

    def list_skills(self) -> list[SkillSpec]:
        return [s.spec for s in self._skills.values()]

    def load(self, name: str) -> Skill:
        try:
            return self._skills[name]
        except KeyError:
            raise SkillNotFound(name) from None


def load_skill_directory(directory: str | Path) -> InMemorySkillCatalogue:
    """Load ``*.yaml`` skills: ``name``, ``version``, ``description``, ``instructions``."""
    catalogue = InMemorySkillCatalogue()
    for path in sorted(Path(directory).glob("*.y*ml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{path} must contain a mapping")
        instructions = data.pop("instructions", None)
        if not isinstance(instructions, str) or not instructions.strip():
            raise ValueError(f"{path}: 'instructions' must be non-empty text")
        data.pop("schema_version", None)
        catalogue.add(Skill(spec=SkillSpec(**data), instructions=instructions))
    return catalogue
