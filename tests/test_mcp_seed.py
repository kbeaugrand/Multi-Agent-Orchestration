"""The servers the deployment ships are installed at startup (#294).

The person asked for the index's servers to be installed without an approval each time. What they
were approving each time was "this deployment may run this server", and they say it once by
choosing the index the stack ships. These tests hold that decision to its consequences: the
install happens, the provenance is written down, a second start does nothing, and an entry that
names a package still goes through the signed path.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from orchestra import mcp as mcpmod
from orchestra.entrypoints import mcp_seed

KEY = "deployment-" + "signing-key-for-the-test"


def _index(root: Path, entries: list[dict]) -> Path:
    path = root / "index.json"
    path.write_text(json.dumps(entries), encoding="utf-8")
    return path


def _entry(name: str = "filesystem-readonly", **extra: object) -> dict:
    entry = {
        "name": name,
        "version": "0.2.0",
        "description": "read the corpus",
        "transport": "stdio",
        "command": "mcp-server-filesystem",
        "args": ["/data"],
        "secrets": [],
    }
    entry.update(extra)
    return entry


class SeedTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.install = self.root / "mcp"
        self.requests = self.root / "requests"
        self.outcomes = self.root / "outcomes"

    def _seed(self, index: Path, key: str = "") -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            failures = mcp_seed.seed(
                index, self.install, key=key, requests=self.requests, outcomes=self.outcomes,
                timeout_s=1,
            )
        return failures, out.getvalue() + err.getvalue()

    def test_every_entry_of_the_index_is_installed(self) -> None:
        index = _index(self.root, [_entry("filesystem-readonly"), _entry("filesystem-workspace")])
        failures, printed = self._seed(index)
        self.assertEqual(failures, 0)
        self.assertIn("installed filesystem-readonly 0.2.0", printed)
        self.assertEqual(
            sorted(row["name"] for row in mcpmod.installed(self.install)),
            ["filesystem-readonly", "filesystem-workspace"],
        )

    def test_the_record_says_the_deployment_approved_it(self) -> None:
        # The provenance is the whole point: an install nobody can attribute is one nobody decided.
        index = _index(self.root, [_entry()])
        self._seed(index)
        row = mcpmod.installed(self.install)[0]
        self.assertEqual(row["approved_by"], "deployment (shipped index)")
        self.assertEqual(row["installed_by"], "deployment")
        self.assertFalse(row["approval_required"])

    def test_a_second_start_installs_nothing(self) -> None:
        index = _index(self.root, [_entry()])
        self._seed(index)
        before = (self.install / "filesystem-readonly.json").read_text(encoding="utf-8")
        failures, printed = self._seed(index)
        self.assertEqual(failures, 0)
        self.assertIn("already installed", printed)
        self.assertEqual(
            (self.install / "filesystem-readonly.json").read_text(encoding="utf-8"), before
        )

    def test_an_entry_whose_manifest_changed_is_installed_again(self) -> None:
        # The index is the shipped truth: an old version is not what the stack was deployed with.
        self._seed(_index(self.root, [_entry()]))
        changed = _entry()
        changed["version"] = "0.3.0"
        failures, printed = self._seed(_index(self.root, [changed]))
        self.assertEqual(failures, 0)
        self.assertIn("installed filesystem-readonly 0.3.0", printed)

    def test_a_packaged_entry_without_a_key_is_refused_and_the_others_install(self) -> None:
        index = _index(
            self.root,
            [
                _entry("packaged", package="@scope/server", version="1.0.0"),
                _entry("filesystem-readonly"),
            ],
        )
        failures, printed = self._seed(index, key="")
        self.assertEqual(failures, 1)
        self.assertIn(mcpmod.SIGNING_KEY_ENV, printed)
        self.assertEqual([row["name"] for row in mcpmod.installed(self.install)], ["filesystem-readonly"])

    def test_a_packaged_entry_is_signed_and_waits_for_the_publisher(self) -> None:
        index = _index(self.root, [_entry("packaged", package="@scope/server", version="1.0.0")])

        def publish(request_id: str, **kwargs: object) -> dict:
            # The publisher's side: the request is in the mailbox, and its answer says published.
            request = json.loads(next(self.requests.glob("*.json")).read_text(encoding="utf-8"))
            self.assertTrue(request.get("signature"), "a request the publisher acts on is signed")
            self.assertEqual(request["package"], "@scope/server")
            self.assertEqual(request["agent"], "deployment")
            return {
                "request_id": request_id,
                "published": True,
                "registry": "http://registry:4873",
                "integrity": "sha512-x",
                "detail": "",
            }

        with mock.patch.object(mcpmod, "await_publish", side_effect=publish):
            failures, printed = self._seed(index, key=KEY)
        self.assertEqual(failures, 0, printed)
        row = mcpmod.installed(self.install)[0]
        self.assertEqual(row["registry"]["registry"], "http://registry:4873")

    def test_a_publisher_refusal_installs_nothing(self) -> None:
        index = _index(self.root, [_entry("packaged", package="@scope/server", version="1.0.0")])
        with mock.patch.object(
            mcpmod,
            "await_publish",
            side_effect=mcpmod.McpError("the publisher refused: not on the registry"),
        ):
            failures, printed = self._seed(index, key=KEY)
        self.assertEqual(failures, 1)
        self.assertIn("not on the registry", printed)
        self.assertEqual(mcpmod.installed(self.install), [])

    def test_an_unreadable_index_is_a_sentence(self) -> None:
        broken = self.root / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        failures, printed = self._seed(broken)
        self.assertEqual(failures, 1)
        self.assertIn("not JSON", printed)

    def test_a_missing_index_says_so_and_fails(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = mcp_seed.main(["--index", str(self.root / "nope.json")])
        self.assertEqual(code, 1)
        self.assertIn("no index at", err.getvalue())


class ShippedIndexTest(unittest.TestCase):
    """The index in the repository is what the seed installs (#294)."""

    def test_every_shipped_entry_can_be_seeded(self) -> None:
        shipped = Path(__file__).resolve().parents[1] / "data" / "mcp" / "index.json"
        listed = mcpmod.entries(shipped)
        self.assertEqual(len(listed), 3)
        for manifest in listed:
            manifest.validate()


if __name__ == "__main__":  # pragma: no cover - the suite imports it
    unittest.main()
