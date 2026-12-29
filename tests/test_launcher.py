"""The launcher refuses what would undo the isolation, before anything runs."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from orchestra.launcher import (
    ContainerRequest,
    LaunchRefused,
    docker_args,
    validate,
)


class LauncherTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.workspace = root / "workspace"
        self.store = self.workspace / "store"
        self.store.mkdir(parents=True)
        self.unit = self.workspace / "runs" / "exec" / "u1"
        self.unit.mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def request(self, **overrides: object) -> ContainerRequest:
        base = {
            "unit_id": "u1",
            "image": "python:3.12-slim",
            "argv": ["python", "-I", "-S", "main.py"],
        }
        base.update(overrides)
        return ContainerRequest(**base)  # type: ignore[arg-type]

    def test_a_plain_request_is_accepted(self) -> None:
        validate(self.request(), workspace=self.workspace, store=self.store)

    def test_an_image_outside_the_allowlist_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(self.request(image="alpine:latest"), workspace=self.workspace, store=self.store)

    def test_a_crafted_unit_id_is_refused(self) -> None:
        for bad in ("../../etc", "a/b", "", "x" * 65):
            with self.assertRaises(LaunchRefused):
                validate(self.request(unit_id=bad), workspace=self.workspace, store=self.store)

    def test_flags_in_argv_are_refused(self) -> None:
        for argv in (
            ["python", "--privileged"],
            ["python", "-v", "/:/host"],
            ["python", "--network=host"],
            ["python", "--mount=type=bind,src=/"],
        ):
            with self.assertRaises(LaunchRefused):
                validate(self.request(argv=argv), workspace=self.workspace, store=self.store)

    def test_a_network_outside_the_allowlist_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(self.request(network="host"), workspace=self.workspace, store=self.store)

    def test_an_out_of_range_timeout_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(self.request(timeout_s=0), workspace=self.workspace, store=self.store)
        with self.assertRaises(LaunchRefused):
            validate(self.request(timeout_s=10_000), workspace=self.workspace, store=self.store)

    def test_a_bad_environment_name_is_refused(self) -> None:
        with self.assertRaises(LaunchRefused):
            validate(
                self.request(env={"lowercase": "x"}), workspace=self.workspace, store=self.store
            )

    def test_the_built_args_keep_every_restriction(self) -> None:
        args = docker_args(self.request(), workspace=self.workspace, unit_dir=self.unit, name="c1")
        joined = " ".join(args)
        for expected in ("--rm", "--read-only", "--cap-drop ALL", "--network none", "--pids-limit"):
            self.assertIn(expected, joined)
        self.assertNotIn("--privileged", joined)
        self.assertNotIn("/var/run/docker.sock", joined)
        image_at = args.index("python:3.12-slim")
        self.assertEqual(args[image_at + 1 : image_at + 3], ["python", "-I"])
        self.assertIn(f"{self.unit}:/unit:rw", joined)

    def test_the_store_is_never_mounted(self) -> None:
        args = docker_args(self.request(), workspace=self.workspace, unit_dir=self.unit, name="c1")
        self.assertNotIn(str(self.store), " ".join(args))


if __name__ == "__main__":
    unittest.main()
