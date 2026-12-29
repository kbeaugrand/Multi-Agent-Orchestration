"""Skills live on disk as folders, in the format that has become the standard:

    <name>/
      SKILL.md          YAML front matter (name, description) + body
      references/       detail loaded only when needed
      scripts/          deterministic code the skill can run
      tests/run.sh      replay of representative cases

The description is a trigger, not a summary: a skill nobody can recognise at the
moment it is needed is a skill that never runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,48}$")


class SkillError(ValueError):
    """Raised when a skill folder is malformed."""


@dataclass(frozen=True)
class SkillRecord:
    name: str
    path: str
    description: str
    gate: str
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "description": self.description,
            "gate": self.gate,
            "reason": self.reason,
        }


def parse_front_matter(text: str) -> dict[str, str]:
    """Parse the tiny YAML subset skills use (``key: value`` pairs)."""
    if not text.startswith("---"):
        raise SkillError("SKILL.md must start with a --- front matter block")
    try:
        _, front, _body = text.split("---", 2)
    except ValueError as exc:
        raise SkillError("unterminated front matter") from exc
    data: dict[str, str] = {}
    for line in front.strip().splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if ":" not in line:
            raise SkillError(f"invalid front matter line: {line!r}")
        key, value = line.split(":", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data


class SkillStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def validate_markdown(self, text: str) -> dict[str, str]:
        meta = parse_front_matter(text)
        name = meta.get("name", "")
        if not NAME_RE.match(name):
            raise SkillError("front matter 'name' must be lowercase-with-dashes")
        description = meta.get("description", "")
        if len(description) < 30:
            raise SkillError("description must state when to use the skill (at least 30 characters)")
        if "use when" not in description.lower():
            raise SkillError("description must be written as a trigger: 'Use when ...'")
        body = text.split("---", 2)[2]
        if len(body.strip()) < 100:
            raise SkillError("skill body is too short to be useful")
        if body.count("\n") > 500:
            raise SkillError("skill body must stay under 500 lines")
        return meta

    def write(self, name: str, files: dict[str, str]) -> Path:
        if not NAME_RE.match(name):
            raise SkillError(f"invalid skill name: {name!r}")
        if "SKILL.md" not in files:
            raise SkillError("a skill must contain SKILL.md")
        self.validate_markdown(files["SKILL.md"])
        base = self.root / name
        for relative, content in files.items():
            target = base / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        return base

    def move_to_rejected(self, name: str, reason: str) -> Path:
        source = self.root / name
        target = self.root / "_rejected" / name
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            import shutil

            shutil.rmtree(target)
        if source.exists():
            source.rename(target)
        (target.parent / f"{name}.reason.txt").write_text(reason + "\n", encoding="utf-8")
        return target

    def list(self) -> list[str]:
        if not self.root.is_dir():
            return []
        return sorted(
            p.name
            for p in self.root.iterdir()
            if p.is_dir() and p.name != "_rejected" and (p / "SKILL.md").is_file()
        )
