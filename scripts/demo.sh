#!/bin/sh
# Run the demo locally (no Docker, no network, no API key).
#
#   scripts/demo.sh [run-id]
set -eu
cd "$(dirname "$0")/.."

export PYTHONPATH=src
export ORCH_WORKSPACE="${ORCH_WORKSPACE:-$PWD/workspace}"
export ORCH_INPUTS="${ORCH_INPUTS:-$PWD/data}"
export ORCH_PROVIDER="${ORCH_PROVIDER:-mock}"
export ORCH_RUN_ID="${1:-run-$(date +%Y%m%d-%H%M%S)}"

python3 -m orchestra run
echo
echo "report: $ORCH_WORKSPACE/runs/$ORCH_RUN_ID/report.md"
