#!/bin/sh
# Initialise, unseal and configure the vault, then hand the container to the server.
#
# The unseal key and the root token live in their own volume, mounted only here: the
# orchestrator and the console never see them, and neither is in .env. That is the trade-off
# this stack chose - the vault opens itself, so the protection is the key volume's
# permissions and the host, not the absence of the key.
#
# POSIX sh on purpose, and LF endings: a CRLF script fails on `\r` in the first line.
set -eu

KEYS_DIR="${ORCH_VAULT_KEYS_DIR:-/openbao/keyring}"
INIT_FILE="$KEYS_DIR/init.json"
CONFIG="${ORCH_VAULT_CONFIG:-/openbao/config/openbao.hcl}"
POLICY="${ORCH_VAULT_POLICY:-/openbao/config/openbao-policy.hcl}"

# The volume is created by Docker owned by root, and this container runs as root so it can
# own its own store: it drops every capability and mounts nothing from the host but the three
# read-only config files. A pre-chowned volume would need an init container for a demo gain.
# Docker creates the named volumes, and on Docker Desktop the owner it gives them does not
# match root inside this container. This container drops every capability, so root without
# DAC_OVERRIDE cannot write a directory owned by someone else: pebbledb answered "open
# /openbao/data/LOCK: permission denied". Take ownership explicitly, with CHOWN as the only
# capability added back, so the server still runs with the least it can.
mkdir -p "$KEYS_DIR"
chown -R 0:0 /openbao/data "$KEYS_DIR" 2>/dev/null || true
export BAO_ADDR="${BAO_ADDR:-http://127.0.0.1:8200}"

# The server runs in the background so this script can talk to it, and the container's exit
# code is the server's. Its output stays on the container's stdout: a server that dies on the
# way up must say why in `docker logs`, and a redirect to a file loses the lines still sitting
# in a buffer when it dies.
bao server -config="$CONFIG" &
server_pid=$!
trap 'kill -TERM "$server_pid" 2>/dev/null || true' TERM INT

# Wait for the API with the vault's own client: `bao status` is 0 unsealed, 2 sealed, anything
# else means it is not listening yet. Curl would be one more thing to assume inside the image.
attempts=0
while :; do
    rc=0
    bao status > /dev/null 2>&1 || rc=$?
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
        break
    fi
    attempts=$((attempts + 1))
    if [ "$attempts" -gt 60 ]; then
        echo "openbao: the server never answered; the client says:" >&2
        bao status >&2 || true
        exit 1
    fi
    sleep 1
done

# One init, ever. The file is the record: a restart finds it and skips this.
if [ ! -f "$INIT_FILE" ]; then
    echo "openbao: initialising the store" >&2
    bao operator init -key-shares=1 -key-threshold=1 -format=json > "$INIT_FILE"
    chmod 600 "$INIT_FILE"
fi

# `bao operator init -format=json` pretty-prints, so the key sits on its own line inside the
# array: flatten the document before matching, or the key reads as absent and the vault stops
# on a file that is perfectly good.
flat=$(tr -d ' \n' < "$INIT_FILE")
root_token=$(printf '%s' "$flat" | sed -n 's/.*"root_token":"\([^"]*\)".*/\1/p')
unseal_key=$(printf '%s' "$flat" | sed -n 's/.*"unseal_keys_b64":\["\([^"]*\)".*/\1/p')
if [ -z "$root_token" ] || [ -z "$unseal_key" ]; then
    echo "openbao: $INIT_FILE holds no root token or unseal key" >&2
    exit 1
fi

if bao status 2>/dev/null | grep -q 'Sealed *true'; then
    bao operator unseal "$unseal_key" > /dev/null
    echo "openbao: unsealed" >&2
fi

# The application's own token, registered with the policy, idempotently: a restart finds it
# and nothing changes. The value is the one already in .env, so nothing is printed.
if [ -n "${ORCH_VAULT_TOKEN:-}" ]; then
    # A fresh store has no key-value engine: dev mode mounts `secret/` for you, a real one does
    # not, and without it every write lands on a path that does not exist. Idempotent, so a
    # restart finds it and nothing changes.
    BAO_TOKEN="$root_token" bao secrets enable -path=secret kv-v2 > /dev/null 2>&1 || true
    BAO_TOKEN="$root_token" bao policy write orchestra "$POLICY" > /dev/null
    BAO_TOKEN="$root_token" bao token create \
        -id="$ORCH_VAULT_TOKEN" -policy=orchestra -ttl=0 -display-name=orchestra \
        > /dev/null 2>&1 || true
    echo "openbao: policy and application token in place" >&2
fi

# The page that writes the vault gets its own token, write-only on one prefix (#229). It is
# created the same idempotent way, from the value in .env, and a deployment that sets none
# simply does not run that service.
if [ -n "${ORCH_VAULT_REQUEST_TOKEN:-}" ] && [ -f "${ORCH_VAULT_REQUEST_POLICY:-/openbao/config/openbao-request-policy.hcl}" ]; then
    BAO_TOKEN="$root_token" bao policy write vault-request \
        "${ORCH_VAULT_REQUEST_POLICY:-/openbao/config/openbao-request-policy.hcl}" > /dev/null
    BAO_TOKEN="$root_token" bao token create \
        -id="$ORCH_VAULT_REQUEST_TOKEN" -policy=vault-request -ttl=0 -display-name=vault-request \
        > /dev/null 2>&1 || true
    echo "openbao: write-only token for the credential page in place" >&2
fi

wait "$server_pid"
