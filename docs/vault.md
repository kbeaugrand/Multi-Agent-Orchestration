# Secrets

Agents that install MCP servers or drive a browser will need credentials. This is
where they go, and what the repository promises about them.

## Where secrets live

One file, **outside the repository**, path in `ORCH_VAULT_FILE`, mounted read-only
into the container. Format: `NAME=value`, `#` starts a description.

```
GITHUB_TOKEN=...   # push access for the demo repository
```

`tests/fixtures/vault.env` holds fake values with the same shape, so the tests and
the CI leak check have something to work with. No real secret is in this repository,
and a test asserts that the fixture values are the only ones present.

## How an agent uses one

By name, never by value:

- a contract or a manifest references `secret://GITHUB_TOKEN`;
- the broker resolves it at the moment of use and hands it to a process (an MCP
  server spawn, a `code.run` environment) - `Vault.env_for` refuses a plain value
  where a reference is expected, because that is how a secret ends up in a prompt;
- the registry records **which unit asked for which secret name**, never the value.

## What refuses a leak

- **Prompts.** The provider is wrapped in `GuardedProvider`: a prompt containing a
  known value is refused before it is sent, and the refusal names the secret. Once a
  value is in a prompt it has left the machine; cleaning up afterwards is not a fix.
- **Logs, artifacts, console.** `Vault.redact` replaces every known value (longest
  first) with `secret://name`. Short values are left alone so ordinary text is not
  mangled - a deliberate trade, and the reason `MIN_REDACT_LEN` is eight characters.
- **CI.** `python -m orchestra vault check --vault tests/fixtures/vault.env --path workspace`
  exits non-zero when a fixture value is found anywhere under `workspace/`. The gate
  is only as good as the fixture: it proves the check can fail, not that your vault
  is clean. Run the same command with your own vault before publishing a run.

## What is not claimed

- **No encryption at rest.** The protection is file permissions and the read-only
  mount. A process that can read the file can read the secrets.
- **No rotation, no UI, no external secret manager.**
- **Redaction is best effort.** It matches the exact values it knows. A secret
  transformed by an agent (base64, split, quoted) will not match, which is one more
  reason the prompt guard refuses rather than redacts.
