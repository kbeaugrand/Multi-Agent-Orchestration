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

# The only writable directory in the image. Everything else stays root-owned and
# read-only once the root filesystem is mounted read-only at run time.
RUN mkdir -p /workspace && chown orchestra:orchestra /workspace

# Runs as root on purpose: dropping the exec child to another uid needs CAP_SETUID.
# compose.yaml grants SETUID and SETGID and drops everything else.
WORKDIR /app

ENTRYPOINT ["python", "-m", "orchestra"]
CMD ["run"]
