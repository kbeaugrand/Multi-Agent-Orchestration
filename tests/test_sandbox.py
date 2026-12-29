import tempfile
import unittest
from pathlib import Path

from orchestra.sandbox import PathEscape, QuotaExceeded, Sandbox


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
