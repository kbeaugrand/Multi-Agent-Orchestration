"""The lead's answer is written for the person, and it is checked before it is shown (#238).

A run that ends with the last unit's report, in the machine's voice, has not answered anybody: the
person asked a question in their own language and got a technical artefact back. So the answer is
the lead's - it says the thing that was asked, in the person's language, with the evidence after
it and the limits stated - and it is judged before it reaches a screen.

The judgement is a function with its own tests, not a second model call. A model grading a model
is how a wrong answer gets a passing grade: the checks below are about the text, and they are the
ones a person would make - is it empty, is it the unit's own text, is it in the wrong language,
does it claim something the run did not produce.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

#: Function words that say which language a text is written in. Not a linguist's list: the words
#: a short answer is made of, which is all this has to recognise.
_FRENCH_WORDS = (
    "le la les un une des du de est sont pour avec dans sur que qui ne pas plus au aux ce "
    "cette il elle nous vous je tu mon ma mes votre vos leur leurs auquel dont ainsi mais "
    "ou et en y se sa son ces cet été a ai ont avez avons peut"
)
_ENGLISH_WORDS = (
    "the a an is are was were of to and for with on in that this it not you we they he she "
    "my your our their there here from by as at be been has have had do does did can could "
    "would will but or so if then than"
)

STOPWORDS: dict[str, frozenset[str]] = {
    "fr": frozenset(_FRENCH_WORDS.split()),
    "en": frozenset(_ENGLISH_WORDS.split()),
}
#: How much of the text has to be function words of one language before the language is claimed.
LANGUAGE_MARGIN = 2

#: An answer this short, or one that only reports a state, is not an answer.
STATUS_LINE = re.compile(
    r"^(?:ok|done|finished|termin[ée]|fini|c['’]est fait|"
    r"\d+\s*(?:units?|unit[ée]s?|tasks?|t[âa]ches?)\s*(?:accepted|accept[ée]es?|done|ok)|"
    r"report:?\s*\S+)$",
    re.IGNORECASE,
)
MIN_ANSWER_CHARS = 40
#: Above this, the answer is the source's own words rather than a reply that cites them.
COPY_THRESHOLD = 0.8
SHINGLE = 5
#: A path in the answer is a claim about the run; these are the shapes a run produces.
PATH_CLAIM = re.compile(r"\b(?:runs|artifacts)/[\w./-]+")


@dataclass(frozen=True)
class Verdict:
    """Whether an answer can be shown, and why not when it cannot."""

    ok: bool
    reasons: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "reasons": list(self.reasons)}

    def line(self) -> str:
        return "the answer was refused: " + "; ".join(self.reasons)


def _tokens(text: str) -> list[str]:
    return re.findall(r"[\w'’]+", text.lower())


def language(text: str) -> str:
    """Which language a text is written in, as far as an answer needs to know: `fr`, `en` or "".

    An empty string is an honest "I cannot tell": refusing an answer for a language the check
    could not identify would make the check the problem.
    """
    words = _tokens(text)
    if not words:
        return ""
    counts = {
        name: sum(1 for word in words if word in stop) for name, stop in STOPWORDS.items()
    }
    ranked = sorted(counts.items(), key=lambda item: item[1], reverse=True)
    best, score = ranked[0]
    runner_up = ranked[1][1] if len(ranked) > 1 else 0
    if score < 2 or score - runner_up < LANGUAGE_MARGIN:
        return ""
    return best


def _shingles(words: Sequence[str]) -> set[tuple[str, ...]]:
    if len(words) < SHINGLE:
        return {tuple(words)} if words else set()
    return {tuple(words[index:index + SHINGLE]) for index in range(len(words) - SHINGLE + 1)}


def similarity(answer: str, source: str) -> float:
    """How much of the answer is the source's own words, from 0 to 1.

    Word shingles rather than characters: a report that was reordered or lightly edited is still
    the report, and a reply that quotes one sentence of it is not.
    """
    left = _shingles(_tokens(answer))
    right = _shingles(_tokens(source))
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def _is_status_line(text: str) -> bool:
    stripped = text.strip()
    if len(stripped) < MIN_ANSWER_CHARS:
        return True
    return bool(STATUS_LINE.match(stripped))


def claimed_paths(answer: str) -> set[str]:
    """The run paths an answer names, which are claims the run can be held to."""
    return {found.rstrip(".,;:)") for found in PATH_CLAIM.findall(answer)}


def judge(
    answer: str,
    *,
    question: str = "",
    sources: Iterable[tuple[str, str]] = (),
    known_paths: Iterable[str] = (),
) -> Verdict:
    """Whether this answer can be shown to the person, and the reasons it cannot.

    `sources` is (name, text) for what the units wrote: a deliverable or a report, so a verbatim
    copy can be named. `known_paths` is what the run actually produced; a path in the answer that
    is not there is a claim the run cannot support.
    """
    reasons: list[str] = []
    text = (answer or "").strip()
    if not text:
        return Verdict(False, ("it is empty",))
    if _is_status_line(text):
        reasons.append("it only reports a state instead of answering")
    for name, source in sources:
        if not source.strip():
            continue
        overlap = similarity(text, source)
        if overlap >= COPY_THRESHOLD:
            reasons.append(f"it is {overlap:.0%} the text of {name}, copied rather than answered")
            break
    asked = language(question)
    answered = language(text)
    if asked and answered and asked != answered:
        reasons.append(f"the question is in {asked} and the answer is in {answered}")
    known = {path.rstrip(".,;:)") for path in known_paths}
    claimed = claimed_paths(text) - known
    if claimed:
        reasons.append(
            "it names what the run did not produce: " + ", ".join(sorted(claimed)[:3])
        )
    return Verdict(not reasons, tuple(reasons))


def system_prompt(language_code: str = "") -> str:
    """What the lead is told when it writes the reply, in the terms the check enforces."""
    named = {"fr": "French", "en": "English"}.get(language_code, "")
    spoken = f" Write it in {named}, the language the person used." if named else (
        " Write it in the language the person used."
    )
    return (
        "You are answering the person who asked for this run. You are not writing a report: the "
        "reports are already written and are for you.\n\n"
        "Rules:\n"
        "- The first sentence answers the question that was asked. The evidence comes after it.\n"
        "- Say what could not be done, what was refused, and what would unblock it, in plain "
        "words. Do not hide a limit and do not pad the answer.\n"
        "- Never paste a unit's report or deliverable. If the answer is in one of them, rewrite "
        "it in your own words, for this person.\n"
        "- Only name files or paths that appear in the material you were given.\n"
        "- No preamble, no headings for their own sake, no summary of what you are about to say."
        + spoken
    )


def user_prompt(
    question: str,
    *,
    material: str,
    limits: str = "",
    language_code: str = "",
    refusal: str = "",
    said: str = "",
) -> str:
    """The material the lead writes from: the question, the units' work, and the limits."""
    parts = [f"The person asked: {question.strip() or '(no question recorded)'}"]
    if said.strip():
        parts += ["", said.strip()]
    if material.strip():
        parts += ["", "What the units produced:", material.strip()]
    if limits.strip():
        parts += ["", "What the run could not do:", limits.strip()]
    if refusal:
        parts += [
            "",
            f"A previous answer was refused: {refusal}",
            "Write it again, fixing exactly that, and keep everything that was right.",
        ]
    if language_code in {"fr", "en"}:
        parts += ["", f"Answer in {'French' if language_code == 'fr' else 'English'}."]
    return "\n".join(parts)


def sources_for(deliverables: Mapping[str, str]) -> list[tuple[str, str]]:
    """The unit texts an answer must not be a copy of, in the shape `judge` takes."""
    return [(name, text) for name, text in deliverables.items() if text.strip()]
