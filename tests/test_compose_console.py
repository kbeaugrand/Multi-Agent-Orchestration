"""The console service: the one container that publishes a port, and its limits.

This file exists because the repository used to claim that no container published a
port. That claim is now false, so what replaces it has to be asserted rather than
described: the binding is on the loopback interface, the workspace is read-only, and
the container holds nothing that would let it change a run.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path


def block(text: str, name: str) -> str:
    """One top-level service's lines, without a YAML parser (CI has no PyYAML)."""
    lines = text.splitlines()
    start = next(index for index, line in enumerate(lines) if line == f"  {name}:")
    out = [lines[start]]
    for line in lines[start + 1 :]:
        if line.strip() and not line.startswith("    ") and not line.startswith("  #"):
            break
        out.append(line)
    return "\n".join(out)


class ConsoleServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.console = block(self.text, "console")

    def test_it_serves_the_workspace_on_the_console_port(self) -> None:
        # The console has its own entry point now (#165): the port is the command, and
        # `serve` is what the image's entrypoint module does.
        self.assertIn('command: ["--host", "0.0.0.0", "--port", "8080"]', self.console)
        self.assertIn("target: console", self.console)
        self.assertIn("- ./data:/data:ro", self.console)

    def test_the_workspace_mount_is_writable_for_one_reason(self) -> None:
        # Not `:ro`: the catalog is a WAL database and SQLite needs a shared-memory
        # file next to it, which a read-only mount refuses ("unable to open database
        # file"). The process still opens the catalog read-only, and the reason is
        # written at the mount rather than left to be guessed.
        # #186: the console reads the runs and opens the catalog; it gets those two
        # subdirectories, never the workspace root.
        self.assertNotIn("target: /workspace\n", self.console)
        self.assertIn("subpath: runs", self.console)
        self.assertIn("subpath: state", self.console)
        self.assertNotIn("./workspace", self.console)
        self.assertIn("WAL", self.console)

    def test_the_port_is_bound_to_the_loopback_interface(self) -> None:
        self.assertIn('"127.0.0.1:${ORCH_CONSOLE_PORT:-8080}:8080"', self.console)
        # A bare "8080:8080" would listen on every interface.
        self.assertNotIn('\n      - "8080:8080"', self.console)

    def test_it_holds_nothing_that_could_change_a_run(self) -> None:
        self.assertNotIn("docker.sock", self.console)
        for volume in ("queue:", "schedule:", "fired:"):
            self.assertNotIn(volume, self.console)
        self.assertIn("read_only: true", self.console)
        self.assertIn("      - ALL\n", self.console)
        self.assertIn("no-new-privileges:true", self.console)

    def test_it_joins_no_agent_network(self) -> None:
        self.assertIn("- console\n", self.console)
        for network in ("model", "modelegress", "weblan", "webnet"):
            self.assertNotIn(f"- {network}\n", self.console)

    def test_it_is_in_the_default_profile(self) -> None:
        # No `profiles:` key: `docker compose up` must start it.
        self.assertNotIn("profiles:", self.console)

    def test_the_console_network_exists_and_only_it_is_used(self) -> None:
        self.assertIn("  console:\n    driver: bridge", self.text)
        self.assertEqual(self.text.count("- console\n"), 1)


class DockerUpTargetTest(unittest.TestCase):
    def test_make_docker_up_starts_the_stack_and_prints_the_url(self) -> None:
        printed = subprocess.run(
            ["make", "-n", "docker-up"], capture_output=True, text=True, check=True
        ).stdout
        self.assertIn("docker compose up -d --build", printed)
        self.assertIn("127.0.0.1", printed)

    def test_the_old_claim_is_gone(self) -> None:
        # The repository said no container published a port. It does now, and the
        # docs must not keep saying otherwise.
        for path in ("README.md", "Makefile", "docs/security-model.md", "docs/operations.md"):
            text = Path(path).read_text(encoding="utf-8")
            self.assertNotIn("publishes no port", text, path)
            self.assertNotIn("no port can be published", text, path)

    def test_ci_starts_it_and_asks_for_the_catalog_page(self) -> None:
        # A compose file that is only asserted from text is not proven to serve
        # anything: the container job starts the service and reads the page.
        workflow = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn("the console serves the workspace on the loopback port", workflow)
        self.assertIn("docker compose up -d console", workflow)
        self.assertIn("127.0.0.1:8080", workflow)


if __name__ == "__main__":
    unittest.main()


class MemoryWiringTest(unittest.TestCase):
    """Every path a person can run must reach the memory database, not a file."""

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_llm_profile_reaches_the_memory_database(self) -> None:
        llm = block(self.text, "orchestra-llm")
        self.assertIn("- memory", llm)
        self.assertIn("ORCH_NEO4J_URL: http://neo4j:7474", llm)
        self.assertIn("ORCH_NEO4J_PASSWORD:", llm)

    def test_the_console_reaches_the_memory_database(self) -> None:
        console = block(self.text, "console")
        self.assertIn("- memory", console)
        self.assertIn("ORCH_NEO4J_URL: http://neo4j:7474", console)

    def test_the_default_service_still_reaches_it(self) -> None:
        orchestra = block(self.text, "orchestra")
        # It also joins `secrets` for the vault, whose only other member is OpenBao:
        # two reachable peers on two internal networks, and nothing else.
        self.assertIn("networks: [memory, secrets, storage]", orchestra)
        self.assertIn("ORCH_NEO4J_URL: http://neo4j:7474", orchestra)

    def test_semantic_memory_reaches_the_vector_api_with_its_own_credential(self) -> None:
        # The review used to be a service here; it is a container the trigger starts now
        # (#171), so its store network is in the role table rather than in this file.
        llm = block(self.text, "orchestra-llm")
        self.assertIn("storage", llm)
        self.assertIn("seaweedfs: {condition: service_started, required: false}", llm)
        from orchestra import roles

        self.assertIn("storage", roles.get("curator").networks)
        llm = block(self.text, "orchestra-llm")
        self.assertIn('ORCH_VECTOR_URL: "http://seaweedfs:8333"', llm)
        self.assertIn("ORCH_VECTOR_ACCESS_KEY: ${ORCH_S3_MEMORY_ACCESS_KEY:-}", llm)
        # The page credentials are never what the model container holds.
        self.assertNotIn("ORCH_S3_ACCESS_KEY", llm)
        self.assertNotIn("ORCH_S3_CONSOLE", llm)

    def test_the_identities_job_and_the_store_can_use_a_volume_the_store_created(self) -> None:
        for name in ("store-identities", "seaweedfs"):
            with self.subTest(service=name):
                self.assertIn("DAC_OVERRIDE", block(self.text, name))
        self.assertIn("-s3.config=/etc/seaweedfs/s3-identities.json", block(self.text, "seaweedfs"))

    def test_the_vault_keeps_its_store_and_unseals_itself(self) -> None:
        # Persistent store in a volume, and an entrypoint that initialises and unseals it, so
        # a person fills .env and starts the stack. The unseal key lives in its own volume.
        openbao = block(self.text, "openbao")
        self.assertIn("openbao:/openbao/data", openbao)
        self.assertIn("openbao-keys:/openbao/keyring", openbao)
        self.assertIn("openbao-entrypoint.sh", openbao)
        self.assertNotIn("-dev", openbao)
        self.assertIn("./docker/openbao.hcl:/openbao/config/openbao.hcl:ro", openbao)
        self.assertIn("./docker/openbao-policy.hcl:/openbao/config/openbao-policy.hcl:ro", openbao)

    def test_only_the_vault_mounts_the_key_volume(self) -> None:
        # Anyone who can read the key volume can open the vault, so no other service gets it.
        mounts = [
            line.strip()
            for line in self.text.splitlines()
            if line.strip().startswith("- openbao-keys:")
        ]
        self.assertEqual(mounts, ["- openbao-keys:/openbao/keyring"])
        openbao = block(self.text, "openbao")
        self.assertIn("- openbao-keys:/openbao/keyring", openbao)

    def test_the_console_never_gets_vault_credentials(self) -> None:
        # It never reads a secret, and the application token can now write.
        console = block(self.text, "console")
        self.assertNotIn("ORCH_VAULT_TOKEN", console)
        self.assertNotIn("ORCH_VAULT_URL", console)
        self.assertNotIn("- secrets", console)

    def test_the_entrypoint_script_keeps_lf_endings(self) -> None:
        script = Path("docker/openbao-entrypoint.sh").read_bytes()
        self.assertNotIn(b"\r", script, "a CRLF script fails on \\r in the first line")
        attributes = Path(".gitattributes").read_text(encoding="utf-8")
        self.assertIn("*.sh text eol=lf", attributes)

    def test_the_vault_holds_no_secret_of_its_own(self) -> None:
        # No root token, no unseal key, no literal: the stack holds a least-privilege token
        # in .env and nothing else.
        openbao = block(self.text, "openbao")
        self.assertNotIn("BAO_DEV_ROOT_TOKEN_ID", openbao)
        self.assertNotIn("ci-vault-token", self.text)
        policy = Path("docker/openbao-policy.hcl").read_text(encoding="utf-8")
        self.assertIn('path "secret/data/ORCH_*"', policy)
        # Read and write on the application's own secrets: the stack seeds what it reads.
        self.assertIn('capabilities = ["create", "update", "read"]', policy)
        # `vault ls` lists names under the mount: list on the directory, never a value.
        self.assertIn('path "secret/metadata/"', policy)
        self.assertNotIn("sudo", policy)
        self.assertNotIn("sys/policies", policy)
        self.assertNotIn("auth/token", policy)

    def test_the_readme_calls_the_seed_optional_and_names_the_fallback(self) -> None:
        # One token in .env does the whole job, including seeding, and the vault needs no
        # manual init or unseal. The README must not tell anyone otherwise - and it must not
        # present the seed as required either: the client falls back to .env, and the value
        # cannot leave .env while the database container is configured from it.
        readme = Path("README.md").read_text(encoding="utf-8")
        seeding = readme[readme.index("Optional, and worth understanding"):]
        seeding = seeding[: seeding.index("**What this costs, plainly**")]
        self.assertNotIn("<root token>", seeding)
        self.assertIn("vault put ORCH_NEO4J_PASSWORD --from-env", seeding)
        self.assertIn("Skip it and the stack still works", seeding)
        self.assertIn("vault: could not read", seeding)
        self.assertIn("NEO4J_AUTH", seeding)
        vault = readme[readme.index("## The vault:"): readme.index("## Quickstart")]
        self.assertIn("docker compose up -d openbao", vault)
        self.assertNotIn("bao operator init", vault)
        self.assertNotIn("bao operator unseal", vault)
        self.assertNotIn("vault setup", vault)

    def test_the_network_is_internal_and_the_database_has_no_host_port(self) -> None:
        self.assertIn("memory:\n    driver: bridge\n    internal: true", self.text)
        neo4j = block(self.text, "neo4j")
        self.assertNotIn("ports:", neo4j)

    def test_chat_start_brings_the_database_and_the_vault_up_with_the_rest(self) -> None:
        # One command, or a person has to know to start a database and a vault first -
        # and the README does not say so.
        cli = Path("src/orchestra/cli.py").read_text(encoding="utf-8")
        self.assertIn('"up", "-d", "neo4j", "openbao", "trigger", "scheduler", "console", "webproxy"', cli)


class VaultProfileTests(unittest.TestCase):
    """Both profiles are the same application: secrets come from the vault in both."""

    def test_every_orchestrator_profile_carries_the_vault(self):
        text = Path("compose.yaml").read_text(encoding="utf-8")
        for name in ("orchestra", "orchestra-llm"):
            with self.subTest(profile=name):
                service = block(text, name)
                self.assertIn("ORCH_VAULT_URL", service)
                self.assertIn("ORCH_VAULT_TOKEN", service)
                self.assertIn("secrets", service)

    def test_the_llm_profile_starts_the_vault_it_needs(self):
        text = Path("compose.yaml").read_text(encoding="utf-8")
        # depends_on is a map so that the store can be optional next to the required vault.
        self.assertIn("      openbao: {condition: service_started}", block(text, "orchestra-llm"))


class QuickstartTests(unittest.TestCase):
    """The README is the first thing a person follows: it must ask for what compose requires."""

    def test_the_quickstart_names_every_variable_compose_requires(self):
        import re

        compose = Path("compose.yaml").read_text(encoding="utf-8")
        readme = Path("README.md").read_text(encoding="utf-8")
        quickstart = readme[readme.index("## Quickstart"):]
        quickstart = quickstart[: quickstart.index("## Isolation")]
        required = sorted(set(re.findall(r"\$\{(ORCH_[A-Z0-9_]+):\?", compose)))
        missing = [name for name in required if name not in quickstart]
        self.assertEqual(missing, [], f"the quickstart never mentions: {missing}")

    def test_the_readme_does_not_describe_a_dev_mode_or_a_root_token_in_env(self):
        readme = Path("README.md").read_text(encoding="utf-8")
        self.assertNotIn("In dev mode it is the", readme)
        quickstart = readme[readme.index("## Quickstart"):]
        quickstart = quickstart[: quickstart.index("## Isolation")]
        # "it is not a root token" is the sentence that corrects the old advice; what must
        # not come back is telling someone to put one in .env.
        self.assertNotIn("it is the\n#                       root token", quickstart)
        self.assertNotIn("In dev mode", quickstart)
#: The variables a person must fill themselves. Named one by one: a rule on the name would
#: catch ORCH_LLM_MAX_TOKENS, which is a number, and miss a secret named something else.
SECRET_NAMES = {
    "ORCH_NEO4J_PASSWORD",
    "ORCH_VAULT_TOKEN",
    "ORCH_S3_ACCESS_KEY",
    "ORCH_S3_SECRET_KEY",
    "ORCH_S3_CONSOLE_ACCESS_KEY",
    "ORCH_S3_CONSOLE_SECRET_KEY",
    "ORCH_API_KEY",
}


class EnvironmentExampleTests(unittest.TestCase):
    """Every variable compose refuses to start without must be in the example file.

    A person's first morning with this stack is `cp .env.example .env` and one command. A
    variable required by `${VAR:?...}` and missing from the example turns that into a refusal
    they have to debug, which is the opposite of what the example is for.
    """

    def test_every_variable_compose_requires_is_in_the_example(self):
        import re

        compose = Path("compose.yaml").read_text(encoding="utf-8")
        example = Path(".env.example").read_text(encoding="utf-8")
        required = sorted(set(re.findall(r"\$\{(ORCH_[A-Z0-9_]+):\?", compose)))
        self.assertTrue(required, "no required variable found: the scan broke, not the file")
        named = set(re.findall(r"^(ORCH_[A-Z0-9_]+)=", example, flags=re.MULTILINE))
        missing = [name for name in required if name not in named]
        self.assertEqual(missing, [], f"compose requires these and .env.example omits them: {missing}")

    def test_the_example_carries_no_value_that_looks_like_a_secret(self):

        example = Path(".env.example").read_text(encoding="utf-8")
        for line in example.splitlines():
            if not line or line.lstrip().startswith("#") or "=" not in line:
                continue
            name, _, value = line.partition("=")
            if name not in SECRET_NAMES:
                continue
            self.assertTrue(
                value == "" or "changeme" in value.lower(),
                f"{name} carries a value in the example: a person would copy it as if it were a secret",
            )


class VaultVolumeOwnershipTests(unittest.TestCase):
    """The vault owns its volumes, and asks for nothing more than the right to.

    On Docker Desktop the named volumes are not owned by root as the container sees it, and
    this container drops every capability, so root without DAC_OVERRIDE cannot write a
    directory owned by someone else: pebbledb answered "open /openbao/data/LOCK: permission
    denied" and the vault never started.
    """

    def test_the_entrypoint_takes_ownership_of_both_volumes(self) -> None:
        script = (Path(__file__).resolve().parents[1] / "docker" / "openbao-entrypoint.sh").read_text()
        line = [row for row in script.splitlines() if row.startswith("chown -R 0:0")]
        self.assertEqual(len(line), 1, "the entrypoint no longer takes ownership of its volumes")
        self.assertIn("/openbao/data", line[0])
        self.assertIn("KEYS_DIR", line[0])
        # Best effort: a host where the volumes are already root-owned must not fail here.
        self.assertTrue(line[0].rstrip().endswith("|| true"), line[0])

    def test_the_container_is_granted_chown_and_not_dac_override(self) -> None:
        compose = Path("compose.yaml").read_text(encoding="utf-8")
        block = compose[compose.index("\n  openbao:"):]
        block = block[: block.index("\n  console:")]
        self.assertIn("- CHOWN", block)
        self.assertNotIn("DAC_OVERRIDE", block)
        self.assertIn("- IPC_LOCK", block)


class VaultEntrypointTests(unittest.TestCase):
    """The entrypoint reads its own key file: that parse is a bug this repository has had."""

    def test_the_key_is_read_from_a_pretty_printed_init_file(self) -> None:
        script = Path(__file__).resolve().parents[1] / "docker" / "openbao-entrypoint.sh"
        lines = [
            line for line in script.read_text().splitlines()
            if line.startswith("flat=") or "root_token=$(printf" in line or "unseal_key=$(printf" in line
        ]
        self.assertEqual(len(lines), 3, "the extraction block moved; update this test with it")
        with tempfile.TemporaryDirectory() as tmp:
            init = Path(tmp) / "init.json"
            init.write_text(json.dumps({
                "unseal_keys_b64": ["abc123def456"],
                "unseal_shares": 1,
                "unseal_threshold": 1,
                "root_token": "hvs.ROOTTOKEN",
            }, indent=2))
            command = "\n".join([
                "set -eu",
                f"INIT_FILE={init}",
                *lines,
                'printf "%s|%s" "$root_token" "$unseal_key"',
            ])
            result = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            # A key on its own line inside the array: matching the field and the value on one
            # line read it as absent and stopped the vault on a file that was perfectly good.
            self.assertEqual(result.stdout, "hvs.ROOTTOKEN|abc123def456")


class ConsolePriceTest(unittest.TestCase):
    """The analytics page reads one optional variable, and compose has to hand it over.

    A variable the page documents but the container never receives is the failure this test
    exists to catch: the person sets `ORCH_MODEL_PRICES` in `.env`, and the page keeps saying
    cost is not configured.
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.console = block(self.text, "console")

    def test_the_console_receives_the_price_table(self) -> None:
        self.assertIn('ORCH_MODEL_PRICES: "${ORCH_MODEL_PRICES:-}"', self.console)
        # Optional, so it must never be the `:?` form: compose interpolates the whole file,
        # and a required variable there stops the stack for everyone who does not set it.
        self.assertNotIn("ORCH_MODEL_PRICES:?}", self.text)

    def test_the_example_offers_it(self) -> None:
        example = Path(".env.example").read_text(encoding="utf-8")
        self.assertIn("ORCH_MODEL_PRICES=", example)

    def test_the_page_reads_the_same_name(self) -> None:
        from orchestra.console_stats import PRICES_ENV

        self.assertEqual(PRICES_ENV, "ORCH_MODEL_PRICES")


class WorkspaceInitRepairTest(unittest.TestCase):
    """A catalogue a root process created is repaired at startup (#245).

    The lead runs as the agent uid and writes the catalogue. When something running as root
    opened it first, the file belongs to root and mode 0600, and the lead fails with "unable to
    open database file" on its next start. `CAP_CHOWN` is dropped, so a mode is the only repair
    available - and it must only ever touch files root owns.
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.init = block(self.text, "workspace-init")

    def test_the_repair_runs_at_startup(self) -> None:
        self.assertIn("/workspace/state/catalog.sqlite", self.init)
        self.assertIn('stat -c %u', self.init)
        self.assertIn('"$(stat -c %u "$f")" = "0"', self.init)
        self.assertIn("chmod 0666", self.init)

    def test_it_leaves_a_catalogue_the_agent_owns_alone(self) -> None:
        # The mode is only changed when the owner is root: a catalogue the lead owns keeps its
        # 0600, which is what makes it the lead's.
        self.assertIn('if [ "$(stat -c %u "$f")" = "0" ]; then chmod 0666 "$f"; fi', self.init)
        self.assertNotIn("chmod 0666 /workspace/state/catalog.sqlite\n", self.init)

    def test_the_documented_repair_matches_the_one_that_runs(self) -> None:
        operations = Path("docs/operations.md").read_text(encoding="utf-8")
        self.assertIn("chmod 0666 /workspace/state/catalog.sqlite*", operations)
        self.assertIn("A catalogue another uid owns", operations)


class StartRunServiceTest(unittest.TestCase):
    """The service that turns a task into a run, and the inbox the console may write (#243)."""

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_run_supervisor_runs_the_loop_with_the_supervisor_identity(self) -> None:
        service = block(self.text, "run-supervisor")
        # `entrypoint`, not `command`: the image's entrypoint is `python -m orchestra`, and a
        # command is appended to it - the container then exits 2 with "invalid choice: 'python'"
        # (#260). This assertion used to hold the broken form.
        self.assertIn('entrypoint: ["python", "-m", "orchestra.entrypoints.console_runs"]', service)
        self.assertIn("<<: *orchestra", service)  # the same image, mounts and credentials
        # It used to be demo-only, and the console - which is in the default stack - then wrote
        # tasks nobody consumed: the person typed, and no run started (#395).
        self.assertNotIn("profiles:", service)
        self.assertIn("<<: *demo-environment", service)

    def test_the_console_writes_the_inbox_and_nothing_else_in_the_queue(self) -> None:
        console = block(self.text, "console")
        # The queue itself stays read-only: the console writes tasks, not results or secrets.
        self.assertIn("target: /queue\n        read_only: true", console)
        self.assertIn("source: runtasks", console)
        self.assertIn("target: /tasks", console)
        # Not a subpath of the read-only queue mount: a writable volume nested inside a
        # read-only one is the kind of mount that works until it does not.
        self.assertNotIn("target: /queue/tasks", console)
        self.assertIn("ORCH_CONSOLE_TASKS: /tasks", console)

    def test_the_one_shot_prepares_the_inbox_the_console_writes(self) -> None:
        """A fresh volume is root:root 0755, and the console writes it as 10001 with no caps (#352).

        Without this the first "start a run" on a stack that has never run answers
        "Permission denied" on /tasks/<id>.json.tmp - and the supervisor, the same uid, could not
        claim the task either.
        """
        init = block(self.text, "workspace-init")
        self.assertIn("source: runtasks", init)
        self.assertIn("target: /tasks", init)
        operations = init.replace("\n", " ")
        self.assertIn("mkdir -p /tasks ", operations)
        self.assertIn("chmod 0777 /tasks ", operations)

    def test_both_sides_share_the_inbox_volume(self) -> None:
        for name in ("console", "run-supervisor"):
            with self.subTest(service=name):
                self.assertIn("source: runtasks", block(self.text, name))
        self.assertIn("\n  runtasks:", self.text)
class ConsoleUidTest(unittest.TestCase):
    """The console runs as the agent uid, so it can see a run while it runs (#249).

    A reader that does not own the catalogue must open a snapshot (`immutable=1`), and a snapshot
    of a WAL database is what is on disk: during a run every row is in the `-wal`, so the running
    session was invisible until the run ended. The owner opens it read-only with the WAL.
    """

    def setUp(self) -> None:
        self.console = block(Path("compose.yaml").read_text(encoding="utf-8"), "console")

    def test_it_runs_as_the_uid_the_catalogue_belongs_to(self) -> None:
        self.assertIn('user: "10001:10001"', self.console)
        self.assertNotIn('user: "0:0"', self.console)

    def test_it_needs_no_capability_to_read_what_it_owns(self) -> None:
        self.assertNotIn("DAC_OVERRIDE", self.console)
        self.assertIn("read_only: true", self.console)  # the root filesystem, still


class McpPageServiceTest(unittest.TestCase):
    """The console is told where the MCP servers are, and where the index is (#252).

    It reads the installed directory and the index; without both variables it can only say
    "none installed", which is what a person reads as "MCP is broken".
    """

    def setUp(self) -> None:
        self.console = block(Path("compose.yaml").read_text(encoding="utf-8"), "console")

    def test_it_is_told_where_the_installed_servers_are(self) -> None:
        self.assertIn("ORCH_MCP_DIR: /workspace/mcp", self.console)

    def test_it_is_told_where_the_index_is(self) -> None:
        self.assertIn("ORCH_MCP_INDEX: /data/mcp/index.json", self.console)
        self.assertIn("- ./data:/data:ro", self.console)  # the file is inside the read-only mount

    def test_it_reads_the_servers_and_cannot_install_one(self) -> None:
        self.assertIn("target: /workspace/mcp", self.console)
        self.assertIn("subpath: mcp", self.console)
        self.assertIn("target: /workspace/mcp\n        read_only: true", self.console)
