"""The internal registry: one place a package comes from, and no way around it (#260).

An MCP server that comes from npm is fetched once, when a person approves it, and published into
a registry the deployment owns. The properties worth asserting are the ones that make "a server
nobody approved cannot be installed" true without anyone having to remember it.
"""

from __future__ import annotations

import unittest
from pathlib import Path

CONFIG = Path("docker/verdaccio/config.yaml")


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


class RegistryServiceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.registry = block(self.text, "registry")

    def test_it_is_built_from_the_current_stable_with_the_s3_plugin(self) -> None:
        # Built rather than pulled, so the plugin ships with the image (#260).
        self.assertIn("target: registry", self.registry)
        self.assertIn("image: orchestra-registry:local", self.registry)
        dockerfile = Path("docker/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("FROM verdaccio/verdaccio:7.2.1@sha256:", dockerfile)
        self.assertIn("verdaccio-aws-s3-storage@${REGISTRY_S3_PLUGIN_VERSION}", dockerfile)
        self.assertIn("ARG REGISTRY_S3_PLUGIN_VERSION=12.1.3", dockerfile)

    def test_it_reaches_the_object_store_and_nothing_else_new(self) -> None:
        # The packages live in SeaweedFS (#260); the credentials are the stack's own.
        self.assertIn("- storage\n", self.registry)
        self.assertIn("ORCH_REGISTRY_S3_ENDPOINT: \"http://seaweedfs:8333\"", self.registry)
        self.assertIn("ORCH_REGISTRY_S3_ACCESS_KEY", self.registry)

    def test_its_storage_is_a_volume_of_its_own(self) -> None:
        # The packages survive a restart, and the registry is the only writer.
        self.assertIn("registrydata:/verdaccio/storage", self.registry)
        self.assertIn("\n  registrydata:", self.text)

    def test_its_config_is_mounted_read_only(self) -> None:
        self.assertIn("./docker/verdaccio/config.yaml:/verdaccio/conf/config.yaml:ro", self.registry)
        self.assertIn("read_only: true", self.registry)

    def test_workers_reach_it_on_an_internal_network(self) -> None:
        # internal: true means no gateway: an install cannot become a way out of the stack.
        self.assertIn("- registry\n", self.registry)
        definition = self.text.split("\n  registry:\n", 1)[1]
        self.assertIn("internal: true", definition.split("\n  registryegress:", 1)[0])

    def test_the_registry_itself_has_no_way_out(self) -> None:
        # It has no uplink, so it needs no route: the publisher is what fetches (#260).
        self.assertNotIn("registryegress", self.registry)

    def test_the_publisher_is_the_only_one_with_a_route_out(self) -> None:
        publisher = block(self.text, "mcp-publisher")
        self.assertIn("- registryegress", publisher)
        members = [
            name
            for name in ("console", "orchestra", "orchestra-cli", "registry", "mcp-publisher")
            if "- registryegress" in block(self.text, name)
        ]
        self.assertEqual(members, ["mcp-publisher"], "another service can reach the internet")

    def test_the_publisher_holds_its_own_credential(self) -> None:
        publisher = block(self.text, "mcp-publisher")
        self.assertIn("ORCH_REGISTRY_TOKEN", publisher)
        # And the lead does not: a lead with the publish credential could install a server
        # without anyone approving it.
        for name in ("orchestra", "orchestra-cli", "console"):
            with self.subTest(service=name):
                self.assertNotIn("ORCH_REGISTRY_TOKEN", block(self.text, name))

    def test_the_publisher_and_the_lead_share_the_mailbox(self) -> None:
        publisher = block(self.text, "mcp-publisher")
        for subpath in ("requests", "outcomes"):
            with self.subTest(subpath=subpath):
                self.assertIn(f"subpath: {subpath}", publisher)
        self.assertIn("ORCH_MCP_REQUESTS: /requests", publisher)
        self.assertIn("ORCH_MCP_OUTCOMES: /outcomes", publisher)

    def test_the_operator_cli_installs_from_it(self) -> None:
        # `orchestra mcp install` runs here. The lead's own container gets the same network from
        # the role table (see LeadNetworkTest), not from the compose service it does not use.
        self.assertIn("registry", block(self.text, "orchestra-cli").split("networks:", 1)[-1])

    def test_the_demo_service_is_not_given_a_new_network(self) -> None:
        # It runs the supervisor, not a lead: its containers are created by the trigger, which
        # reads the role table. Adding the network here would be a route nothing asked for.
        self.assertNotIn("registry", block(self.text, "orchestra").split("networks:", 1)[-1])


class RegistryConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self.config = CONFIG.read_text(encoding="utf-8")

    def test_it_has_no_uplink_at_all(self) -> None:
        # This is the structural guarantee: a package the registry does not hold cannot be
        # proxied in, because there is nothing to proxy from. The approval publishes instead.
        self.assertNotIn("uplinks:", self.config)
        self.assertNotIn("proxy:", self.config)

    def test_its_packages_live_in_the_object_store(self) -> None:
        # S3-compatible endpoints such as SeaweedFS need path-style addressing, and there is no
        # DynamoDB here, so the registry's own state has to stay in S3 too (#260).
        self.assertIn("store:\n  aws-s3-storage:", self.config)
        self.assertIn("s3ForcePathStyle: true", self.config)
        self.assertIn("dynamoTableName: none", self.config)

    def test_the_bucket_and_the_credentials_are_names_not_values(self) -> None:
        # A bucket or a key written into the file would be a credential in the repository.
        for name in ("ORCH_REGISTRY_BUCKET", "ORCH_REGISTRY_S3_ACCESS_KEY", "ORCH_REGISTRY_S3_SECRET_KEY"):
            with self.subTest(variable=name):
                self.assertIn(name, self.config)
        self.assertNotIn("AKIA", self.config)

    def test_nobody_can_sign_up_to_publish(self) -> None:
        # One account, and it is seeded before the registry starts: the limit is reached from the
        # first second, so no container can register a second identity. `-1` would refuse
        # registration and the publisher's login with it ("user registration disabled").
        self.assertIn("max_users: 1", self.config)
        # By name, not "anyone authenticated": a token another caller obtained is not a publish
        # identity either.
        self.assertIn("publish: publisher", self.config)

    def test_an_install_does_not_call_out_for_an_audit(self) -> None:
        self.assertIn("audit:\n    enabled: false", self.config)


class WorkerImageTest(unittest.TestCase):
    """The worker image carries node, and npm knows only the internal registry."""

    def setUp(self) -> None:
        self.dockerfile = Path("docker/Dockerfile").read_text(encoding="utf-8")
        self.agent = self.dockerfile.split("FROM base AS agent", 1)[1]

    def test_node_comes_from_the_pinned_image(self) -> None:
        self.assertIn("FROM node:22-slim@sha256:", self.dockerfile)
        self.assertIn("COPY --from=nodejs /usr/local/bin/node", self.agent)

    def test_npm_points_at_the_internal_registry(self) -> None:
        self.assertIn("NPM_CONFIG_REGISTRY=http://registry:4873", self.agent)
        # And nowhere else: a worker that fell back to npmjs would be a second source of code.
        self.assertNotIn("registry.npmjs.org", self.agent)

    def test_the_image_does_not_carry_the_server_itself(self) -> None:
        # The image must not need rebuilding when the approved list changes (#260).
        self.assertNotIn("server-filesystem", self.dockerfile)


class LeadNetworkTest(unittest.TestCase):
    def test_the_lead_can_install_from_the_registry(self) -> None:
        from orchestra import roles

        self.assertIn("registry", roles.get("lead").networks)

    def test_a_unit_still_cannot(self) -> None:
        # The server container keeps `network: none`: the package is installed before it starts.
        from orchestra import roles

        self.assertNotIn("registry", roles.get("unit").networks)


if __name__ == "__main__":
    unittest.main()


class MailboxScaffoldingTest(unittest.TestCase):
    """The mailbox directories exist, with a mode every writer can use (#260).

    `workspace-init` runs as root without CAP_CHOWN, so the mode is the only lever - and a
    directory it does not create is one the trigger then fails to create inside a volume owned by
    the agent uid: "the workspace cannot be prepared at /workspace/outcomes".
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.init = block(self.text, "workspace-init")

    def test_the_mailbox_is_created_and_writable(self) -> None:
        for name in ("requests", "outcomes"):
            with self.subTest(directory=name):
                self.assertIn(f"/workspace/{name}", self.init)

    def test_every_scaffolding_directory_is_created_there(self) -> None:
        # The list in roles.py and the shell list in compose are two copies of one fact; a
        # directory in one and not the other is a run that cannot start.
        from orchestra import roles

        for name in sorted(roles.WORKSPACE_SCAFFOLDING):
            with self.subTest(directory=name):
                self.assertIn(f"/workspace/{name}", self.init)


class RegistryBootstrapTest(unittest.TestCase):
    """What has to exist before the registry serves its first publish (#260).

    Two things, and both fail in a way that reads like a broken deployment rather than like a
    missing step: the bucket its storage plugin writes into, and the publisher's account. Verdaccio 7
    has no login - the registration endpoint answers 409 once the account exists - so the account is
    registered once, after the registry is up, and the token it answers with is what the publisher
    publishes with. Only the account named `publisher` may publish, so the guarantee does not rest on
    the timing of that registration.
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")
        self.dockerfile = Path("docker/Dockerfile").read_text(encoding="utf-8")

    def test_the_registry_waits_for_its_bucket(self) -> None:
        self.assertIn(
            "registry-bucket: {condition: service_completed_successfully}",
            block(self.text, "registry"),
        )

    def test_the_publisher_waits_for_its_token(self) -> None:
        publisher = block(self.text, "mcp-publisher")
        self.assertIn("registry-token: {condition: service_completed_successfully}", publisher)
        # Read-only: it reads the credential it publishes with and never rewrites it.
        self.assertIn("/registry", publisher)

    def test_the_bucket_is_created_by_the_application(self) -> None:
        # Not by hand: the same signed request the store already accepts for pages.
        self.assertIn("orchestra.entrypoints.bucket", self.dockerfile)
        self.assertIn('"--bucket"', block(self.text, "registry-bucket"))

    def test_the_account_is_registered_once_and_no_second_one_can_be(self) -> None:
        self.assertIn("registry_token.py", self.dockerfile)
        self.assertIn("orchestra.entrypoints.registry_token", block(self.text, "registry-token"))
        config = Path("docker/verdaccio/config.yaml").read_text(encoding="utf-8")
        self.assertIn("max_users: 1", config)
        self.assertIn("publish: publisher", config)

    def test_the_plugin_directory_is_named(self) -> None:
        # Verdaccio does not look in its own plugin directory unless it is told to. Without this the
        # registry starts with "package not found" and keeps packages in local storage, which reads
        # as a working registry until the container is replaced.
        config = Path("docker/verdaccio/config.yaml").read_text(encoding="utf-8")
        self.assertIn("plugins: /verdaccio/plugins", config)

    def test_the_token_is_what_is_stored_and_not_the_secret(self) -> None:
        module = Path("src/orchestra/entrypoints/registry_token.py").read_text(encoding="utf-8")
        # The account's password is the deployment's secret; what reaches the disk is the token the
        # registry answered with, which is what a publish uses.
        self.assertIn("publish-token", module)
        self.assertIn("write_text(token", module)


class RegistryStateTest(unittest.TestCase):
    """The registry's own state object exists before the registry starts (#260).

    Its storage plugin reads that object at start; when it is missing it tries to *create* it with a
    `HeadObject`, which answers 404 for the very object it wanted to create, and the plugin throws
    from a promise nobody awaits - Verdaccio dies before it answers its first request.
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_bucket_init_creates_the_registry_state(self) -> None:
        bucket = block(self.text, "registry-bucket")
        self.assertIn("--registry-state", bucket)
        self.assertIn("--key-prefix", bucket)

    def test_the_state_it_writes_is_the_one_the_plugin_reads(self) -> None:
        from orchestra.entrypoints import bucket as bucketmod

        self.assertEqual(bucketmod.REGISTRY_STATE["name"], "verdaccio")
        self.assertEqual(bucketmod.REGISTRY_STATE["list"], [])


class RegistryProfileTest(unittest.TestCase):
    """The registry is part of the standard stack, not a profile a person has to know (#260).

    It was in the `demo` profile, so a stack started with `--profile web --profile llm` - the one
    the console and the model relay run in - came up without a registry and without a publisher,
    and the first approval would wait for something nobody started. Infrastructure is not a
    profile: the store, the trigger and the scheduler have none either.
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_the_registry_family_has_no_profile(self) -> None:
        for name in ("registry", "registry-bucket", "registry-token", "mcp-publisher"):
            with self.subTest(service=name):
                self.assertNotIn("profiles:", block(self.text, name))

    def test_the_supervisor_does_not_wait_for_the_registry(self) -> None:
        # Tempting, and wrong: `compose run orchestra demo` starts only that service's
        # dependencies, so depending on the publisher would make a demo wait for the registry, its
        # bucket and the store - and fail with them. A stack started with `up` has the publisher.
        self.assertNotIn("mcp-publisher", block(self.text, "orchestra"))


class ServiceEntrypointTest(unittest.TestCase):
    """A service that runs a Python module sets the entrypoint, not the command (#260).

    The agent image's entrypoint is `python -m orchestra`, so `command: ["python", "-m", "..."]`
    becomes `python -m orchestra python -m ...`: the container exits 2 with "argument command:
    invalid choice: 'python'". That is how `mcp-publisher` failed for the first person to run the
    stack, and `run-supervisor` had the same shape waiting for the first person to start a run from
    the console.
    """

    def setUp(self) -> None:
        self.text = Path("compose.yaml").read_text(encoding="utf-8")

    def test_no_service_appends_python_to_the_image_entrypoint(self) -> None:
        for name in ("mcp-publisher", "run-supervisor"):
            with self.subTest(service=name):
                body = block(self.text, name)
                self.assertNotIn('command: ["python"', body)
                self.assertIn('entrypoint: ["python", "-m", "orchestra.entrypoints.', body)
