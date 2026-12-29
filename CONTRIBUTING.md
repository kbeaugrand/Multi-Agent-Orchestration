# Contributing

This repository is small, but it is not a scratchpad. Every change goes through the
same loop, because a demo about verifiable work is only convincing if the way it is
built is verifiable too.

## The loop, with no exceptions

1. **Issue first.** Open an issue before writing code. It carries the specification,
   not just the wish: the problem, what the change must do, the acceptance criteria
   that decide it is done, and what is explicitly out of scope. A feature or a bug fix
   without an issue is not ready to start.
2. **Branch off `main`.** Name it `<type>/<short-slug>`, for example
   `feat/console-live-view` or `fix/compose-without-env`.
3. **Pull request.** The body links the issue with `Closes #n`, repeats the
   acceptance criteria as a checklist, and says for each one how the change meets it.
4. **CI must start *and* finish green.** Open the Checks tab of the pull request and
   confirm that every job listed below actually started and succeeded. A run that
   never started is a failure, not a pass: fix the workflow before touching the
   merge button. Do not merge, and do not report the change as done, on a run that is
   still queued, partially started, or red.
5. **Review.** A review comes from someone other than the author. When an agent
   reviews a change, the review says so and is never presented as a person's. A
   review that only restates the diff is not a review: it says what was checked, how,
   and what is still a known limit.
6. **Merge with a merge commit.** No squash, no rebase, no force-push. Pushed history
   is never rewritten, on `main` or on a branch someone else may have based work on.

Retroactive issues - a change that already exists and is only now being written down -
say so in their first line. They are the exception that proves the rule, not a way
around it.

## Gates

Every gate runs on every pull request, and the `main` ruleset requires them before a
merge (see *Settings -> Rules -> main*).

| Gate | Command | What it proves |
| --- | --- | --- |
| lint | `ruff check src tests` | no dead imports, no obvious bug patterns, security rules on |
| types | `mypy src` | the typed surface holds together |
| tests | `python -m unittest discover -s tests -t .` on 3.11 and 3.12 | the behaviour the tests describe |
| coverage | `python -m coverage report` (threshold in `.coveragerc`) | the suite still exercises the orchestrator |
| image build | `docker compose build` | the image still builds from a clean tree |
| secrets | `python -m orchestra vault check --vault tests/fixtures/vault.env --path workspace` | no fixture secret value leaked into the workspace |
| sandbox (host) | `python -m orchestra isolation-check` | path escapes, symlink escapes and the write quota are refused |
| container isolation | `python -m orchestra isolation-check --container`, run inside the container | read-only root filesystem, no network egress, non-root uid |

The last gate is the one that matters most: the assertions run *inside* the container,
so they test the real runtime and not the compose file's good intentions.

### What the gates do not prove

- **Coverage is measured on the orchestrator process only.** Worker and verifier
  agents run as subprocesses, so their lines are not counted. They are covered
  behaviourally by the container job, which runs the whole demo. The number is not a
  claim that "the agents are 70% tested".
- **Green CI is not a security review.** The isolation gate checks the guarantees
  this repository promises; it does not audit the container runtime itself.

## Run the gates locally before you push

CI is the record, not the first test. Run this and fix it before opening the pull
request:

```sh
make lint typecheck test isolation
python -m coverage run -m unittest discover -s tests -t .
python -m coverage report
docker compose build && make docker-check
```

The first version of this repository learned that the hard way: a pull request went
up with sixty lint errors and fifteen type errors, because the gates only ran in CI.
They run locally in one command now, and so should they for you.

## Commits

Subject in the imperative, under seventy characters: `fix(ci): compose must parse
without a .env`. The body says why the change is needed, not what the diff already
shows. One logical change per commit; a refactor and a behaviour change in the same
commit hide each other.

## Reporting something that is broken

Use the bug issue template and include what you ran, what you expected, what happened,
and the run id from `workspace/runs/<run-id>/`. The run directory holds `metrics.json`,
`events.jsonl` and the artifacts, which is usually enough to reproduce a failure
without guessing.
