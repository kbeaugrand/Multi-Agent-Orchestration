# What the application may do: read the secrets it needs, by name, and nothing else.
#
# The stack never holds the root token. It holds a token carrying this policy, so a
# compromised orchestrator can read the memory password and cannot mint tokens, write
# policy, read the audit device or touch any other path.

path "secret/data/ORCH_*" {
  capabilities = ["read"]
}

path "secret/metadata/ORCH_*" {
  capabilities = ["read", "list"]
}
