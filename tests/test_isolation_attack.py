"""The attack the isolation gate runs, and what it must say without the barrier.

On a host the orchestrator is not root, so the exec child keeps the same uid and
the attack succeeds. The gate must then report a failure - a check that cannot
fail would be worse than no check. In the container, where the child runs under
another uid, the same code must pass.
"""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.catalog import open_catalog
from orchestra.cli import _assert_the_store_resists_agent_code
from orchestra.config import Config
from orchestra.supervisor import hand_back_artifacts as _hand_back_artifacts


class IsolationAttackTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        # Let the dropped uid traverse the fixture, as it can the Docker mount.
        root.chmod(0o711)
        (root / "workspace" / "runs").mkdir(parents=True)
        (root / "data").mkdir()
        env = {
            "ORCH_WORKSPACE": str(root / "workspace"),
            "ORCH_INPUTS": str(root / "data"),
            "ORCH_RUN_ID": "run-isolation",
            "ORCH_PROVIDER": "mock",
        }
        patcher = mock.patch.dict(os.environ, env, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = Config.from_env()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_the_verdict_matches_whether_the_barrier_exists(self) -> None:
        ok = _assert_the_store_resists_agent_code(self.config)
        if os.geteuid() == 0:
            self.assertTrue(ok, "the barrier must hold when the orchestrator can drop privileges")
        else:
            self.assertFalse(ok, "without a separate uid the attack succeeds and the gate must say so")

    def test_check_preserves_the_live_catalog_and_anchor(self) -> None:
        with open_catalog(self.config.workspace) as catalog:
            catalog.append(session_id="run-live", actor="lead", kind="note")
        original = {path: path.read_bytes() for path in (catalog.path, catalog.anchor_path)}

        _assert_the_store_resists_agent_code(self.config)

        for path, contents in original.items():
            self.assertEqual(path.read_bytes(), contents, path.name)
        self.assertFalse((self.config.run_dir / "registry.sqlite").exists())

    def test_a_private_workspace_is_skipped_not_passed(self) -> None:
        """A 0700 mount leaves the agent uid no way in, so the check proves nothing."""
        self.config.workspace.chmod(0o700)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            ok = _assert_the_store_resists_agent_code(self.config)

        printed = output.getvalue()
        self.assertTrue(ok, printed)
        self.assertIn("SKIP  agent code cannot reach the store", printed)
        self.assertNotIn("PASS  agent code cannot delete the catalog", printed)

    def test_handing_artifacts_back_is_a_no_op_without_root(self) -> None:
        _hand_back_artifacts(self.config)  # must not raise when we are not root


if __name__ == "__main__":
    unittest.main()
