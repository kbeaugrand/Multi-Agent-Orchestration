# Architecture

Six parts, one direction of flow: the lead plans, the registry coordinates, workers
produce files, the verifier judges files, and the skill writer packages what worked.

```
              +----------------------------------------------+
              | lead agent (orchestra.agents.lead)           |
              |  plan -> spawn -> read refs -> stop          |
              +-------+-----------------------+--------------+
                      | contracts             | verdicts
                      v                       ^
        +-------------------------+   +-------+------------------+
        | task registry (SQLite)  |   | verifier (fresh context) |
        | pending/running/...     |   | deterministic + review   |
        +-------+-----------------+   +-------^------------------+
                | claim                       | deliverable + criteria
                v                             |
        +-------------------------------------+------------------+
        | worker processes: one contract each, own OS process     |
        | tools limited to the contract, writes one artifact      |
        +------------------------+-------------------------------+
                                 v
                    workspace/runs/<run-id>/artifacts/...
                                 |
                                 v
                    skill writer -> gate -> workspace/skills/
```

## The six parts

| Part | Module | Responsibility | Never does |
| --- | --- | --- | --- |
| Lead | `agents/lead.py` | Decompose, validate contracts, run waves, enforce budgets, stop | Read a worker's reasoning or write a deliverable |
| Registry | `registry.py` | Shared state: who is pending, running, accepted, failed | Hold content (it holds references and status) |
| Catalog | `catalog.py` | Append-only log of every exchange, session, agent version and skill version | Let anyone rewrite or delete a row |
| Worker | `agents/worker.py` | Execute exactly one contract in its own process | Choose its own scope, call a tool it was not granted |
| Verifier | `agents/verifier.py` | Recompute the ground truth, then judge against criteria | Rewrite the deliverable or see the author's reasoning |
| Skill writer | `agents/skill_writer.py` | Turn a finished run into a skill folder, then gate it | Publish a skill that regresses a held-out case |
| Sandbox | `sandbox.py` | Resolve every path, refuse escapes, enforce the quota | Trust a path it was given |
| Console | `web.py` | Read-only view of the catalog, served or exported | Write anything |

## One run, step by step

1. **Decide.** The lead sends the task, the read-only input listing, the run prefix
   and the runtime's unit kinds and worker tools to the model. A `reply` ends the
   run with a direct answer, zero units and no skill.
   A `question` allows one clarification before a reply or plan. For a `units`
   response, each unit is parsed into a `TaskContract` and validated
   (see [task-contracts.md](task-contracts.md)). An invalid plan gets exactly one
   repair round, with the rejection message quoted back.
2. **Enqueue.** Contracts go into the registry and `plan.md` is written. From here
   on, the plan is data, not conversation.
3. **Wave.** `registry.claim(n)` returns up to *n* units whose dependencies are all
   accepted. Each one becomes a `python -m orchestra.agents.worker` process. A
   `generic` unit is a model loop: one JSON action per turn (`tool`, `final` or
   `blocked`, at most 12 turns), only the granted tools exist, and the deliverables
   of its `depends_on` units are given to it as input. The runtime writes the final
   content to the contracted path; `workspace.write` is limited to that path and
   `runs/<run-id>/artifacts/` of the run that wrote the contract. The demo `audit`
   and `synthesis` kinds keep their deterministic handlers.
4. **Verify.** Each successful unit gets a `python -m orchestra.agents.verifier`
   process. It loads the deliverable and the criteria, runs the deterministic check
   for the unit's kind (for a generic unit: not empty, and valid JSON for `.json`),
   and returns ACCEPT or REVISE with evidence.
5. **Close the gap.** A REVISE unit goes back to `pending` while it has attempts
   left, and its next contract carries the previous verdict. A unit that exhausts
   its attempts fails, and everything depending on it is marked blocked.
6. **Package.** For an audit run, the skill writer turns the traces (what was
   produced, which defects were found) into a skill folder and runs the acceptance
   gate. The report, metrics, registry snapshot and event log are written next to
   the artifacts.
7. **Answer.** The lead writes the reply to the person from the accepted results,
   what failed and what was refused - in the person's language, answering the
   question in its first sentence. The text is judged before it is shown
   (`answer.py`): empty or status-only answers, verbatim copies of a unit's report,
   the wrong language, and paths the run did not produce are refused, and the lead
   is asked once more with the reason. Both attempts land in the catalog, the
   verdict in the registry. If the model cannot answer at all, the composed
   material is the answer, so a run never ends with an empty screen. That one
   string is the CLI session's answer, the run page's answer and the chat's answer.

## Why one process per unit

The units are separate OS processes, not threads and not functions:

- a fresh context per unit is structural, not a convention: there is no shared
  memory to leak a previous unit's reasoning into the next one;
- the environment is rebuilt from an allowlist (`Config.child_env`), so a worker
  never inherits the lead's secrets;
- a crash, a hang or a memory blow-up is contained: the lead kills the process at
  `ORCH_UNIT_TIMEOUT_S` and records it as a failed unit instead of dying with it.

## Model providers

One interface, three names: `mock` (deterministic, offline), `lmstudio` (a model on
the host, no key) and `openai` (any hosted endpoint). All connection details are
environment variables, and the client refuses any host outside `ORCH_ALLOWED_HOSTS`,
so the only outbound route a container can have is the one it was configured with.
`python -m orchestra netcheck` probes that route and three external endpoints, and
reports which of them answer.

## Context discipline

The lead's context holds: the task, the plan, statuses, artifact references and
short summaries. It never holds a deliverable's body. This is the rule that keeps
one lead able to drive a large team: results travel through the filesystem, and
only references and verdicts travel back through the orchestrator.

With [semantic memory](../README.md#recalling-by-meaning), the lead asks SeaweedFS for
nearest IDs, resolves current facts in Neo4j, reranks them and walks one hop from up to
four matching entities. Named and recent results fill remaining slots, never more than
eight entries and six relations in total. The database returns bounded recent and named
results rather than transferring the entire graph. Counting current entries and matching
names can still scan nodes in Neo4j; rebuilding the index reads the whole graph.

## Budgets

Three hard limits, checked before every spawn and every charge: tokens, wall clock,
number of units. Exceeding one stops the run cleanly and is recorded as the reason.
A run that cannot fail on cost is not production ready.

## What the demo measures, and what it does not

The report gives wall clock, wave time, summed unit time, waves and attempts. On
this dataset (six modules, a few dozen milliseconds of real work per unit) the
fixed cost of starting a process dominates, so the timings say nothing about how
the design scales. They are there to make the run auditable, not to claim a
speed-up. `make demo` with `ORCH_MAX_WORKERS=1` and with `ORCH_MAX_WORKERS=4` gives
two comparable wall clocks if you want to see the difference at this scale.
