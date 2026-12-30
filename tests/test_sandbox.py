import tempfile
import unittest
from pathlib import Path

from orchestra.sandbox import PathEscape, QuotaExceeded, Sandbox, open_sandbox
from orchestra.shared_store import SharedStoreUnavailable


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.inputs = root / "inputs"
        self.workspace.mkdir()
        self.inputs.mkdir()
        (self.inputs / "module.py").write_text("x = 1\n", encoding="utf-8")
        self.sandbox = Sandbox(self.workspace, self.inputs, 1024)

    def tearDown(self):
        self._tmp.cleanup()

    def test_writes_inside_the_workspace(self):
        path = self.sandbox.write_text("runs/run-1/out.json", "{}")
        self.assertTrue(path.is_file())
        self.assertEqual(self.sandbox.read_text("runs/run-1/out.json"), "{}")

    def test_relative_escape_is_refused(self):
        with self.assertRaises(PathEscape):
            self.sandbox.wpath("../escape.txt")

    def test_the_root_can_be_listed_but_not_escaped(self):
        for relative in (".", "", "./"):
            with self.subTest(relative=relative):
                self.assertEqual(self.sandbox.listdir(relative, where="inputs"), ["module.py"])
        for relative in ("..", "./.."):
            with self.subTest(relative=relative), self.assertRaises(PathEscape):
                self.sandbox.listdir(relative, where="inputs")
        with self.assertRaises(PathEscape):
            self.sandbox.write_text(".", "x")

    def test_absolute_path_is_refused(self):
        with self.assertRaises(PathEscape):
            self.sandbox.wpath("/etc/passwd")

    def test_nul_byte_is_refused(self):
        with self.assertRaises(PathEscape):
            self.sandbox.wpath("runs/a\x00b")

    def test_symlink_escape_is_refused(self):
        (self.workspace / "link").symlink_to("/etc")
        with self.assertRaises(PathEscape):
            self.sandbox.wpath("link/passwd")

    def test_inputs_are_read_only(self):
        self.assertEqual(self.sandbox.read_text("module.py", where="inputs"), "x = 1\n")
        with self.assertRaises(PathEscape):
            self.sandbox.ipath("../workspace/out.txt")

    def test_quota_is_enforced(self):
        with self.assertRaises(QuotaExceeded):
            self.sandbox.write_text("runs/big.txt", "x" * 2048)

    def test_write_is_atomic(self):
        self.sandbox.write_text("runs/atomic.txt", "one")
        self.sandbox.write_text("runs/atomic.txt", "two")
        self.assertEqual(self.sandbox.read_text("runs/atomic.txt"), "two")
        self.assertFalse((self.workspace / "runs" / "atomic.txt.tmp").exists())

    def test_relative_path_helper(self):
        path = self.sandbox.write_text("runs/x/y.txt", "y")
        self.assertEqual(self.sandbox.relative(path), "runs/x/y.txt")


if __name__ == "__main__":
    unittest.main()


class SharedAreaTests(unittest.TestCase):
    """A path under the run's shared area is read and written in the store, not on the mount."""

    def sandbox(self, store):
        import tempfile
        from pathlib import Path

        from orchestra.sandbox import Sandbox

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        workspace, inputs = root / "workspace", root / "inputs"
        workspace.mkdir()
        inputs.mkdir()
        return Sandbox(workspace, inputs, 1_000_000, store=store)

    class Store:
        run_id = "run-1"

        def __init__(self):
            self.objects = {}

        def write(self, relative, data):
            self.objects[relative] = data

        def read(self, relative):
            if relative not in self.objects:
                from orchestra.publish import PublishError

                raise PublishError(f"the store refused GET runs/run-1/shared/{relative}: HTTP 404")
            return self.objects[relative]

        def exists(self, relative):
            return relative in self.objects

    def test_a_shared_write_lands_in_the_store_and_not_on_the_mount(self):
        store = self.Store()
        sandbox = self.sandbox(store)
        sandbox.write_text("runs/run-1/shared/notes/a.md", "# a")
        self.assertEqual(store.objects, {"notes/a.md": b"# a"})
        self.assertFalse((sandbox.workspace_root / "runs/run-1/shared/notes/a.md").exists())

    def test_a_shared_read_comes_from_the_store(self):
        store = self.Store()
        sandbox = self.sandbox(store)
        store.objects["notes/a.md"] = b"# from the store"
        self.assertEqual(sandbox.read_text("runs/run-1/shared/notes/a.md"), "# from the store")
        self.assertTrue(sandbox.exists("runs/run-1/shared/notes/a.md"))

    def test_a_path_outside_the_shared_area_keeps_using_the_mount(self):
        store = self.Store()
        sandbox = self.sandbox(store)
        sandbox.write_text("runs/run-1/artifacts/local.md", "local")
        self.assertEqual(store.objects, {})
        self.assertEqual((sandbox.workspace_root / "runs/run-1/artifacts/local.md").read_text(), "local")

    def test_another_runs_shared_area_is_not_shared(self):
        store = self.Store()
        sandbox = self.sandbox(store)
        sandbox.write_text("runs/run-2/shared/x.md", "not mine")
        self.assertEqual(store.objects, {})
class OpenSandboxTests(unittest.TestCase):
    """One factory decides where the shared area lives, so no caller carries a branch."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.inputs = root / "inputs"
        self.workspace.mkdir()
        self.inputs.mkdir()
        self.store_env = {
            "ORCH_SHARED_STORE": "1",
            "ORCH_RUN_ID": "run-1",
            "ORCH_S3_URL": "http://store:8333",
            "ORCH_S3_ACCESS_KEY": "access",
            "ORCH_S3_SECRET_KEY": "secret",
            "ORCH_S3_BUCKET": "pages",
        }

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_without_the_switch_the_sandbox_is_the_local_one(self) -> None:
        sandbox = open_sandbox(self.workspace, self.inputs, 1024, env={})
        self.assertIsNone(sandbox.store)

    def test_the_switch_without_a_run_id_is_a_named_failure(self) -> None:
        # A store that is asked for but incomplete must not fall back to the local directory:
        # the artefacts would land where no other container looks.
        with self.assertRaises(SharedStoreUnavailable) as caught:
            open_sandbox(self.workspace, self.inputs, 1024, env={"ORCH_SHARED_STORE": "1"})
        self.assertIn("ORCH_RUN_ID", str(caught.exception))

    def test_the_switch_without_a_store_is_a_named_failure(self) -> None:
        with self.assertRaises(SharedStoreUnavailable) as caught:
            open_sandbox(self.workspace, self.inputs, 1024,
                         env={"ORCH_SHARED_STORE": "1", "ORCH_RUN_ID": "run-1"})
        self.assertIn("ORCH_S3_URL", str(caught.exception))

    def test_with_a_store_the_shared_area_is_the_store(self) -> None:
        sandbox = open_sandbox(self.workspace, self.inputs, 1024, env=self.store_env)
        self.assertIsNotNone(sandbox.store)
        assert sandbox.store is not None
        self.assertEqual(sandbox.store.run_id, "run-1")
        # Paths outside the shared area keep their local meaning.
        self.assertEqual(sandbox._shared("runs/run-1/report.md"), None)
        self.assertEqual(sandbox._shared("runs/run-1/shared/notes.md"), "notes.md")
