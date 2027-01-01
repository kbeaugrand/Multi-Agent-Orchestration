"""Streaming, and what happens when a stream stops halfway (#259).

The point of these tests is the failure case as much as the happy one: a stream that dies after
two deltas must hand back the two deltas, not an empty answer and not a second copy of them.
"""

from __future__ import annotations

import json
import unittest
import urllib.error
from unittest import mock

from orchestra.providers.base import Completion, ProviderError, streamed
from orchestra.providers.mock import MockProvider
from orchestra.providers.openai_compatible import OpenAICompatibleProvider


class _Events:
    """A response body that arrives as SSE lines, and can stop in the middle."""

    def __init__(self, pieces: list[str], *, fail_after: int | None = None, finish: str = "stop") -> None:
        self.pieces = pieces
        self.fail_after = fail_after
        self.finish = finish

    def __enter__(self) -> _Events:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def __iter__(self):  # noqa: ANN204 - a stand-in for an HTTP body
        for index, piece in enumerate(self.pieces):
            if self.fail_after is not None and index >= self.fail_after:
                raise OSError("the connection dropped")
            yield b'data: ' + json.dumps({"choices": [{"delta": {"content": piece}}]}).encode() + b"\n\n"
        yield b'data: ' + json.dumps(
            {"choices": [{"delta": {}, "finish_reason": self.finish}], "usage": {"prompt_tokens": 12,
                                                                                 "completion_tokens": 7}}
        ).encode() + b"\n\n"
        yield b"data: [DONE]\n\n"


def _provider() -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(base_url="http://model.local:1234/v1", model_lead="lead", model_worker="worker")


class StreamTest(unittest.TestCase):
    def test_deltas_arrive_in_order_and_the_usage_comes_with_the_end(self) -> None:
        seen: list[str] = []
        with mock.patch("urllib.request.urlopen", return_value=_Events(["Hel", "lo ", "there"])):
            completion = streamed(_provider(), tag="plan", system="s", user="u", on_delta=seen.append)
        self.assertEqual(completion.text, "Hello there")
        self.assertEqual(seen, ["Hel", "lo ", "there"])
        self.assertEqual((completion.tokens_in, completion.tokens_out), (12, 7))
        self.assertEqual(completion.stream_error, "")

    def test_a_stream_that_dies_halfway_keeps_what_arrived(self) -> None:
        with mock.patch("urllib.request.urlopen", return_value=_Events(["one ", "two ", "three"], fail_after=2)):
            completion = streamed(_provider(), tag="plan", system="s", user="u")
        self.assertEqual(completion.text, "one two ")
        self.assertIn("OSError", completion.stream_error)

    def test_a_cut_reply_says_it_was_cut_and_keeps_the_text(self) -> None:
        with mock.patch("urllib.request.urlopen", return_value=_Events(["half a sentence"], finish="length")):
            completion = streamed(_provider(), tag="plan", system="s", user="u")
        self.assertEqual(completion.text, "half a sentence")
        self.assertIn("max_tokens", completion.stream_error)

    def test_a_server_that_refuses_the_usage_option_is_asked_again(self) -> None:
        refused = urllib.error.HTTPError("http://model.local", 400, "bad", {}, None)  # type: ignore[arg-type]
        refused.read = lambda: b"unknown field stream_options"  # type: ignore[method-assign]
        calls: list[dict] = []

        def answer(request, timeout=None):  # noqa: ANN001, ANN202
            payload = json.loads(request.data)
            calls.append(payload)
            if "stream_options" in payload:
                raise refused
            return _Events(["ok"])

        with mock.patch("urllib.request.urlopen", side_effect=answer):
            completion = streamed(_provider(), tag="plan", system="s", user="u")
        self.assertEqual(completion.text, "ok")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("stream_options", calls[1])

    def test_a_callback_that_fails_does_not_cost_the_answer(self) -> None:
        def broken(piece: str) -> None:
            raise RuntimeError("the person detached")

        with mock.patch("urllib.request.urlopen", return_value=_Events(["still ", "here"])):
            completion = streamed(_provider(), tag="plan", system="s", user="u", on_delta=broken)
        self.assertEqual(completion.text, "still here")


class FallbackTest(unittest.TestCase):
    def test_a_provider_that_cannot_stream_is_called_as_before(self) -> None:
        class Plain:
            name = "plain"

            def complete(self, **request: object) -> Completion:
                return Completion(text="whole", model="plain")

        self.assertEqual(streamed(Plain(), tag="work", system="s", user="u").text, "whole")

    def test_the_mock_streams_the_same_text_it_completes(self) -> None:
        provider = MockProvider()
        whole = provider.complete(tag="plan", system="s", user="u", metadata={"task": "say hello"})
        pieces = list(provider.stream(tag="plan", system="s", user="u", metadata={"task": "say hello"}))
        self.assertGreater(len(pieces), 1)
        self.assertEqual("".join(pieces), whole.text)
        completion = streamed(provider, tag="plan", system="s", user="u", metadata={"task": "say hello"})
        self.assertEqual(completion.text, whole.text)
        self.assertEqual(completion.tokens_out, whole.tokens_out)

    def test_an_error_before_the_first_delta_is_raised_not_swallowed(self) -> None:
        class Broken:
            name = "broken"

            def stream(self, **request: object):  # noqa: ANN201
                raise ProviderError("no model configured")

        with self.assertRaises(ProviderError):
            list(Broken().stream())


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
