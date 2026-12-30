# What the page that writes the vault may do: write one credential, and nothing else.
#
# This is a second token on purpose. The application token can read every secret in the
# mount, and the service that serves the form is the one container a person's browser
# reaches: handing it the reading token would turn a filled form into a way to read the
# whole vault. So it gets `create`/`update` on one prefix, and no `read` at all - it writes
# a value it never sees again, and it cannot list or open what it wrote.
path "secret/data/ORCH_CREDENTIAL_*" {
  capabilities = ["create", "update"]
}
