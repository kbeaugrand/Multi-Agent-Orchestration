# syntax=docker/dockerfile:1.7
#
# One runtime stage, no build network, no runtime dependency.
# The image is meant to be run with a read-only root filesystem (see compose.yaml):
# the only writable place is the /workspace volume.
ARG PYTHON_VERSION=3.12
FROM python:${PYTHON_VERSION}-slim AS runtime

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

RUN groupadd --gid 10001 orchestra \
 && useradd --uid 10001 --gid orchestra --no-create-home --shell /usr/sbin/nologin orchestra

WORKDIR /app
COPY --chown=root:root src ./src
COPY --chown=root:root pyproject.toml README.md ./
# The MCP fixture server: a sibling container runs it in the CI proof, so it has to
# be in the image, root-owned and read-only like the rest.
COPY --chown=root:root docker/mcp ./docker/mcp

# The only writable directory in the image. Everything else stays root-owned and
# read-only once the root filesystem is mounted read-only at run time.
RUN mkdir -p /workspace && chown orchestra:orchestra /workspace

# Runs as root on purpose: dropping the exec child to another uid needs CAP_SETUID.
# compose.yaml grants SETUID and SETGID and drops everything else.
WORKDIR /app

ENTRYPOINT ["python", "-m", "orchestra"]
CMD ["run"]

# The trigger is the only process that talks to the Docker daemon, and it needs the
# client to do it. A separate stage keeps the CLI out of the image the agents run:
# a container that can start containers has no business being the one running agent
# code. The binary is fetched at build time and pinned.
FROM runtime AS trigger

ARG DOCKER_CLI_VERSION=27.3.1

RUN python -c "import urllib.request; urllib.request.urlretrieve( \
        'https://download.docker.com/linux/static/stable/x86_64/docker-' \
        '${DOCKER_CLI_VERSION}.tgz', '/tmp/docker.tgz')" \
 && tar -xzf /tmp/docker.tgz -C /tmp \
 && mv /tmp/docker/docker /usr/local/bin/docker \
 && rm -rf /tmp/docker /tmp/docker.tgz \
 && docker --version

CMD ["trigger", "--queue", "/queue"]
