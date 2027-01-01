"""A question asked again and again, or an instruction given once, is a procedure waiting (#235).

The person asked the chat for a link to store his Gmail password, got advice, and said so: some
of what he says is a procedure he wants to keep, not a one-off. The system learns procedures from
runs - a unit that worked becomes a skill through a gate - and a direct answer produced nothing at
all, however often it was repeated.

This module is the arithmetic of that: a question's signature, so the same question written twice
counts once; the window the count is taken over; and the sentence patterns that mark an
instruction ("when I ask X, do Y") as one that holds rather than a question asked today.

It proposes. It does not publish: a proposal goes through the same gate as one from a run, and a
single occurrence is never enough.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

#: How many times a question has to come back before it is a procedure rather than a question.
DEFAULT_REPEAT_MIN = 3
#: How far back the count reaches. A question asked three times in a day is a habit; the same
#: question three times over a year is three unrelated questions.
DEFAULT_WINDOW_DAYS = 30
#: Sentences that mark an instruction as one that holds. French and English, because the person
#: writes in French and the artefacts are in English.
_FRENCH_INSTRUCTION = (
    r"\b(?:quand|chaque fois que|d[ée]sormais|dor[ée]navant|toujours)\b.{0,80}"
    r"\b(?:fais|faites|fais-le|utilise)\b"
)
_ENGLISH_INSTRUCTION = (
    r"\b(?:when|whenever|from now on|always)\b.{0,80}\b(?:do|use|answer|reply|give)\b"
)
_REMEMBER = r"\b(?:retiens que|souviens-toi que|note que|remember that)\b"
STANDING = (
    re.compile(_FRENCH_INSTRUCTION, re.I),
    re.compile(_ENGLISH_INSTRUCTION, re.I),
    re.compile(_REMEMBER, re.I),
)
#: Words that carry no meaning for a signature: a question asked politely and the same question
#: asked bluntly are the same question.
_FILLER_WORDS = (
    "peux tu pouvez vous pourrais voudrais veux stp svp merci please could you would can "
    "want to the a an of for me my le la les un une des de du et "
    "donne donner donne-moi give moi me show montre dis tell aide help"
)
FILLER = frozenset(_FILLER_WORDS.split())



@dataclass(frozen=True)
class Repeat:
    """A question that came back often enough to be proposed as a procedure."""

    signature: str
    question: str
    answers: tuple[str, ...]
    occurrences: int

    def evidence(self) -> dict[str, Any]:
        """What the skill writer is given: the question, the answers, and how often."""
        return {
            "source": "repeated_answer",
            "task": self.question,
            "task_kind": "directive",
            "signature": self.signature,
            "occurrences": self.occurrences,
            "answers": list(self.answers),
        }


def _fold(text: str) -> str:
    """Lowercase, no accents, punctuation as spaces."""
    decomposed = unicodedata.normalize("NFD", text.lower())
    plain = "".join(char for char in decomposed if unicodedata.category(char) != "Mn")
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


def signature(text: str) -> str:
    """The question, reduced to what makes it the same question.

    "Peux-tu me donner un lien pour stocker mon mot de passe Gmail ?" and "donne moi un lien pour
    stocker mon mot de passe gmail" are the same question, and a procedure is proposed once.
    """
    words = [word for word in _fold(text).split() if word not in FILLER]
    return " ".join(words)


def is_instruction(text: str) -> bool:
    """Whether a message tells the assistant how to behave from now on, not what to do today."""
    return any(pattern.search(text) for pattern in STANDING)


def repeats(
    rows: Iterable[Any],
    *,
    minimum: int = DEFAULT_REPEAT_MIN,
) -> list[Repeat]:
    """The questions that reached the threshold, newest answer first, one entry per signature.

    `rows` are catalogue exchanges: only `kind == "reply"` counts, and each row's `data` carries
    the question and the answer. A signature already proposed is not offered again - the caller
    passes only what it has not proposed yet.
    """
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        if str(getattr(row, "kind", "")) != "reply":
            continue
        data = getattr(row, "data", {}) or {}
        question = str(data.get("question", "")).strip()
        if not question:
            continue
        key = str(data.get("signature", "")).strip() or signature(question)
        if not key:
            continue
        grouped.setdefault(key, []).append(row)
    found: list[Repeat] = []
    for key, group in grouped.items():
        if len(group) < max(2, int(minimum)):
            continue
        answers = [
            str((getattr(row, "data", {}) or {}).get("answer", "")).strip()
            for row in group
        ]
        question = str((getattr(group[-1], "data", {}) or {}).get("question", "")).strip()
        found.append(
            Repeat(
                signature=key,
                question=question,
                answers=tuple(answer for answer in answers if answer),
                occurrences=len(group),
            )
        )
    return found


def instruction_evidence(message: str) -> dict[str, Any]:
    """What the skill writer is given for an instruction the person gave once."""
    return {
        "source": "standing_instruction",
        "task": message,
        "task_kind": "directive",
        "signature": signature(message),
        "occurrences": 1,
        "answers": [message],
    }


def proposed_signatures(rows: Iterable[Any]) -> set[str]:
    """The signatures a proposal was already asked for, so a repeat does not propose twice."""
    found: set[str] = set()
    for row in rows:
        if str(getattr(row, "kind", "")) != "skill_proposal":
            continue
        data = getattr(row, "data", {}) or {}
        value = str(data.get("signature", "")).strip()
        # A proposal that never reached the queue is still owed.
        if value and data.get("status") != "not queued":
            found.add(value)
    return found


def within_window(rows: Sequence[Any], *, days: int = DEFAULT_WINDOW_DAYS, now: str) -> list[Any]:
    """The rows inside the window. A timestamp that cannot be read is kept: silence is not proof."""
    from datetime import datetime, timedelta

    try:
        cutoff = datetime.fromisoformat(now) - timedelta(days=days)
    except ValueError:
        return list(rows)
    kept: list[Any] = []
    for row in rows:
        stamp = str(getattr(row, "ts", ""))
        try:
            moment = datetime.fromisoformat(stamp)
        except ValueError:
            kept.append(row)
            continue
        if moment.tzinfo is None and cutoff.tzinfo is not None:
            moment = moment.replace(tzinfo=cutoff.tzinfo)
        if moment >= cutoff:
            kept.append(row)
    return kept
