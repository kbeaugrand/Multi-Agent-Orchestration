# Task contracts

A contract is the whole interface between the lead and a worker. Everything the
worker is allowed to know, do and write is in it, and everything the verifier needs
to judge the result is in it too.

## The four mandatory fields

| Field | What it must say | Why it is mandatory |
| --- | --- | --- |
| `objective` | The goal, in one sentence, 20 to 600 characters | A vague goal is where duplicated work and scope creep start |
| `deliverable` | The exact file the worker writes, under `runs/<run-id>/` | A unit with no file has no result anyone can check |
| `acceptance` | 1 to 8 checkable criteria | The verifier needs the target, not an opinion |
| `out_of_scope` | What the worker must not do | The cheapest way to stop a unit from "helpfully" doing more |

Plus three operational fields: `allowed_tools` (a subset of a closed list),
`depends_on` (empty when the unit is truly independent) and `kind`.

## Example

```json
{
  "id": "audit-mod_03_rules",
  "objective": "Audit mod_03_rules.py against the six static rules and produce one finding per detected defect, with severity, evidence line and fix hint.",
  "deliverable": "runs/run-20261229/artifacts/findings/mod_03_rules.json",
  "acceptance": [
    "every finding names a rule id from R001-R006 and a line number that exists",
    "the evidence string is the exact source line for that number",
    "each finding carries a severity in {blocking, major, minor} and a one-line fix"
  ],
  "allowed_tools": ["inputs.read", "audit.scan", "audit.classify", "workspace.write"],
  "out_of_scope": ["editing the audited module", "auditing other modules"],
  "depends_on": [],
  "kind": "audit",
  "payload": {"module": "mod_03_rules.py"}
}
```

## What validation refuses

`TaskContract.validate()` rejects a unit, with the reason, when:

- a mandatory field is missing;
- the objective is shorter than 20 characters (that is a label, not a goal);
- the deliverable is absolute, contains `..`, is not under `runs/`, or is not
  `.json`/`.md`;
- the deliverable is not a normalised path (`./`, `//`, a backslash, a `~`, a `:`,
  or a segment ending in a dot or a space: Windows reads `contracts.`, the 8.3 short
  name `CONTRA~1` and the NTFS stream `contracts:$I30:$INDEX_ALLOCATION` as
  `contracts`);
- the deliverable is outside the current run, `runs/<run-id>/`: the lead checks it
  when it plans and the worker again when it receives the contract, so a unit cannot
  overwrite an earlier run;
- the deliverable would overwrite a file the run keeps (`report.md`, `plan.md`,
  `metrics.json`, `manifest.json`, `registry.json`, or anything under `contracts/`,
  `results/`, `verdicts/`, `logs/`, `exec/`, `web/`), whatever the letter case;
- there is no acceptance criterion, or a criterion is shorter than 8 characters;
- a tool outside `KNOWN_TOOLS` is named;
- `out_of_scope` is empty;
- a unit depends on itself, on an unknown unit, or the plan has a cycle;
- the plan has duplicate ids or more units than `ORCH_MAX_UNITS`.

The lead gets one repair round: the rejection message is sent back to the model with
the plan request. A second invalid plan fails the run before anything is spawned,
which is the point - a bad plan must not cost a wave of processes.

## Dependencies are a scheduling fact, not a chat

`depends_on` does not create a conversation. The registry simply refuses to hand a
unit to a worker until every dependency is `accepted`. In the demo, the synthesis
unit depends on the six audit units and therefore runs in a later wave, with no
message passing at all.

## Writing acceptance criteria

Good criteria are countable, comparable or quotable:

- "every finding names a rule id from R001-R006 and a line number that exists"
- "the totals per severity match the sum of the per-module files"
- "the report lists every accepted module exactly once"

Bad criteria are moods:

- "the report is clear"
- "the audit is complete"
- "the code is good"

A criterion the verifier cannot check is a criterion that will be passed by
politeness.
