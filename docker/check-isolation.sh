#!/bin/sh
# Prove the isolation guarantees instead of claiming them.
#
#   docker/check-isolation.sh          build, then assert from inside the container
#
# Every assertion runs inside the container, so it tests the real runtime and not
# the compose file's good intentions.
set -eu

cd "$(dirname "$0")/.."

# The container runs as your uid so it can write to the bind-mounted workspace.
export ORCH_UID="$(id -u)"
export ORCH_GID="$(id -g)"

echo "== building image =="
docker compose build

echo "== sandbox and container assertions =="
docker compose run --rm --no-TTY orchestra isolation-check --container

echo "== mounts as seen by the container =="
docker compose run --rm --no-TTY --entrypoint sh orchestra -c '
  echo "-- writable mounts --"; grep " rw," /proc/mounts | grep -v -E "^(proc|sysfs|cgroup|devpts|mqueue|shm|tmpfs /tmp)" || true
  echo "-- root filesystem --"; grep " / " /proc/mounts
  echo "-- identity --"; id
'
