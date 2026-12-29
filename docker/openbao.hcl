# OpenBao for this stack: file storage in a named volume, sealed at every start.
#
# The store lives in the volume, so a restart keeps every secret. The price is that the
# server comes up sealed: someone holding the unseal keys must unseal it, and that is
# deliberate - auto-unseal would put the key next to the data it protects.
#
# No UI: nothing in this stack needs a browser to talk to the vault, and a UI is one more
# surface on a service that holds every secret.

storage "file" {
  path = "/openbao/file"
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
}

# The container drops every capability except IPC_LOCK, which needs mlock disabled here.
disable_mlock = true

ui = false
