"""Secrets by name: resolution, redaction, and the leak check that can fail."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.vault import Vault, VaultError


class VaultTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.path = self.root / "vault.env"
        self.path.write_text(
            "# fixture only, never a real secret\n"
            "GITHUB_TOKEN=fixture-token-not-real-0123456789  # push access for the demo\n"
            "MODEL_KEY=fixture-model-key-abcdef123456\n",
            encoding="utf-8",
        )
        self.vault = Vault(self.path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_names_are_listed_without_values(self) -> None:
        secrets = self.vault.names()
        self.assertEqual([s.name for s in secrets], ["GITHUB_TOKEN", "MODEL_KEY"])
        self.assertIn("push access", secrets[0].description)

    def test_a_secret_resolves_by_name(self) -> None:
        self.assertEqual(self.vault.get("MODEL_KEY"), "fixture-model-key-abcdef123456")
        self.assertEqual(self.vault.resolve("secret://MODEL_KEY"), "fixture-model-key-abcdef123456")

    def test_an_unknown_secret_is_refused(self) -> None:
        with self.assertRaises(VaultError):
            self.vault.get("NOPE")

    def test_a_bare_value_is_not_a_reference(self) -> None:
        with self.assertRaises(VaultError):
            self.vault.resolve("fixture-model-key-abcdef123456")

    def test_redaction_replaces_every_value(self) -> None:
        text = "auth: fixture-token-not-real-0123456789 / key fixture-model-key-abcdef123456"
        redacted = self.vault.redact(text)
        self.assertNotIn("fixture-token-not-real-0123456789", redacted)
        self.assertNotIn("fixture-model-key-abcdef123456", redacted)
        self.assertIn("secret://GITHUB_TOKEN", redacted)
        self.assertIn("secret://MODEL_KEY", redacted)

    def test_short_values_are_not_redacted_to_avoid_mangling_text(self) -> None:
        short = self.root / "short.env"
        short.write_text("PORT=8080\n", encoding="utf-8")
        self.assertEqual(Vault(short).redact("port 8080"), "port 8080")

    def test_a_leak_is_found(self) -> None:
        leaky = self.root / "workspace" / "runs" / "r1"
        leaky.mkdir(parents=True)
        (leaky / "log.txt").write_text("token=fixture-token-not-real-0123456789", encoding="utf-8")
        findings = self.vault.leaked(self.root / "workspace")
        self.assertEqual(findings, [(str(leaky / "log.txt"), "GITHUB_TOKEN")])

    def test_a_clean_tree_has_no_findings(self) -> None:
        clean = self.root / "clean"
        clean.mkdir()
        (clean / "notes.md").write_text("nothing to see", encoding="utf-8")
        self.assertEqual(self.vault.leaked(clean), [])

    def test_the_repository_ships_no_real_secret(self) -> None:
        repo = Path(__file__).resolve().parent.parent
        findings = self.vault.leaked(repo / "src")
        self.assertEqual(findings, [])
        self.assertEqual(self.vault.leaked(repo / "docs"), [])

    def test_a_malformed_line_is_refused(self) -> None:
        bad = self.root / "bad.env"
        bad.write_text("this is not a pair\n", encoding="utf-8")
        with self.assertRaises(VaultError):
            Vault(bad)

    def test_a_missing_file_is_refused(self) -> None:
        with self.assertRaises(VaultError):
            Vault(self.root / "absent.env")

    def test_env_for_resolves_references_only(self) -> None:
        env = self.vault.env_for({"GITHUB_TOKEN": "secret://GITHUB_TOKEN"})
        self.assertEqual(env, {"GITHUB_TOKEN": "fixture-token-not-real-0123456789"})
        with self.assertRaises(VaultError):
            self.vault.env_for({"GITHUB_TOKEN": "fixture-token-not-real-0123456789"})

    def test_first_leak_names_the_secret(self) -> None:
        self.assertEqual(self.vault.first_leak("x fixture-model-key-abcdef123456 y"), "MODEL_KEY")
        self.assertIsNone(self.vault.first_leak("nothing here"))

    def test_a_prompt_carrying_a_secret_is_refused(self) -> None:
        from orchestra.vault import GuardedProvider, SecretInPrompt

        class Recording:
            name = "recording"

            def __init__(self) -> None:
                self.prompts: list[str] = []

            def complete(self, **kwargs: object) -> str:
                self.prompts.append(str(kwargs.get("user")))
                return "ok"

        inner = Recording()
        guarded = GuardedProvider(inner, self.vault)
        self.assertEqual(guarded.complete(tag="t", system="s", user="clean prompt"), "ok")
        with self.assertRaises(SecretInPrompt):
            guarded.complete(tag="t", system="s", user="key fixture-model-key-abcdef123456")
        self.assertEqual(inner.prompts, ["clean prompt"])

    def test_the_cli_reports_a_leak(self) -> None:
        import io
        from contextlib import redirect_stderr, redirect_stdout

        from orchestra.cli import main

        leaky = self.root / "scan"
        leaky.mkdir()
        (leaky / "log.txt").write_text("token=fixture-token-not-real-0123456789", encoding="utf-8")
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(["vault", "check", "--vault", str(self.path), "--path", str(leaky)])
        self.assertEqual(code, 1)
        self.assertIn("GITHUB_TOKEN", out.getvalue())

        clean = self.root / "clean2"
        clean.mkdir()
        with redirect_stdout(out):
            code = main(["vault", "check", "--vault", str(self.path), "--path", str(clean)])
        self.assertEqual(code, 0)

        with redirect_stdout(out):
            code = main(["vault", "list", "--vault", str(self.path)])
        self.assertEqual(code, 0)
        self.assertNotIn("fixture-model-key-abcdef123456", out.getvalue())

    def test_an_empty_vault_redacts_nothing(self) -> None:
        self.assertEqual(Vault(None).redact("anything"), "anything")


if __name__ == "__main__":
    unittest.main()
