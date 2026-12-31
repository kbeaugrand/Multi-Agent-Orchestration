#!/bin/sh
# Seed the one account the internal registry has (#260).
#
# The registry refuses every registration (`max_users: -1`), so the publisher's account is written
# here, before the registry starts, from the deployment's secret. Verdaccio stores htpasswd entries
# as bcrypt, and the hash is computed with the bcrypt implementation the registry image already
# ships - so the secret itself never reaches the disk, only its hash.
#
# Idempotent: an existing entry is left alone, so a restart does not rewrite the identity.
set -eu

file=${VERDACCIO_HTPASSWD:-/verdaccio/storage/htpasswd}
user=${VERDACCIO_PUBLISH_USER:-publisher}
secret=${VERDACCIO_PUBLISH_TOKEN:-}

if [ -z "$secret" ]; then
  echo "seed-user: VERDACCIO_PUBLISH_TOKEN is empty, so there is no account to seed" >&2
  exit 2
fi

mkdir -p "$(dirname "$file")"
if [ -s "$file" ] && grep -q "^${user}:" "$file"; then
  echo "seed-user: ${user} is already there"
  exit 0
fi

# Where the registry keeps its bcrypt implementation. Not a fixed path: the image decides how it
# lays out its dependencies, and a wrong guess is a registry with no account.
module=${BCRYPT_DIR:-}
if [ -z "$module" ]; then
  module=$(find / -maxdepth 8 -type d -name bcryptjs -print 2>/dev/null | head -1 || true)
fi
if [ -z "$module" ]; then
  echo "seed-user: no bcrypt implementation in this image, so no account could be written" >&2
  exit 1
fi

hash=$(node -e 'process.stdout.write(require(process.argv[1]).hashSync(process.argv[2], 10))' \
  "$module" "$secret")

if [ -z "$hash" ]; then
  echo "seed-user: ${module} produced no hash" >&2
  exit 1
fi

printf '%s:%s\n' "$user" "$hash" >> "$file"
# The registry runs as its own user: a file only root can read is a login that fails with a 401.
chown 10001:65533 "$file" 2>/dev/null || true
chmod 640 "$file" 2>/dev/null || true
echo "seed-user: ${user} is ready"
