"""Reading an upload out of a browser's POST (#372).

A file input posts `multipart/form-data`: a boundary in the content type, then parts separated by
it, each with its own headers and body. This reads exactly that and nothing more - the console
takes one file per message, so the parser returns every text field and every file, and the caller
decides what it wanted.

Why by hand: the console has no dependencies and no build step, and the alternative is a library
for a grammar this small. The rules that matter are the ones a hand-written parser gets wrong, so
each has a test:

* the body is bytes, not text: a PNG is not decodable and must not be decoded;
* a boundary that never appears is a malformed request, not an empty one;
* a part's filename is what the browser says, so it is data - the store cleans it, and nothing
  here builds a path from it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


class MultipartError(ValueError):
    """A body that is not the multipart request it claims to be."""


@dataclass(frozen=True)
class Part:
    """One part of the body: its field name, its filename when it has one, and its bytes."""

    name: str
    filename: str
    content_type: str
    data: bytes

    @property
    def is_file(self) -> bool:
        return bool(self.filename)


_BOUNDARY = re.compile(r'boundary="?([^";]+)"?', re.IGNORECASE)


def parse_multipart(body: bytes, content_type: str) -> list[Part]:
    """Every part of a ``multipart/form-data`` body, in the order the browser sent them."""
    match = _BOUNDARY.search(content_type or "")
    if not match:
        raise MultipartError("the upload has no boundary; a file input always sends one")
    boundary = match.group(1).strip()
    if not boundary:
        raise MultipartError("the upload has an empty boundary")
    marker = b"--" + boundary.encode("latin-1")
    if marker not in body:
        raise MultipartError("the body does not contain the boundary it declares")

    parts: list[Part] = []
    # A body is marker, part, marker, part, ..., marker, "--". Splitting on the marker leaves a
    # leading empty chunk (anything before the first marker) and a trailing one after the final
    # "--", both of which are dropped by the checks below rather than by position.
    for chunk in body.split(marker)[1:]:
        if chunk.startswith(b"--"):
            break  # the closing marker: nothing after it belongs to this request
        chunk = chunk.lstrip(b"\r\n")
        head, separator, data = chunk.partition(b"\r\n\r\n")
        if not separator:
            raise MultipartError("a part has headers but no body")
        fields: dict[str, str] = {}
        for line in head.split(b"\r\n"):
            name, _, value = line.decode("latin-1").partition(":")
            if name.strip():
                fields[name.strip().lower()] = value.strip()
        disposition = fields.get("content-disposition", "")
        name_match = re.search(r'name="([^"]*)"', disposition)
        if not name_match:
            continue  # a part with no field name is not a field; ignoring it is the safe read
        filename_match = re.search(r'filename="([^"]*)"', disposition)
        # The trailing CRLF before the next boundary belongs to the delimiter, not the data.
        if data.endswith(b"\r\n"):
            data = data[:-2]
        parts.append(
            Part(
                name=name_match.group(1),
                filename=filename_match.group(1) if filename_match else "",
                content_type=fields.get("content-type", ""),
                data=data,
            )
        )
    return parts


def one_file(parts: list[Part], field: str = "file") -> Part | None:
    """The file part a person attached, or None when the request carried no file."""
    for part in parts:
        if part.name == field and part.is_file:
            return part
    return None


def text_field(parts: list[Part], name: str) -> str:
    """A plain field of the same request, such as the form's token."""
    for part in parts:
        if part.name == name and not part.is_file:
            return part.data.decode("utf-8", "replace")
    return ""
