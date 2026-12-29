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
