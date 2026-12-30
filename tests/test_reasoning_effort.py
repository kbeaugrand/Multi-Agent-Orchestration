"""Per-agent reasoning effort, and the limits that go with it.

Kevin's point was that the orchestration never told the model how hard to think: the
effort was left to the server's default, for every role. Planning and verification
benefit from a higher effort; extracting a skill does not. These tests pin the four
defaults, the payload that carries them, and the two ways a server can refuse.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from orchestra.config import Config, ConfigError
from orchestra.providers.openai_compatible import OpenAICompatibleProvider


class _Response:
    """The two methods the provider uses on a urllib response."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload


def _config(**env: str) -> Config:
    base = {
        "ORCH_WORKSPACE": tempfile.mkdtemp(),
        "ORCH_INPUTS": tempfile.mkdtemp(),
        "ORCH_PROVIDER": "lmstudio",
        "ORCH_BASE_URL": "http://model.local:1234/v1",
        "ORCH_MODEL_LEAD": "lead-model",
    }
    base.update(env)
    with mock.patch.dict("os.environ", base, clear=False):
        return Config.from_env()


class ConfigDefaultsTest(unittest.TestCase):
    def test_the_four_roles_get_kevins_values(self) -> None:
        config = _config()
        self.assertEqual(config.reasoning_lead, "high")
        self.assertEqual(config.reasoning_worker, "medium")
        self.assertEqual(config.reasoning_verifier, "high")
        self.assertEqual(config.reasoning_skill, "low")

    def test_a_role_can_be_turned_off_or_left_to_the_server(self) -> None:
        self.assertEqual(_config(ORCH_REASONING_LEAD="none").reasoning_lead, "none")
        self.assertEqual(_config(ORCH_REASONING_SKILL="").reasoning_skill, "")

    def test_the_extreme_efforts_a_server_may_support_are_accepted(self) -> None:
        self.assertEqual(_config(ORCH_REASONING_LEAD="xhigh").reasoning_lead, "xhigh")
        self.assertEqual(_config(ORCH_REASONING_WORKER="minimal").reasoning_worker, "minimal")

    def test_a_nonsense_value_is_refused_at_startup(self) -> None:
        with self.assertRaises(ConfigError):
            _config(ORCH_REASONING_WORKER="very")

    def test_the_limits_are_coherent_with_a_long_reply(self) -> None:
        config = _config()
        self.assertEqual(config.max_tokens, 32_768)
        self.assertGreaterEqual(config.http_timeout_s, 600)
        # One reply is 32k; a run makes many calls, so the aggregate has to leave room.
        self.assertGreaterEqual(config.token_budget, 20 * config.max_tokens)


class PayloadTest(unittest.TestCase):
    def setUp(self) -> None:
        self.provider = OpenAICompatibleProvider(
            base_url="http://model.local:1234/v1",
            model_lead="lead-model",
            model_worker="worker-model",
            reasoning_by_tag={
                "plan": "high",
                "verify": "high",
                "skill": "low",
                "classify": "medium",
            },
        )

    def _answer(self, *, finish_reason: str = "stop") -> _Response:
        payload = {
            "model": "lead-model",
            "choices": [{"message": {"content": "{}"}, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        }
        return _Response(json.dumps(payload).encode("utf-8"))

    def _capture(self, tag: str) -> dict:
        seen: dict = {}

        def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
            seen.update(json.loads(request.data.decode("utf-8")))
            return self._answer()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            self.provider.complete(tag=tag, system="s", user="u")
        return seen

    def test_each_role_sends_its_own_effort(self) -> None:
        self.assertEqual(self._capture("plan")["reasoning_effort"], "high")
        self.assertEqual(self._capture("verify")["reasoning_effort"], "high")
        self.assertEqual(self._capture("skill")["reasoning_effort"], "low")
        self.assertEqual(self._capture("classify")["reasoning_effort"], "medium")

    def test_a_role_with_no_effort_sends_no_parameter(self) -> None:
        provider = OpenAICompatibleProvider(base_url="http://model.local:1234/v1", model_lead="m", reasoning_by_tag={})
        seen: dict = {}

        def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
            seen.update(json.loads(request.data.decode("utf-8")))
            return self._answer()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            provider.complete(tag="plan", system="s", user="u")
        self.assertNotIn("reasoning_effort", seen)

    def test_a_server_that_refuses_the_parameter_is_asked_again_without_it(self) -> None:
        bodies: list[dict] = []

        def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
            body = json.loads(request.data.decode("utf-8"))
            bodies.append(body)
            if "reasoning_effort" in body:
                raise urllib.error.HTTPError(
                    request.full_url, 400, "Bad Request", {}, io.BytesIO(b'{"error": "unknown field reasoning_effort"}')
                )
            return self._answer()

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            completion = self.provider.complete(tag="plan", system="s", user="u")
        self.assertEqual(completion.text, "{}")
        self.assertIn("reasoning_effort", bodies[0])
        self.assertNotIn("reasoning_effort", bodies[1])

    def test_a_reply_cut_at_the_cap_says_so(self) -> None:
        def fake_urlopen(request, timeout=None):  # noqa: ANN001, ARG001
            return self._answer(finish_reason="length")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), self.assertRaises(Exception) as caught:
            self.provider.complete(tag="plan", system="s", user="u")
        self.assertIn("cut at max_tokens", str(caught.exception))


class ComposeTest(unittest.TestCase):
    """A `.env` override is useless if the container never reads the variable."""

    def block(self, name: str) -> str:
        lines = Path("compose.yaml").read_text(encoding="utf-8").splitlines()
        start = next(index for index, line in enumerate(lines) if line == f"  {name}:")
        out = [lines[start]]
        for line in lines[start + 1 :]:
            if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
                break
            out.append(line)
        return "\n".join(out)

    def test_the_container_gets_the_same_defaults(self) -> None:
        service = self.block("orchestra-llm")
        self.assertIn("ORCH_LLM_MAX_TOKENS: ${ORCH_LLM_MAX_TOKENS:-32768}", service)
        self.assertIn("ORCH_HTTP_TIMEOUT_S: ${ORCH_HTTP_TIMEOUT_S:-600}", service)
        self.assertIn("ORCH_UNIT_TIMEOUT_S: ${ORCH_UNIT_TIMEOUT_S:-900}", service)
        self.assertIn("ORCH_TOKEN_BUDGET: ${ORCH_TOKEN_BUDGET:-1000000}", service)

    def test_the_four_efforts_reach_the_container(self) -> None:
        service = self.block("orchestra-llm")
        for role, effort in (("LEAD", "high"), ("WORKER", "medium"), ("VERIFIER", "high"), ("SKILL", "low")):
            self.assertIn(f"ORCH_REASONING_{role}: ${{ORCH_REASONING_{role}:-{effort}}}", service)

    def test_the_example_file_agrees_with_the_code(self) -> None:
        text = Path(".env.example").read_text(encoding="utf-8")
        for line in (
            "ORCH_LLM_MAX_TOKENS=32768",
            "ORCH_HTTP_TIMEOUT_S=600",
            "ORCH_UNIT_TIMEOUT_S=900",
            "ORCH_TOKEN_BUDGET=1000000",
            "ORCH_REASONING_LEAD=high",
            "ORCH_REASONING_WORKER=medium",
            "ORCH_REASONING_VERIFIER=high",
            "ORCH_REASONING_SKILL=low",
        ):
            self.assertIn(line, text)


class TruncationWarningTest(unittest.TestCase):
    """#191: a server that read less of the prompt than we sent has to say so."""

    def test_a_server_that_read_far_less_than_we_sent_is_reported(self) -> None:
        from orchestra.providers.openai_compatible import _truncation_warning

        system, user = "s" * 400, "u" * 76_000  # about 19 100 tokens of text
        warning = _truncation_warning(2_048, system, user, "plan")
        self.assertIn("truncated the prompt", warning)
        self.assertIn("plan", warning)

    def test_a_server_that_read_what_we_sent_says_nothing(self) -> None:
        from orchestra.providers.openai_compatible import _truncation_warning

        system, user = "s" * 400, "u" * 7_600
        self.assertEqual(_truncation_warning(2_000, system, user, "plan"), "")

    def test_a_short_prompt_is_not_judged(self) -> None:
        # Below a couple of hundred tokens the estimate is noise, and a warning would be too.
        from orchestra.providers.openai_compatible import _truncation_warning

        self.assertEqual(_truncation_warning(1, "s" * 40, "u" * 40, "plan"), "")
        self.assertEqual(_truncation_warning(0, "s" * 4_000, "u" * 40_000, "plan"), "")

    def test_the_provider_carries_the_warning_on_the_completion(self) -> None:
        from orchestra.providers.base import Completion

        completion = Completion(text="ok", model="m", tokens_in=10, truncation_warning="cut")
        self.assertEqual(completion.truncation_warning, "cut")
        self.assertEqual(Completion(text="ok", model="m").truncation_warning, "")


if __name__ == "__main__":
    unittest.main()
