# Registry, sessions and the console

Everything a run does is written to one append-only catalog, `workspace/state/catalog.sqlite`.
It holds four things:

| Table | What it is | Authoritative? |
| --- | --- | --- |
| `exchanges` | The log: every prompt, every response, every session boundary, every registration | **Yes** |
| `sessions` | One row per run: task, models, status, units, tokens, reused and produced skill | No, rebuilt from the log |
| `agents` | One row per agent role and prompt version (digest, model, tools) | No, rebuilt from the log |
| `skills` | One row per skill version (digest, gate, path, session) | No, rebuilt from the log |

`orchestra catalog` prints the summary, `orchestra catalog --json` dumps all of it,
and `Catalog.rebuild()` regenerates the three projections from the log if they are
ever lost.

## What gets recorded

Every model call, from every role:

| kind | actor | content |
| --- | --- | --- |
| `session_started` / `session_finished` | orchestrator | task, models, status, units, attempts, tokens |
| `agent_registered` | orchestrator | role, version, prompt path, prompt sha256, model, tools |
| `plan`, `plan_repair` | lead | the full planning prompt and the plan it returned |
| `classify` | `worker:<unit>` | the findings it was given and the classification it returned |
| `verify` | `verifier:<unit>` | the deliverable, the criteria, the deterministic checks and the verdict |
| `skill` | skill-writer | the traces it was given and the SKILL.md it wrote |
| `skill_registered` / `skill_confirmed` / `skill_reused` | skill-writer / orchestrator | which skill version, which digest, which session |

A worker or a verifier never writes to the catalog. Each one runs in its own
process, returns its exchanges in its result file, and the orchestrator appends them.
That single writer is what keeps the chain linear.

## Immutability: what it guarantees, and what it does not

**Guaranteed:**

- `UPDATE` and `DELETE` on `exchanges` are refused by SQLite triggers, so no code
  path - including a bug or a careless `sqlite3` session - can rewrite history.
- Only the orchestrator process holds a write connection. Workers and verifiers get
  a filesystem sandbox and a tool allowlist; they have no database handle at all.
- Every row stores the hash of the row before it, computed over the row's own
  content. `orchestra catalog` recomputes the whole chain and reports the first row
  that does not match; `verify()` also returns the head hash.

**Not guaranteed:**

- **Rewrite of the whole file.** A process with write access to
  `workspace/state/catalog.sqlite` can drop the triggers, rewrite rows and recompute every
  hash. The chain would then verify. Detecting that needs an **anchor**: publish the
  head hash somewhere the agents cannot write - a commit, a timestamping service, a
  log on another machine - and compare. The console shows the head hash for exactly
  this purpose; nothing in this repo anchors it for you.
- **Confidentiality.** The catalog stores prompts and responses in clear text, in the
  workspace. It is a record, not a safe.
- **Deletion of the whole file.** Deleting the catalog is not detected; there is no
  replica.
- **Honest reporting by the orchestrator.** The chain proves the log was not edited
  afterwards, not that what was logged is true. A lying agent produces a perfectly
  valid chain.

If you need stronger guarantees, the next step is to sign each head hash with a key
the agents cannot read, or to append the head to an external log after every run.
Neither is implemented here, and calling this "immutable" without saying so would be
dishonest.

## Re-consumption

The orchestrator reads the catalog at the start of every run:

- **Agents** are registered by role with a prompt digest. An unchanged prompt keeps
  its version; a changed prompt file becomes the next version, so a session always
  points at an exact text.
- **Skills** are reusable only if their gate passed. When one exists for the task
  kind, the lead records `skill_reused`, passes its path into every audit contract,
  and the worker loads that skill's `scripts/scan.py` instead of the built-in engine.
  A run that produces the same skill text as an existing version records
  `skill_confirmed` rather than minting a duplicate version.

The demo shows the full cycle in three runs: v1 is registered (with the defect it
learned from), v2 is registered after a clean run (different gotchas), and a third
run confirms v2 and reuses it.

## The console

```sh
make docker-up        # http://127.0.0.1:8080, live
docker compose --profile demo run --rm orchestra-cli export --out /workspace/console
```

Pages: sessions, one session (units, verdicts, every exchange with its hash), agents,
skills, and the chain with its head hash. The console opens the catalog read-only and
never appends - it can start a run and answer a conversation, which write a task file and a
turn, never a catalogue row; `orchestra export` writes the same pages as files, which is how you
look at a run without publishing a port; `make docker-up` serves the same pages from
the stack, on the loopback interface only.
