# What the application may do: read the secrets it needs, by name, and nothing else.
#
# The stack never holds the root token. It holds a token carrying this policy, so a
# compromised orchestrator can read the memory password and cannot mint tokens, write
# policy, read the audit device or touch any other path.

path "secret/data/ORCH_*" {
  capabilities = ["read"]
}

# `vault ls` lists the names under the mount, which is a LIST on the directory. It
# returns names only, never a value, so it stays inside "read what this app needs".
path "secret/metadata/" {
  capabilities = ["list"]
}

path "secret/metadata/ORCH_*" {
  capabilities = ["read", "list"]
}
