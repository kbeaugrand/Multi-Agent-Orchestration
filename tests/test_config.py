import os
import unittest
from unittest import mock

from orchestra.config import Config, ConfigError
from orchestra.providers import MockProvider, ProviderError, build_provider


def env(**values):
    base = {
        "ORCH_WORKSPACE": os.getcwd(),
        "ORCH_INPUTS": os.getcwd(),
        "ORCH_RUN_ID": "run-test-01",
    }
    base.update(values)
    return mock.patch.dict(os.environ, base, clear=True)


class ConfigTests(unittest.TestCase):
    def test_mock_is_the_default(self):
        with env():
            config = Config.from_env()
        self.assertEqual(config.provider, "mock")
        self.assertTrue(config.offline)
        self.assertIsInstance(build_provider(config), MockProvider)

    def test_lmstudio_settings(self):
        with env(
            ORCH_PROVIDER="lmstudio",
            ORCH_MODEL_LEAD="qwen/qwen4-35b-a3b",
            ORCH_BASE_URL="http://host.docker.internal:1234/v1",
        ):
            config = Config.from_env()
        self.assertEqual(config.base_url, "http://host.docker.internal:1234/v1")
        self.assertEqual(config.model_lead, "qwen/qwen4-35b-a3b")
        self.assertEqual(config.model_worker, "qwen/qwen4-35b-a3b")
        self.assertEqual(config.allowed_hosts, ("host.docker.internal",))
        self.assertEqual(config.api_key, "")

    def test_model_is_required_for_a_real_provider(self):
        with env(ORCH_PROVIDER="lmstudio"), self.assertRaises(ConfigError) as ctx:
            Config.from_env()
        self.assertIn("ORCH_MODEL_LEAD", str(ctx.exception))

    def test_openai_requires_a_key(self):
        with env(ORCH_PROVIDER="openai", ORCH_MODEL_LEAD="gpt-4o-mini"), self.assertRaises(ConfigError):
            Config.from_env()

    def test_unknown_provider_is_refused(self):
        with env(ORCH_PROVIDER="ollama"), self.assertRaises(ConfigError):
            Config.from_env()

    def test_bad_base_url_is_refused(self):
        with env(ORCH_PROVIDER="lmstudio", ORCH_MODEL_LEAD="m", ORCH_BASE_URL="host.docker.internal:1234"):  # noqa: SIM117
            with self.assertRaises(ConfigError):
                Config.from_env()

    def test_child_env_carries_the_model_settings_and_nothing_else(self):
        with env(
            ORCH_PROVIDER="lmstudio",
            ORCH_MODEL_LEAD="m",
            ORCH_BASE_URL="http://host.docker.internal:1234/v1",
            ORCH_API_KEY="secret-key",
            SECRET_THAT_MUST_NOT_LEAK="x",  # noqa: S106
        ):
            child = Config.from_env().child_env()
        self.assertEqual(child["ORCH_MODEL_LEAD"], "m")
        self.assertEqual(child["ORCH_API_KEY"], "secret-key")
        self.assertNotIn("SECRET_THAT_MUST_NOT_LEAK", child)

    def test_a_container_is_told_the_proxy_and_the_allowlist(self):
        with env(
            ORCH_WEB_PROXY="webproxy:3128",
            ORCH_WEB_ALLOWED_HOSTS="example.com,.arxiv.org",
            ORCH_BASE_URL="http://host.docker.internal:1234/v1",
            ORCH_MODEL_LEAD="m",
        ):
            child = Config.from_env().child_env()
        self.assertEqual(child["ORCH_WEB_PROXY"], "webproxy:3128")
        self.assertEqual(child["ORCH_WEB_ALLOWED_HOSTS"], "example.com,.arxiv.org")
        self.assertEqual(child["HTTPS_PROXY"], "http://webproxy:3128")
        # A model call is not a web fetch: it must not depend on the allowlist.
        self.assertIn("host.docker.internal", child["NO_PROXY"])

    def test_the_lead_container_is_told_the_proxy_too(self):
        """The lead is where a worker's `web.fetch` runs, so it needs the route as well (#210).

        `child_env` covered worker subprocesses; the lead container itself was built from
        `lead_env`, which forwarded a fixed list and never carried the proxy. A stack with the
        proxy set still answered "no proxy is configured".
        """
        with env(
            ORCH_WEB_PROXY="webproxy:3128",
            ORCH_WEB_ALLOWED_HOSTS="example.com",
            ORCH_BASE_URL="http://host.docker.internal:1234/v1",
            ORCH_MODEL_LEAD="m",
        ):
            plain, _secret = Config.from_env().lead_env()
        self.assertEqual(plain["ORCH_WEB_PROXY"], "webproxy:3128")
        self.assertEqual(plain["ORCH_WEB_ALLOWED_HOSTS"], "example.com")
        # Not the generic proxy variables: in the lead they would route its Neo4j, vault and
        # store calls through a proxy that refuses them, and the run would die before its
        # first unit. The lead's own tool reads ORCH_WEB_PROXY and nothing else.
        self.assertNotIn("HTTPS_PROXY", plain)
        self.assertNotIn("NO_PROXY", plain)

    def test_no_proxy_configured_leaves_the_container_without_a_route(self):
        with env(ORCH_WEB_PROXY="", ORCH_BASE_URL="http://host.docker.internal:1234/v1", ORCH_MODEL_LEAD="m"):
            child = Config.from_env().child_env()
        self.assertEqual(child["ORCH_WEB_PROXY"], "")
        self.assertNotIn("HTTPS_PROXY", child)

    @unittest.skipUnless(os.name == "nt", "SYSTEMROOT only matters on Windows")
    def test_a_windows_child_keeps_systemroot_so_it_can_resolve_the_model_host(self):
        with env(SYSTEMROOT=r"C:\Windows"):
            self.assertEqual(Config.from_env().child_env()["SYSTEMROOT"], r"C:\Windows")


class ProviderAllowlistTests(unittest.TestCase):
    def test_a_host_outside_the_allowlist_is_refused(self):
        from orchestra.providers.openai_compatible import OpenAICompatibleProvider

        with self.assertRaises(ProviderError):
            OpenAICompatibleProvider(
                base_url="http://example.com/v1", model_lead="m", allowed_hosts=("host.docker.internal",)
            )

    def test_the_configured_host_is_accepted(self):
        from orchestra.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider(
            base_url="http://host.docker.internal:1234/v1",
            model_lead="m",
            allowed_hosts=("host.docker.internal",),
        )
        self.assertEqual(provider.host, "host.docker.internal")


if __name__ == "__main__":
    unittest.main()
