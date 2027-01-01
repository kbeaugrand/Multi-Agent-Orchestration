"""The small markdown a conversation actually uses (#368).

A transcript is data a run produced, so this module escapes before it decorates: the text is
turned into HTML entities first, and every construct below is matched on the escaped string. That
order is what makes a bubble safe - a message that says `<script>` shows the word, it does not run
it.

What is supported is what people type in a chat: fenced code, inline code, bold, italic, links,
headings, bullet and numbered lists, quotes, and line breaks inside a paragraph. What is not supported is
deliberately not: raw HTML, tables, images, footnotes, nested lists. A dependency-free renderer
that tries to be CommonMark is a renderer with holes in it.

Nothing here is a security boundary on its own: the caller escapes too, and a link is only made a
link when it is http(s).
"""

from __future__ import annotations

import html
import re

FENCE = re.compile(r"^\s*(```|~~~)\s*([\w+-]*)\s*$")
HEADING = re.compile(r"^(#{1,4})\s+(.*)$")
BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
NUMBERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
#: The block rules run on the escaped text, so a quote marker is `&gt;` here, not `>`. That is the
#: price of escaping first, and it is why this pattern looks odd.
QUOTE = re.compile(r"^\s*&gt;\s?(.*)$")
INLINE_CODE = re.compile(r"`([^`\n]+)`")
BOLD = re.compile(r"\*\*([^*\n]+)\*\*")
ITALIC = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
UNDERSCORE = re.compile(r"(?<![_\w])_([^_\n]+)_(?![_\w])")
LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")

#: A marker a message cannot contain after escaping, so it can carry a code span or a link while
#: the other inline rules run over the rest.
HOLD = "\x00{}\x00"


def _inline(escaped: str) -> str:
    """Inline constructs, on text that has already been escaped."""
    held: list[str] = []

    def keep(fragment: str) -> str:
        held.append(fragment)
        return HOLD.format(len(held) - 1)

    # Code spans first: their content is literal, so nothing inside them may be decorated.
    text = INLINE_CODE.sub(lambda m: keep(f"<code>{m.group(1)}</code>"), escaped)
    text = LINK.sub(
        lambda m: keep(
            f'<a href="{m.group(2)}" rel="noreferrer noopener" target="_blank">{m.group(1)}</a>'
        ),
        text,
    )
    text = BOLD.sub(r"<strong>\1</strong>", text)
    text = ITALIC.sub(r"<em>\1</em>", text)
    text = UNDERSCORE.sub(r"<em>\1</em>", text)
    # Put the held fragments back, last one first, so an index inside a fragment is not replaced
    # by a later pass.
    for index in reversed(range(len(held))):
        text = text.replace(HOLD.format(index), held[index])
    return text


def render_markdown(text: str) -> str:
    """The HTML for one message. Escaped first, decorated second."""
    if not text:
        return ""
    lines = html.escape(text.replace("\r\n", "\n"), quote=True).split("\n")
    out: list[str] = []
    paragraph: list[str] = []
    index = 0

    def flush() -> None:
        if paragraph:
            out.append(f"<p>{_inline('<br>'.join(paragraph))}</p>")
            paragraph.clear()

    while index < len(lines):
        line = lines[index]
        fence = FENCE.match(line)
        if fence is not None:
            flush()
            marker, language = fence.group(1), fence.group(2)
            body: list[str] = []
            index += 1
            while index < len(lines) and not lines[index].strip().startswith(marker):
                body.append(lines[index])
                index += 1
            index += 1  # the closing fence
            code = "\n".join(body)
            label = f' class="language-{language}"' if language else ""
            out.append(f"<pre><code{label}>{code}</code></pre>")
            continue
        heading = HEADING.match(line)
        if heading is not None:
            flush()
            level = min(4, len(heading.group(1)) + 1)  # the page owns h1; a message starts at h2
            out.append(f"<h{level}>{_inline(heading.group(2))}</h{level}>")
            index += 1
            continue
        if BULLET.match(line):
            flush()
            items: list[str] = []
            while index < len(lines):
                bullet = BULLET.match(lines[index])
                if bullet is None:
                    break
                items.append(f"<li>{_inline(bullet.group(1))}</li>")
                index += 1
            out.append("<ul>" + "".join(items) + "</ul>")
            continue
        if QUOTE.match(line):
            flush()
            quoted: list[str] = []
            while index < len(lines):
                quote = QUOTE.match(lines[index])
                if quote is None:
                    break
                quoted.append(quote.group(1))
                index += 1
            out.append(f"<blockquote>{_inline('<br>'.join(quoted))}</blockquote>")
            continue
        if NUMBERED.match(line):
            flush()
            items = []
            while index < len(lines):
                numbered = NUMBERED.match(lines[index])
                if numbered is None:
                    break
                items.append(f"<li>{_inline(numbered.group(1))}</li>")
                index += 1
            out.append("<ol>" + "".join(items) + "</ol>")
            continue
        if not line.strip():
            flush()
            index += 1
            continue
        paragraph.append(line)
        index += 1
    flush()
    return "".join(out)
