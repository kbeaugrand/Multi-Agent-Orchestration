# syntax=docker/dockerfile:1.7
#
# One image per role, from a shared base (#165).
#
# Every container used to run the same image and the same `orchestra` command, so the
# console carried the agent runtime, the pages server carried the orchestrator, and the
# isolation story rested on what each service was configured to do rather than on what it
# could do. Each stage below copies the modules its role needs and nothing else: a module
# that is not copied is not in the container, and `import orchestra.agents.lead` failing in
# the console is a stronger statement than a comment saying it must not be called.
#
# The lists come from the import closure of each entry point (`orchestra.entrypoints`), so
# a module added to a role's path has to be added here too - and the test that reads this
# file fails when a stage copies the agent package by accident.
#
# The agent image keeps the name `orchestra-demo:local`: it is what the trigger's allowlist
# names and what the demo's documentation tells a person to run.

ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim AS base

LABEL org.opencontainers.image.title="multi-agent-orchestration-demo" \
      org.opencontainers.image.description="Verifiable multi-agent orchestration stack, isolated in Docker" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    ORCH_WORKSPACE=/workspace \
    ORCH_INPUTS=/data \
    ORCH_PROVIDER=mock \
    HOME=/tmp

# libatomic1 is not for us: it is for the Node binary the agent stages copy out of the
# `nodejs` stage (#281). Node 26 links it, the Debian slim base does not ship it, and without
# it `node --version` fails with "error while loading shared libraries: libatomic.so.1" - a
# build that reads like a broken base image rather than a missing library. One package, no
# recommended extras, and the apt lists removed again so the layer carries only the library.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && rm -rf /var/lib/apt/lists/*

RUN groupadd --gid 10001 orchestra \
 && useradd --uid 10001 --gid orchestra --no-create-home --shell /usr/sbin/nologin orchestra

WORKDIR /app

# The only writable directory in the image. Everything else stays root-owned and
# read-only once the root filesystem is mounted read-only at run time.
RUN mkdir -p /workspace && chown orchestra:orchestra /workspace

# The trigger is the only process that talks to the Docker daemon, and it needs the
# client to do it. This stage is the only one that carries it: a container that can start
# containers has no business being the one running agent code.
FROM base AS trigger

ARG DOCKER_CLI_VERSION=27.3.1

RUN python -c "import urllib.request; urllib.request.urlretrieve( \
        'https://download.docker.com/linux/static/stable/x86_64/docker-' \
        '${DOCKER_CLI_VERSION}.tgz', '/tmp/docker.tgz')" \
 && tar -xzf /tmp/docker.tgz -C /tmp \
 && mv /tmp/docker/docker /usr/local/bin/docker \
 && rm -rf /tmp/docker /tmp/docker.tgz \
 && docker --version

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/catalog.py \
     src/orchestra/broker.py src/orchestra/config.py src/orchestra/launcher.py \
     src/orchestra/queue.py \
     src/orchestra/roles.py src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/trigger.py \
     src/orchestra/entrypoints/
# Runs as root on purpose: the daemon socket is root-owned and the launcher passes no
# capability of its own. compose.yaml drops everything except what it needs.
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.trigger"]
CMD ["--queue", "/queue"]

# The scheduler writes requests and reads a directory. No socket, no network, and no
# agent code: it cannot plan, which is the claim the schedule directory's read-only mount
# is there to make twice.
FROM base AS scheduler

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/catalog.py \
     src/orchestra/broker.py src/orchestra/config.py src/orchestra/launcher.py \
     src/orchestra/queue.py \
     src/orchestra/roles.py src/orchestra/scheduler.py src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/scheduler.py \
     src/orchestra/entrypoints/
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.scheduler"]
CMD ["--dir", "/schedule", "--fired", "/fired", "--queue", "/queue"]

# The console: the catalog, the runs and their pages. It reads them, and it carries no
# agent runtime, so a console that could plan a task is not a matter of configuration.
FROM base AS console

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/attachments.py \
     src/orchestra/catalog.py src/orchestra/chat_markdown.py \
     src/orchestra/uploads.py \
     src/orchestra/config.py src/orchestra/console_link.py src/orchestra/console_stats.py \
     src/orchestra/credential_request.py \
     src/orchestra/broker.py src/orchestra/knowledge.py src/orchestra/launcher.py \
     src/orchestra/mcp.py src/orchestra/memory.py src/orchestra/neo4j_store.py \
     src/orchestra/publish.py src/orchestra/queue.py src/orchestra/roles.py \
     src/orchestra/scheduler.py src/orchestra/semantic.py src/orchestra/vault.py \
     src/orchestra/vault_client.py src/orchestra/web.py src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/console.py \
     src/orchestra/entrypoints/
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.console"]
CMD ["--host", "0.0.0.0", "--port", "8080"]

# The model relay: a proxy with one target. Nothing else, and no Python beyond the
# standard library.
FROM base AS relay

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/modelrelay.py src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/relay.py \
     src/orchestra/entrypoints/
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.relay"]

# The allowlist proxy: the only way off the browser network.
FROM base AS proxy

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/webproxy.py src/orchestra/protocols.py \
     src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/proxy.py \
     src/orchestra/entrypoints/
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.proxy"]
CMD ["--listen", "0.0.0.0:3128"]

# The identities file the store authorises from. It mints nothing else and holds no
# orchestrator: one document, then it exits.
FROM base AS identities

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/publish.py \
     src/orchestra/sandbox.py src/orchestra/shared_store.py src/orchestra/vault.py src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/identities.py \
     src/orchestra/entrypoints/
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.identities"]

# The bucket the internal registry writes into (#260). S3 wants the bucket to exist before an
# object lands in it, and the first approval is the first object: an init container that only
# knows how to sign one PUT, rather than the whole orchestrator.
FROM base AS bucket

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/publish.py \
     src/orchestra/sandbox.py src/orchestra/shared_store.py src/orchestra/vault.py src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py src/orchestra/entrypoints/bucket.py \
     src/orchestra/entrypoints/registry_token.py src/orchestra/entrypoints/
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.bucket"]

# The one page that writes the vault (#229). It carries the store client (to read the
# template from the store), the vault client (to write the credential), and the fixed form -
# nothing else of the orchestrator, and no capability beyond writing one prefix.
FROM base AS vault-request

COPY --chown=root:root src/orchestra/__init__.py src/orchestra/credential_request.py \
     src/orchestra/publish.py src/orchestra/sandbox.py src/orchestra/shared_store.py \
     src/orchestra/vault.py src/orchestra/vault_client.py src/orchestra/vaultrequest.py \
     src/orchestra/
COPY --chown=root:root src/orchestra/entrypoints/__init__.py \
     src/orchestra/entrypoints/vaultrequest.py src/orchestra/entrypoints/
COPY --chown=root:root docker/vault-request/request.html /vault-request/request.html
ENTRYPOINT ["python", "-m", "orchestra.entrypoints.vaultrequest"]

# Static files and nothing else: the published pages server carries no Python code of
# this project at all.
FROM base AS pages

ENTRYPOINT ["python", "-m", "http.server"]
CMD ["8080", "--directory", "/pages"]

# The Playwright MCP server (#200): a headless Chromium a worker can drive through MCP,
# so the lead can ask for a browser action in a contract and a unit can carry it out.
#
# It is the second container that needs the web - the browser sidecar is the first - and it
# reaches it the same way: the proxy's network, the proxy's allowlist, never the network
# that has a route out. The server is installed here, at build time: a container that ran
# `npx` on first use would need the internet to fetch the package before it could reach the
# internet, which is a chicken and an egg and a supply-chain surprise.
# Pinned by digest: a rebuild must produce the same image, and a moving base tag is a change
# nobody made (#200).
FROM mcr.microsoft.com/playwright:v1.66.1-noble@sha256:6e51ecafc37cbc4a35e851b5610767561f89e7f0de7d2e91032b74a24f854199 AS mcp-playwright

# The server's version is pinned too: `@latest` moved under us once already, and the browser it
# then asked for was not the one the image had - which reads like a broken server rather than a
# version that changed overnight. 0.0.88 is the version this proof runs against.
ARG PLAYWRIGHT_MCP_VERSION=0.0.88

RUN npm install -g "@playwright/mcp@${PLAYWRIGHT_MCP_VERSION}" \
 && node "$(npm root -g)/@playwright/mcp/cli.js" install-browser chromium \
 && npm cache clean --force
# The browser build the server expects is its own, not the one the base image ships: the
# image carries chromium-1148 (Playwright 1.49) and the server asks for the build of the
# playwright version it depends on. Without this line the first call answers
# "Browser chrome-for-testing is not installed" (#200).

# The image's own user. A browser does not need root; `--no-sandbox` is what it needs
# instead, and the manifest's argv carries it. No ENTRYPOINT on purpose: the launcher passes
# the manifest's own command and arguments.
USER pwuser
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    NODE_OPTIONS=--no-deprecation

# The agent runtime: the lead, the workers, the verifier, the memory review, the MCP
# client, the vault and the store clients. This is the image the trigger starts a lead,
# a unit and a curator from, so it is the last stage: a plain `docker build` gets it.
# The internal MCP registry (#260): Verdaccio 7.2.1, the current stable, with the maintained S3
# storage plugin installed into the plugin directory the image already loads from.
#
# The plugin is pinned by version, and it is installed at build time - which is the one network
# call this image makes. At run time the registry only talks to the object store the deployment
# gives it, and it has no uplink: a package is put there by an approval, not fetched on demand.
FROM verdaccio/verdaccio:7.2.1@sha256:066adb1fff3cb19118d2a67165f59b12cf32b2d54fbe23b67f657dc65c9ed7d3 AS registry

ARG REGISTRY_S3_PLUGIN_VERSION=12.1.3

USER root
# Installed into Verdaccio's own package, not into its plugin directory: the registry resolves a
# storage plugin through Node's module resolution from its own code, and a package sitting in
# `/verdaccio/plugins/node_modules` was not found even with `plugins:` pointing there. Installing
# into the global root instead is worse - npm prunes the packages it finds there and removes
# Verdaccio itself ("verdaccio: not found"), so the install goes into the package that needs it.
RUN vdir=$(dirname "$(dirname "$(readlink -f "$(command -v verdaccio)")")") \
 && cd "$vdir" \
 && npm install --no-fund --no-audit --omit=dev \
        "verdaccio-aws-s3-storage@${REGISTRY_S3_PLUGIN_VERSION}" \
 && chown -R 10001:65533 "$vdir"
USER 10001

# Node for the worker image (#260). An MCP server that comes from npm needs a runtime, and the
# base image is `python:*-slim`. The binaries are copied from the pinned node image rather than
# installed from a package manager at build time: same version everywhere, no build-time network
# beyond the image pull.
#
# npm is configured to talk to the internal registry and nothing else. The registry is where an
# approval put the package; a worker that reached npmjs directly would be a second, unaudited
# source of code.
FROM node:26-slim@sha256:a74d637856659a6f5bb7e8e815a0c9c0be1901711ae0d0279c1e8a53e8d0c27e AS nodejs

FROM base AS agent

COPY --chown=root:root src ./src
COPY --chown=root:root pyproject.toml README.md ./

# Node, for an MCP server that comes from npm (#260). The registry is the internal one: it holds
# what an approval fetched, and a worker has no other source.
COPY --from=nodejs /usr/local/bin/node /usr/local/bin/node
COPY --from=nodejs /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && node --version && npm --version
ENV NPM_CONFIG_REGISTRY=http://registry:4873 \
    NPM_CONFIG_UPDATE_NOTIFIER=false \
    NPM_CONFIG_FUND=false \
    NPM_CONFIG_AUDIT=false

# The MCP fixture server: a sibling container runs it in the CI proof, so it has to
# be in the image, root-owned and read-only like the rest.
COPY --chown=root:root docker/mcp ./docker/mcp

# Runs as root on purpose: dropping the exec child to another uid needs CAP_SETUID.
# compose.yaml grants SETUID and SETGID and drops everything else.
ENTRYPOINT ["python", "-m", "orchestra"]
CMD ["run"]
