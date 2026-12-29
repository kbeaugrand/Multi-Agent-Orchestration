"""The attack the isolation gate runs, and what it must say without the barrier.

On a host the orchestrator is not root, so the exec child keeps the same uid and
the attack succeeds. The gate must then report a failure - a check that cannot
fail would be worse than no check. In the container, where the child runs under
another uid, the same code must pass.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra.cli import _assert_the_store_resists_agent_code, _hand_back_artifacts
from orchestra.config import Config


class IsolationAttackTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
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

    def test_handing_artifacts_back_is_a_no_op_without_root(self) -> None:
        _hand_back_artifacts(self.config)  # must not raise when we are not root


if __name__ == "__main__":
    unittest.main()
