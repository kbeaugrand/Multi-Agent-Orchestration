"""The files a person owns and the agent keeps current: profile, soul, identity (#179).

OpenClaw's default agent is a directory of Markdown files injected into the system prompt at
the start of every session - `USER.md` for the person, `SOUL.md` for voice, `IDENTITY.md` for
the name. What is worth taking is the middle layer they give a person: a handful of directives
that are always true, always in the prompt, and cheap enough to send every turn, between "a
fact recalled by similarity" and "not in the prompt at all".

Two things are deliberately not the same as theirs:

* **the budgets are refusals, not truncations.** A file over its budget is rejected with the
  size and the limit, because a truncated preference is a preference the agent half knows;
* **the agent writes them, and every write is recorded.** Kevin asked for the agent to keep
  `SOUL.md` and `IDENTITY.md` current from its interactions. That makes these files a thing
  an agent can change, so each change is a catalogue row with its digest: a person can see the
  voice drift instead of discovering it.

A unit never reads or writes any of this: the role table decides, and only the lead mounts it.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

#: The three files, the key a proposal uses, and the budget each one has. The numbers are
#: small on purpose: these files are sent with every turn.
FILES: dict[str, tuple[str, int]] = {
    "user": ("USER.md", 4000),
    "soul": ("SOUL.md", 2000),
    "identity": ("IDENTITY.md", 400),
}

class ProfileError(RuntimeError):
    """Raised when a profile file cannot be written, with the reason a person can read."""


@dataclass(frozen=True)
class Profile:
    """The three files, read and written as text with a hard budget each."""

    root: Path

    def path(self, kind: str) -> Path:
        if kind not in FILES:
            raise ProfileError(f"unknown profile file: {kind!r} (known: {', '.join(sorted(FILES))})")
        return self.root / FILES[kind][0]

    def budget(self, kind: str) -> int:
        if kind not in FILES:
            raise ProfileError(f"unknown profile file: {kind!r} (known: {', '.join(sorted(FILES))})")
        return FILES[kind][1]

    def read(self, kind: str) -> str:
        path = self.path(kind)
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def digests(self) -> dict[str, str]:
        """What each file holds, so a run can say which voice it spoke with."""
        out: dict[str, str] = {}
        for kind in FILES:
            text = self.read(kind)
            if text:
                out[kind] = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        return out

    def exists(self) -> bool:
        return any(self.read(kind) for kind in FILES)

    def write(self, kind: str, text: str) -> str:
        """Replace one file. Returns its digest. Refuses rather than truncates."""
        path = self.path(kind)
        budget = self.budget(kind)
        cleaned = text.strip()
        if not cleaned:
            raise ProfileError(f"{path.name} cannot be emptied: remove the line instead of the file")
        if len(cleaned) > budget:
            raise ProfileError(
                f"{path.name} is {len(cleaned)} characters and its budget is {budget}: "
                "keep the directives that are still true and drop the rest"
            )
        if any(ord(character) < 9 for character in cleaned):
            raise ProfileError(f"{path.name} contains control characters")
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        temp.write_text(cleaned + "\n", encoding="utf-8")
        # Owner only (#411). These files are what the agent knows about the person - their name,
        # what they are working on, the people around them - and nothing else on the box has a
        # reason to read them: the console, the supervisor and the lead all run as the same uid.
        os.chmod(temp, 0o600)
        temp.replace(path)
        return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:16]

    def render(self) -> str:
        """The block the prompt carries: what is known, and what is still missing."""
        blocks: list[str] = []
        for kind, (name, budget) in FILES.items():
            text = self.read(kind)
            if text:
                blocks.append(f"### {name} ({len(text)}/{budget} characters)\n{text}")
        if not blocks:
            return (
                "No profile is written yet. On this run, ask the person what to call you and one line "
                'of how they want you to sound, then return it as `profile`: {"identity": "...", '
                '"soul": "...", "user": "..."}. Write only what they told you; leave a file out '
                "rather than inventing it."
            )
        missing = [FILES[kind][0] for kind in FILES if not self.read(kind)]
        tail = (
            "\n\nNot written yet: " + ", ".join(missing) + ". Fill one only when the conversation gives it."
            if missing
            else ""
        )
        return "What the person told you about themselves and how you sound:\n\n" + "\n\n".join(blocks) + tail
