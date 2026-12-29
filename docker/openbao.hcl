# OpenBao for this stack: PebbleDB storage in a named volume, sealed at every start.
#
# PebbleDB, not `file`: OpenBao 2.7.0 removed the file storage backend, and a 2.7 image with
# `storage "file"` exits at once with "unknown storage type file". PebbleDB is the embedded
# single-node store the file backend was replaced by, so this is a rename and not a new
# dependency. A stack already holding data in a file volume needs a one-time
# `bao operator migrate`, which the README says.
#
# The store lives in the volume, so a restart keeps every secret. The price is that the
# server comes up sealed: someone holding the unseal keys must unseal it, and that is
# deliberate - auto-unseal would put the key next to the data it protects.
#
# No UI: nothing in this stack needs a browser to talk to the vault, and a UI is one more
# surface on a service that holds every secret.
#
# Memory locking stays on (this OpenBao no longer takes `disable_mlock`), so the container
# needs the IPC_LOCK capability: compose grants it and drops every other one.

storage "pebbledb" {
  path = "/openbao/file"
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = true
}

ui = false
