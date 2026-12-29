# Security model

The request was blunt: the system must be totally isolated and run in Docker with a
restricted filesystem only. This document says exactly what that means here, what is
enforced where, and what is deliberately out of scope.

## Six layers, all enforced at run time

| Layer | Enforced by | What it stops |
| --- | --- | --- |
| Read-only root filesystem | `read_only: true` in `compose.yaml` | Writing anywhere in the image: no dropped payload, no modified code |
| One writable volume | `./workspace:/workspace` | Results cannot land outside the run directory |
| Read-only inputs | `./data:/data:ro` | An agent editing the corpus it is auditing |
| No network | `network_mode: none` | Exfiltration, downloads, callbacks, DNS |
| No capabilities | `cap_drop: [ALL]` + `no-new-privileges:true` | Privilege escalation, mounts, raw sockets |
| Non-root, capped | `user: 10001:10001`, `pids_limit`, `mem_limit`, `cpus` | Fork bombs, memory exhaustion, CPU theft |

`docker/check-isolation.sh` runs the assertions from inside the container instead of
trusting the file:

```sh
docker/check-isolation.sh
```

It fails if the root filesystem is writable, if an outbound connection succeeds, if
the uid is 0, or if any of the sandbox checks below stops holding.

## The in-process sandbox

Docker restricts the filesystem; `sandbox.py` restricts the paths. Every path an
agent handles goes through it, and it refuses:

- absolute paths (`/etc/passwd`);
- traversal (`../`, `a/../../b`);
- NUL bytes and paths longer than 240 characters;
- symlink escapes: the path is resolved and must stay under its root, so a symlink
  pointing at `/etc` cannot be walked through;
- writes that exceed `ORCH_WRITE_QUOTA_MB` for the run;
- reads above 1 MB per file, so a unit cannot pull a huge input into its context.

Writes are atomic: the payload goes to `<name>.tmp` and is renamed, so a reader
never sees a half-written artifact.

## What a worker cannot do

A worker gets one contract and a toolbox built from it. Calling a tool the contract
did not grant raises `ToolDenied` before the tool runs; naming a tool that does not
exist in the closed list is rejected at contract validation, before the process
starts. There is no shell tool in the list at all.

## Threat model

In scope:

- an agent that goes off-scope, duplicates work or invents findings;
- an agent that tries to write outside its run directory;
- an agent that hangs, crashes or floods the disk;
- a run that would cost more than its budget;
- a prompt or an input that asks the system to do something else.

Out of scope, and stated plainly:

- **Model-level prompt injection inside the audited corpus.** The demo's inputs are
  Python source, and the deterministic scanner parses them as data. A real corpus of
  prose would need an explicit input-sanitisation policy; this repo does not claim
  one.
- **Kernel or container-runtime escapes.** The isolation here is Docker's. If the
  runtime is compromised, so is everything above it.
- **Multi-tenant isolation.** One run, one workspace. Two runs on the same volume
  share it by design.
- **Secrets.** The demo needs none. If you switch to a real provider, `ORCH_API_KEY`
  is passed to child processes only when the provider needs it, and it is never
  written to an artifact or a log.

## Switching to a real provider

`ORCH_PROVIDER=openai` removes the offline guarantee: the container needs egress.
That is a deliberate trade-off and it must be made explicitly - replace
`network_mode: none` with a network that reaches your model endpoint only, keep the
read-only root filesystem, and expect every unit to cost tokens. The mock provider
exists so that the isolation claims above can be tested with no network at all.
