"""The markdown a conversation uses, and the escaping that makes it safe (#368).

A transcript is data a run produced. The renderer escapes first and decorates second, so a message
that says `<script>` shows the word. These tests hold both halves: the constructs a person types
in a chat, and the fact that nothing in a message can become HTML.
"""

from __future__ import annotations

import unittest

from orchestra.chat_markdown import render_markdown


class EscapingTest(unittest.TestCase):
    def test_a_message_cannot_become_html(self) -> None:
        rendered = render_markdown('<script>alert("x")</script> & <b>bold</b>')
        self.assertNotIn("<script>", rendered)
        self.assertNotIn("<b>bold</b>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
        self.assertIn("&amp;", rendered)

    def test_an_attribute_cannot_break_out_of_a_link(self) -> None:
        # The quote inside the URL is an entity in the source, so the parser reads it as part of
        # the href value and not as the end of the attribute. Read the raw HTML: decoding the
        # entities first would recreate the very quote the escaping removed.
        rendered = render_markdown('[click](https://example.com/"onmouseover="alert(1))')
        self.assertNotIn('onmouseover="', rendered)
        self.assertIn("&quot;", rendered)
        self.assertEqual(rendered.count('href="'), 1)

    def test_a_link_that_is_not_http_stays_text(self) -> None:
        for url in ("javascript:alert(1)", "/etc/passwd", "data:text/html,<b>"):
            with self.subTest(url=url):
                rendered = render_markdown(f"[click]({url})")
                self.assertNotIn("<a ", rendered)


class ConstructsTest(unittest.TestCase):
    def test_a_fenced_block_is_code_and_its_content_is_literal(self) -> None:
        rendered = render_markdown("before\n```python\n**not bold** <tag>\n```\nafter")
        self.assertIn('<pre><code class="language-python">', rendered)
        self.assertIn("**not bold** &lt;tag&gt;", rendered)
        self.assertNotIn("<strong>", rendered)

    def test_inline_code_bold_italic_and_links(self) -> None:
        rendered = render_markdown("`x = 1` and **strong** and *em* and [docs](https://example.com)")
        self.assertIn("<code>x = 1</code>", rendered)
        self.assertIn("<strong>strong</strong>", rendered)
        self.assertIn("<em>em</em>", rendered)
        self.assertIn('href="https://example.com"', rendered)
        self.assertIn('rel="noreferrer noopener"', rendered)

    def test_code_span_content_is_not_decorated(self) -> None:
        rendered = render_markdown("`**x**`")
        self.assertIn("<code>**x**</code>", rendered)
        self.assertNotIn("<strong>", rendered)

    def test_lists_and_headings(self) -> None:
        rendered = render_markdown("## Results\n- one\n- two\n\n1. first\n2. second")
        self.assertIn("<h3>Results</h3>", rendered)
        self.assertIn("<ul><li>one</li><li>two</li></ul>", rendered)
        self.assertIn("<ol><li>first</li><li>second</li></ol>", rendered)

    def test_a_single_newline_is_a_line_break_in_the_paragraph(self) -> None:
        rendered = render_markdown("line one\nline two")
        self.assertEqual(rendered, "<p>line one<br>line two</p>")

    def test_empty_text_renders_nothing(self) -> None:
        self.assertEqual(render_markdown(""), "")


class InTheConversationTest(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        from pathlib import Path

        from orchestra.catalog import open_catalog
        from orchestra.web import Console

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name) / "workspace"
        self.workspace.mkdir(parents=True)
        open_catalog(self.workspace).close()
        self.console = Console(self.workspace)
        directory = self.workspace / "runs" / "run-md"
        directory.mkdir(parents=True)
        import json

        (directory / "console.log").write_text("\n".join([
            json.dumps({"at": 1767270000.0, "from": "person",
                        "message": {"type": "message", "text": "audit the repo"}}),
            json.dumps({"at": 1767270009.0, "from": "orchestrator",
                        "message": {"type": "say",
                                    "text": "Done:\n```\nqueue is writable\n```\nand **2** files"}}),
        ]) + "\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_a_bubble_renders_the_markdown_of_the_turn(self) -> None:
        _, page = self.console.render("/chat/run-md")
        self.assertIn("<pre><code>queue is writable</code></pre>", page)
        self.assertIn("<strong>2</strong>", page)

    def test_the_api_carries_the_rendered_html_for_the_appended_turn(self) -> None:
        import json

        status, payload = self.console.render("/api/chat/run-md")
        self.assertEqual(status, 200)
        turns = json.loads(payload)["turns"]
        self.assertIn("<pre><code>queue is writable</code></pre>", turns[1]["html"])
        # The raw text is still there: a client that does not render can show it.
        self.assertIn("```", turns[1]["text"])


if __name__ == "__main__":
    unittest.main()


class QuoteTest(unittest.TestCase):
    """A quoted line is a quote, not a stray > (#370)."""

    def test_a_quote_renders_as_a_quote_with_its_inline_markdown(self) -> None:
        rendered = render_markdown("> a check that cannot fail is **decoration**")
        self.assertIn("<blockquote>a check that cannot fail is <strong>decoration</strong>",
                      rendered)

    def test_consecutive_quoted_lines_are_one_quote(self) -> None:
        rendered = render_markdown("> one\n> two")
        self.assertEqual(rendered, "<blockquote>one<br>two</blockquote>")

    def test_a_blank_line_ends_the_quote(self) -> None:
        rendered = render_markdown("> quoted\n\nafter")
        self.assertEqual(rendered, "<blockquote>quoted</blockquote><p>after</p>")

    def test_a_quote_cannot_introduce_html(self) -> None:
        rendered = render_markdown("> <script>alert(1)</script>")
        self.assertNotIn("<script>", rendered)
        self.assertIn("&lt;script&gt;", rendered)
