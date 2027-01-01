"""One image per role, asserted from the Dockerfile and the compose file (#165).

The claim is that a container which *cannot* run the orchestrator is a stronger statement
than one that is told not to. That only holds if the agent package is genuinely absent from
the image, so these tests read the build recipe itself: every role has a stage, the stage
copies every module its entry point imports, and only the trigger stage carries the Docker
client.

CI has no PyYAML, so the compose file is read with line matching, like the other tests here.
"""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

DOCKERFILE = Path("docker/Dockerfile")
COMPOSE = Path("compose.yaml")
SOURCE = Path("src/orchestra")

#: The role each non-agent service must run, and the image it must name.
ROLE_IMAGES = {
    "scheduler": "orchestra-scheduler:local",
    "trigger": "orchestra-trigger:local",
    "modelrelay": "orchestra-relay:local",
    "webproxy": "orchestra-proxy:local",
    "pages": "orchestra-pages:local",
    "console": "orchestra-console:local",
    "store-identities": "orchestra-identities:local",
}
#: The services that are the agent runtime: they run the lead, a unit or the operator CLI.
AGENT_SERVICES = ("orchestra", "orchestra-llm", "orchestra-cli", "orchestra-llm-cli")


def stages(text: str) -> dict[str, str]:
    """The Dockerfile, split by stage name."""
    out: dict[str, list[str]] = {}
    current = ""
    for line in text.splitlines():
        match = re.match(r"^FROM\s+\S+\s+AS\s+(\w+)\s*$", line.strip(), re.IGNORECASE)
        if match:
            current = match.group(1)
            out[current] = [line]
            continue
        if current:
            out[current].append(line)
    return {name: "\n".join(lines) for name, lines in out.items()}


def service(text: str, name: str) -> str:
    """One top-level service's lines."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {name}:")
    out = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
            break
        out.append(line)
    return "\n".join(out)


def copied_modules(stage: str) -> set[str]:
    """Every module file a stage copies, as bare module names."""
    found: set[str] = set()
    for line in stage.splitlines():
        if "src/orchestra/" not in line:
            continue
        for match in re.finditer(r"src/orchestra/([A-Za-z_][\w]*)\.py", line):
            found.add(match.group(1))
    return found


def entry_point(stage: str) -> str:
    match = re.search(r'ENTRYPOINT \["python", "-m", "orchestra\.entrypoints\.(\w+)"\]', stage)
    if match is None:
        raise AssertionError("no per-role entry point")
    return match.group(1)


def closure(module: str) -> set[str]:
    """What a module imports from this package, followed transitively.

    ``module`` is dotted from the package root (``entrypoints.console``), and each relative
    import is resolved against the package of the file it sits in: an entry point's
    ``from ..web import serve`` is ``web``, not a path that does not exist.
    """
    seen: set[str] = set()
    todo = [module]
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        parts = name.split(".")
        path = SOURCE.joinpath(*parts[:-1], f"{parts[-1]}.py")
        package = parts[:-1]
        if not path.is_file():
            path = SOURCE.joinpath(*parts, "__init__.py")
            package = parts
        if not path.is_file():
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ImportFrom) or not node.level:
                continue
            base = package[: len(package) - node.level + 1]
            if node.module:
                todo.append(".".join([*base, node.module]))
            else:
                todo.extend(".".join([*base, alias.name]) for alias in node.names)
    return {name for name in seen if (SOURCE / f"{name}.py").is_file()}


class StageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = DOCKERFILE.read_text(encoding="utf-8")
        self.stages = stages(self.text)

    def test_every_role_has_its_own_stage_and_entry_point(self) -> None:
        for role in ROLE_IMAGES:
            stage = "relay" if role == "modelrelay" else role.replace("-", "")
            stage = {"storeidentities": "identities", "webproxy": "proxy"}.get(stage, stage)
            with self.subTest(role=role):
                self.assertIn(stage, self.stages)
                if role == "pages":
                    # A static file server: no Python of this project in the image at all.
                    self.assertIn('ENTRYPOINT ["python", "-m", "http.server"]', self.stages["pages"])
                    continue
                self.assertTrue((SOURCE / "entrypoints" / f"{entry_point(self.stages[stage])}.py").is_file())

    def test_the_agent_image_is_the_last_stage(self) -> None:
        # A plain `docker build` must keep producing the image the trigger starts
        # containers from: that is what every document tells a person to run.
        self.assertEqual(list(self.stages)[-1], "agent")
        self.assertIn('ENTRYPOINT ["python", "-m", "orchestra"]', self.stages["agent"])

    def test_only_the_trigger_carries_the_docker_client(self) -> None:
        carrying = [name for name, stage in self.stages.items() if "download.docker.com" in stage]
        self.assertEqual(carrying, ["trigger"])

    def test_the_console_stage_carries_no_agent_runtime(self) -> None:
        # The whole point: not "the console does not plan" but "the console cannot".
        stage = self.stages["console"]
        modules = copied_modules(stage)
        for forbidden in ("agents", "cli", "curation", "execution", "demo", "sandbox"):
            self.assertNotIn(forbidden, modules)
        self.assertFalse((SOURCE / "agents").is_dir() and "agents" in modules)
        self.assertIn("web", modules)
        self.assertIn("catalog", modules)

    def test_a_stage_copies_every_module_its_entry_point_imports(self) -> None:
        # A module the stage forgets is a container that starts and dies on an import
        # error, which reads like a broken deployment rather than a missing line.
        for role in ROLE_IMAGES:
            stage_name = {
                "scheduler": "scheduler",
                "trigger": "trigger",
                "modelrelay": "relay",
                "webproxy": "proxy",
                "console": "console",
                "store-identities": "identities",
            }.get(role)
            if stage_name is None:
                continue
            stage = self.stages[stage_name]
            copied = copied_modules(stage)
            needed = closure(f"entrypoints.{entry_point(stage)}")
            with self.subTest(role=role):
                self.assertEqual(sorted(needed - copied - {"__init__"}), [], f"{stage_name} misses modules")


class ComposeImageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = COMPOSE.read_text(encoding="utf-8")

    def test_each_role_names_its_own_image_and_build_target(self) -> None:
        for name, image in ROLE_IMAGES.items():
            block = service(self.text, name)
            with self.subTest(service=name):
                self.assertIn(f"image: {image}", block)
                self.assertIn("target:", block)

    def test_the_agent_services_share_the_agent_image_on_purpose(self) -> None:
        # Three services, one role: they run the lead, a unit or the operator CLI, and
        # the trigger's allowlist names this image. Sharing it here is the decision, not
        # an accident.
        for name in AGENT_SERVICES:
            block = service(self.text, name)
            with self.subTest(service=name):
                if "build:" in block:
                    self.assertIn("target: agent", block)

    def test_the_launcher_still_accepts_the_agent_image(self) -> None:
        from orchestra import launcher

        self.assertIn("orchestra-demo:local", launcher.IMAGE_ALLOWLIST)


if __name__ == "__main__":
    unittest.main()


class ConsoleImageTest(unittest.TestCase):
    """The console image carries every module the console imports (#368).

    A new module that `web.py` imports and the Dockerfile does not copy builds, tests and ships -
    and then the container answers "Empty reply from server" because the import fails at the first
    request. That is how `chat_markdown` reached CI.
    """

    def test_every_module_web_imports_is_copied_into_the_console_stage(self) -> None:
        import re as _re
        from pathlib import Path as _Path

        root = _Path(__file__).resolve().parent.parent
        web = (root / "src" / "orchestra" / "web.py").read_text(encoding="utf-8")
        imported = set(_re.findall(r"from \.(\w+) import", web))
        stage = stages((root / "docker" / "Dockerfile").read_text(encoding="utf-8"))["console"]
        for module in sorted(imported):
            with self.subTest(module=module):
                self.assertIn(f"src/orchestra/{module}.py", stage)
