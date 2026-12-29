"""Tolerant JSON extraction.

Local models wrap JSON in prose or code fences far more often than hosted ones do.
A plan or a verdict that cannot be parsed is a failed unit, so the extraction is
explicit, tested, and never guesses a value: it either finds one JSON document or
raises.
"""

from __future__ import annotations

import json
from typing import Any


class JSONExtractionError(ValueError):
    """Raised when no JSON document can be recovered from a completion."""


def _strip_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        return "\n".join(lines)
    return stripped


def extract_json(text: str) -> Any:
    """Return the first JSON object or array found in ``text``."""
    if not text:
        raise JSONExtractionError("empty completion")
    candidate = _strip_fences(text)
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        pass

    for opening, closing in (("{", "}"), ("[", "]")):
        start = candidate.find(opening)
        if start == -1:
            continue
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(candidate)):
            char = candidate[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == opening:
                depth += 1
            elif char == closing:
                depth -= 1
                if depth == 0:
                    fragment = candidate[start : index + 1]
                    try:
                        return json.loads(fragment)
                    except json.JSONDecodeError as exc:
                        raise JSONExtractionError(
                            f"found a JSON-looking block but it is invalid: {exc}"
                        ) from exc
    raise JSONExtractionError("no JSON object or array found in the completion")
