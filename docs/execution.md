# Code execution

An agent that cannot run anything can only assert. This is the one way an agent
runs code here, and what it does not protect against.

## What runs

`code.run` is a tool a contract can grant, like `workspace.write`. It executes a
Python script with `python -I -S` in a throwaway directory
`workspace/runs/<run-id>/exec/<unit-id>/`, with:

- a timeout (`ORCH_EXEC_TIMEOUT_S`, default 30 s), enforced twice: the parent kills
  the process, and `RLIMIT_CPU` kills it from inside;
- `RLIMIT_AS` at 768 MB, `RLIMIT_NOFILE` at 64, `RLIMIT_NPROC` at 64;
- a minimal environment: `PATH`, `PYTHONPATH`, `LANG`, `HOME` and `TMPDIR` pointing
  at the exec directory. No `ORCH_*` variable, so no API key, no vault path, no
  inherited secret;
- stdout and stderr captured, truncated at 64 kB and 16 kB, and written to
  `result.json` next to the script.

From the shell, the same path is `python -m orchestra exec --script <file> --unit <id>`.

## What is recorded

One row per execution in `registry.sqlite` (`exec_calls`): run id, unit id, the
command, the exit code, the duration, the SHA-256 of stdout, and whether stdout was
truncated. The output itself stays in the run directory as an artifact, so the
registry stays small and the evidence stays complete.

## The barrier that matters

The child does not keep the orchestrator's uid. Before the script runs, the exec
directory is handed to `ORCH_AGENT_UID` (default 10001) and the child drops to that
uid: `setgroups`, `setgid`, `setuid`, in that order, inside the preexec hook. The
store files are `0600` and owned by the orchestrator, so agent-run code cannot open
them for writing, cannot replace them, and cannot delete them.

That costs one guarantee to buy another: the orchestrator must be root to be allowed
to drop privileges, so it runs as root with only `CAP_SETUID`, `CAP_SETGID` and `CAP_DAC_OVERRIDE`, and
the isolation gate asserts the capability set rather than a non-root uid. It is a
trade, and `docs/security-model.md` says so.

Without root (on a bare host, or on Docker Desktop for macOS where the bind mount's
ownership is virtualised), the child keeps our uid and the barrier is absent.
`orchestra isolation-check --container` runs the check against a disposable
catalog and registry on the workspace mount. The temporary directory mirrors the
workspace permission bits so a world-writable mount is not hidden by a private
temporary directory. A failed check does not replace the live catalog or its anchor. A private mount (mode `0700`) is reported as `SKIP`, not `PASS`: the
check's directory belongs to the orchestrator's uid, so the agent uid reaches it
through the "other" bits alone, and without them the attack fails for lack of access
rather than because the store is protected.

## What this does not protect against

The confinement above keeps a script inside its directory and inside its budget.
It does not sandbox the process. What stops a script from writing to `/etc` or
opening a socket is the container: read-only root filesystem, one writable volume,
`network_mode: none`, non-root user. `orchestra isolation-check --container` asserts
exactly that from inside.

On a host without the container (`make test`, `make demo`), the directory
confinement is advisory: a script that writes to `/tmp` or opens a socket will
succeed. That is why the isolation gate that matters runs in the container, in CI,
and why the CI job that proves it is a required check on `main`.

## Unit ids are path segments

The unit id becomes a directory name, so it is validated (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`).
A crafted id such as `../../escape` would otherwise place the run outside its own
tree, still inside the workspace - a quiet escape the sandbox would allow because it
only guards the root. A test covers it.
