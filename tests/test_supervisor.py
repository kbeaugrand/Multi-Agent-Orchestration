"""The supervisor starts the lead; the lead is the only thing that plans.

Kevin's scope change (#166): the lead is an ephemeral container too. These tests hold the
two halves of that to their contract - a run without a container runtime fails by name, the
lead is started with the role's mounts and networks, and its exit code is the run's.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestra import launcher, roles, supervisor
from orchestra.config import Config


class SupervisorTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.workspace.mkdir()
        self.inputs = root / "data"
        self.inputs.mkdir()
        self._env = dict(os.environ)
        os.environ.update(
            {
                "ORCH_WORKSPACE": str(self.workspace),
                "ORCH_INPUTS": str(self.inputs),
                "ORCH_PROVIDER": "mock",
                "ORCH_RUN_ID": "run-super-0001",
            }
        )
        for name in ("ORCH_QUEUE_DIR", "ORCH_SHARED_STORE", "ORCH_LEAD_NETWORKS"):
            os.environ.pop(name, None)
        self._harness = supervisor._HARNESS
        supervisor._HARNESS = False
        self.config = Config.from_env()

    def tearDown(self) -> None:
        supervisor._HARNESS = self._harness
        os.environ.clear()
        os.environ.update(self._env)
        self._tmp.cleanup()


class NoContainerRuntimeTest(SupervisorTestBase):
    def test_a_run_without_a_queue_fails_and_names_the_variable(self) -> None:
        # The path that ran the whole run in one process is gone, and a run that cannot
        # start its lead container must say so instead of quietly doing the work itself.
        code = supervisor.supervise(self.config, "audit the sample repo")
        self.assertEqual(code, 2)

    def test_no_environment_variable_brings_a_supervisor_inside_the_lead_back(self) -> None:
        plausible = {
            "ORCH_IN_PROCESS": "1",
            "ORCH_LOCAL": "1",
            "ORCH_HARNESS": "1",
            "ORCH_NO_CONTAINER": "1",
            "ORCH_RUNNER": "local",
        }
        with mock.patch.dict(os.environ, plausible, clear=False):
            self.assertEqual(supervisor.supervise(self.config, "audit the sample repo"), 2)


class LeadRequestTest(SupervisorTestBase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["ORCH_QUEUE_DIR"] = "/queue"
        os.environ["ORCH_VAULT_TOKEN"] = "s3cr3t-vault-token"  # noqa: S105 - a fixture
        os.environ["ORCH_NEO4J_PASSWORD"] = "s3cr3t-neo4j"  # noqa: S105 - a fixture
        self.config = Config.from_env()

    def test_the_lead_is_asked_for_as_the_lead_role_of_this_run(self) -> None:
        request = supervisor.lead_request(self.config)
        self.assertEqual(request.role, "lead")
        self.assertEqual(request.run_id, "run-super-0001")
        self.assertEqual(request.argv, ["python", "-m", "orchestra", "lead"])
        self.assertEqual(request.network, "memory")
        self.assertEqual(request.extra_networks, ("secrets", "storage"))
        # The launcher refuses anything above its ceiling, and a long wallclock budget plus
        # the lead's epilogue would ask for more than that.
        self.assertLessEqual(request.timeout_s, launcher.max_timeout_s())

    def test_a_budget_above_the_old_ceiling_reaches_the_container(self) -> None:
        # #187: ORCH_WALLCLOCK_BUDGET_S=1800 used to be silently capped at 900 by the
        # launcher's constant, so the documented knob did nothing.
        with mock.patch.dict(os.environ, {"ORCH_WALLCLOCK_BUDGET_S": "1800"}):
            config = Config.from_env()
        self.assertEqual(config.wallclock_budget_s, 1800)
        # The container gets the budget plus the lead's epilogue, not the old 900 cap.
        self.assertEqual(supervisor.lead_request(config).timeout_s, 1920)

    def test_the_ceiling_is_the_deployment_s_to_raise(self) -> None:
        with mock.patch.dict(os.environ, {"ORCH_MAX_CONTAINER_TIMEOUT_S": "600"}):
            self.assertEqual(launcher.max_timeout_s(), 600)
        with mock.patch.dict(os.environ, {"ORCH_MAX_CONTAINER_TIMEOUT_S": "not-a-number"}):
            self.assertEqual(launcher.max_timeout_s(), launcher.DEFAULT_MAX_TIMEOUT_S)
        with mock.patch.dict(os.environ, {"ORCH_MAX_CONTAINER_TIMEOUT_S": ""}):
            self.assertEqual(launcher.max_timeout_s(), launcher.DEFAULT_MAX_TIMEOUT_S)
        # The default fits a real-model run, which the old 900-second cap did not.
        self.assertGreaterEqual(launcher.DEFAULT_MAX_TIMEOUT_S, 3600)

    def test_a_secret_reaches_the_lead_as_a_secret_and_never_in_the_plain_environment(self) -> None:
        request = supervisor.lead_request(self.config)
        self.assertEqual(request.secret_env["ORCH_VAULT_TOKEN"], "s3cr3t-vault-token")
        self.assertNotIn("ORCH_VAULT_TOKEN", request.env)
        self.assertNotIn("s3cr3t-vault-token", json.dumps(request.env))
        # And it is not in the argv either: that is what `ps` on the host would show.
        self.assertNotIn("s3cr3t-vault-token", " ".join(request.argv))

    def test_the_store_admin_pair_is_not_handed_to_the_lead(self) -> None:
        # A lead that inherited the deployment's admin key could mint itself any prefix, so
        # with the store on the supervisor mints a run-wide credential instead.
        os.environ["ORCH_SHARED_STORE"] = "1"
        os.environ["ORCH_S3_URL"] = "http://store:8333"
        os.environ["ORCH_S3_ACCESS_KEY"] = "ADMINKEY"
        os.environ["ORCH_S3_SECRET_KEY"] = "ADMINSECRET"  # noqa: S105 - a fixture
        config = Config.from_env()
        plain, secret = config.lead_env()
        self.assertNotIn("ORCH_S3_ACCESS_KEY", plain)
        self.assertNotIn("ORCH_S3_SECRET_KEY", secret)
        self.assertNotIn("ADMINSECRET", json.dumps({**plain, **secret}))

    def test_semantic_memory_reaches_the_lead_and_its_vector_key_stays_secret(self) -> None:
        # The lead recalls and writes memory, so a supervisor that kept these to itself would
        # leave the lead recalling by name only, and nothing would say so.
        os.environ["ORCH_SHARED_STORE"] = "1"
        os.environ["ORCH_EMBED_MODEL"] = "text-embedding-qwen3-embedding-8b"
        os.environ["ORCH_RERANK_MODEL"] = "qwen3-reranker-8b"
        os.environ["ORCH_VECTOR_URL"] = "http://seaweedfs:8333"
        os.environ["ORCH_VECTOR_ACCESS_KEY"] = "MEMORYKEY"
        os.environ["ORCH_VECTOR_SECRET_KEY"] = "MEMORYSECRET"  # noqa: S105 - a fixture
        plain, secret = Config.from_env().lead_env()
        self.assertEqual(plain["ORCH_EMBED_MODEL"], "text-embedding-qwen3-embedding-8b")
        self.assertEqual(plain["ORCH_RERANK_MODEL"], "qwen3-reranker-8b")
        self.assertEqual(plain["ORCH_VECTOR_URL"], "http://seaweedfs:8333")
        # The vector identity holds no page grant, so the store being on does not withhold it.
        self.assertEqual(secret["ORCH_VECTOR_ACCESS_KEY"], "MEMORYKEY")
        self.assertEqual(secret["ORCH_VECTOR_SECRET_KEY"], "MEMORYSECRET")
        self.assertNotIn("MEMORYSECRET", json.dumps(plain))

    def test_the_lead_joins_the_networks_the_deployment_lists(self) -> None:
        os.environ["ORCH_LEAD_NETWORKS"] = "memory,secrets"
        request = supervisor.lead_request(Config.from_env())
        self.assertEqual(request.network, "memory")
        self.assertEqual(request.extra_networks, ("secrets",))

    def test_a_lead_with_no_network_to_join_is_refused_rather_than_started_alone(self) -> None:
        os.environ["ORCH_LEAD_NETWORKS"] = "none"
        with self.assertRaises(supervisor.SupervisorError):
            supervisor.lead_request(Config.from_env())


class RunCodeTest(SupervisorTestBase):
    """The supervisor's exit code is the run's, and the run's files say what happened."""

    def setUp(self) -> None:
        super().setUp()
        os.environ["ORCH_QUEUE_DIR"] = "/queue"
        self.config = Config.from_env()
        (self.config.run_dir / "lead").mkdir(parents=True, exist_ok=True)

    def _record(self, exit_code: int) -> int:
        lead = supervisor.LeadOutcome(
            exit_code=exit_code, stdout="", stderr="", container="orchestra-lead-x", duration_s=1.0
        )
        return supervisor._record(  # noqa: SLF001 - the unit under test
            self.config, roles.mounts("supervisor", run_id=self.config.run_id), lead
        )

    def test_an_accepted_run_exits_zero(self) -> None:
        self.assertEqual(self._record(0), 0)

    def test_a_refused_run_keeps_its_code(self) -> None:
        self.assertEqual(self._record(2), 2)

    def test_a_stopped_run_keeps_its_code(self) -> None:
        self.assertEqual(self._record(3), 3)

    def test_any_other_failure_is_a_failure(self) -> None:
        self.assertEqual(self._record(1), 1)
        self.assertEqual(self._record(137), 1)

    def test_the_run_records_the_containers_and_the_mounts_it_used(self) -> None:
        self._record(0)
        recorded = json.loads((self.config.run_dir / supervisor.SUPERVISOR_FILE).read_text())
        self.assertEqual(recorded["containers"][0]["name"], "orchestra-lead-x")
        self.assertEqual(
            [mount["target"] for mount in recorded["mounts"]["lead"]],
            [mount.target for mount in roles.mounts("lead", run_id=self.config.run_id)],
        )

    def test_the_report_names_the_container_that_ran_it(self) -> None:
        # A person watching Docker Desktop and a person reading the report see the same thing.
        (self.config.run_dir / "report.md").write_text("# Run\n", encoding="utf-8")
        self._record(0)
        text = (self.config.run_dir / "report.md").read_text(encoding="utf-8")
        self.assertIn("## Containers", text)
        self.assertIn("orchestra-lead-x", text)


class LeadEntryPointTest(SupervisorTestBase):
    def test_the_lead_refuses_a_run_with_no_control_file(self) -> None:
        self.assertEqual(supervisor.run_lead(self.config), supervisor.EXIT_FAILED)

    def test_the_lead_reads_its_task_from_the_run_it_owns(self) -> None:
        supervisor.write_control(self.config, "audit the sample repo")
        with mock.patch("orchestra.agents.lead.Lead") as lead:
            lead.return_value.execute.return_value = {"status": "accepted"}
            code = supervisor.run_lead(self.config)
        self.assertEqual(code, 0)
        self.assertEqual(lead.call_args.args[1], "audit the sample repo")
        result = json.loads((self.config.run_dir / supervisor.RESULT_FILE).read_text())
        self.assertEqual(result["status"], "accepted")

    def test_a_stopped_lead_exits_three(self) -> None:
        from orchestra.agents.lead import RunStopped

        supervisor.write_control(self.config, "audit the sample repo")
        with mock.patch("orchestra.agents.lead.Lead") as lead:
            lead.return_value.execute.side_effect = RunStopped("stopped by signal 15")
            self.assertEqual(supervisor.run_lead(self.config), 3)


if __name__ == "__main__":
    unittest.main()
