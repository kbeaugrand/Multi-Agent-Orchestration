"""Every container's files and networks, in one place, asserted rather than described.

Kevin's requirement (#166): the orchestrator, the lead and every worker get only the files
they need for their execution. These tests hold that to something a reviewer can check:
the lists are in `orchestra.roles`, the launcher builds containers from them, and nothing
mounts the workspace root.
"""

from __future__ import annotations

import unittest
from pathlib import Path

from orchestra import roles


class RoleTableTest(unittest.TestCase):
    def test_a_role_is_named_for_every_container_a_run_uses(self) -> None:
        self.assertEqual(
            sorted(roles.ROLES), ["agent-writer", "curator", "lead", "skill", "supervisor", "unit"]
        )

    def test_no_agent_role_mounts_the_workspace_root(self) -> None:
        # The workspace root is what made "which files does this one need" unanswerable.
        # Since #186 there is no exception: the supervisor mounts the run tree too.
        for name in ("supervisor", "lead", "curator", "unit"):
            for mount in roles.mounts(name, run_id="run-0000000001", unit_id="unit-0001"):
                self.assertNotEqual(mount.target, "/workspace", name)
                if not (mount.queue or mount.inputs):
                    self.assertNotIn(mount.source, {"", "."}, name)

    def test_the_lead_gets_its_run_and_nothing_of_the_rest_of_the_checkout(self) -> None:
        targets = {
            mount.target
            for mount in roles.mounts("lead", run_id="run-0000000001")
        }
        self.assertIn("/workspace/runs/run-0000000001", targets)
        self.assertIn("/queue", targets)
        self.assertIn("/data", targets)
        # Not the workspace root, and not a sibling run: the lead owns one run.
        self.assertNotIn("/workspace", targets)
        self.assertNotIn("/workspace/runs", targets)

    def test_only_the_lead_can_write_what_the_person_owns(self) -> None:
        # The agent keeps these current (#179), so the lead writes them. A unit that could
        # rewrite them could rewrite how the agent speaks to the person it works for.
        lead = {mount.target: mount.mode for mount in roles.mounts("lead", run_id="run-0000000001")}
        self.assertEqual(lead["/workspace/profile"], "rw")
        unit = roles.mounts("unit", run_id="run-0000000001", unit_id="unit-0001")
        self.assertEqual([mount.target for mount in unit], ["/unit"])
        self.assertFalse(any("profile" in mount.source or "profile" in mount.target for mount in unit))

    def test_the_supervisor_mounts_the_run_tree_and_the_queue(self) -> None:
        # #186: the run tree, not the workspace root. The root is the trigger's alone, so no
        # container of a run - supervisor included - can write another run or the profile.
        prepared = roles.mounts("supervisor", run_id="run-0000000001")
        self.assertEqual(
            [(mount.target, mount.mode) for mount in prepared],
            [("/workspace/runs", "rw"), ("/workspace/state", "rw"), ("/queue", "rw")],
        )

    def test_a_unit_mounts_exactly_its_own_directory(self) -> None:
        prepared = roles.mounts("unit", run_id="run-0000000001", unit_id="unit-0001")
        self.assertEqual(len(prepared), 1)
        self.assertEqual(prepared[0].source, "runs/run-0000000001/exec/unit-0001")
        self.assertEqual(prepared[0].target, "/unit")
        self.assertEqual(prepared[0].mode, "rw")

    def test_a_role_may_join_only_the_networks_it_declares(self) -> None:
        self.assertEqual(roles.get("unit").networks, ("none", "store", "weblan"))
        self.assertIn("model", roles.get("lead").networks)
        self.assertIn("weblan", roles.get("lead").networks)
        self.assertEqual(roles.get("supervisor").networks, ("none",))

    def test_only_the_proxy_joins_the_network_with_a_route_out(self) -> None:
        """`webnet` is the one network that reaches the internet; nothing else may join it (#200)."""
        for name in roles.ROLES:
            self.assertNotIn("webnet", roles.get(name).networks, name)

    def test_a_network_is_named_the_way_the_deployment_names_it(self) -> None:
        environment = {roles.NETWORK_PREFIX_ENV: "multi-agent-orchestration"}
        self.assertEqual(
            roles.network_name("store", environment), "multi-agent-orchestration_storage"
        )
        self.assertEqual(roles.network_name("memory", environment), "multi-agent-orchestration_memory")
        self.assertEqual(roles.network_name("none", environment), "none")
        # Without a prefix the logical name is used as-is, which is what a bare `docker run`
        # on a development machine wants.
        self.assertEqual(roles.network_name("memory", {}), "memory")

    def test_the_queue_volume_is_required_rather_than_assumed(self) -> None:
        with self.assertRaises(roles.RoleError) as caught:
            roles.queue_volume({})
        self.assertIn(roles.QUEUE_VOLUME_ENV, str(caught.exception))
        self.assertEqual(roles.queue_volume({roles.QUEUE_VOLUME_ENV: "q"}), "q")

    def test_an_unknown_role_is_refused_by_name(self) -> None:
        with self.assertRaises(roles.RoleError) as caught:
            roles.get("worker")
        self.assertIn("worker", str(caught.exception))

    def test_every_writable_mount_is_the_ones_the_role_writes(self) -> None:
        # A read-only mount that should be writable fails the container at its first write;
        # a writable one that should be read-only hands it a way to change the inputs.
        lead = {mount.target: mount.mode for mount in roles.mounts("lead", run_id="run-0000000001")}
        self.assertEqual(lead["/data"], "ro")
        self.assertEqual(lead["/workspace/runs/run-0000000001"], "rw")


class PrepareWorkspaceTest(unittest.TestCase):
    def test_it_creates_every_directory_a_service_mounts(self) -> None:
        # #186: a service mounts a subdirectory of the volume when it is created, and Docker
        # refuses a subpath that does not exist. The trigger prepares them all, at startup.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            created = roles.prepare_workspace(root)
            self.assertEqual(sorted(path.name for path in created), sorted(roles.WORKSPACE_SCAFFOLDING))
            for path in created:
                self.assertTrue(path.is_dir())
                self.assertEqual(path.stat().st_mode & 0o777, 0o777)
            # Idempotent: a restart finds them there and creates nothing.
            self.assertEqual(roles.prepare_workspace(root), [])


class ScaffoldingTest(unittest.TestCase):
    """An existing workspace must still start a run after an image adds a mount (#182)."""

    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_a_missing_workspace_directory_is_created_for_the_role(self) -> None:
        # The workspace of someone who upgraded: everything exists except the new directory.
        for name in ("runs", "chats", "skills", "memory", "mcp", "requests", "outcomes", "state"):
            (self.workspace / name).mkdir()
        # The supervisor owns the run directory; this test is about the scaffolding only.
        (self.workspace / "runs" / "run-0000000001").mkdir()
        prepared = roles.mounts("lead", run_id="run-0000000001")
        created = roles.ensure_scaffolding(prepared, self.workspace)
        self.assertEqual([path.name for path in created], ["profile"])
        self.assertTrue((self.workspace / "profile").is_dir())
        self.assertEqual((self.workspace / "profile").stat().st_mode & 0o777, 0o777)
        roles.require_sources(prepared, self.workspace)

    def test_a_missing_run_directory_is_still_refused(self) -> None:
        # The rule this must not weaken: the trigger does not create another container's run.
        prepared = roles.mounts("lead", run_id="run-0000000001")
        created = roles.ensure_scaffolding(prepared, self.workspace)
        self.assertNotIn("run-0000000001", [path.name for path in created])
        with self.assertRaises(roles.RoleError) as ctx:
            roles.require_sources(prepared, self.workspace)
        self.assertIn("does not exist", str(ctx.exception))


class PrepareTest(unittest.TestCase):
    def test_a_missing_bind_source_is_created_before_the_container_starts(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            roles.prepare("lead", workspace=workspace, run_id="run-0000000001")
            for relative in ("runs/run-0000000001", "chats", "skills", "memory", "mcp", "profile"):
                self.assertTrue((workspace / relative).is_dir(), relative)
            # A file mount is a file: Docker would otherwise create a directory there.
            self.assertTrue((workspace / "state").is_dir())

    def test_a_writable_mount_lets_the_container_s_uid_write(self) -> None:
        # The preparer is root without CAP_CHOWN, so a chown would fail silently and the
        # container would die on its first write. The mode is what makes it writable.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            roles.prepare("lead", workspace=workspace, run_id="run-0000000001")
            for relative in ("runs/run-0000000001", "chats", "skills", "memory", "mcp"):
                mode = (workspace / relative).stat().st_mode & 0o777
                self.assertEqual(mode, 0o777, relative)
            self.assertEqual((workspace / "state").stat().st_mode & 0o777, 0o777)


if __name__ == "__main__":
    unittest.main()
